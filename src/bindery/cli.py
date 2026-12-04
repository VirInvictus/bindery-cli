"""Command-line interface for Bindery."""

from __future__ import annotations

import argparse
import csv
import difflib
import html
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import zipfile
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

from . import __version__, fastsweep
from ._ui import available_themes as _ui_available_themes
from ._ui import configure_theme as _ui_configure_theme
from ._ui import tqdm
from .audit import (
    ALL,
    DEFAULT_MAX_DOC_CHARS,
    DEFAULT_MIN_CHARS,
    DEFAULT_THIN_CHARS,
    resolve_library_root,
    run_directory,
    run_single,
)
from .audit import (
    run_library as run_audit_library,
)
from .epub import RepairFlags, ncx_uid_mismatch, repair_epub, spine_resolution
from .library import (
    CalibreIdResolver,
    atomic_replace,
    install_format,
    iter_epubs,
    make_backup,
)
from .observe import run_observe
from .validate import (
    CheckResult,
    OracleTimeout,
    epubcheck_available,
    gate,
    no_worse,
    run_epubcheck,
    set_daemon_pool_size,
)


@dataclass
class Outcome:
    epub: Path
    # accept | partial | reject | nochange | equal | unvalidated | error | unreadable
    status: str
    before: CheckResult | None
    after: CheckResult | None
    summary: str
    # The structured half of `summary`: the RepairReport's own data, so
    # consumers (run phase1's decisions, CalibreQuarry's lossy-consent
    # mirror) read fix classes as data instead of substring-matching the
    # rendered string.
    fixes: dict[str, int] = field(default_factory=dict)
    ncx_uid_synced: bool = False
    watermark_refusals: int = 0


def _flags_from_args(args: argparse.Namespace) -> RepairFlags:
    """The repair selection from parsed args: each flag OR'd with --all, so
    --all enables every opt-in. The one place the argparse-to-RepairFlags
    name mapping is spelled out; both verbs share it."""
    all_ = getattr(args, "all", False)
    return RepairFlags(
        fix_ids=args.fix_ids or all_,
        reserialize=args.reserialize or all_,
        strip_attrs=args.strip_bad_attrs or all_,
        strip_pagination=args.strip_pagination or all_,
        strip_brokentags=args.strip_broken_tags or all_,
        strip_watermarks=args.strip_watermarks or all_,
        strip_stub_docs=args.strip_stub_docs or all_,
        escape_entities=args.escape_unknown_entities or all_,
        img_alt=args.add_img_alt or all_,
        empty_body=args.fix_empty_body or all_,
        missing_title=args.fix_missing_title or all_,
        id_colons=args.fix_id_colons or all_,
        block_in_inline=args.unwrap_block_in_inline or all_,
        invalid_value=args.strip_invalid_value or all_,
        illegal_tags=args.unwrap_illegal_tags or all_,
        page_map=args.fix_page_map or all_,
        fix_opf_scheme=args.fix_opf_scheme or all_,
        strip_epub3_attrs=args.strip_epub3_attrs or all_,
        downgrade_epub3=args.downgrade_epub3_tags or all_,
        prune_missing=args.prune_missing_resources or all_,
        declare_missing=args.declare_missing_items or all_,
        strip_anchors=args.strip_broken_anchors or all_,
        prune_ncx_targets=args.prune_dangling_ncx_targets or all_,
        url_spaces=args.encode_url_spaces or all_,
        fix_container=args.fix_container or all_,
        fix_media_types=args.fix_media_types or all_,
        fix_cover=args.fix_cover or all_,
        fix_ncx_ref=args.fix_ncx_ref or all_,
        dedupe_opf_entries=args.dedupe_opf_entries or all_,
        strip_empty_identifiers=args.strip_empty_identifiers or all_,
        fix_spine_mimes=args.fix_spine_mimes or all_,
        comment_double_hyphens=args.fix_comment_double_hyphen or all_,
        svg_dup_ids=args.fix_svg_dup_ids or all_,
        duplicate_ids=args.fix_duplicate_ids or all_,
        cdata_terminator=args.fix_cdata_terminator or all_,
        misnested_inline=args.fix_misnested_inline or all_,
        stray_close=args.fix_stray_close or all_,
        unterminated_attr=args.fix_unterminated_attr or all_,
        unbound_prefix=args.fix_unbound_prefix or all_,
        unique_identifier=args.fix_unique_identifier or all_,
        package_version=args.fix_package_version or all_,
        doctype=args.fix_doctype or all_,
        prune_guide_refs=args.prune_invalid_guide_refs or all_,
        item_properties=args.fix_item_properties or all_,
        double_colon_tags=args.fix_double_colon_tags or all_,
        presentational_attrs=args.strip_presentational_attrs or all_,
        encode_ref_brackets=args.encode_ref_brackets or all_,
        encode_ref_delims=args.encode_ref_delims or all_,
        strip_dead_font_faces=args.strip_dead_font_faces or all_,
        prune_dead_spine=args.prune_dead_spine or all_,
    )


def process_book(
    epub: Path,
    workdir: Path,
    validate: bool,
    flags: RepairFlags | None = None,
    before: CheckResult | None = None,
) -> Outcome:
    """Repair `epub` into a temp file and decide whether the result is acceptable.

    `before` is a pre-measured epubcheck result for `epub` (from a --sweep pass),
    saving a second multi-second run; when None it is measured here."""
    repaired = workdir / "repaired.epub"
    report = repair_epub(epub, repaired, flags=flags)
    if not report:
        # A sweep-measured candidate keeps its measurement: the file is
        # unchanged, so its before counts ARE its after counts, and a
        # measured residual must reach the JSON and the trouble exit (issue
        # #62: a schema finding no bindery fix targets used to report as a
        # clean, null-counted nochange). The standalone probe (before is
        # None) stays unmeasured: the oracle would run a second time for no
        # gate value, and repair never exits 2.
        return Outcome(epub, "nochange", before, before, "no applicable fixes")

    summary = ", ".join(f"{k}:{v}" for k, v in report.fixes.items())
    if report.ncx_uid_synced:
        summary = (summary + ", " if summary else "") + "ncx_uid_synced"
    if report.watermark_refusals:
        summary = (summary + ", " if summary else "") + (
            f"watermark_refusals:{report.watermark_refusals}"
        )

    if not validate:
        return Outcome(
            epub,
            "unvalidated",
            None,
            None,
            summary,
            fixes=report.fixes,
            ncx_uid_synced=report.ncx_uid_synced,
            watermark_refusals=report.watermark_refusals,
        )

    timed_out = False

    if before is None:
        try:
            before = run_epubcheck(epub, entry_count=report.entry_count)
        except OracleTimeout:
            timed_out = True
    after = None
    try:
        after = run_epubcheck(repaired, entry_count=report.out_entry_count)
    except OracleTimeout:
        timed_out = True
    if before is None or after is None:
        # Validation was requested but the oracle failed (crash, timeout, unparsable
        # output). This is "error", not "unvalidated": the gate did not accept the
        # repair, so it must never be applied. Only --no-validate skips the gate.
        # A timeout after the scaled budget and the retry says so by name (issue
        # #15): the flake must not read as a crash.
        reason = "epubcheck timeout" if timed_out else "epubcheck failed"
        return Outcome(
            epub,
            "error",
            before,
            after,
            summary + f" ({reason})",
            fixes=report.fixes,
            ncx_uid_synced=report.ncx_uid_synced,
            watermark_refusals=report.watermark_refusals,
        )
    verdict = gate(before, after)
    if verdict == "noop" and before.fatals > 0:
        # The masked-axis rule. v0.51.0 (issue #9) named it for the NCX uid
        # sync; v0.57.0 (issue #22) generalizes it to every fired fix. A
        # still-fatal package keeps epubcheck's per-file halt, so any gain
        # living below the halt — the dtb:uid comparison, a cleared error
        # axis, a second latent fatal unmasked by the fix that cleared the
        # first (the Hackers dc:date scar: unbound_prefixes_bound fired,
        # 1f/1e -> 1f/0e, fatals read 1 -> 1) — measures as no gain. The
        # honest verdict for real, unmeasurable work on a book that still
        # will not open is partial, never equal: partial lands the book on
        # the manual list (the sweep's still_fatal set) instead of vanishing
        # into a silent skip. Application behavior is unchanged: still-fatal
        # books are never auto-applied, and the gate's own partial/reject
        # answers (fatals reduced, or a regression) never enter this branch
        # (gate noop with fatals before implies fatals after).
        verdict = "partial"
    # A no_worse bar's rejection is sticky against the one deviant bar below:
    # refs_delim_encoded may override the gate's own error-rise rejection (the
    # missing-file mask promotion is exactly that override), but a fired
    # no_worse bar measured a REAL regression the unmasking license never
    # covers (issue #68: the delims bar unconditionally overwrote it). All
    # four no_worse bars evaluate the identical predicate, so one flag serves.
    no_worse_rejected = False
    if (
        report.fixes.get("stripped_pagination")
        or report.fixes.get("stripped_broken_tags")
        or report.fixes.get("stripped_watermarks")
        or report.fixes.get("dropped_marker")
        or report.fixes.get("stub_docs_dropped")
    ):
        # The strip's gain (in-body page numbers removed) is invisible to epubcheck, so
        # 'no measurable gain' is expected; accept as long as nothing regressed. But a
        # book that still has fatals will not open: no_worse must never promote it past
        # the gate's 'partial' (still-fatal books are never auto-applied).
        if not no_worse(before, after):
            verdict = "reject"
            no_worse_rejected = True
        elif after.fatals > 0:
            verdict = "partial"
        else:
            verdict = "accept"
    if (
        report.fixes.get("cover_meta_repointed")
        or report.fixes.get("cover_meta_removed")
        or report.fixes.get("cover_nook_reordered")
    ):
        # Cover wiring is invisible to epubcheck (a dangling meta is not a
        # schema finding), so a cover-only repair always answers 'equal'
        # from the improvement gate. The cover-wiring ruling treats the
        # wiring as worth fixing: same bar as the lossy strips, no_worse
        # with the partial rule intact.
        if not no_worse(before, after):
            verdict = "reject"
            no_worse_rejected = True
        elif after.fatals > 0:
            verdict = "partial"
        else:
            verdict = "accept"
    if (
        report.fixes.get("spine_toc_wired")
        or report.fixes.get("manifest_dupes_removed")
        or report.fixes.get("spine_dupes_removed")
        or report.fixes.get("empty_identifiers_stripped")
        or report.fixes.get("spine_mimes_normalized")
    ):
        # The OPF-hygiene flags' gains (issue #70 item 4, the 2026-12-02
        # charter approval): a wired toc=, a deduped manifest, an empty
        # identifier gone, and a corrected spine media-type are not schema
        # findings epubcheck scores, so a repair they fire alone answers
        # 'equal'. Same no_worse bar as the cover wiring, partial rule
        # intact; the spine veto still overrides everything.
        if not no_worse(before, after):
            verdict = "reject"
            no_worse_rejected = True
        elif after.fatals > 0:
            verdict = "partial"
        else:
            verdict = "accept"
    if report.fixes.get("media_types_normalized"):
        # v0.56.0: the font half of --fix-media-types clears CSS-007, an INFO
        # finding the error/warning counts do not measure, so a font-only
        # repair answers 'equal' from the improvement gate. The
        # magic-byte-confirmed normalization is worth having regardless (the
        # cover-wiring ruling's shape): same no_worse bar, partial rule
        # intact. The OPF-029 error slice still measures a real decrease and
        # accepts through the normal gate; this promotion only stops an
        # INFO-only or mixed-equal repair from reading as gainless.
        if not no_worse(before, after):
            verdict = "reject"
            no_worse_rejected = True
        elif after.fatals > 0:
            verdict = "partial"
        else:
            verdict = "accept"
    if report.fixes.get("entries_renamed"):
        # The rename half's gain sits on epubcheck's WARNING axis
        # (PKG-010 space-in-filename advisories), which the improvement
        # gate does not measure: a rename-only repair answers 'noop'
        # from the gate. Same bar as the cover wiring: no_worse, with
        # the partial rule intact (a book that still has fatals is
        # never auto-applied).
        if not no_worse(before, after):
            verdict = "reject"
            no_worse_rejected = True
        elif after.fatals > 0:
            verdict = "partial"
        else:
            verdict = "accept"
    if report.fixes.get("refs_delim_encoded"):
        # The missing-file mask (issue #26, the Elminster shape). A manifest
        # item whose file the archive lacks is never parsed by epubcheck, so
        # that document's own schema errors stay invisible -- the fatal
        # branch's masking, one class over: a fatal halts its file's
        # remaining checks, a missing file skips the file entirely. The
        # error-cleanup branch demands a strict error decrease, and here the
        # encode LOSES that comparison (0f/3e -> 0f/6e: the RSC-001 mass
        # clears while the newly parsed documents surface their latent
        # damage) while the spine-amputating prune wins it (0f/3e -> 0f/1e
        # by deleting the documents). The encode's own gates bound the risk:
        # it only rewrites references whose encoded spelling provably
        # matches an archive entry and never touches a reference that
        # already resolves, so it cannot damage a resolving reference --
        # the rise is the mask lifting, not new damage. Bar: the fatal
        # branch's, one class over -- net-new fatals still reject, a
        # still-fatal candidate stays partial (never auto-applied), a
        # fatal-free candidate accepts whatever the unmasking did to the
        # error count. The spine veto below still overrides everything.
        if after.fatals > before.fatals:
            verdict = "reject"
        elif no_worse_rejected:
            # A fired no_worse bar's rejection stands; see the flag above.
            pass
        elif after.fatals > 0:
            verdict = "partial"
        else:
            verdict = "accept"
    # The spine-resolution veto (issue #10). The epubcheck count is not
    # spine-aware: a repair that orphans live itemrefs (manifest items pruned
    # whose files the archive still carries, idrefs rewritten to forms that
    # match nothing) removes the broken documents' errors from the
    # measurement, so a destroyed book can read as an error reduction. A
    # spine that resolved before the repair and dangles after it is a
    # regression no message count can buy back: reject, regardless of the
    # counts or the bar any fix class promotes under. The probe runs on both
    # real files; a probe failure (unreadable package, no locatable OPF)
    # carries no evidence and vetoes nothing.
    res_before = spine_resolution(epub)
    res_after = spine_resolution(repaired)
    spine_collapse = (
        res_before is not None
        and res_after is not None
        and res_after.dangles > res_before.dangles
    )
    if spine_collapse:
        verdict = "reject"
    # The half-spine veto (issue #35, the Flux specimen). The dangle-count
    # veto above is blind to a prune: pruning removes the dangling
    # declarations along with the rest, so an amputation can LOWER the
    # dangle count to zero while epubcheck measures an error win on the
    # smaller book (Flux measured 0f/38e/31w -> 0f/30e/0w with 31 of 32
    # spine documents pruned). The prune's contract says it drops only
    # never-resolving positions, so its candidate's resolved-spine count
    # cannot be lower than the source's: a drop is the census having
    # disagreed with the rename/rewrite passes about the same items. A
    # dead_spine_items_pruned candidate whose spine resolves to less than
    # half of what resolved before the repair is an amputation no message
    # count can buy back: reject, regardless of the counts or the
    # promotion that produced it. The comparison counts documents that
    # RESOLVE on both sides, so the genuine shell keeps its v0.64.0
    # contract (the Wandering Inn prune drops only never-resolving
    # positions: the same documents resolve before and after, no veto);
    # only orphaned live documents fire this.
    spine_halved = (
        report.fixes.get("dead_spine_items_pruned", 0) > 0
        and res_before is not None
        and res_after is not None
        and res_after.resolved * 2 < res_before.resolved
    )
    if spine_halved:
        verdict = "reject"
    if verdict == "reject":
        summary += " (REGRESSION)"
    elif verdict == "noop":
        summary += " (no measurable gain)"
    if spine_collapse:
        summary += " (spine collapse)"
    if spine_halved:
        summary += " (spine halved)"
    status = "equal" if verdict == "noop" else verdict
    return Outcome(
        epub,
        status,
        before,
        after,
        summary,
        fixes=report.fixes,
        ncx_uid_synced=report.ncx_uid_synced,
        watermark_refusals=report.watermark_refusals,
    )


def _load_audit(path: Path) -> dict[str, tuple[int, int, int]]:
    out: dict[str, tuple[int, int, int]] = {}
    with path.open() as fh:
        for row in csv.reader(fh):
            if len(row) != 4:
                continue
            f, e, w, p = row
            try:
                # Resolved, so a CSV written with one path shape still matches a scan
                # run with another (relative vs. absolute, symlinked mounts).
                out[str(Path(p).expanduser().resolve())] = (int(f), int(e), int(w))
            except ValueError:  # the header row, if present
                continue
    return out


def _select(epubs, only: str, audit: dict | None, audit_hits: list | None = None):
    """Filter the candidate list by --only and an optional audit CSV."""
    for epub in epubs:
        counts = None
        if audit is not None:
            counts = audit.get(str(epub.resolve()))
            if counts is not None and audit_hits is not None:
                audit_hits.append(epub)
        if only == "fatals":
            if audit is not None and (counts is None or counts[0] == 0):
                continue
        elif only == "ncx":
            if not ncx_uid_mismatch(epub):
                continue
        else:  # all
            if audit is not None and counts == (0, 0, 0):
                continue
        yield epub


def _sweep_select(epubs, only: str, root: Path, checks: dict, *, quiet: bool):
    """Candidate selection driven by a live epubcheck sweep instead of an audit CSV.

    Each result is cached in `checks` so process_book reuses it as the book's
    `before` measurement instead of running epubcheck twice. A book the oracle
    cannot read stays a candidate (it cannot be proven clean); process_book will
    classify it as an error."""
    for epub in epubs:
        if not quiet:
            tqdm.write(f"[sweep] {epub.relative_to(root)}", file=sys.stderr)
        try:
            counts = run_epubcheck(epub)
        except OracleTimeout:
            counts = None
        if counts is not None:
            checks[epub] = counts
        if only == "fatals":
            if counts is not None and counts.fatals == 0:
                continue
        elif counts == CheckResult(0, 0, 0):  # only == "all": skip clean books
            continue
        yield epub


def _sweep_select_parallel(
    epubs, only: str, root: Path, checks: dict, *, quiet: bool, workers: int
):
    """--workers N: k concurrent epubcheck workers over the sweep pass.

    epubcheck runs in a subprocess that releases the GIL, so threads
    parallelize the oracle honestly (this pass measured ~4.4 s/book on the
    2026-08-27 full-library walk). Books are checked in windows of `workers`;
    each window is consumed (and its keepers yielded) before the next one is
    submitted, so a --limit still stops the sweep after at most one window of
    overshoot instead of checking the whole tree. Within a window, results are
    applied in input order, so the candidate set and every emitted line match
    the serial sweep. The repair phase stays serial: that is where the shared
    workdir and the atomic-replacement contract live."""
    from concurrent.futures import ThreadPoolExecutor

    todo = list(epubs)
    if not todo:
        return

    def _oracle(epub: Path) -> CheckResult | None:
        try:
            return run_epubcheck(epub)
        except OracleTimeout:
            return None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        progress = (
            None if quiet else tqdm(total=len(todo), desc="Sweeping", unit="book")
        )
        for start in range(0, len(todo), workers):
            window = todo[start : start + workers]
            futures = [ex.submit(_oracle, epub) for epub in window]
            for epub, fut in zip(window, futures, strict=True):
                c = fut.result()
                if not quiet:
                    tqdm.write(f"[sweep] {epub.relative_to(root)}", file=sys.stderr)
                    progress.update(1)
                if c is not None:
                    checks[epub] = c
                if only == "fatals":
                    keep = c is None or c.fatals > 0
                else:  # only == "all": skip clean books
                    keep = c != CheckResult(0, 0, 0)
                if keep:
                    yield epub
        if progress is not None:
            progress.close()


# Everything a run did not (or could not) auto-repair; the --manual-list export.
_MANUAL_STATUSES = frozenset(
    {"nochange", "equal", "partial", "reject", "error", "unreadable"}
)


def _counts_dict(r: CheckResult | None) -> dict | None:
    return (
        None
        if r is None
        else {"fatals": r.fatals, "errors": r.errors, "warnings": r.warnings}
    )


def _unreadable_reason(e: Exception) -> str:
    """Split the sweep's `unreadable` bucket by disease.

    The bucket used to lump corruption together with not-a-zip/truncated/
    encrypted; the sub-reason names the disease so a CRC-damaged download
    (re-source) is distinguishable from a DRM'd or truncated one without
    leaving the sweep. zipfile names the broken entry in its CRC message.
    """
    msg = str(e)
    if isinstance(e, RuntimeError) and "encrypted" in msg:
        return "encrypted"
    if "CRC" in msg:
        return "corrupt_entry"
    if isinstance(e, EOFError) or "truncated" in msg.lower():
        return "truncated"
    if isinstance(e, zipfile.BadZipFile) and "not a zip file" in msg:
        return "not_a_zip"
    return "unreadable"


def _has_id_tokens(id_csv: str) -> bool:
    """An explicit --id value must name at least one book."""
    return any(part.strip() for part in id_csv.split(","))


def _epubs_for_ids(root: Path, id_csv: str) -> list[Path] | None:
    """Resolve comma-separated Calibre book ids to EPUB paths via cquarry's
    get_format_path (the audit --id contract, sweep-shaped). Unresolvable ids
    warn and skip: one wrong id must not sink the batch."""
    from cquarry.db import CalibreDB

    db_path = root / "metadata.db"
    if not db_path.is_file():
        print("error: --id needs metadata.db in the library root", file=sys.stderr)
        return None
    try:
        db = CalibreDB(str(db_path))
    except Exception as e:
        print(f"error: cannot open {db_path}: {e}", file=sys.stderr)
        return None
    epubs: list[Path] = []
    seen: set[int] = set()
    try:
        for raw in id_csv.split(","):
            raw = raw.strip()
            if not raw:
                continue
            try:
                bid = int(raw)
            except ValueError:
                print(
                    f"warning: --id {raw!r} is not a number; skipped", file=sys.stderr
                )
                continue
            # SQLite binds signed 64-bit integers; Python's int() accepts
            # wider decimals, and the binding's OverflowError used to abort
            # the whole scoped sweep with a traceback (issue #65). The same
            # skip-and-warn policy as any other unresolvable id applies.
            if not -(2**63) <= bid < 2**63:
                print(
                    f"warning: --id {raw!r} is out of range; skipped",
                    file=sys.stderr,
                )
                continue
            if bid in seen:
                continue
            seen.add(bid)
            try:
                epubs.append(Path(db.get_format_path(bid, "EPUB", verify=False)))
            except (ValueError, FileNotFoundError) as e:
                print(f"warning: book #{bid}: {e}; skipped", file=sys.stderr)
    finally:
        db.close()
    return epubs


class _HelpJsonAction(argparse.Action):
    """The machine surface: dump the complete CLI surface as JSON and exit.
    Like _HelpRepairsAction, deliberately not a store_true dest, and never
    colored: the output must stay valid JSON under any environment."""

    def __init__(
        self,
        option_strings,
        dest=argparse.SUPPRESS,
        default=argparse.SUPPRESS,
        help=None,
    ):
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            default=default,
            nargs=0,
            help=help,
        )

    def __call__(self, parser, namespace, values, option_string=None):
        payload = {
            "tool": "bindery",
            "version": __version__,
            "exit_contract": {
                "0": "clean (repair: also probed or written, including partial)",
                "1": "repair: trouble (refused/failed/unreadable) or "
                "invocation problem; library/run slices: invocation problem; "
                "audit: FINDINGS (the inverse contract, per spec.md); "
                "lock-class refusals (Calibre open at a metadata.db door)",
                "2": "library/run slices: trouble found (rejected/error/"
                "unreadable/partial books; a no-change book whose sweep "
                "measurement found errors or fatals; unscoped phase3 "
                "sweep); audit: usage/environment errors; argparse usage "
                "errors; missing vir_tui/cquarry on Python < 3.14",
                "3": "audit: findings PLUS a failed --json/--tag write",
                "130": "interrupted",
                "per_verb": {
                    "repair": "0 clean/probed/written (a probe writes "
                    "nothing, not even the sibling; partial writes, exit 0); "
                    "1 trouble or invocation problem; never 2",
                    "audit": "0 clean; 1 findings; 2 usage/environment; "
                    "3 findings + failed report write",
                    "library": "0 clean; 2 trouble (rejected/error/"
                    "unreadable/partial; a measured no-change residual); "
                    "1 invocation problem",
                    "run phase1": "0 clean; 2 trouble (audit-flagged, "
                    "rejected, partial, measured no-change residual, error, "
                    "unreadable); 1 invocation",
                    "observe": "0 artifact written; 1 invocation problem "
                    "(no EPUBs, toolchain missing, output inside the scanned "
                    "root, --against schema mismatch); 2 the census harness "
                    "failed mid-run",
                    "run phase3": "the library contract: 0 clean; 2 trouble "
                    "(rejected/error/unreadable/partial) and an unscoped "
                    "sweep; 1 invocation problem",
                    "fast-sweep": "0 swept (a missing audit row warns on "
                    "stderr; the books stay candidates; missing optional epubveri "
                    "warns and falls back to epubcheck); 1 invocation problem "
                    "(including a failed epubveri version probe)",
                },
            },
            "calibre_gates": [
                "audit --tag",
                "library --apply --install-to-calibre",
                "run phase3 (transitively: it wraps library --apply "
                "--install-to-calibre)",
            ],
            "subcommands": [],
            "repair_reference": [
                {
                    "group": title,
                    "flags": [
                        {"dest": dest, "summary": summary, "reference": long}
                        for dest, summary, long in rows
                    ],
                }
                for title, rows in _REPAIR_FLAG_TABLE.items()
            ],
        }
        subparsers = next(
            (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        sub_helps = (
            {pa.dest: pa.help for pa in subparsers._choices_actions}
            if subparsers
            else {}
        )
        for name, sub in subparsers.choices.items() if subparsers else []:

            def sub_flags(subparser):
                out = []
                for group in subparser._action_groups:
                    for action in group._group_actions:
                        if action.dest in ("help",):
                            continue
                        entry = {
                            "flags": list(action.option_strings) or [action.dest],
                            "dest": action.dest,
                            "help": " ".join((action.help or "").split()),
                        }
                        if action.metavar:
                            met = action.metavar
                            entry["metavar"] = (
                                " ".join(met) if isinstance(met, tuple) else met
                            )
                        if action.choices:
                            entry["choices"] = [str(c) for c in action.choices]
                        out.append(entry)
                return out

            payload["subcommands"].append(
                {
                    "name": name,
                    "help": " ".join((sub_helps.get(name) or "").split()),
                    "description": " ".join((sub.description or "").split()),
                    "flags": sub_flags(sub),
                    "flag_groups": [
                        {
                            "title": group.title,
                            "flags": [
                                " ".join((a.help or "").split())
                                for a in group._group_actions
                                if a.dest != "help"
                            ],
                        }
                        for group in sub._action_groups
                        if group.title
                    ],
                }
            )
        # the run slices are one level deeper
        run_choice = subparsers.choices.get("run") if subparsers else None
        if run_choice is not None:
            run_subs = next(
                (
                    a
                    for a in run_choice._actions
                    if isinstance(a, argparse._SubParsersAction)
                ),
                None,
            )
            run_entry = next(
                (s for s in payload["subcommands"] if s["name"] == "run"),
                None,
            )
            if (
                run_choice is not None
                and run_subs is not None
                and run_entry is not None
            ):
                slice_helps = {pa.dest: pa.help for pa in run_subs._choices_actions}
                run_entry["slices"] = [
                    {
                        "name": name,
                        "help": " ".join((slice_helps.get(name) or "").split()),
                        "flags": [
                            {
                                "flags": list(a.option_strings) or [a.dest],
                                "dest": a.dest,
                                "help": " ".join((a.help or "").split()),
                            }
                            for group in sub._action_groups
                            for a in group._group_actions
                            if a.dest != "help"
                        ],
                    }
                    for name, sub in run_subs.choices.items()
                ]
        print(json.dumps(payload, indent=1, sort_keys=True))
        raise SystemExit(0)


def run_library(args) -> int:
    root = Path(args.path).expanduser()
    if args.apply and args.install_to_calibre:
        rc = _require_closed_calibre("--apply --install-to-calibre")
        if rc:
            return rc
    # cquarry-backed id resolution for --install-to-calibre: one lazy map
    # build per run, read-only against metadata.db.
    id_resolver = CalibreIdResolver(root)
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 1
    if args.only == "fatals" and not (args.audit or args.sweep):
        # Without fatal-count data (a CSV or a live sweep), silently scanning every
        # book is not what --only fatals promised.
        print("error: --only fatals needs --audit CSV or --sweep", file=sys.stderr)
        return 1
    if args.sweep and args.audit:
        print("error: --sweep and --audit are mutually exclusive", file=sys.stderr)
        return 1
    id_csv = getattr(args, "id", None)
    if id_csv is not None and getattr(args, "audit", None):
        print("error: --id and --audit are mutually exclusive", file=sys.stderr)
        return 1
    if id_csv is not None and not _has_id_tokens(id_csv):
        # issue #64: --id defaulted to "", so `--id ''` (an unset shell
        # variable, a generated argument) was indistinguishable from an
        # omitted --id, and the scoped --apply silently expanded into the
        # unscoped tree walk. Omission is the sentinel; an explicit value
        # must name at least one book.
        print(
            "error: --id names no book; pass comma-separated Calibre book "
            "ids, or omit --id for the unscoped tree walk",
            file=sys.stderr,
        )
        return 1
    if args.sweep and args.no_validate:
        print(
            "error: --sweep is an epubcheck sweep; drop --no-validate", file=sys.stderr
        )
        return 1
    if args.sweep and args.only == "ncx":
        print(
            "error: --sweep does not apply to --only ncx (NCX-001 detection "
            "needs no epubcheck data)",
            file=sys.stderr,
        )
        return 1

    backup_dir = Path(args.backup).expanduser() if args.backup else None
    if backup_dir is not None:
        # A backup directory inside the library root would have its .epub-named
        # copies swept as candidates on the next run (and replaced in place):
        # backups must live outside the tree being swept (2026-09-08).
        # Validated before the epubcheck check: argument errors are argument
        # errors, whatever the environment looks like.
        try:
            backup_dir.resolve().relative_to(root.resolve())
        except ValueError:
            pass
        else:
            print(
                "error: --backup directory is inside the library root; its "
                "copies would be swept as candidates on the next run. Use a "
                "directory outside the library.",
                file=sys.stderr,
            )
            return 1

    validate = not args.no_validate
    if validate and not epubcheck_available():
        print(
            "error: epubcheck not found. install it or pass --no-validate.",
            file=sys.stderr,
        )
        return 1

    keep = getattr(args, "backup_keep", None)
    if keep is not None:
        if backup_dir is None and not args.backup_inplace:
            print(
                "error: --backup-keep needs --backup DIR or --backup-inplace.",
                file=sys.stderr,
            )
            return 1
        if keep < 2:
            print(
                "error: --backup-keep must be at least 2: the author original "
                ".bak is never deleted.",
                file=sys.stderr,
            )
            return 1

    audit_path = Path(args.audit).expanduser() if args.audit else None
    if audit_path is not None and not audit_path.is_file():
        print(f"error: no such audit file: {audit_path}", file=sys.stderr)
        return 1
    audit = _load_audit(audit_path) if audit_path else None
    wants_backup = backup_dir is not None or args.backup_inplace
    if wants_backup and not args.apply:
        print(
            "note: dry run -- --backup/--backup-inplace do nothing without --apply",
            file=sys.stderr,
        )
    if (
        args.apply
        and not wants_backup
        and (
            args.strip_pagination
            or args.strip_broken_tags
            or args.strip_watermarks
            or args.strip_stub_docs
        )
    ):
        print(
            "WARNING: the --strip-* modes are lossy; strongly consider --backup DIR "
            "or --backup-inplace when applying them.",
            file=sys.stderr,
        )

    if args.id:
        # Validated above: None (omitted) walks the tree, a token-bearing
        # value scopes, and an explicit empty value already exited.
        scoped = _epubs_for_ids(root, args.id)
        if scoped is None:
            return 1
        all_epubs = scoped
    else:
        all_epubs = list(iter_epubs(root))
    audit_hits: list[Path] = []
    checks: dict[Path, CheckResult] = {}
    if audit:
        # The CSV's counts are the before measurements on this door, exactly
        # as --sweep caches its own (issue #62's second half, found in the
        # bar-change dry run: the audit rows filtered candidates but never
        # reached process_book, so every candidate re-measured its before
        # live and a no-change book carried nothing to report). The same
        # resolved-path key _select matches on.
        for p, (f, e, w) in audit.items():
            checks[Path(p)] = CheckResult(f, e, w)

    workers = getattr(args, "workers", 1)
    if workers is None:
        workers = 1
    if workers < 1:
        print(f"error: --workers must be >= 1, got {workers}", file=sys.stderr)
        return 1
    # The daemon pool grows with the worker count: N workers on one warm JVM
    # serialized behind its pipe, so --workers N silently degraded to serial
    # exactly when epubcheck was present (reported 2026-09-08).
    set_daemon_pool_size(workers)
    if not args.sweep and workers > 1:
        print(
            "note: --workers applies to the --sweep candidate pass; ignored here.",
            file=sys.stderr,
        )
    if args.sweep:
        if workers > 1:
            selected = _sweep_select_parallel(
                all_epubs, args.only, root, checks, quiet=args.quiet, workers=workers
            )
        else:
            iterator = (
                all_epubs
                if args.quiet
                else tqdm(all_epubs, desc="Sweeping", unit="book")
            )
            selected = _sweep_select(
                iterator, args.only, root, checks, quiet=args.quiet
            )
    else:
        selected = _select(all_epubs, args.only, audit, audit_hits)
    if args.limit is not None:
        if args.limit < 1:
            print(f"error: --limit must be >= 1 (got {args.limit})", file=sys.stderr)
            return 1
        # islice keeps the scan lazy: draining it pulls at most `limit` candidates, so
        # --only ncx --limit 20 still stops opening archives after the 20th instead of
        # probing every book in the tree. Draining it here (rather than iterating it in
        # the loop) is what lets the progress line show the real denominator: a tree
        # with 3 candidates under --limit 20 used to count "[1/20]".
        candidates = list(islice(selected, args.limit))
        header = f"limit={args.limit}"
    else:
        candidates = list(selected)
        header = f"{len(candidates)} candidate book(s)"

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"Bindery {mode}: {header}, only={args.only}, validate={validate}\n")

    accepted = applied = rejected = equal = nochange = unvalidated = partials = 0
    errors = unreadable = processed = 0
    reasons: dict[str, int] = {}
    still_fatal = []
    records: list[Outcome] = []  # every processed book, for --json / --manual-list
    applied_paths: set[Path] = set()

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        repair_iterator = (
            candidates
            if args.quiet
            else tqdm(candidates, desc="Repairing", unit="book")
        )
        for epub in repair_iterator:
            processed += 1
            try:
                rel = epub.relative_to(root)
            except ValueError:
                # a path-shape mismatch (symlinked root, normalized vs raw)
                # must not abort the run with a bare traceback; the display
                # path falls back to the full path
                rel = epub
            try:
                o = process_book(
                    epub,
                    work,
                    validate,
                    flags=_flags_from_args(args),
                    before=checks.get(epub),
                )
            except (zipfile.BadZipFile, OSError, RuntimeError) as e:
                # One corrupt (non-zip, truncated, encrypted) book must not abort a
                # multi-hour sweep; report it under its sub-reason and keep going.
                reason = _unreadable_reason(e)
                unreadable += 1
                reasons[reason] = reasons.get(reason, 0) + 1
                records.append(
                    Outcome(epub, "unreadable", None, None, f"{reason}: {e}")
                )
                tqdm.write(f"  ERROR   {rel}\n            unreadable ({reason}): {e}")
                continue
            except Exception as e:
                # The crash guard (v0.61.1): an unexpected per-book exception (a
                # transform meeting an input shape no test imagined) used to
                # escape as a run-killing traceback that cost a multi-hour sweep
                # its whole report (the 2026-11-03 hex-ref href crash). One
                # book's bug is that book's error verdict, not the run's.
                errors += 1
                records.append(
                    Outcome(
                        epub,
                        "error",
                        None,
                        None,
                        f"crash ({type(e).__name__}): {e}; not applied",
                    )
                )
                tqdm.write(
                    f"  ERROR   {rel}\n            crash ({type(e).__name__}): {e}; not applied"
                )
                continue
            records.append(o)
            if o.status == "nochange":
                nochange += 1
                # A measured residual is the book's own console pointer (the
                # other trouble classes print REJECT/PARTIAL/ERROR lines):
                # no bindery fix applies to what the oracle found, so the
                # book needs eyes under its measurement.
                if o.before is not None and (
                    o.before.fatals > 0 or o.before.errors > 0
                ):
                    tqdm.write(
                        f"  NO-FIX  {rel}\n"
                        f"            {o.before} measured; no repair applies; "
                        f"needs eyes"
                    )
                continue
            if o.status == "reject":
                rejected += 1
                tqdm.write(
                    f"  REJECT  {rel}\n            {o.before} -> {o.after}  {o.summary}"
                )
                continue
            if o.status == "equal":
                equal += 1
                continue
            if o.status == "error":
                errors += 1
                tqdm.write(f"  ERROR   {rel}\n            {o.summary}; not applied")
                continue
            if o.status == "partial":
                # Fewer fatals but not zero: a real improvement, but the book still will
                # not open, so it needs manual work. Never auto-applied.
                partials += 1
                still_fatal.append((rel, o.after))
                tqdm.write(
                    f"  PARTIAL {rel}\n            {o.before} -> {o.after}  {o.summary}"
                )
                continue

            # accept or unvalidated
            if o.status == "unvalidated":
                unvalidated += 1
                ba = ""
            else:
                # counted after the apply attempt succeeds (or in a dry run,
                # where nothing can fail): a failed apply used to leave the
                # book in `accepted` AND append a second record for its path
                ba = f"{o.before} -> {o.after}  "

            tag = "ACCEPT"
            if args.apply:
                try:
                    if backup_dir is not None or args.backup_inplace:
                        make_backup(epub, backup_dir, keep=args.backup_keep)
                    if args.install_to_calibre:
                        # The id comes from cquarry's metadata.db view — accurate
                        # even when the (id) directory was renamed.
                        install_format(epub, work / "repaired.epub", id_resolver)
                    else:
                        atomic_replace(epub, work / "repaired.epub")
                except OSError as e:
                    # A full disk or a permission error partway through a
                    # multi-hour run must not abort it raw with no summary,
                    # no JSON, and no record of what was already applied.
                    # Record the failure as an error Outcome and keep going;
                    # the accepted outcome is popped so the JSON carries one
                    # record per path.
                    errors += 1
                    records.pop()
                    # Forward o's structured fields: the repair itself
                    # happened (its fixes are facts about the candidate),
                    # and the record contract promises them on every
                    # outcome, apply-failed included.
                    records.append(
                        Outcome(
                            epub,
                            "error",
                            o.before,
                            o.after,
                            f"apply failed: {e}",
                            fixes=o.fixes,
                            ncx_uid_synced=o.ncx_uid_synced,
                            watermark_refusals=o.watermark_refusals,
                        )
                    )
                    tqdm.write(
                        f"  ERROR   {rel}\n            apply failed: {e}; not applied"
                    )
                    continue
                applied += 1
                applied_paths.add(epub)
                if o.status != "unvalidated":
                    accepted += 1
                tag = "APPLIED"
            elif o.status != "unvalidated":
                accepted += 1
            tqdm.write(f"  {tag}  {rel}\n            {ba}{o.summary}")

    if audit is not None and not audit_hits:
        print(
            "\nWARNING: no scanned book matched any path in the audit CSV. The CSV "
            "was probably generated against a different path (absolute vs. relative, "
            "another mount point), so candidate selection saw no fatal counts.",
            file=sys.stderr,
        )

    print("\n========== SUMMARY ==========")
    print(f"candidates:      {processed}")
    print(
        f"accepted:        {accepted}"
        + (f"  (applied: {applied})" if args.apply else "")
    )
    print(f"partial (manual):{partials}")
    print(f"no change:       {nochange}")
    print(f"equal (skipped): {equal}")
    print(f"unvalidated:     {unvalidated}")
    print(f"epubcheck errors:{errors}")
    print(f"unreadable:      {unreadable}")
    for reason in sorted(reasons):
        print(f"  {reason}:      {reasons[reason]}")
    print(f"REJECTED:        {rejected}")
    if still_fatal:
        print(f"\nimproved but STILL FATAL ({len(still_fatal)}) -- manual follow-up:")
        for rel, after in still_fatal:
            print(f"  {after}  {rel}")
    if not args.apply:
        print(
            "\n(dry run -- no files written. re-run with --apply to replace in place.)"
        )

    if args.manual_list:
        manual = [o for o in records if o.status in _MANUAL_STATUSES]
        Path(args.manual_list).expanduser().write_text(
            "".join(f"{o.epub}\n" for o in manual)
        )
        print(
            f"manual list: {len(manual)} book(s) -> {args.manual_list}",
            file=sys.stderr,
        )
    if args.json:
        payload = {
            "mode": "apply" if args.apply else "dry-run",
            "root": str(root),
            "only": args.only,
            "validate": validate,
            "candidates": processed,
            "summary": {
                "accepted": accepted,
                "applied": applied,
                "partial": partials,
                "nochange": nochange,
                "equal": equal,
                "unvalidated": unvalidated,
                "errors": errors,
                "unreadable": unreadable,
                "rejected": rejected,
            },
            "books": [
                {
                    "path": str(o.epub),
                    "status": o.status,
                    "before": _counts_dict(o.before),
                    "after": _counts_dict(o.after),
                    "summary": o.summary,
                    "fixes": o.fixes,
                    "ncx_uid_synced": o.ncx_uid_synced,
                    "watermark_refusals": o.watermark_refusals,
                    "applied": o.epub in applied_paths,
                }
                for o in records
            ],
        }
        Path(args.json).expanduser().write_text(json.dumps(payload, indent=2) + "\n")

    # 2 lets scripts and cron distinguish "ran fine but some books are in trouble"
    # from a clean sweep (0) and a usage error (1).
    # Exit codes per the documented contract, unified on "trouble" (Brandon's
    # option-A call, 2026-09-10): a partial book (improved but still unable
    # to open) IS trouble -- the run itself succeeded, but a book still needs
    # a human. phase1 already mapped partial to 2; library and phase3 (which
    # propagates this rc) now agree with it.
    # A no-change book whose sweep measurement found errors or fatals is
    # trouble too (issue #62): the sweep selected it BECAUSE the oracle
    # flagged it, no bindery fix applied, and reporting that as clean exit 0
    # told the operator an unsupported finding was absent. Warnings-only
    # residuals stay clean, matching the contract's trouble set.
    nochange_measured = sum(
        1
        for o in records
        if o.status == "nochange"
        and o.before is not None
        and (o.before.fatals > 0 or o.before.errors > 0)
    )
    return (
        2 if (rejected + errors + unreadable + partials + nochange_measured) > 0 else 0
    )


def _print_repair_diff(src: Path, repaired: Path, cap: int = 3000) -> None:
    """The --diff preview (issue #70 item 6): a unified diff of every text
    entry the candidate changed, from the source archive to the repaired
    one. Display material only -- the gate never sees it, and a missing
    or unreadable candidate prints nothing (the report above already says
    why). Per-entry output caps at `cap` lines so a reserialized
    monolithic document cannot flood the terminal."""

    def entries(path: Path):
        with zipfile.ZipFile(path) as z:
            return {n: z.read(n) for n in z.namelist() if not n.endswith("/")}

    if not repaired.exists():
        return
    try:
        before = entries(src)
        after = entries(repaired)
    except (zipfile.BadZipFile, OSError):
        return
    text_suffixes = (
        ".xhtml",
        ".html",
        ".htm",
        ".xml",
        ".css",
        ".xpgt",
        ".opf",
        ".ncx",
        ".svg",
        ".txt",
    )
    for name in before:
        if name not in after or not name.lower().endswith(text_suffixes):
            continue
        a = before[name].decode("utf-8", "replace").splitlines()
        b = after[name].decode("utf-8", "replace").splitlines()
        if a == b:
            continue
        diff = list(
            difflib.unified_diff(a, b, fromfile=f"a/{name}", tofile=f"b/{name}")
        )
        if len(diff) > cap:
            diff = diff[:cap] + [f"... (diff truncated at {cap} lines)"]
        print("\n".join(diff))


def run_repair(args) -> int:
    src = Path(args.path).expanduser()
    if not src.is_file():
        print(f"error: no such file: {src}", file=sys.stderr)
        return 1
    # No output path is the probe form (issue #7): the gate runs and the
    # report carries the projection, but nothing is written; the old
    # implicit "(repaired).epub" sibling was import litter in a vetted tree.
    # Writing needs an explicit destination.
    dst = Path(args.output).expanduser() if args.output else None
    if dst is not None:
        if dst.resolve() == src.resolve():
            print("error: refusing to overwrite the input in place", file=sys.stderr)
            return 1
        if dst.exists() and not args.force:
            print(
                f"error: output exists: {dst} (pass --force to overwrite)",
                file=sys.stderr,
            )
            return 1

    def emit(record: dict) -> None:
        if getattr(args, "json_path", None):
            Path(args.json_path).expanduser().write_text(
                json.dumps(record, indent=2) + "\n"
            )

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        try:
            o = process_book(
                src,
                work,
                validate=not args.no_validate,
                flags=_flags_from_args(args),
            )
        except (zipfile.BadZipFile, OSError, RuntimeError) as e:
            print(f"error: cannot read {src}: {e}", file=sys.stderr)
            emit(
                {
                    "mode": "repair",
                    "path": str(src),
                    "output": str(dst) if dst else None,
                    "status": "error",
                    "applied": False,
                    "before": None,
                    "after": None,
                    "summary": "",
                    "fixes": {},
                    "ncx_uid_synced": False,
                    "watermark_refusals": 0,
                    "error": f"{type(e).__name__}: {e}",
                }
            )
            return 1
        if getattr(args, "diff", None) and o.status != "error":
            _print_repair_diff(src, work / "repaired.epub")
        base_record = {
            "mode": "repair",
            "path": str(src),
            "output": str(dst) if dst else None,
            "status": o.status,
            "applied": False,
            "before": _counts_dict(o.before),
            "after": _counts_dict(o.after),
            "summary": o.summary,
            "fixes": o.fixes,
            "ncx_uid_synced": o.ncx_uid_synced,
            "watermark_refusals": o.watermark_refusals,
        }
        if o.status == "nochange":
            print("no applicable fixes; nothing written.")
            emit(base_record)
            return 0
        if o.status == "reject":
            print(
                f"repair REJECTED (regression): {o.before} -> {o.after}; nothing written."
            )
            emit(base_record)
            return 1
        if o.status == "error":
            print(
                "epubcheck failed; nothing written (pass --no-validate to skip the gate).",
                file=sys.stderr,
            )
            emit(base_record)
            return 1
        ba = f"{o.before} -> {o.after}  " if o.before else ""
        if dst is None:
            # Probe: the accepted bytes stay in the scratch workdir; the JSON
            # record and these console lines are the whole deliverable. The
            # verdict word is the record's own status vocabulary.
            verdict = (
                "PARTIAL (still has fatals; needs manual work)"
                if o.status == "partial"
                else o.status
            )
            print(
                f"{verdict}: {ba}{o.summary}\n"
                "probe: nothing written (pass an output path to write the repaired file)"
            )
            emit(base_record)
            return 0
        if o.status == "equal":
            # Issue #42: the gate measured no gain, so there is nothing to
            # write. The probe and the library sweep already write and apply
            # nothing on equal; this form was the odd one out.
            print(
                f"equal: {ba}{o.summary}\nnothing written: the gate measured no gain."
            )
            emit(base_record)
            return 0
        # Copy the exact bytes the gate accepted. Re-repairing src here would silently
        # drop the opt-in flags (--fix-ids, --reserialize, --strip-bad-attrs) and write
        # a file that differs from the one epubcheck validated.
        shutil.copyfile(work / "repaired.epub", dst)
        base_record["applied"] = True
        emit(base_record)
        if o.status == "partial":
            # The file is a real improvement and worth writing, but calling it
            # "repaired" would read as fixed; it still will not open.
            print(
                f"PARTIAL (still has fatals; needs manual work): {ba}{o.summary}\n"
                f"wrote {dst}"
            )
        else:
            print(f"repaired: {ba}{o.summary}\nwrote {dst}")
    return 0


def _library_argv(argv: list[str]) -> argparse.Namespace:
    """Parse a constructed argv through the real subparser so a run verb
    drives the shipped library runner with exactly the flags a user's
    equivalent command would carry."""
    return build_parser().parse_args(argv)


def _load_json_file(path: Path) -> dict:
    return json.loads(path.read_text())


# Repair outcomes that mean a phase-1 book is in trouble: the gate rejected the
# candidate repair, the oracle failed, the file could not be read, or the book
# improved but still will not open (partial). A plain reject is a normal, good
# outcome for the repair sweep itself, but in a vetting report it is trouble:
# the book ships as-is and needs eyes before import.
_PHASE1_REPAIR_TROUBLE = frozenset({"reject", "partial"})
_PHASE1_REPAIR_ERROR = frozenset({"error", "unreadable"})


def _measured_residual(rec: dict) -> bool:
    """A no-change book whose sweep measurement found errors or fatals
    (issue #62): the oracle flagged it, no bindery fix applied, and the
    phase-1 vocabulary must say problem while the exit says trouble --
    a clean-labeled batch that still exits 2 names nothing (review of
    v1.3.2)."""
    if rec.get("status") != "nochange":
        return False
    before = rec.get("before")
    return isinstance(before, dict) and (
        before.get("fatals", 0) > 0 or before.get("errors", 0) > 0
    )


def _phase1_status(audit_rec: dict | None, repair_rec: dict | None) -> str:
    if audit_rec is not None and audit_rec.get("status") == "error":
        return "error"
    if repair_rec is not None and repair_rec["status"] in _PHASE1_REPAIR_ERROR:
        return "error"
    if repair_rec is not None and (
        repair_rec["status"] in _PHASE1_REPAIR_TROUBLE or _measured_residual(repair_rec)
    ):
        return "problem"
    if audit_rec is not None and audit_rec.get("status") == "problem":
        return "problem"
    return "clean"


def _run_phase1_audit(root: Path) -> tuple[list[dict], int]:
    """Stage 1: the read-only audit battery (corruption sweep, content
    battery, monolithic, completeness spot-check) exactly as
    `bindery audit all DIR` runs it, with the report captured through its
    own --json payload in a temp file."""
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "audit.json"
        rc = run_directory(
            root, list(ALL), DEFAULT_MIN_CHARS, DEFAULT_THIN_CHARS, json_path=out
        )
        records = _load_json_file(out)["books"] if out.exists() else []
    return records, rc


def _repair_sweep(argv: list[str]) -> tuple[dict, int]:
    """Drive the shipped library runner and capture its --json payload."""
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "repair.json"
        rc = run_library(_library_argv(argv + ["--json", str(out)]))
        payload = _load_json_file(out) if out.exists() else {}
    return payload, rc


# The fix classes the lossy-strip consent exists for: the LOSSY-labeled
# strips and the watermark markers. A book whose queued fixes carry none of
# these never needed the consent, and labeling it apply_lossy diverged from
# what the follow-up command applies (issue #44). Mirrors CalibreQuarry's
# _LOSSY_REPAIR_MARKERS plus dead_font_faces_stripped (the v1.2.0 strip the
# mirror predates).
_LOSSY_FIX_MARKERS = (
    "stripped_pagination",
    "stripped_broken_tags",
    "stripped_watermarks",
    "dropped_marker",
    "stub_docs_dropped",
    "dead_font_faces_stripped",
)


def _phase1_decisions(books: list[dict], apply: bool) -> list[dict]:
    """Open questions a human would be asked, for the calling agent. The run
    verbs never prompt; --non-interactive only declares what is already
    true off a TTY."""
    decisions: list[dict] = []
    manual_wm: list[str] = []
    if not apply:
        pending: list[str] = []
        plain_pending: list[str] = []
        watermarked: list[str] = []
        for b in books:
            r = b["repair"]
            if r is None:
                continue
            fixes = r.get("fixes") or {}
            if fixes.get("stripped_watermarks") or fixes.get("dropped_marker"):
                watermarked.append(b["path"])
            if r.get("watermark_refusals"):
                manual_wm.append(b["path"])
            if r["status"] in ("accept", "partial"):
                if any(fixes.get(k) for k in _LOSSY_FIX_MARKERS):
                    pending.append(b["path"])
                else:
                    plain_pending.append(b["path"])
        if pending or watermarked:
            decisions.append(
                {
                    "decision": "apply_lossy",
                    "detail": (
                        f"{len(pending)} book(s) have gate-accepted repairs "
                        f"pending ({len(watermarked)} watermarked); this run "
                        "was read-only. Re-run with --apply-lossy to record "
                        "the lossy-strip consent and apply. A book still "
                        "carrying fatals stays unapplied until its fatal is "
                        "fixed: the sweep never applies a still-fatal book."
                    ),
                    "books": sorted(set(pending + watermarked)),
                }
            )
        if plain_pending:
            # Non-lossy repairs need no consent; the advice names the exact
            # stage-2 command (issue #44: the old single apply_lossy label
            # misnamed these, and the documented follow-up omitted --all,
            # applying fewer fixes than the run previewed).
            decisions.append(
                {
                    "decision": "apply",
                    "detail": (
                        f"{len(plain_pending)} book(s) have gate-accepted "
                        "repairs pending and no lossy strip fired for any of "
                        "them: no lossy-strip consent is needed. This run was "
                        "read-only. Re-run `bindery library <library> --sweep "
                        "--only all --all --apply` to apply exactly what this "
                        "run previewed."
                    ),
                    "books": sorted(set(plain_pending)),
                }
            )
    else:
        for b in books:
            r = b["repair"]
            if r is not None and r.get("watermark_refusals"):
                manual_wm.append(b["path"])
    if manual_wm:
        decisions.append(
            {
                "decision": "manual_watermark_repair",
                "detail": (
                    f"{len(manual_wm)} book(s) carry a watermark the strip "
                    "refused to remove (the anchored stamp match was too "
                    "large to be safe, likely an unclosed stamp anchor "
                    "swallowing prose); remove it by hand."
                ),
                "books": sorted(set(manual_wm)),
            }
        )
    return decisions


def _probe_version(cmd: list[str]) -> str | None:
    """First output line of a --version probe, or None on any failure."""
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = (r.stdout or r.stderr).strip().splitlines()
    return line[0].strip() if line else None


def run_doctor(args) -> int:
    """`bindery doctor`: the environment self-check.

    The stranded stranger's first command: it must always run, never
    traceback, and always exit 0 (a diagnosis is not a failure; the findings
    are the output). It reports every install-shape fact the other verbs
    assume: Python floor and stack tier, the epubcheck oracle, Java (the
    daemon), the optional html5lib, and whether a Calibre library is
    discoverable here. Deliberately imports none of the VirInvictus stack:
    on a 3.12/3.13 install their absence IS the finding.
    """
    problems: list[str] = []

    print("bindery doctor")
    print()

    py = sys.version.split()[0]
    print(f"python:      {py} (floor 3.12)  [{sys.executable}]")

    stack = []
    for mod in ("vir_tui", "cquarry"):
        if importlib.util.find_spec(mod) is not None:
            stack.append(mod)
    if len(stack) == 2:
        print("stack:       full (vir_tui + cquarry importable; every verb runs)")
    elif py.startswith(("3.12", "3.13")):
        print(
            "stack:       stack-free core (vir_tui/cquarry absent; they install "
            "on 3.14+ only): repair works in full, audit/library/run print a note "
            "instead of running"
        )
    else:
        problems.append(
            "vir_tui/cquarry are not importable on this interpreter; audit, "
            "library, and run cannot work. Install on Python 3.14+ for the "
            "full stack."
        )
        print("stack:       MISSING (audit/library/run cannot run; see note)")
    print()

    if epubcheck_available():
        path = shutil.which("epubcheck") or ""
        ver = _probe_version(["epubcheck", "--version"]) or "(version probe failed)"
        print(f"epubcheck:   {ver}  [{path}]")
    else:
        problems.append(
            "epubcheck was not found on PATH: every validated run refuses to "
            "start. Install it (see README, Install) or pass --no-validate to "
            "skip the gate."
        )
        print("epubcheck:   NOT FOUND (the gate refuses to run without it)")
    print()

    if shutil.which("java"):
        ver = _probe_version(["java", "-version"]) or "(version probe failed)"
        print(f"java:        {ver} (the epubcheck daemon can run)")
    else:
        print(
            "java:        not found (optional: runs fall back to the per-book "
            "epubcheck subprocess)"
        )

    if importlib.util.find_spec("html5lib") is not None:
        print("html5lib:    present (--reserialize works)")
    else:
        print(
            "html5lib:    not installed (optional: only --reserialize needs it; "
            'uv tool install "bindery-cli[reserialize]")'
        )
    print()

    root = resolve_library_root()
    if root is not None:
        print(f"library:     {root} (metadata.db found; audit/library/run work here)")
    else:
        print(
            "library:     no metadata.db in this directory (run audit/library "
            "from a Calibre library, or pass a directory to audit)"
        )
    print()

    if problems:
        for p in problems:
            print(f"problem: {p}")
        print(f"\n{len(problems)} problem(s) found; everything else works.")
    else:
        print("no problems found: the full repair toolchain is usable.")
    return 0


def run_phase1(args) -> int:
    root = Path(args.path).expanduser()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 1
    if not next(iter_epubs(root), None):
        print(f"error: no .epub files under {root}", file=sys.stderr)
        return 1
    apply = args.apply_lossy
    if args.backup and not apply:
        print(
            "note: dry run -- --backup does nothing without --apply-lossy",
            file=sys.stderr,
        )
    mode = "APPLY-LOSSY" if apply else "READ-ONLY"
    print(f"Bindery run phase1 ({mode}): {root}\n")

    print(
        "== stage 1/2: audit battery (corruption sweep, content battery, monolithic, completeness) =="
    )
    audit_records, audit_rc = _run_phase1_audit(root)

    print(
        "\n== stage 2/2: gated repair sweep (epubcheck, watermarks, repairability) =="
    )
    argv = ["library", str(root), "--sweep", "--only", "all", "--all"]
    if apply:
        argv += ["--apply"]
        if args.backup:
            argv += ["--backup", args.backup]
    repair_payload, repair_rc = _repair_sweep(argv)

    rep_by_key = {
        str(Path(r["path"]).resolve()): r for r in repair_payload.get("books", [])
    }
    books: list[dict] = []
    for arec in audit_records:
        key = str(Path(arec["path"]).resolve())
        rrec = rep_by_key.pop(key, None)
        books.append(
            {
                "path": arec["path"],
                "audit": arec,
                "repair": rrec,
                "status": _phase1_status(arec, rrec),
            }
        )
    # A book the repair sweep saw but the audit's case-sensitive rglob missed
    # (a hand-added Book.EPUB) still lands in the report.
    for rrec in rep_by_key.values():
        books.append(
            {
                "path": rrec["path"],
                "audit": None,
                "repair": rrec,
                "status": _phase1_status(None, rrec),
            }
        )

    decisions = _phase1_decisions(books, apply)
    trouble = sum(1 for b in books if b["status"] != "clean")

    print("\n========== PHASE 1 SUMMARY ==========")
    print(
        f"books: {len(books)}  clean: {sum(1 for b in books if b['status'] == 'clean')}"
        f"  problem: {sum(1 for b in books if b['status'] == 'problem')}"
        f"  error: {sum(1 for b in books if b['status'] == 'error')}"
    )
    if decisions:
        print("decisions needed:")
        for d in decisions:
            print(f"  - {d['decision']}: {d['detail']}")
    else:
        print("decisions needed: none")

    if args.json:
        payload = {
            "mode": "phase1",
            "root": str(root),
            "non_interactive": bool(getattr(args, "non_interactive", False)),
            "apply_lossy": apply,
            "summary": {
                "books": len(books),
                "clean": sum(1 for b in books if b["status"] == "clean"),
                "problem": sum(1 for b in books if b["status"] == "problem"),
                "error": sum(1 for b in books if b["status"] == "error"),
                "repair": repair_payload.get("summary", {}),
            },
            "decisions_needed": decisions,
            "books": books,
        }
        Path(args.json).expanduser().write_text(json.dumps(payload, indent=2) + "\n")

    # Exit codes per the library contract: a flagged or rejected book is
    # trouble (2), a broken invocation is (1), an all-clean run is (0).
    if repair_rc == 1:
        return 1
    if trouble or audit_rc != 0 or repair_rc != 0:
        return 2
    return 0


def _phase3_decisions(books: list[dict]) -> list[dict]:
    decisions: list[dict] = []
    partial = [b["path"] for b in books if b["status"] == "partial"]
    if partial:
        decisions.append(
            {
                "decision": "manual_repair",
                "detail": (
                    f"{len(partial)} book(s) improved but still have fatals; "
                    "manual repair or re-source needed."
                ),
                "books": partial,
            }
        )
    errored = [b["path"] for b in books if b["status"] in ("error", "unreadable")]
    if errored:
        decisions.append(
            {
                "decision": "investigate",
                "detail": f"{len(errored)} book(s) could not be read or validated.",
                "books": errored,
            }
        )
    return decisions


def _pre_post_summary(books: list[dict]) -> tuple[dict, dict, dict]:
    """Sum epubcheck counts over the swept books, before vs after.

    The after total only sums real post-run states: an applied repair
    contributes its after measurement; an unapplied book still reads at its
    before counts, because its file was never replaced. A refused candidate's
    projected after-state (reject/partial) is returned separately so the
    caller can print it as its own labeled line instead of mixing it into
    the totals (the 2026-09-13 OMW incident: a clean run printed 0f -> 1f
    from one REGRESSION reject's projection).
    """
    fields = ("fatals", "errors", "warnings")

    def measured(b: dict, key: str) -> dict | None:
        v = b.get(key)
        return v if isinstance(v, dict) else None

    before: list[dict] = []
    after: list[dict] = []
    projected: list[dict] = []
    for b in books:
        pre = measured(b, "before")
        if pre is not None:
            before.append(pre)
        if b.get("applied"):
            post = measured(b, "after")
            if post is not None:
                after.append(post)
        elif pre is not None:
            # not applied: the file still reads at its before counts
            after.append(pre)
            post = measured(b, "after")
            if post is not None and b.get("status") in ("reject", "partial"):
                projected.append(post)
    return (
        {f: sum(d[f] for d in before) for f in fields},
        {f: sum(d[f] for d in after) for f in fields},
        {f: sum(d[f] for d in projected) for f in fields},
    )


def run_phase3(args) -> int:
    ids_csv = (getattr(args, "ids", "") or "").strip()
    if not ids_csv or set(ids_csv) <= {","}:
        # The phase-3 skill's step-10 scope warning, mechanized: a library-wide
        # sweep is a dedicated hours-long task, never a verb call. Exit 2, not
        # a prose warning an agent can skip.
        print(
            "refused: run phase3 is scoped by --ids; an unscoped library-wide "
            "sweep is a dedicated long task (hours), not a verb call. Pass the "
            "batch's comma-separated book ids.",
            file=sys.stderr,
        )
        return 2
    root = resolve_library_root()
    if root is None:
        print(
            "error: no metadata.db next to this script or in the current "
            "directory. Run from the library directory.",
            file=sys.stderr,
        )
        return 1
    scoped = _epubs_for_ids(root, ids_csv)
    if not scoped:
        print(
            f"error: no scoped books resolved from --ids {ids_csv!r} in {root}",
            file=sys.stderr,
        )
        return 1

    print(f"Bindery run phase3: {len(scoped)} scoped book(s) in {root}\n")
    argv = [
        "library",
        str(root),
        "--id",
        ids_csv,
        "--sweep",
        "--only",
        "all",
        "--all",
        "--apply",
        "--install-to-calibre",
    ]
    repair_payload, repair_rc = _repair_sweep(argv)
    books = repair_payload.get("books", [])
    before, after, projected = _pre_post_summary(books)
    decisions = _phase3_decisions(books)

    print("\n========== PHASE 3 SUMMARY ==========")
    print(f"scoped book(s): {len(scoped)}  swept: {len(books)}")
    print(
        f"before: {before['fatals']}f/{before['errors']}e/{before['warnings']}w"
        f"  after: {after['fatals']}f/{after['errors']}e/{after['warnings']}w"
    )
    if any(projected.values()):
        print(
            f"rejected projections (not applied): "
            f"{projected['fatals']}f/{projected['errors']}e/{projected['warnings']}w"
        )
    summary = repair_payload.get("summary", {})
    print(
        f"applied: {summary.get('applied', 0)}  nochange: "
        f"{summary.get('nochange', 0)}  clean-skipped: "
        f"{max(0, len(scoped) - len(books))}"
    )
    if decisions:
        print("decisions needed:")
        for d in decisions:
            print(f"  - {d['decision']}: {d['detail']}")
    else:
        print("decisions needed: none")

    if args.json:
        payload = {
            "mode": "phase3",
            "root": str(root),
            "ids": ids_csv,
            "non_interactive": bool(getattr(args, "non_interactive", False)),
            "summary": {
                "scoped": len(scoped),
                "swept": len(books),
                "before": before,
                "after": after,
                "rejected_projection": projected,
                "repair": summary,
            },
            "decisions_needed": decisions,
            "books": books,
        }
        Path(args.json).expanduser().write_text(json.dumps(payload, indent=2) + "\n")

    if repair_rc == 1:
        return 1
    return 2 if repair_rc != 0 else 0


# The repair-flag inventory, one table, two renderings: `_add_repair_flags`
# registers the short one-liners into argparse argument groups (the compact
# `--help`), and `--help-repairs` renders the long descriptions as the full
# reference, while render_repairs_doc writes the same text into
# docs/repairs.md (pinned by tests/test_repairs_doc.py). Adding a flag means
# adding a row here and re-running scripts/render_repairs_doc.py; the dests
# below are the contract tests/test_flags_wiring.py pins.
# Row shape: (dest, short one-liner, long reference text). The long text is
# printed in a terminal and rendered as markdown, so it is plain sentences
# with backticked code and blank lines between paragraphs (never an em-dash
# or a double-hyphen stand-in, and never a version or issue number: those
# belong in patchnotes.md).
_REPAIR_FLAG_TABLE: dict[str, list[tuple[str, str, str]]] = {
    "safe opt-ins (markup-neutral)": [
        (
            "fix_ids",
            "rewrite invalid OPF/NCX ids (RSC-005), every reference in sync",
            "Rewrite ids that are not valid XML names in the OPF manifest and in the "
            "NCX. An id qualifies when it starts with a digit, contains a colon, or "
            "carries any character outside the XML NameChar set, such as the "
            "apostrophes calibre copies from filenames. Old conversions stamp NCX "
            "navPoint ids from UUIDs, which is the common NCX shape."
            "\n\n"
            "Every reference follows the rename: the spine's `idref` and `toc`, an "
            "item's `fallback` and `media-overlay`, and the EPUB 2 cover meta, so a "
            "table of contents never dangles against the ids it names. The reference "
            "matchers carry the same `data-*` guard the id matchers do, so a "
            "`data-fallback`, `data-toc`, or `data-content` value is never rewritten."
            "\n\n"
            "`dc:` metadata is never altered. The flag touches the OPF, which is why "
            "it is opt-in.",
        ),
        (
            "add_img_alt",
            'add alt="" to <img> elements missing the required attribute',
            'Add `alt=""` to `<img>` elements that are missing the required '
            "attribute. It renders identically, but it adds markup the author never "
            'wrote, and an empty `alt` asserts "decorative" to a screen reader where '
            "a missing one did not. Hence opt-in.",
        ),
        (
            "reserialize",
            "rebuild still-malformed documents via html5lib",
            "Rebuild content documents that still fail to parse by re-parsing them "
            "with html5lib and re-emitting XHTML. It closes unclosed non-void "
            "elements (`<p>`, `<div>`, `<span>`, `<blockquote>`, and the like) that "
            "the regex transforms cannot reach."
            "\n\n"
            "It runs only on documents that raise an XML parse error, so documents "
            "that already parse are left alone even when they carry content-model "
            "errors (wrapping those would change layout). It needs an `<html>` root "
            "to anchor on and refuses non-HTML XML sidecars. This is the one repair "
            "that depends on html5lib, the optional `reserialize` extra.",
        ),
        (
            "strip_bad_attrs",
            "drop invalid attributes (digit-led names, unbound prefixes)",
            "Drop attributes that make the XML unparseable: a name starting with a "
            'digit (a mangled `31=""`), or a namespaced name whose prefix is not '
            "declared anywhere in the document (Office VML's `v:shapes`). Surgical, "
            "and a no-op on well-formed files.",
        ),
        (
            "escape_unknown_entities",
            "&foo; -> &amp;foo; for names outside the HTML5 table",
            "Escape entity names that are not in the HTML5 table (`&foo;` becomes "
            "`&amp;foo;`), which renders exactly as browsers already render an "
            "unknown entity. Documents whose DOCTYPE carries an internal subset are "
            "skipped wholesale, since a subset can declare custom entities.",
        ),
        (
            "fix_double_colon_tags",
            "escape unescaped pseudo-tags whose name carries :: (a fatal QName break)",
            "Escape the `<` and `>` around pseudo-tags whose name contains a double "
            "colon, such as a C++ sample like `std::vector<std::shared_ptr>` whose "
            "converter escaped the trailing bracket but not the tag. An XML name "
            "carries at most one colon, so such a construct is never markup, and the "
            "parser dies on it with a fatal RSC-016."
            "\n\n"
            "When the pseudo-tag has a raw closing `>`, escaping both ends restores "
            "exactly the text the author wrote, and real markup is unreachable "
            "because the double colon lives in the name grammar itself. A nested "
            "template is escaped over successive passes until the result is stable "
            "(at most 16 passes)."
            "\n\n"
            "The text after the name runs to the construct's own closing bracket, "
            "raw `>` or entity-escaped `&gt;`, up to 120 characters away: a "
            "following real tag is never escaped with the pseudo-tag.",
        ),
    ],
    "structural repairs: markup and nesting": [
        (
            "strip_presentational_attrs",
            "strip deprecated presentational attributes (align/valign/bgcolor/border, body link/vlink, list type)",
            "Strip the deprecated presentational hints the XHTML 1.1 DTD rejects, "
            "wherever they appear: `align`, `valign`, `border`, `bgcolor`, `vspace`, "
            "`hspace`, and `compact`; the body element's `link`, `vlink`, `alink`, "
            "`text`, and `background` family; `type` on list elements; and Amazon's "
            "`data-AmznRemoved` scraper junk. `type` is legal and load-bearing on "
            "`style`, `link`, and `script`, which are never touched."
            "\n\n"
            "The edit is anchored to real start tags and never touches CDATA or "
            "comments."
            "\n\n"
            "Known caveat: these are presentational hints, and readers that honor "
            "them render differently after the strip (`bgcolor` stops coloring, "
            "`align` stops centering).",
        ),
        (
            "fix_empty_body",
            "fill a strictly empty <body></body> with <p>&#160;</p>",
            "Fill a strictly empty `<body></body>` with one minimal paragraph, "
            '`<p>&#160;</p>`, to clear the "body incomplete" error. The numeric '
            "character reference needs no DTD (a named `&nbsp;` is an "
            "undeclared-entity parse fatal under every DOCTYPE epubcheck does not "
            "resolve locally), and the wrapping `p` is the block element XHTML 1.1's "
            "body content model demands, which bare text never satisfied."
            "\n\n"
            "It adds visible content the author never wrote, which is why it is "
            "opt-in.",
        ),
        (
            "fix_missing_title",
            "inject <title>Unknown</title> when the head has none",
            "Inject a `<title>Unknown</title>` fallback when the head has no usable "
            "title: an empty `<title/>` is filled in, and an absent tag is added to "
            "the head."
            "\n\n"
            "The fill is scoped to the `<head>` when the document has one; a document "
            "with no `<head>` keeps the document-wide fill but skips every closed SVG "
            "span, so an SVG `<title>` (visible text: the image's accessibility name) "
            "is never filled under either shape.",
        ),
        (
            "fix_id_colons",
            'id="X:Y" colons and matching #X:Y fragments become underscores',
            "Rename any content-document `id` that cannot be an XML NCName to a valid "
            "one, and translate internal fragment references with it. That covers a "
            'colon in `id="X:Y"` with its matching `#X:Y` fragments (both become '
            "underscores), digit-led scraped ids, and apostrophe-bearing calibre ids "
            "(the same invalid-name check as the manifest half, `--fix-ids`; the "
            "content half adds the `id_` prefix only when the name cannot start with "
            "its own first character). The NCX's `content src` fragments follow the "
            "same predicate, so the table of contents never dangles against the ids "
            "it references. The fragment matchers translate an apostrophe-bearing "
            'value such as `href="c1.xhtml#Lisey\'s_story"` whole.'
            "\n\n"
            "The rename also syncs the same document's IDREF attributes: "
            "`aria-labelledby`, `aria-describedby`, the table `headers` list, and "
            "label/output `for` follow the id they name, so a renamed id never "
            "leaves a dangling accessibility reference behind. A token that names no "
            "renamed id survives verbatim."
            "\n\n"
            "Three things are never touched: the fragment of an external URL (it "
            "names a position in another document), `data-id` values, and an escaped "
            "fragment (a percent-escape like `#caf%C3%A9` or an entity reference). An "
            "escaped fragment names its target under decoding, and renaming the "
            "encoded form would manufacture a target that exists nowhere.",
        ),
        (
            "unwrap_block_in_inline",
            "unwrap a <span> illegally wrapping a block element",
            "Unwrap a `<span>` that illegally wraps a block element (`<div>`, `<p>`, "
            "`<blockquote>`), keeping the block element and its text.",
        ),
        (
            "strip_invalid_value",
            "strip misplaced value= attributes from non-form elements",
            'Strip misplaced `value="..."` attributes from elements like `<div>`, '
            "`<span>`, and `<p>`, where they are schema violations. A `data-value` "
            "attribute is arbitrary data and is never touched.",
        ),
        (
            "unwrap_illegal_tags",
            "delete illegal tags (<st>, <w>...) keeping text; styled names safe",
            "Delete illegal or deprecated HTML tags that break EPUB 3 validation "
            "(`<st>`, `<sentence>`, `<o>`, `<w>`, `<pagebreak>`) while keeping their "
            "inner text."
            "\n\n"
            "A name that an EPUB stylesheet styles as an element selector is "
            "protected for the whole book, so styled formatting survives. Both `.css` "
            "entries and inline `<style>` blocks count, and only element selectors "
            "do: a class or id selector like `.st` or `#w` does not protect the tag.",
        ),
        (
            "strip_epub3_attrs",
            "scrub EPUB3-only attributes an EPUB2 package rejects (fixed set)",
            "Scrub the EPUB 3-only attributes epubcheck rejects on an EPUB 2 package: "
            "`page-progression-direction`, `epub:type`, `aria-label`, `role`, and "
            "`aria-hidden`. It is a fixed, documented set, and rendering is "
            "unchanged. Lookalikes such as `type` and `aria-labelledby` survive, and "
            "so does `hidden`, since stripping it would reveal hidden content."
            "\n\n"
            "The edit is anchored to real start tags, so prose that merely mentions "
            '`epub:type="chapter"` is preserved. The flag is gated on the package '
            "version declared in the OPF: on an EPUB 3 book, or when no version can "
            "be read, it does nothing, because its target defects only exist below "
            "EPUB 3.",
        ),
        (
            "downgrade_epub3_tags",
            "figure/section/nav/header to div, figcaption to p; semantic name kept as class",
            "Downgrade EPUB 3 and HTML5 semantic elements to their EPUB 2 "
            "equivalents: `figure`, `section`, `nav`, and `header` become `div`, and "
            "`figcaption` becomes `p`. Existing classes are kept and the semantic "
            'name is appended as the styling hook (`class="figure"`).'
            "\n\n"
            "A tag name that a stylesheet styles as an element selector is protected "
            "book-wide, so styled formatting is never destroyed. Comments and CDATA "
            "are never rewritten, and a `data-class` attribute is never mistaken for "
            "the class hook."
            "\n\n"
            "Like `--strip-epub3-attrs`, the flag is gated on the package version: it "
            "does nothing on an EPUB 3 book or when no version can be read, and the "
            "version read accepts a namespace-prefixed package element (`<opf:package "
            'version="2.0">` is an EPUB 2 declaration).',
        ),
        (
            "fix_misnested_inline",
            "rewrite the drop-cap mis-nest <i><b>X</i></b> to <i><b>X</b></i>",
            "Rewrite the Mobipocket drop-cap mis-nest `<i><b>X</i></b>` to "
            "`<i><b>X</b></i>`, the one well-formed form of the same two spans "
            "(`em`/`strong` variants and either tag order are covered)."
            "\n\n"
            "Only the both-open-then-reversed-close shape is touched, and only within "
            "bounds: the start tags must be bare (no attributes), the shared text "
            "between them 1 to 64 characters, and at most 8 punctuation characters "
            "may sit between the reversed closers. A punctuation run caught there "
            "(`<i><b>xile</i>,</b>`) survives outside both spans, and a letter run is "
            "refused, because which span keeps the letters has no deterministic "
            "answer.",
        ),
        (
            "fix_stray_close",
            "remove end tags whose element has no open start (stray </div>)",
            "Remove an end tag whose element has no open start tag anywhere above it: "
            'the stray extra `</div>` on a shell page, which cascades into "body must '
            'be terminated by the matching end-tag".'
            "\n\n"
            "A merely mis-nested pair (`<div><span></div></span>`) is never touched. "
            "A close is removed only when nothing by that name is open.",
        ),
        (
            "fix_unterminated_attr",
            "close attribute values open to the tag's own '>' (RSC-016)",
            "Close an attribute value left open to the tag's own `>` (`<p "
            'class="footnote>` becomes `<p class="footnote">`). The parser swallows '
            "prose into the value until the next quote and dies on the first `<` it "
            "meets."
            "\n\n"
            "Guards keep it off legal `>`-bearing values: only double-quoted values "
            "are judged, the value must be one bare word, and no quote may close "
            "before the next `<`.",
        ),
        (
            "fix_cdata_terminator",
            "complete truncated /*]]> closers in inline <style> blocks (CSS-008)",
            "Complete a truncated CDATA-terminator comment in an inline `<style>` "
            "block: `/*]]>` becomes `/*]]>*/`. A comment-wrapped CDATA block whose "
            "closing `*/` the converter dropped leaves the CSS parser inside an "
            'unterminated comment, one CSS-008 "Premature end of file" per affected '
            "document."
            "\n\n"
            "Only the malformed-terminator token class is rewritten. Invalid CSS "
            "stays unfixed, and stylesheet files are not touched.",
        ),
    ],
    "structural repairs: references and resources": [
        (
            "strip_dead_font_faces",
            "drop @font-face blocks whose url() references all miss the archive (RSC-007)",
            "Drop every `@font-face` block in a stylesheet whose `url()` references "
            "all miss the archive. The shape is ebook-convert's azw3 to EPUB output: "
            "it carries the source's font declarations without the font payloads, "
            "filling `page_styles.css` with `url(styles/XXXXXXXXXXXXXXXX)` "
            "placeholders. Each dead reference is an RSC-007 the manifest prune "
            "cannot reach, because the OPF never declared the fonts."
            "\n\n"
            "The drop is rendering-neutral: the font never loaded, so the fallback is "
            "what the file already does. One live `url()` keeps the whole block, and "
            "so does anything that cannot be read exactly: a scheme, query, fragment, "
            "raw-space, or `local()`-only reference, or a block with nested braces. "
            "Comments are never rewritten, XML and plain CSS alike. Runs on `.css` "
            "entries.",
        ),
        (
            "prune_dead_spine",
            "the shell repair: drop manifest items and spine positions whose files the archive never carried",
            "The shell repair. It fires only at the shell signature: half or more of "
            "the manifest's content hrefs name files the archive does not carry, the "
            "same shape the audit's `shell` analyzer reports. It then drops the dead "
            "manifest items, the spine itemrefs that name them, the dead NCX "
            "navPoints, and the OPF guide references to the dead files, and "
            "re-sequences the surviving playOrder values to 1..K. The re-sequence is "
            "unconditional: epubcheck demands the 1 base on the post-prune shape."
            "\n\n"
            "Two kinds of item look dead and are not counted as dead. When "
            "`--encode-url-spaces` runs alongside, a raw-space href whose file exists "
            "in the source archive is rename material, not a dead item. An item whose "
            "file exists under a delimiter-encoded spelling is refused too: those "
            "hrefs are `--encode-ref-delims`' repair class, and pruning them would "
            "amputate live documents while the counts read it as an error win."
            "\n\n"
            "A lone missing chapter never crosses the signature. Below it nothing is "
            "dropped: a present spine document is never pruned, and an ordinary "
            "missing chapter is reported, not removed.",
        ),
        (
            "encode_ref_brackets",
            "percent-encode raw [ ] in internal references whose target exists (RSC-020)",
            "Percent-encode `[` and `]` in the path portion of internal "
            "`src`/`href`/`poster`/`data` references whose archive target exists "
            "with the raw brackets (RSC-020, "
            '"Illegal character in path segment"). epubcheck decodes a reference '
            "before it looks the entry up, so the encoded spelling resolves to the "
            "raw-spelled entry. `--encode-url-spaces` performs this encoding only "
            "while renaming space-bearing entries; this flag covers brackets without "
            "spaces."
            "\n\n"
            "The fragment and query portions are left untouched, entry names are "
            "never renamed, and unresolvable references stay as written. Runs on "
            "content documents, the OPF, the NCX, SVG files, and stylesheet `url()` "
            "tokens and bare-string `@import` targets.",
        ),
        (
            "encode_ref_delims",
            "percent-encode raw # ? that defeat their own reference's resolution (RSC-001)",
            "Percent-encode a literal `#` or `?` inside a filename reference whose "
            "raw delimiter defeats the reference's own resolution. In "
            '`href="Book_#01.htm"` the reference parses as file `Book_` plus fragment '
            '`01.htm`; the manifest item goes missing (RSC-001, "File ... could not '
            'be found"), and epubcheck never parses the document at all.'
            "\n\n"
            "Two gates are required. The reference's path portion, read the way "
            "epubcheck parses it (the first `#` or `?` starts the fragment or query), "
            "must miss the archive, so a working `doc.xhtml#intro` is never touched "
            "and where both `a` and `a#b` exist the standard spelling wins. And the "
            "delimiter-encoded spelling must match an archive entry."
            "\n\n"
            "Two values are refused outright: one whose attribute text carries a "
            "numeric character reference anywhere (`&#`; the entity's own spelling "
            "contains a raw `#`, and the rewrite would corrupt it), and one whose "
            "path portion is empty (`#intro` is an in-document anchor, never filename "
            "damage). Entry names stay raw-spelled, and a genuinely missing file "
            "stays as written. Runs on content documents, the OPF, the NCX, SVG "
            "files, and stylesheet `url()` tokens and bare-string `@import` "
            "targets, beside `--encode-ref-brackets`."
            "\n\n"
            "Acceptance has its own bar, keyed on this flag having fired: net-new "
            "fatals reject, a candidate that is still fatal stays partial, and a "
            "fatal-free candidate is accepted whatever the unmasking did to the error "
            "count. The spine veto still overrides.",
        ),
        (
            "fix_page_map",
            'drop the OPF page-map attribute; class="pages" on NCX pageLists',
            'Normalize legacy page-map markup: drop the non-standard `page-map="..."` '
            'attribute from the OPF `<spine>`, and add `class="pages"` to NCX '
            "`<pageList>` elements that have none (epubcheck rejects both on older "
            "HarperCollins and Anna's Archive conversions). A `<pageList>` with no "
            'plain `id` also gets `id="bindery-pagelist"` (suffixed if that id is '
            "taken), because epubcheck demands the id once the class is present. The "
            "checks read the plain attributes only, so a `data-class` or `data-id` "
            "never suppresses the insertion epubcheck's demand needs.",
        ),
        (
            "prune_missing_resources",
            "remove references to files the archive does not contain (RSC-007)",
            "Remove references to files the archive does not contain (RSC-007, "
            "PKG-010): dead `<link>` elements, anchors' `href` to absent files (the "
            "anchor text is preserved), absent `<img>` sources (replaced by their alt "
            "text when they carry one), the media elements' missing references "
            "(`audio`/`video`/`source` `src`, video `poster`, `object` `data`, SVG "
            "`image` targets; the attribute goes, the element and its fallback "
            "content stay), and orphaned non-spine OPF manifest items."
            "\n\n"
            "Every package edge that pointed at a pruned item is rewritten: the "
            "spine's `toc`, `media-overlay`, `fallback`, the EPUB 2 cover meta, and "
            "the OPF guide `<reference>` elements naming the pruned files. A "
            "reference left behind would read as new errors the prune itself "
            "manufactured. In a run that also drops stub documents, a surviving "
            "document's link into a dropped stub is treated as absent and stripped "
            "here, with its anchor text kept."
            "\n\n"
            "Spine documents are never pruned. A missing spine document is reported "
            "as a damaged fragment, not silently dropped.",
        ),
        (
            "strip_broken_anchors",
            "strip hrefs that cannot resolve; anchor text always preserved",
            "Strip `href` attributes that cannot resolve, keeping the anchor text "
            "byte for byte. Two classes qualify: a `#fragment` the target document "
            "does not define (RSC-020, RSC-012), and unresolvable URI schemes "
            "(`kindle:`, `file:`). NCX navTargets and OPF guide references keep their "
            "document target, so chapter navigation survives."
            "\n\n"
            "Fragments are percent-decoded before the existence check, so a valid "
            'link to a non-ASCII id (`#caf%C3%A9` naming `id="café"`) is kept. When '
            "NCX fragments are stripped, the always-on playOrder pass re-runs on the "
            "final navMap, so two fragments collapsing onto one document cannot leave "
            "the playOrder contract violated.",
        ),
        (
            "prune_dangling_ncx_targets",
            "remove NCX navPoints/pageTargets whose content src is absent (RSC-007)",
            "Remove NCX `navPoint`, `navTarget`, and `pageTarget` elements whose "
            "`<content src>` names a document the archive does not contain (RSC-007 "
            "at the toc). `--prune-missing-resources` cannot reach this class, "
            "because the OPF never declared the dropped file."
            "\n\n"
            "The prune is node-exact. A dead node whose whole subtree dies with it "
            "drops as one span. A dead node above surviving descendants is spliced: "
            "its tags and its own label go, and the children re-home one level up, "
            "because dropping live navigation to repair a dead label is no repair. "
            "Scheme URLs, bare fragments, and contentless nodes are never this class. "
            "An unbalanced walk aborts unchanged, and a prune that would empty a "
            "container refuses, since an empty navMap is itself an error."
            "\n\n"
            "When it fires, the always-on playOrder pass re-runs on the final navMap, "
            "so the table of contents stays valid in one run.",
        ),
        (
            "encode_url_spaces",
            "encode raw spaces in URLs; rename space-bearing entries (PKG-010)",
            "Repair raw-space URLs two ways. It percent-encodes raw spaces in "
            "reference attribute values (`src`, `href`, `poster`, `data`) across "
            "the package (OPF manifest, NCX, content documents), because a URL "
            "with a literal space is not a valid URL (RSC-020) and does not "
            "resolve on strict readers. And it renames archive entries whose "
            "names carry raw spaces to their underscore spellings, rewriting "
            "every reference to them (OPF, NCX, content, SVG files, CSS "
            "`url()` and bare-string `@import`), which clears the PKG-010 "
            "space-in-filename advisories."
            "\n\n"
            "The rename uses underscores, never percent-encoding, because epubcheck "
            "decodes references before entry lookup. `[` and `]` in a renamed "
            "reference are percent-encoded, since epubcheck rejects them raw in a URL "
            "path. A rename that two entries would both claim is refused per entry, "
            "and a book with any non-UTF-8 document keeps all of its entry names "
            "(those entries pass through byte-for-byte, with no chance to rewrite "
            "their references). Both halves rewrite only attributes inside real start "
            "tags and processing instructions: a book that displays HTML in its prose "
            'carries `href="..."` in its text, and a bare attribute regex corrupts '
            "the next real tag."
            "\n\n"
            "Accepted under the no-worse bar: the rename half's gain sits on the "
            "warning axis.",
        ),
        (
            "fix_svg_dup_ids",
            "rename duplicate glyph ids in .svg entries (first keeps its name)",
            "Rename duplicate `id` values inside standalone `.svg` entries, the shape "
            "old calibre SVG page renders produce when they repeat glyph ids within "
            "one document. The first occurrence keeps its name and later ones gain "
            "`_2`, `_3`, and so on."
            "\n\n"
            "Internal references are deliberately not rewritten: they already resolve "
            "to the first definition under every reader's first-match lookup. "
            "Duplicate ids in the content documents themselves are "
            "`--fix-duplicate-ids`.",
        ),
        (
            "fix_duplicate_ids",
            "rename duplicate ids in content documents (first keeps its name)",
            "Rename duplicate `id` values within each content document (the RSC-005 "
            '"Duplicate id" class on `.xhtml` and `.html` carriers), by the same rule '
            "as the SVG fix: the first occurrence keeps its name, later ones gain "
            '`_2`, `_3`, and so on, and no reference is rewritten. `href="#x"` '
            "anchors, CSS `#x` selectors, and cross-document fragments all resolve to "
            "the first definition, exactly as readers resolved them before."
            "\n\n"
            "Commented-out and CDATA-hidden tags do not count as duplicates. They are "
            "invisible to epubcheck and to every reader, and counting them would "
            "rename the real definition away from its name.",
        ),
    ],
    "structural repairs: package wiring": [
        (
            "fix_opf_scheme",
            "drop the EPUB 2 `opf:scheme` attribute from dc:identifier (EPUB 3 RSC-005)",
            "Drop the `opf:scheme` attribute from every `<dc:identifier>` on an EPUB "
            "3 package. The attribute is EPUB 2 vocabulary; under the EPUB 3 rules "
            'epubcheck rejects it (RSC-005, `attribute "opf:scheme" not allowed '
            "here`), typically after `calibredb embed_metadata` rewrote the "
            "package. The identifier keeps its `id`, and the scheme value is "
            "converter metadata, not content. On an EPUB 2 package the attribute "
            "is legal and the flag removes nothing; an unknown package version "
            "licenses nothing.",
        ),
        (
            "fix_container",
            "generate container.xml when missing or stale (the gateway defect)",
            "Generate `META-INF/container.xml` pointing at the located OPF when the "
            "container is missing or names a file the archive does not contain. This "
            "is the gateway defect: epubcheck stays fatal while the OPF is "
            "unfindable, so no repair can be gate-accepted on such a book until the "
            "container exists.",
        ),
        (
            "fix_media_types",
            "normalize wrong manifest media-types (magic-byte confirmed)",
            "Normalize wrong manifest media-type declarations (OPF-029, for example a "
            "JPEG stamped `image/png` by an aggregator). The font slice is covered "
            "too: a `ttf`, `otf`, `woff`, or `woff2` whose declared type is not the "
            "exact `font/*` spelling (for example `application/x-font-ttf`) is "
            "rewritten to it."
            "\n\n"
            "For a recognized extension, the edit is attribute-only and quote-preserving, and it fires only when "
            "the file's magic bytes confirm the extension, so a "
            "misnamed-but-consistent file (a PNG renamed `.jpg`) is never made worse. "
            "`.eot` is never touched, since epubcheck rejects EOT as a font source "
            "however it is declared."
            "\n\n"
            "For RSC-032, an `application/octet-stream` item with no extension or "
            "an `.unknown` extension is renamed when its signature identifies a JPEG, PNG, "
            "or GIF. The archive name, manifest media-type, and references are updated "
            "together. Ambiguous renames are refused."
            "\n\n"
            "Accepted under the no-worse bar: the font half's gain sits on the INFO "
            "axis, which the counts do not measure.",
        ),
        (
            "declare_missing_items",
            "declare referenced-but-undeclared files present in the archive (RSC-008)",
            "Add the manifest `<item>` declarations the OPF never wrote for files the "
            "book references and the archive carries (RSC-008): content `<img src>` "
            "and `<link href>` targets, the media references (`audio`/`video`/`source` "
            "`src`, video `poster`, `object` `data`, SVG `image` `href` and "
            "`xlink:href`, in markup and in `.svg` files), bare-string CSS "
            '`@import "..."` targets alongside the `url()` resources, and OPF guide '
            "references."
            "\n\n"
            "Ids are deterministic (`bindery-dN`, numbered in sorted-target order and "
            "`_`-prefixed until free) and media types come from a blessed extension "
            "map only; anything else is skipped rather than guessed. No `<itemref>` "
            "is ever written, so the spine is untouched, and an itemref with no "
            "manifest item is deliberately not repaired: which file it meant is "
            "underdetermined. NCX `<content src>` targets are not scanned. "
            "Namespace-prefixed packages declare too.",
        ),
        (
            "fix_unique_identifier",
            "wire the dangling OPF unique-identifier onto the first dc:identifier (OPF-030)",
            'Wire the dangling OPF unique-identifier (OPF-030, "The unique-identifier '
            "X was not found\"). The id the package's `unique-identifier` attribute "
            "names is added to the first `dc:identifier` start tag when no element "
            "carries it. Only that id is written; the `dc:` values are never touched."
            "\n\n"
            "The NCX `dtb:uid` is aligned in the same run, since the broken wiring "
            "was masking that comparison."
            "\n\n"
            "It refuses to guess. An absent or empty attribute, an id that is not a "
            "valid XML name, an OPF that is already wired, no `dc:identifier` "
            "element, or a first identifier that already carries an id each leave the "
            "document untouched.",
        ),
        (
            "fix_cover",
            "re-point or remove a dangling EPUB2 cover meta (no-worse bar)",
            'Repair dangling EPUB 2 cover wiring. A `<meta name="cover">` whose '
            "content names no manifest item is re-pointed when the OPF guide's own "
            "cover reference names exactly one existing item, and removed when "
            "nothing identifies it. A cover meta whose `content` attribute is "
            "spelled before its `name` has the two swapped (some readers, the Nook "
            "notably, only recognize the cover when `name` comes first). EPUB 3's "
            '`properties="cover-image"` is deliberately audit-only, since guessing '
            "which image is the cover is not deterministic."
            "\n\n"
            "Cover wiring is invisible to epubcheck, so cover-only repairs are "
            "accepted under the no-worse bar rather than the normal gate.",
        ),
        (
            "fix_ncx_ref",
            "wire the spine's missing toc= onto the single NCX (no-worse bar)",
            "Add the `toc` attribute to a `<spine>` that carries none, naming the "
            "manifest's single `application/x-dtbncx+xml` item: that reference is "
            "what tells readers which NCX renders as the table of contents, and a "
            "book with the NCX declared but unwired shows no ToC in most of them."
            "\n\n"
            "Exactly one NCX item with an id is required; two make the wiring "
            "ambiguous and zero make it impossible, and either leaves the spine "
            "untouched. A spine that already carries `toc` is never touched, even "
            "when it points nowhere (that class belongs to the dangling-edge "
            "machinery). The wiring is invisible to epubcheck, so repairs it fires "
            "alone are accepted under the no-worse bar.",
        ),
        (
            "dedupe_opf_entries",
            "remove duplicate manifest hrefs and spine idrefs, all but the first (no-worse bar)",
            "Remove the OPF's duplicate declarations: a manifest `<item>` whose "
            "`href` appears twice, or a spine `<itemref>` whose `idref` does, is a "
            "schema violation whose second spelling no reader needs. All but the "
            "first occurrence in document order are removed, so ids, fallbacks, and "
            "cover metas naming the first copy keep resolving."
            "\n\n"
            "Only self-closing `<item .../>` elements are removed (the spec's only "
            "legal shape). The gate and the spine veto guard the edges: a removed "
            "duplicate that was some reference's only declaration reads as a "
            "regression, not a repair. The change is invisible to epubcheck, so "
            "repairs it fires alone are accepted under the no-worse bar.",
        ),
        (
            "strip_empty_identifiers",
            "remove empty dc:identifier elements (no-worse bar)",
            "Remove `<dc:identifier>` elements with no text: schema junk the "
            "readers ignore. The element named by the package's "
            "`unique-identifier` is never removed (stripping it would break the "
            "wiring), and identifier VALUES are never edited; this removes only "
            "the empty shells."
            "\n\n"
            "The removal is invisible to epubcheck, so repairs it fires alone are "
            "accepted under the no-worse bar.",
        ),
        (
            "fix_spine_mimes",
            "normalize spine-carried HTML documents' media-type to application/xhtml+xml (no-worse bar)",
            "Normalize the media-type of spine-carried HTML documents: an item the "
            "spine carries whose href names an `.xhtml`/`.html`/`.htm` file but "
            "whose declared media-type says something else reads as non-HTML to "
            "most readers, which refuse to render it."
            "\n\n"
            "The rule is narrowed to the safe slice: only HTML-shaped targets are "
            "re-typed, so a genuinely non-HTML spine item (an SVG, a PDF) is never "
            "mislabeled. The spine order, the ids, and the files are untouched, "
            "and the change is invisible to epubcheck, so repairs it fires alone "
            "are accepted under the no-worse bar.",
        ),
        (
            "fix_comment_double_hyphen",
            "replace -- inside XML comments with an en-dash (RSC-016)",
            "Replace `--` sequences inside XML comments with en-dashes. `--` is "
            "illegal inside an XML comment (a fatal RSC-016: the book opens in "
            "lenient readers but never passes epubcheck)."
            "\n\n"
            "The edit stays inside comment bodies in content documents, the NCX, and "
            "the OPF alike. Text nodes and CDATA sections are never touched, and each "
            "comment's terminator is left intact. This is the one deliberate "
            "exception to the rule that comments are never rewritten.",
        ),
        (
            "fix_unbound_prefix",
            "bind an undeclared namespace prefix inline on the element that uses it",
            "Bind a prefix the OPF never declares in scope, inline on the element "
            'that uses it (a fatal RSC-016, "prefix is not bound"). Two shapes left '
            "by calibre's metadata writer qualify: a `dc:identifier` carrying "
            "`ns0:scheme` while its `xmlns:ns0` declaration sits on a sibling, out of "
            "XML scope; and a `dc:` element whose own name is unbound because every "
            "other `dc:` element self-declares `xmlns:dc` except that one. Either one "
            "fatals the whole package."
            "\n\n"
            "The namespace URI is evidence-based, never guessed: the same prefix "
            "declared elsewhere in the document, with every declaration agreeing, or "
            "the use site's own namespace under an OPF-namespaced package (the OPF "
            "namespace for a Dublin Core element's attributes, the DC namespace for a "
            "`dc:` element name). Anything else refuses the document untouched."
            "\n\n"
            "Runs on the OPF only. Content documents are not touched; their unbound "
            "prefixes have the `--strip-bad-attrs` drop.",
        ),
        (
            "fix_package_version",
            'rewrite package version="1.0" to "2.0" (OPF-001)',
            "Rewrite a `<package>` element whose version attribute is the literal "
            "`1.0` to `2.0` (OPF-001: an EPUB version epubcheck cannot parse). Only "
            "the exact literal qualifies. A missing attribute (an OEB 1.0 package "
            "needs a migration, not an attribute bump) or any other spelling refuses "
            "the document untouched, and a `data-version` attribute is arbitrary "
            "data, never rewritten. The gate decides whether the revalidation under "
            "the new profile is a real decrease.",
        ),
        (
            "fix_doctype",
            "replace a forbidden DOCTYPE with the profile's expected form (HTM-004)",
            "Replace each content document's DOCTYPE when it differs from the form "
            "its package profile expects (HTM-004). EPUB 3 expects `<!DOCTYPE html>`, "
            "so an XHTML 1.x public doctype is a violation. EPUB 2's OPS content docs "
            "are XHTML 1.1, so an XHTML 1.0 doctype, or a bare `<!DOCTYPE html>`, is "
            "replaced with the XHTML 1.1 declaration. The package version must be "
            "known: an unknown version licenses nothing."
            "\n\n"
            "A declaration that differs only in spacing is left alone, and an absent "
            "DOCTYPE is legal in both profiles and is never inserted. A DOCTYPE "
            "carrying an internal subset is never touched, since the subset declares "
            "entities and swapping it would change what the parser resolves.",
        ),
        (
            "prune_invalid_guide_refs",
            "remove guide references whose target is not a content doc (OPF-032)",
            "Remove guide `<reference>` elements whose target is declared in the "
            "manifest but is not an OPS content document (OPF-032; the common "
            "fingerprint is a Random House guide block pointing cover references at "
            "JPEGs). Both self-closed and paired elements are removed. The guide is "
            "furniture, so removal is content-neutral."
            "\n\n"
            "A reference to an undeclared file is OPF-031, `--declare-missing-items`' "
            "lane, and is left alone, as is an external scheme.",
        ),
        (
            "fix_item_properties",
            "declare scripted/svg/remote-resources on EPUB3 manifest items (OPF-014)",
            "Scan each content document for what epubcheck wants declared (OPF-014, "
            '"The property X should be declared in the OPF"): `scripted` from a '
            "`<script>` element or a `<form>`, `svg` from an `<svg>` element, and "
            "`remote-resources` from an absolute-scheme `src`, `link href`, or CSS "
            "`url()`. The tokens are merged into the owning manifest item's "
            "`properties` attribute, sorted and deduplicated."
            "\n\n"
            "EPUB 3 packages only: on EPUB 2 the attribute is itself a finding, so "
            "there the flag does nothing and the finding stays in the report. "
            "Declares reality and changes no content.",
        ),
    ],
    "lossy strips (these delete converter-injected content; accepted on a no-worse bar)": [
        (
            "strip_pagination",
            "LOSSY: page numbers/running heads baked into the body text",
            "Remove print page numbers and running headers that a PDF or OCR "
            "conversion baked into the body text as literal paragraphs, where they "
            'reflow into the middle of a sentence ("where the hay cart **16** was '
            'taking him"). It removes only that injected furniture, never the '
            "author's prose. Where a number split a sentence it rejoins the two "
            "paragraphs, closing up a word split like `compli-` / `mentary`, and it "
            "preserves roman chapter numbers, page-list nav anchors, and years."
            "\n\n"
            "A roman numeral counts as a page number only when it is well-formed and "
            "under 100, so ordinary words (`mid`, `mix`, `civil`) are never mistaken "
            "for pages. A book is treated as paginated only when it has both a dense "
            "run of arabic numbers and several confident mid-sentence interrupts, so "
            "a merely chapter-numbered book is left alone. Navigation anchors are "
            "real ids only (`id` and `xml:id`); a `data-id` is arbitrary data no "
            "reader can resolve."
            "\n\n"
            "Every removal requires prose flow. A digit enclosed by foreign markup on "
            "both sides (a lone recipe-quantity table cell) is layout content, never "
            "page furniture, and a confident merge runs only when the whole corridor "
            "between the merged paragraphs is plain text. A document whose "
            "standalone-number values are substantially shared with other documents "
            "(25% or more) carries the book's own numbering (verse stanzas, sections "
            "that restart per unit, so their values reappear, unlike page numbers, "
            "which are unique), and the strip takes no numbers from it."
            "\n\n"
            "Four safety nets guard every edit: character conservation, `p`/`a` tag "
            "balance, an all-tag open/close delta check, and the epubcheck "
            "no-regression check. Any failure leaves the document untouched.",
        ),
        (
            "strip_broken_tags",
            "LOSSY: leaked close tags rendered as text (</p> without <)",
            "Remove leaked HTML closing tags that are missing their open brackets "
            "(`</p>` rendered as raw text in the reader).",
        ),
        (
            "strip_watermarks",
            "LOSSY: producer stamps (OceanofPDF ...) and marker files",
            "Remove known producer and distributor watermarks (OceanofPDF, ABC Amber "
            "LIT Converter, and the like) and stray marker files. The pass locates "
            "the stamp and deletes the outermost wrapper whose entire visible text is "
            "the stamp, so prose that merely mentions the URL is preserved."
            "\n\n"
            "When the stamp link sits inline, the bare `<a>` element is deleted under "
            "one of two conditions: it is the only `<a>` in the match and its body is "
            "tag-free text no longer than a stamp (120 normalized characters) that "
            "carries the stamp's own text; or its visible text is exactly the "
            "watermark. "
            "Anything larger, such as an unclosed stamp anchor that swallowed prose, "
            "is refused, counted, and reported for manual repair rather than deleted.",
        ),
        (
            "strip_stub_docs",
            "LOSSY: repeated placeholder spine docs, full manifest/NCX cascade",
            "Drop spine documents whose entire visible body text is one identical "
            "short placeholder repeated across the spine: the Bookmate-style export "
            'whose chapters are all the same "content unavailable" notice, which '
            "passes epubcheck because the placeholder is valid XHTML."
            "\n\n"
            "The drop cascades through the archive entries, manifest items, spine "
            "order, NCX navPoints, nav toc entries, and the OPF guide references "
            "naming a dropped file. The dropped files also count as absent to the "
            "broken-reference machinery, so when `--prune-missing-resources` runs in "
            "the same pass, a surviving document's link into a dropped stub is "
            "stripped, with its anchor text kept, instead of dangling. The book then "
            "opens straight into its real chapters."
            "\n\n"
            "The identity rule is deliberately conservative: the same body text in at "
            "least 3 documents covering at least 30% of the spine, each short but not "
            "blank, with the pool taken from the `<body>` span. Pages that carry an "
            "`<img>` or `<image>` are exempt whatever short text they hold, since a "
            "cover or an illustrated divider is never a stub however it is stamped."
            "\n\n"
            "A book whose every spine doc is the stub is refused outright: that book "
            "is empty and needs a re-source, never a repair.",
        ),
    ],
}


# The reference preamble, shared verbatim by `--help-repairs` and
# docs/repairs.md.
_REPAIR_REFERENCE_PREAMBLE: tuple[str, ...] = (
    "The always-on core pass is exactly five well-formedness fixes (strip "
    "prolog junk, drop duplicate xmlns, escape bare ampersands, fix named "
    "entities, self-close void tags), the NCX pipeline, and the mimetype fix. "
    "Everything below is opt-in, and every repair is epubcheck-gated: a "
    "candidate is applied only when epubcheck accepts it under one of three "
    "acceptance bars. The default gate demands a measured improvement. The "
    "no-worse bar, for the lossy strips, `--fix-cover`, `--encode-url-spaces`, "
    "`--fix-media-types`, and the OPF-hygiene flags, only forbids a "
    "regression, because their gains sit where epubcheck's counts do not look. `--encode-ref-delims` rides a "
    "bar keyed on its fix having fired. `--all` enables every flag below at "
    "once, and library mode is dry-run by default.",
    "Statuses a record can carry: accept (gate-applied), partial (improved "
    "but still failing epubcheck; written only by the single-file form with "
    "an output path, never applied to a library), reject (the gate refused), "
    "error, unreadable, "
    "nochange (nothing to do), equal (already as good as the result), "
    "unvalidated (applied under `--no-validate`, never gate-checked).",
)

# docs/repairs.md's static prose, around the generated flag entries.
_REPAIRS_DOC_INTRO = (
    "Everything on this page is off until its flag is passed, or all at once "
    "via `--all`. It is the same reference `bindery repair --help-repairs` "
    "prints, generated from the CLI's own flag table so the two cannot drift. "
    "`bindery --help-json` dumps the whole surface machine-readable, and "
    "[spec.md](../spec.md) is the contract this page describes."
)
_REPAIRS_DOC_ACCEPTED_INTRO = (
    "Three acceptance bars apply. The safety contract in the README explains "
    "why each exists, and spec.md is the contract."
)
_REPAIRS_DOC_ACCEPTED: tuple[tuple[str, str], ...] = (
    (
        "`gate` (the default)",
        "the candidate is applied only when it measurably improves the book: "
        "strictly fewer fatals on a book that had fatals, or strictly fewer "
        "errors on one that did not. A run with no measurable gain applies "
        "nothing to a library, and no repair form writes it: the probe "
        "never writes, and a DST run reports the measurement and stops.",
    ),
    (
        "`no_worse`",
        "`--fix-cover`, `--encode-url-spaces`, `--fix-media-types`, the four "
        "lossy strips, and the OPF-hygiene flags (`--fix-ncx-ref`, "
        "`--dedupe-opf-entries`, `--strip-empty-identifiers`, "
        "`--fix-spine-mimes`) are accepted when the result is not worse (no "
        "net-new fatals, and no new errors unless fatals were already masking "
        "them), because their gains sit on axes "
        "epubcheck's counts do not measure: cover wiring is not a schema "
        "finding, the rename half's PKG-010 gain sits on the warning axis, "
        "the font half's CSS-007 gain on the INFO axis, a lossy strip's "
        "gain is invisible to epubcheck, and the OPF-hygiene repairs "
        "(ToC wiring, dedupes, an empty shell gone, a corrected media-type) "
        "are not schema findings either.",
    ),
    (
        "the delimiter bar",
        "`--encode-ref-delims` is accepted by a bar keyed on its fix having "
        "fired (the missing-file mask): net-new fatals reject, a still-fatal "
        "candidate stays partial, and a fatal-free candidate accepts whatever "
        "the unmasking did to the error count.",
    ),
)
_REPAIRS_DOC_ACCEPTED_TAIL = (
    "The bar is chosen per candidate, keyed on whether one of these fixes "
    "fired in it: in a candidate where a no-worse fix fired, every fix in "
    "that candidate is judged by the no-worse bar. One structural veto rides "
    "above all three: a candidate whose spine "
    "resolves worse than the source's (more dangling itemrefs, or fewer than "
    "half the documents resolved after a dead-spine prune) is rejected "
    "whatever the counts say."
)

# A wrapped line that starts like a markdown list marker or blockquote would
# be rendered as one, so the page wrapper never breaks before these.
_MD_MARKER_RE = re.compile(r"^(?:\d+[.)]|[-+*]\s|>)")


def _doc_wrap(text: str) -> list[str]:
    """Wrap one paragraph for the committed page: 79 columns, never inside a
    token, and never onto a line that markdown would read as a marker."""
    fixed: list[str] = []
    for line in textwrap.wrap(
        text, width=79, break_long_words=False, break_on_hyphens=False
    ):
        if fixed and _MD_MARKER_RE.match(line):
            fixed[-1] += " " + line
        else:
            fixed.append(line)
    return fixed


def render_repairs_doc() -> str:
    """docs/repairs.md, rendered from the same rows `--help-repairs` prints.
    `scripts/render_repairs_doc.py` writes the file and
    tests/test_repairs_doc.py pins the committed copy to this output, so the
    page and the terminal reference cannot drift apart."""
    out = [
        "# Opt-in repairs reference",
        "",
        "<!-- Generated from _REPAIR_FLAG_TABLE in src/bindery/cli.py by",
        "     scripts/render_repairs_doc.py and pinned by tests/test_repairs_doc.py.",
        "     Edit the table, not this page. -->",
        "",
        *_doc_wrap(_REPAIRS_DOC_INTRO),
        "",
    ]
    for para in _REPAIR_REFERENCE_PREAMBLE:
        out += [*_doc_wrap(para), ""]
    out += [
        "## How repairs are accepted",
        "",
        *_doc_wrap(_REPAIRS_DOC_ACCEPTED_INTRO),
        "",
    ]
    for label, text in _REPAIRS_DOC_ACCEPTED:
        out += [*_doc_wrap(f"- **{label}**: {text}"), ""]
    out += [*_doc_wrap(_REPAIRS_DOC_ACCEPTED_TAIL), ""]
    for title, rows in _REPAIR_FLAG_TABLE.items():
        name, sep, rest = title.partition(" (")
        out += [f"## {name[0].upper()}{name[1:]}", ""]
        if sep:
            note = rest.rstrip(")")
            out += [f"*{note[0].upper()}{note[1:]}.*", ""]
        for dest, short, long_help in rows:
            flag = "--" + dest.replace("_", "-")
            lead = short if short.endswith(".") else short + "."
            out += [
                f"### `{flag}`",
                "",
                html.escape(lead, quote=False),
                "",
            ]
            for para in long_help.split("\n\n"):
                out += [*_doc_wrap(para), ""]
    return "\n".join(out).rstrip("\n") + "\n"


# The --help-repairs page is custom-rendered (not argparse output), so it
# paints itself with the exact CPython 3.14 argparse default theme
# (ColorfulTheme: bold blue headings, magenta prog, bold cyan long options
# -- read off real 3.14 output, so the page reads like the argparse-rendered
# -h beside it). This is the lattice-music lesson (6b88a52 there): a custom
# help renderer that prints plain silently loses the colorization argparse
# gives every other surface.
_THEME = {
    "heading": "\x1b[1;34m",
    "prog": "\x1b[35m",
    "long_option": "\x1b[1;36m",
    "reset": "\x1b[0m",
}


def _can_color_help() -> bool:
    """True exactly when argparse itself would colorize -h here: CPython
    3.14's own detection (_colorize.can_colorize: PYTHON_COLORS, NO_COLOR,
    FORCE_COLOR, TERM=dumb, isatty), so the two help levels can never
    disagree about color. Plain False below 3.14, where argparse has no
    colorization to match."""
    if sys.version_info < (3, 14):
        return False
    from _colorize import can_colorize

    return can_colorize()


def _terminal_wrap(text: str, indent: str = "") -> list[str]:
    """Wrap one reference paragraph for the terminal page: 88 columns, never
    inside a token (a split flag name cannot be copied or grepped)."""
    return textwrap.wrap(
        text,
        width=88,
        initial_indent=indent,
        subsequent_indent=indent,
        break_long_words=False,
        break_on_hyphens=False,
    )


def _repair_flag_reference(color: bool | None = None) -> str:
    """The full repair-flag reference: the _REPAIR_FLAG_TABLE rows with
    their long descriptions. `color=None` decides by the same gate argparse
    uses; the disabled style emits empty codes, so one layout path serves
    both faces and the strip invariant (colored, codes stripped == plain)
    holds by construction."""
    if color is None:
        color = _can_color_help()
    if color:
        heading, prog, option, reset = (
            _THEME["heading"],
            _THEME["prog"],
            _THEME["long_option"],
            _THEME["reset"],
        )
    else:
        heading = prog = option = reset = ""
    lines = [
        prog
        + "bindery"
        + reset
        + " repair-flag reference (shared by `bindery repair` and "
        "`bindery library`)",
        "",
    ]
    for para in _REPAIR_REFERENCE_PREAMBLE:
        if lines[-1] != "":
            lines.append("")
        lines.extend(_terminal_wrap(para))
    for title, rows in _REPAIR_FLAG_TABLE.items():
        lines.append("")
        lines.append(heading + title + reset)
        lines.append("")
        for dest, _short, long_help in rows:
            lines.append("  " + option + "--" + dest.replace("_", "-") + reset)
            for para in long_help.split("\n\n"):
                lines.extend(_terminal_wrap(para, indent="      "))
                lines.append("")
            lines.pop()
    return "\n".join(lines)


def _calibre_running() -> bool:
    """pgrep -x calibre. Fail-closed: this gates a metadata.db write, and
    an unrunnable or timed-out pgrep means "can't tell", so the safe
    answer is running (refusing costs a closed-Calibre re-run; guessing
    wrong writes underneath a live Calibre)."""
    try:
        return (
            subprocess.run(
                ["pgrep", "-x", "calibre"], capture_output=True, timeout=10
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return True


def _require_closed_calibre(door: str) -> int:
    """The lock-class refusal shared by the metadata.db write doors
    (`audit --tag`, `library --apply --install-to-calibre`). Exit 1, not
    a usage error: an open Calibre is an environment condition, exactly
    like the companion tools' convention (usage problems exit 2)."""
    if _calibre_running():
        print(
            f"ERROR: Calibre is running; close it before {door} "
            "(the write goes through metadata.db).",
            file=sys.stderr,
        )
        return 1
    return 0


class _HelpRepairsAction(argparse.Action):
    """The second help level: print the full repair-flag reference and exit.

    Deliberately NOT a store_true action: tests/test_flags_wiring.py counts
    every store_true dest in _add_repair_flags as a repair selection, and
    this is a help affordance like -h, not a selection."""

    def __init__(
        self,
        option_strings,
        dest=argparse.SUPPRESS,
        default=argparse.SUPPRESS,
        help=None,
    ):
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            default=default,
            nargs=0,
            help=help,
        )

    def __call__(self, parser, namespace, values, option_string=None):
        print(_repair_flag_reference())
        parser.exit(0)


def _add_repair_flags(p: argparse.ArgumentParser) -> None:
    """The fix-selection and gate flags shared by both subcommands,
    registered from _REPAIR_FLAG_TABLE into titled groups (the compact
    --help); --help-repairs prints the same inventory with the long
    descriptions."""
    for title, rows in _REPAIR_FLAG_TABLE.items():
        g = p.add_argument_group(title)
        for dest, short, _long in rows:
            g.add_argument(
                "--" + dest.replace("_", "-"),
                dest=dest,
                action="store_true",
                help=short,
            )
    g = p.add_argument_group("gate and selection")
    g.add_argument(
        "--all",
        action="store_true",
        help="enable every opt-in fix flag (safe, structural, and lossy); "
        "this IS the lossy consent here (run phase1's separate "
        "--apply-lossy door is the phase1 equivalent)",
    )
    g.add_argument(
        "--no-validate",
        action="store_true",
        help="skip the epubcheck gate: the repair still writes/appends "
        "with status unvalidated (no gate check runs)",
    )
    p.add_argument(
        "--help-repairs",
        action=_HelpRepairsAction,
        help="print the full repair-flag reference (every flag's long "
        "description, grouped) and exit",
    )


def run_audit_cmd(args: argparse.Namespace) -> int:
    if getattr(args, "tag", None):
        rc = _require_closed_calibre("audit --tag")
        if rc:
            return rc
    selected = list(ALL) if args.mode == "all" else [args.mode]
    max_doc = args.max_doc_chars
    if args.min_chars > args.thin_chars:
        # the EMPTY threshold sitting above the THIN threshold silently
        # shadows every THIN advisory
        print(
            f"error: --min-chars ({args.min_chars}) must not exceed "
            f"--thin-chars ({args.thin_chars})",
            file=sys.stderr,
        )
        return 2
    if args.id is not None:
        if args.path:
            print("ERROR: --id audits a library book; drop the directory argument.")
            return 2
        id_list = [s.strip() for s in str(args.id).split(",") if s.strip()]
        if args.json and len(id_list) != 1:
            # Each run_single writes the file wholesale; two ids would leave
            # only the second book's report behind with no warning.
            print(
                "ERROR: --json with --id supports exactly one book id.",
                file=sys.stderr,
            )
            return 2
        rc = 0
        for raw in id_list:
            try:
                bid = int(raw)
            except ValueError:
                print(f"ERROR: --id {raw!r} is not a book id.", file=sys.stderr)
                rc |= 2
                continue
            rc |= run_single(
                bid,
                selected,
                args.min_chars,
                args.thin_chars,
                tag=args.tag,
                max_doc_chars=max_doc,
                json_path=args.json,
            )
        return rc
    if args.path:
        return run_directory(
            Path(args.path).expanduser(),
            selected,
            args.min_chars,
            args.thin_chars,
            max_doc_chars=max_doc,
            json_path=args.json,
        )
    return run_audit_library(
        selected,
        args.min_chars,
        args.thin_chars,
        tag=args.tag,
        max_doc_chars=max_doc,
        json_path=args.json,
    )


def run_fast_sweep(args) -> int:
    """The multi-core JVM sweep (#67): one warm JVM over every EPUB under
    root, printing the audit CSV or the extract profile. Trouble here is
    invocation trouble (no root, no java, no jar), exit 1; a swept run
    exits 0 even when the JVM could not read a book (the missing-row
    warning names the count, and the books stay candidates)."""
    if args.summary and args.mode != "extract":
        print("error: --summary works with --mode=extract", file=sys.stderr)
        return 1
    if args.oracle_out and not args.epubveri:
        print("error: --oracle-out requires --epubveri", file=sys.stderr)
        return 1
    comparison = None
    try:
        # the root check first: a missing-input path is a usage-class error
        # and must not be shadowed by the toolchain probe on a machine
        # without epubcheck (CI's red run on 45a9549 was exactly that)
        paths = fastsweep.collect_paths(args.root, args.from_file)
        if args.oracle_out:
            protected = {Path(path).resolve() for path in paths}
            if args.out:
                protected.add(args.out.resolve())
            if args.from_file and args.from_file != "-":
                protected.add(Path(args.from_file).resolve())
            if args.oracle_out.resolve() in protected:
                raise fastsweep.FastSweepError(
                    "--oracle-out must differ from input and --out paths"
                )
        jar = fastsweep.find_jar(args.jar)
        binary = fastsweep.find_epubveri() if args.epubveri else None
        if binary is None:
            if args.epubveri:
                print(
                    "warning: epubveri not found; running epubcheck only",
                    file=sys.stderr,
                )
            lines = fastsweep.run(paths, args.mode, jar)
        else:
            comparison = fastsweep.run_comparison(paths, jar, binary)
            checker, veri = comparison
            lines = fastsweep.comparison_output(checker, args.mode)
            missing = len(veri.keys() - checker.keys())
            if missing:
                print(
                    f"warning: {missing} book(s) produced no epubcheck row",
                    file=sys.stderr,
                )
            unavailable = sum(
                not fastsweep.has_epubveri_result(book) for book in veri.values()
            )
            if unavailable:
                print(
                    f"warning: {unavailable} book(s) produced no comparable epubveri result",
                    file=sys.stderr,
                )
            if args.oracle_out:
                rows = fastsweep.epubveri_output(veri)
                args.oracle_out.write_text(
                    "\n".join(rows) + ("\n" if rows else ""), encoding="utf-8"
                )
        if args.out:
            args.out.write_text("\n".join(lines) + ("\n" if lines else ""))
    except (
        fastsweep.FastSweepError,
        subprocess.CalledProcessError,
        FileNotFoundError,
        OSError,
        json.JSONDecodeError,
    ) as e:
        reason = (
            f"java failed: {e}"
            if isinstance(e, subprocess.CalledProcessError)
            else str(e)
        )
        print(f"error: {reason}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    if args.summary:
        agg = fastsweep.summarize(lines)
        print(f"\n{len(lines)} book(s) with findings; top error codes:")
        for code, n in agg["occurrences"].most_common(30):
            print(f"{code}: {n} occurrence(s) in {agg['books'][code]} book(s)")
        if comparison is not None:
            print("\n".join(fastsweep.divergence_summary(*comparison)))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="bindery",
        description="Repair EPUBs, epubcheck-gated.",
        epilog="both `repair` and `library` accept the same opt-in repair-flag\n"
        "set (--all enables every one): `bindery repair --help` lists them\n"
        "grouped, and `bindery repair --help-repairs` prints the full\n"
        "reference.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--version", action="version", version=f"bindery {__version__}")
    ap.add_argument(
        "--theme",
        metavar="PRESET",
        choices=list(_ui_available_themes()),
        help="vir-tui theme preset for the styled surfaces (the audit console, "
        "progress labels); VIR_TUI_THEME selects the same way when this flag "
        "is absent. Only 'default' is accepted below Python 3.14, where the "
        "stack is absent, and pinning it changes nothing there.",
    )
    ap.add_argument(
        "--help-json",
        action=_HelpJsonAction,
        help="dump the complete CLI surface (subcommands, flags, the "
        "repair reference, the exit contract) as JSON and exit",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser(
        "repair",
        help="repair a single EPUB (a probe when no output path is given)",
        usage="bindery repair [options] path [output]",
        description="Repair one EPUB with the epubcheck-gated core pass: the "
        "five well-formedness fixes, the NCX pipeline, and the mimetype fix "
        "run always; every other repair is opt-in (grouped below) and "
        "applied only when epubcheck confirms the result improved. Without "
        "an output path the verb is a probe: the gate runs and the report "
        "says what would change, and nothing is written anywhere. Never "
        "prompts. Exit codes: 0 clean, probed, or written (a PARTIAL repair "
        "writes its best output and exits 0; the --json record's status "
        "says so), 1 trouble (repair refused by the gate, epubcheck "
        "failure, or unreadable input) or invocation problem (bad args, "
        "or an existing output without --force). This verb does not use "
        "the tool-wide trouble=2 contract; library and the run slices do.",
        epilog="examples:\n"
        "  bindery repair book.epub out.epub\n"
        "  bindery repair book.epub out.epub --all\n"
        "  bindery repair book.epub --all --json report.json   "
        "# probe: report only, nothing written\n"
        "  bindery repair book.epub out.epub --fix-svg-dup-ids "
        "--fix-cdata-terminator\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    r.add_argument("path")
    r.add_argument(
        "output",
        nargs="?",
        help="destination for the repaired file; omit it to probe "
        "(report only, nothing written)",
    )
    rc = r.add_argument_group("run control")
    rc.add_argument(
        "--force",
        action="store_true",
        help="overwrite the output file if it already exists",
    )
    rc.add_argument(
        "--json",
        dest="json_path",
        metavar="FILE",
        help="write a machine-readable report: one record per file with "
        "mode, path, output, status, before, after, and the per-fix "
        "summary (the library --json per-book shape)",
    )
    r.add_argument(
        "--diff",
        action="store_true",
        help="print a unified diff of every text entry the candidate "
        "changed (probe or written run alike; the diff is display "
        "material and never part of the gate)",
    )
    _add_repair_flags(r)
    r.set_defaults(func=run_repair)

    doc = sub.add_parser(
        "doctor",
        help="check the environment: Python stack tier, epubcheck, Java, "
        "html5lib, and Calibre-library discovery",
        description="Check the environment and exit 0 ALWAYS: the output "
        "is the diagnosis, never a failure (run this first). Checks: the "
        "Python stack tier, epubcheck, Java, html5lib, and Calibre-library "
        "discovery.",
    )
    doc.set_defaults(func=run_doctor)

    audit = sub.add_parser(
        "audit",
        help="audit EPUB body text to detect non-schema content flaws (OCR damage, hardcoded page numbers, empty books, non-English text)",
        description="Read-only content audit (ten analyzers: monolithic "
        "scans, completeness, cover wiring, toc drift, fan-bundle "
        "contamination, the shell detector, and the body-text battery over "
        "OCR damage, "
        "hardcoded page numbers, empty/thin books, and non-English text). "
        "Library mode resolves the Calibre "
        "library from the CURRENT DIRECTORY's metadata.db, or pass a "
        "directory, or --id for specific books (--id plus --json takes "
        "exactly one id). Exit codes are the audit inverse: 0 clean, "
        "1 FINDINGS (flagged books), 2 usage or environment errors, "
        "3 findings plus a failed --json/--tag write. Never prompts.",
    )
    audit.add_argument(
        "mode",
        choices=(
            "content",
            "pagenumbers",
            "emptytext",
            "ocr",
            "monolithic",
            "completeness",
            "cover",
            "tocdrift",
            "contamination",
            "shell",
            "imagescan",
            "all",
        ),
        help="which audit to run",
    )
    audit.add_argument(
        "path",
        nargs="?",
        help="vet loose .epub files under this directory instead of the library",
    )
    audit.add_argument(
        "--min-chars",
        type=int,
        default=DEFAULT_MIN_CHARS,
        help="emptytext EMPTY threshold",
    )
    audit.add_argument(
        "--thin-chars",
        type=int,
        default=DEFAULT_THIN_CHARS,
        help="emptytext THIN advisory threshold",
    )
    audit.add_argument(
        "--max-doc-chars",
        type=int,
        default=DEFAULT_MAX_DOC_CHARS,
        help="monolithic FLAG threshold (chars in ONE content document)",
    )
    audit.add_argument(
        "--tag",
        default=None,
        metavar="TAG",
        help="after a library-mode audit, tag every flagged book in metadata.db "
        "via cquarry's write module (Calibre must be closed; books are queued "
        "for OPF regeneration automatically)",
    )
    audit.add_argument(
        "--id",
        metavar="BOOK_IDS",
        default=None,
        help="audit library book(s) by Calibre id: one id or a comma-separated "
        "list (fetched via cquarry's single-entity get_book; cannot be "
        "combined with a directory)",
    )
    audit.add_argument(
        "--json",
        metavar="FILE",
        default=None,
        help="write a machine-readable report of the run to FILE: one record "
        "per book with per-analyzer verdicts (problem/status/details), in the "
        "library --json shape; with --id, exactly one book id",
    )
    audit.set_defaults(func=run_audit_cmd)

    lib = sub.add_parser(
        "library",
        help="scan/repair a Calibre library tree",
        usage="bindery library [options] path",
        description="Scan a Calibre library tree for repair candidates and "
        "repair them in place. Dry run by default; --apply atomically "
        "replaces accepted books. Shares the repair-flag set with `bindery "
        "repair` (--all enables every opt-in). Never prompts: --apply is "
        "the only confirmation. --apply WITHOUT --backup or --backup-inplace "
        "replaces in place and keeps NO copy of the original. Exit codes: "
        "0 all clean, 2 any flagged/rejected/error/unreadable/partial book, "
        "1 invocation problem. --apply --install-to-calibre writes "
        "metadata.db and demands a closed Calibre (refused, exit 1, while "
        "it runs).",
        epilog="examples:\n"
        "  bindery library ~/docs/Calibre\\ Library --sweep\n"
        "  bindery library ~/docs/Calibre\\ Library --id 1234 --apply "
        "--backup /tmp/bindery-backups --install-to-calibre\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    lib.add_argument("path")
    rc = lib.add_argument_group("run control")
    rc.add_argument(
        "--apply",
        action="store_true",
        help="atomically replace accepted books in place (default: dry run)",
    )
    rc.add_argument(
        "--only",
        choices=("fatals", "ncx", "all"),
        default="all",
        help="restrict to books with fatals, the NCX-001 mismatch "
        "(toc.ncx dtb:uid != the OPF unique-identifier), or all (default); "
        "fatals requires --audit CSV or --sweep",
    )
    rc.add_argument(
        "--limit", type=int, help="process at most N candidates (for sampling)"
    )
    rc.add_argument(
        "--workers",
        type=int,
        default=1,
        metavar="N",
        help="concurrent epubcheck workers for the --sweep candidate pass "
        "(default 1: serial, unchanged). The repair phase stays serial",
    )
    rc.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the per-book progress line on stderr",
    )
    cs = lib.add_argument_group("candidate selection")
    cs.add_argument(
        "--sweep",
        action="store_true",
        help="select candidates via a live epubcheck sweep instead of an "
        "--audit CSV (each sweep result doubles as that book's 'before' "
        "measurement)",
    )
    cs.add_argument(
        "--audit", help="audit CSV (fatals,errors,warnings,path) to filter candidates"
    )
    cs.add_argument(
        "--id",
        default=None,
        metavar="IDS",
        help="comma-separated Calibre book ids to scope the run to "
        "(resolved via cquarry's get_format_path; works without --sweep, "
        "since ids replace the tree walk; mutually exclusive with --audit; "
        "an explicitly empty value is a usage error, omit --id for the "
        "tree walk)",
    )
    bk = lib.add_argument_group("backups")
    bk.add_argument("--backup", help="directory to mirror backups into before --apply")
    bk.add_argument(
        "--backup-inplace",
        action="store_true",
        help="with --apply, write a .epub.bak beside each replaced file",
    )
    bk.add_argument(
        "--backup-keep",
        type=int,
        metavar="N",
        help="with backups, rotate: at most N backup files per book "
        "(minimum 2; the author original .bak is never deleted). Opt-in: "
        "without it the rotation grows unbounded",
    )
    out = lib.add_argument_group("output and library integration")
    out.add_argument(
        "--json",
        metavar="FILE",
        help="write a machine-readable JSON report of the run to FILE. Top-level envelope keys: mode (apply|dry-run), root, only, validate, candidates, summary, books (one record per candidate)",
    )
    out.add_argument(
        "--manual-list",
        metavar="FILE",
        help="write the paths of books that were not auto-repaired "
        "(nochange/equal/partial/reject/error/unreadable), one per line",
    )
    out.add_argument(
        "--install-to-calibre",
        action="store_true",
        help="Calibre must be closed for this door (the row write goes through metadata.db; refused with exit 1 while it runs). with --apply, re-register the format natively in metadata.db "
        "through cquarry's write module (remove + add in one transaction) "
        "instead of a bare filesystem replace",
    )
    _add_repair_flags(lib)
    lib.set_defaults(func=run_library)

    obs = sub.add_parser(
        "observe",
        help="read-only whole-library census: one versioned .observe artifact",
        usage="bindery observe [options] path",
        description="Validate every EPUB under a tree in one warm-JVM pass "
        "(epubcheck counts and error codes together), tabulate the census "
        "(severity histogram, dominant error-code classes, worst offenders), "
        "optionally compose the gated repair preview (what `bindery library "
        "--apply` would write: a dry-run over the default flag set), and "
        "write one self-describing .observe artifact for trend diffing with "
        "--against. Strictly read-only: the only file written is the "
        "artifact, and the writer refuses to land it inside the scanned "
        "root. Exit codes: 0 artifact written, 1 invocation problem (no "
        "EPUBs, toolchain missing, output inside the scanned root, --against "
        "schema mismatch), 2 the census harness failed mid-run.",
        epilog="examples:\n"
        "  bindery observe ~/docs/Calibre\\ Library --output ~/observe/base.observe\n"
        "  bindery observe ~/docs/Calibre\\ Library --output next.observe "
        "--against base.observe\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    obs.add_argument("path")
    og = obs.add_argument_group("output")
    og.add_argument(
        "--output",
        "-o",
        metavar="FILE",
        help="the .observe artifact path (default: observe-<timestamp>.observe "
        "in the current directory; refused inside the scanned root)",
    )
    og.add_argument(
        "--against",
        metavar="FILE",
        help="a previous .observe artifact: the new artifact carries a trend "
        "delta block (library totals, error mass, per-code changes)",
    )
    oc = obs.add_argument_group("run control")
    oc.add_argument(
        "--workers",
        type=int,
        default=1,
        metavar="N",
        help="concurrent epubcheck workers for the preview's sweep pass "
        "(default 1); the census pass is parallel inside its own JVM",
    )
    oc.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help="validate at most N books (sampling)",
    )
    oc.add_argument(
        "--no-preview",
        action="store_true",
        help="skip the repair preview: census and tabulation only, a single "
        "validation pass",
    )
    obs.set_defaults(func=run_observe)

    run = sub.add_parser(
        "run",
        help="the acquisition run slices: phase-1 pre-import vetting, phase-3 "
        "post-import scoped repair (the run verbs wrap shipped behavior; no "
        "new repair classes)",
    )
    run_sub = run.add_subparsers(dest="run_cmd", required=True)

    p1 = run_sub.add_parser(
        "phase1",
        help="the EPUB pre-import vetting slice over a directory of loose "
        "files: corruption sweep, epubcheck, content battery, monolithic, "
        "watermark detection, repairability. Read-only without --apply-lossy. "
        "Exit codes: 0 clean, 2 trouble (reject/partial/error/unreadable "
        "books; decisions_needed in --json), 1 invocation problem",
    )
    p1.add_argument("path")
    p1.add_argument(
        "--json",
        metavar="FILE",
        help="write a machine-readable report of the run to FILE "
        "(per-book audit verdicts, repair outcome, decisions_needed)",
    )
    p1.add_argument(
        "--apply-lossy",
        dest="apply_lossy",
        action="store_true",
        help="apply gate-accepted repairs (the --all set, lossy strips "
        "included); this IS the recorded lossy-strip consent. Without it the "
        "verb is read-only",
    )
    p1.add_argument(
        "--backup",
        metavar="DIR",
        help="with --apply-lossy, mirror originals into DIR before replacing "
        "(backups belong OUTSIDE the vetted directory)",
    )
    p1.add_argument(
        "--non-interactive",
        action="store_true",
        help="declare the caller is not a TTY: run verbs never prompt, open "
        "questions surface in the JSON as decisions_needed",
    )
    p1.set_defaults(func=run_phase1)

    p3 = run_sub.add_parser(
        "phase3",
        help="the post-import scoped repair sweep: library --id <ids> --sweep "
        "--only all --apply --all --install-to-calibre with a pre/post "
        "summary. Refuses unscoped library-wide sweeps (exit 2); run from "
        "the library directory. Exit codes follow library's: 0 clean, "
        "2 trouble, 1 invocation problem",
    )
    p3.add_argument(
        "--ids",
        default="",
        metavar="IDS",
        help="comma-separated Calibre book ids for this batch (REQUIRED in "
        "practice: the verb mechanically refuses an unscoped sweep)",
    )
    p3.add_argument(
        "--json",
        metavar="FILE",
        help="write a machine-readable report of the run to FILE "
        "(pre/post counts, per-book outcome, decisions_needed)",
    )
    p3.add_argument(
        "--non-interactive",
        action="store_true",
        help="declare the caller is not a TTY: run verbs never prompt, open "
        "questions surface in the JSON as decisions_needed",
    )
    p3.set_defaults(func=run_phase3)

    fs = sub.add_parser(
        "fast-sweep",
        help="multi-core JVM epubcheck sweep: the audit CSV that "
        "`library --audit` consumes, or the per-code error profile",
        usage="bindery fast-sweep [options] [root]",
        description="Sweep every EPUB under root (or the paths named by "
        "--from-file) on one parallel JVM, paying JVM startup once instead "
        "of per book: a full-library census runs in minutes multi-core "
        "against the serial oracle sweep's books-per-second tail. Paths "
        "ride the library walker, so .caltrash is never swept. --mode "
        "audit prints the CSV `bindery library --audit CSV` consumes "
        "(header line included); --mode extract prints `path ||| CODE,CODE` "
        "for books with findings and --summary aggregates it per code. "
        "Needs java and epubcheck on PATH (or --jar / EPUBCHECK_JAR). "
        "--epubveri runs a second, advisory validator if installed. "
        "With --summary, it adds a per-book comparison. "
        "Exit codes: 0 swept (a missing audit row warns on stderr and "
        "still exits 0; the books stay candidates), 1 invocation problem "
        "(no root, no java, no epubcheck jar, --summary without extract)",
        epilog="examples:\n"
        '  bindery fast-sweep "$HOME/docs/Calibre Library" --mode audit '
        "--out census.csv\n"
        "  bindery library --sweep --audit census.csv   # consume it\n"
        "  bindery fast-sweep testing_facility --mode extract --summary\n"
        "  find . -name '*.epub' | bindery fast-sweep --from-file - "
        "--mode extract\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fs.add_argument(
        "root",
        nargs="?",
        type=Path,
        help="directory to scan for .epub files",
    )
    fs.add_argument(
        "--mode",
        choices=("audit", "extract"),
        default="audit",
        help="audit: the CSV `library --audit` reads; extract: per-code "
        "profile (default: audit)",
    )
    fs.add_argument(
        "--from-file",
        metavar="PATH",
        help="read EPUB paths from this file instead of walking root ('-' = stdin)",
    )
    fs.add_argument(
        "--jar",
        help="epubcheck.jar path (default: EPUBCHECK_JAR or the epubcheck launcher)",
    )
    fs.add_argument(
        "--out",
        type=Path,
        metavar="PATH",
        help="also write the raw output lines to PATH",
    )
    fs.add_argument(
        "--summary",
        action="store_true",
        help="aggregate extract-mode output into a per-code report",
    )
    fs.add_argument(
        "--epubveri",
        action="store_true",
        help="compare against a user-installed epubveri (EPUBVERI_BIN or PATH)",
    )
    fs.add_argument(
        "--oracle-out",
        type=Path,
        metavar="PATH",
        help="write epubveri per-book results to PATH (requires --epubveri)",
    )
    fs.set_defaults(func=run_fast_sweep)
    return ap


def main(argv: list[str] | None = None) -> int:
    # Line-buffer stdout so per-book progress is visible live even when redirected to a
    # file or pipe (otherwise a long library run shows nothing until the buffer fills).
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except AttributeError:
        pass
    args = build_parser().parse_args(argv)
    if getattr(args, "theme", None):
        # The stack's own preset pin; a no-op below 3.14 (_ui says so).
        _ui_configure_theme(preset=args.theme)
    try:
        return args.func(args)
    except ModuleNotFoundError as e:
        # The VirInvictus stack (vir-tui, cquarry) is marker-gated to Python
        # 3.14+ since the v0.40.0 floor drop: a 3.12/3.13 install runs the
        # single-book repair core, and the audit/library surfaces say what
        # they need instead of dying with a traceback. Anything else missing
        # is a real bug and still raises.
        if e.name not in ("vir_tui", "cquarry"):
            raise
        print(
            f"this command needs the {e.name} library, which currently "
            "installs only on Python 3.14+; run it under Python 3.14",
            file=sys.stderr,
        )
        return 2
    except KeyboardInterrupt:
        # A library run can take a long time; end a Ctrl-C cleanly instead of with a
        # traceback. In-flight work is safe: the original is only ever touched by the
        # atomic os.replace.
        print("\ninterrupted", file=sys.stderr)
        return 130
