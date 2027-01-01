"""Command-line interface for Bindery."""

from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Iterable
from contextlib import closing
from dataclasses import replace
from functools import partial
from itertools import islice
from pathlib import Path

from . import __version__, fastsweep
from ._archive import norm_path
from ._audit_book import Book
from ._config import ORACLES, ConfigError, config_path, configured_oracle, save_oracle
from ._graph import build_graph
from ._iterative import MAX_ATTEMPTS, MAX_SECONDS, repair_iteratively
from ._oracle_launcher import (
    MIN_EPUBVERI_VERSION_TEXT,
    OracleSetupError,
    find_epubveri,
    probe_epubveri,
)
from ._phase_reports import (
    _phase1_decisions,
    _phase1_status,
    _phase3_decisions,
    _pre_post_summary,
)
from ._protection import ProtectedBook
from ._repair_options import _REPAIR_FLAG_TABLE as _REPAIR_FLAG_TABLE
from ._repair_options import (
    _REPAIR_SPECS,
    _add_repair_flags,
    _flags_from_args,
    fired_repair_specs,
)
from ._repair_options import _REPAIRS as _REPAIRS
from ._repair_options import _can_color_help as _can_color_help
from ._repair_options import _repair_flag_reference as _repair_flag_reference
from ._repair_options import render_repairs_doc as render_repairs_doc
from ._reports import (
    Outcome,
    RepairRecord,
    destination_problem,
    library_record,
    measured_residual,
    repair_record,
    report_collision,
    write_json,
    write_text,
)
from ._ui import available_themes as _ui_available_themes
from ._ui import configure_theme as _ui_configure_theme
from ._ui import tqdm
from .audit import (
    ALL,
    DEFAULT_MAX_DOC_CHARS,
    DEFAULT_MIN_CHARS,
    DEFAULT_THIN_CHARS,
    load_book,
    resolve_library_root,
    run_directory,
    run_single,
)
from .audit import (
    run_library as run_audit_library,
)
from .epub import (
    RepairFlags,
    _locate_opf,
    _manifest_media_type_map,
    ncx_uid_mismatch,
    repair_epub,
    spine_resolution,
)
from .library import (
    CalibreIdResolver,
    FormatInstallError,
    atomic_replace,
    file_sha256,
    install_format,
    iter_epubs,
    make_backup,
)
from .observe import run_observe
from .validate import (
    CheckResult,
    OracleFailure,
    OracleTimeout,
    epubcheck_available,
    repair_verdict,
    run_epubcheck,
    run_epubveri,
    set_daemon_pool_size,
)


def _write_json_report(destination: str, payload: object) -> bool:
    path = Path(destination).expanduser()
    try:
        write_json(path, payload)
    except OSError as exc:
        print(
            f"error: cannot write --json {path}: {exc.strerror or exc}", file=sys.stderr
        )
        return False
    return True


def _refuse_destination(
    flag: str,
    destination: str | Path,
    protected: Iterable[tuple[str, Path]],
    *,
    create_parent: bool = False,
    appends: bool = False,
) -> bool:
    """Whether a file a verb is about to write would land on something it must
    keep: an input, another output, or a Calibre catalogue. Prints the reason.

    `create_parent` is for the verbs that make a missing report directory.
    `appends` is for writes that go through a hard link instead of replacing
    the name."""
    target = Path(destination).expanduser()
    probe = target
    if create_parent:
        while not probe.parent.exists() and probe.parent != probe:
            probe = probe.parent
    if problem := destination_problem(probe):
        print(f"error: cannot write {flag} {destination}: {problem}", file=sys.stderr)
        return True
    for kind, path in protected:
        same = report_collision(target, (path,)) is not None
        if not same and appends:
            try:
                same = target.samefile(path)
            except OSError:
                same = False
        if same:
            print(
                f"error: refusing the {flag} destination {destination}: "
                f"it would overwrite {kind} {path}",
                file=sys.stderr,
            )
            return True
    resolved = target.resolve()
    if resolved.name == "metadata.db" and resolved.exists():
        print(
            f"error: refusing the {flag} destination {destination}: "
            f"it would overwrite the library catalogue (metadata.db) {resolved}",
            file=sys.stderr,
        )
        return True
    return False


def _write_workbench_json(destination: str, payload: object) -> bool:
    """`_write_json_report` for the verbs that create the report directory."""
    parent = Path(destination).expanduser().parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"error: cannot write --json {destination}: {exc.strerror or exc}",
            file=sys.stderr,
        )
        return False
    return _write_json_report(destination, payload)


def _epubveri_for_gate(args) -> str | None:
    if getattr(args, "no_validate", False):
        return None
    if (getattr(args, "oracle", None) or configured_oracle()) == "epubcheck":
        return None
    if getattr(args, "audit", None):
        raise ConfigError(
            "--audit uses epubcheck counts; use --oracle epubcheck or replace --audit with --sweep"
        )
    try:
        binary = find_epubveri()
    except OracleSetupError as exc:
        raise ConfigError(str(exc)) from exc
    if binary is None:
        raise ConfigError(
            "epubveri is selected but unavailable; install it or pass --oracle epubcheck"
        )
    return binary


def _measure(
    path: Path, epubveri_binary: str | None, *, report_failure: bool = False, **options
) -> CheckResult | None:
    if epubveri_binary is not None:
        if report_failure:
            options["report_failure"] = True
        return run_epubveri(path, binary=epubveri_binary, **options)
    return run_epubcheck(path, **options)


def process_book(
    epub: Path,
    workdir: Path,
    validate: bool,
    flags: RepairFlags | None = None,
    before: CheckResult | None = None,
    *,
    before_digest: str | None = None,
    epubveri_binary: str | None = None,
    diagnostic: bool = False,
    evidence: bool = False,
) -> Outcome:
    """Repair `epub` into a temp file and decide whether the result is acceptable.

    `before` is a result from the selected oracle, measured by the live sweep
    or supplied by a compatible audit CSV. When None it is measured here.

    Everything reads one private snapshot of the book, so the repair, both
    measurements and the recorded digest describe the same bytes even when the
    live file changes under the run (issue #319). `before_digest` names the
    bytes `before` measured: the gate reuses the measurement only when it
    matches the snapshot. A census CSV carries no digest, so its counts select
    and describe the book but the gate measures the source again."""
    # The suffix survives because the oracle reports on the file name's extension.
    source = workdir / f"source{epub.suffix}"
    shutil.copyfile(epub, source)
    source_sha256 = file_sha256(source)
    census = None
    if before is not None and before_digest != source_sha256:
        census = before if before_digest is None else None
        before = None
        remeasure = before_digest is not None
    else:
        remeasure = False
    repaired = workdir / "repaired.epub"
    try:
        report = repair_epub(source, repaired, flags=flags)
    except ProtectedBook as exc:
        # No candidate exists, so there is nothing to measure, retry or write.
        return Outcome(
            epub,
            "reject",
            before if before is not None else census,
            None,
            f"protected: {exc}",
            source_sha256=source_sha256,
        )
    if not report:
        # A sweep-measured candidate keeps its measurement: the file is
        # unchanged, so its before counts ARE its after counts, and a
        # measured residual must reach the JSON and the trouble exit (issue
        # #62: a schema finding no bindery fix targets used to report as a
        # clean, null-counted nochange). The standalone probe (before is
        # None) stays unmeasured: the oracle would run a second time for no
        # gate value, and repair never exits 2.
        if remeasure:
            # The sweep flagged bytes that are gone; measure what is there.
            try:
                before = _measure(source, epubveri_binary)
            except OracleTimeout:
                before = None
        residual = before if before is not None else census
        return Outcome(
            epub,
            "nochange",
            residual,
            residual,
            "no applicable fixes",
            source_sha256=source_sha256,
        )

    candidate_sha256 = file_sha256(repaired)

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
            renamed_entries=report.renamed_entries,
            source_sha256=source_sha256,
            candidate_sha256=candidate_sha256,
        )

    timed_out = False
    oracle_error = None

    if before is None:
        try:
            before = _measure(
                source,
                epubveri_binary,
                entry_count=report.entry_count,
                report_failure=True,
            )
        except OracleTimeout:
            timed_out = True
        except OracleFailure as exc:
            oracle_error = str(exc)
    after = None
    if before is not None:
        try:
            options: dict[str, bool] = {}
            if diagnostic and not epubveri_binary:
                options["diagnostic"] = True
            if evidence:
                options["evidence"] = True
            after = _measure(
                repaired,
                epubveri_binary,
                entry_count=report.out_entry_count,
                report_failure=True,
                **options,
            )
        except OracleTimeout:
            timed_out = True
        except OracleFailure as exc:
            oracle_error = str(exc)
    if before is None or after is None:
        # Validation was requested but the oracle failed (crash, timeout, unparsable
        # output). This is "error", not "unvalidated": the gate did not accept the
        # repair, so it must never be applied. Only --no-validate skips the gate.
        # A timeout after the scaled budget and the retry says so by name (issue
        # #15): the flake must not read as a crash.
        engine = "epubveri" if epubveri_binary else "epubcheck"
        reason = oracle_error or f"{engine} {'timeout' if timed_out else 'failed'}"
        return Outcome(
            epub,
            "error",
            before,
            after,
            summary + f" ({reason})",
            fixes=report.fixes,
            oracle_error=oracle_error,
            ncx_uid_synced=report.ncx_uid_synced,
            watermark_refusals=report.watermark_refusals,
            renamed_entries=report.renamed_entries,
            source_sha256=source_sha256,
            candidate_sha256=candidate_sha256,
        )
    verdict, spine_collapse, spine_halved = repair_verdict(
        before,
        after,
        report.fixes,
        spine_resolution(source),
        spine_resolution(repaired),
    )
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
        renamed_entries=report.renamed_entries,
        source_sha256=source_sha256,
        candidate_sha256=candidate_sha256,
    )


def _load_audit(path: Path) -> tuple[dict[str, tuple[int, int, int]], int]:
    """The census map keyed by resolved path, and the rejected-row count.

    The producer's header line (`fatals,errors,warnings,path`) is skipped
    quietly; any other row with the wrong field count or non-integer counts
    is rejected and counted (issue #214), so a partially corrupt census
    cannot silently exclude its damaged rows' books from `--only` selection.
    """
    out: dict[str, tuple[int, int, int]] = {}
    rejected = 0
    # The producer (fast-sweep) writes UTF-8; the platform default here once
    # raised UnicodeDecodeError from the middle of the run on a non-UTF-8
    # census (issue #195). Decode failures surface at the call boundary.
    with path.open(encoding="utf-8") as fh:
        for row in csv.reader(fh):
            if row[:3] == ["fatals", "errors", "warnings"] and len(row) == 4:
                continue  # the producer's header line
            if not row:
                continue  # a blank line is noise, not corruption
            if len(row) != 4:
                rejected += 1
                continue
            f, e, w, p = row
            try:
                # Resolved, so a CSV written with one path shape still matches a scan
                # run with another (relative vs. absolute, symlinked mounts).
                out[str(Path(p).expanduser().resolve())] = (int(f), int(e), int(w))
            except ValueError:
                rejected += 1
    return out, rejected


def _select(
    epubs, only: str, audit: dict | None, checks: dict[Path, CheckResult] | None = None
):
    """Filter the candidate list by --only and an optional audit CSV."""
    for epub in epubs:
        counts = None
        if audit is not None:
            counts = audit.get(str(epub.resolve()))
            if counts is not None and checks is not None:
                # Match the CSV by resolved path, but cache under the path the
                # scan passes to process_book, just as a live sweep does.
                checks[epub] = CheckResult(*counts)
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


def _sweep_display_path(path: Path, root: Path) -> Path:
    try:
        return path.relative_to(root)
    except ValueError:
        return path


def _sweep_measure(
    epub: Path, epubveri_binary: str | None
) -> tuple[str | None, CheckResult | None]:
    """The oracle's counts and the digest of the bytes they describe."""
    try:
        digest = file_sha256(epub)
    except OSError:
        digest = None
    try:
        return digest, _measure(epub, epubveri_binary)
    except OracleTimeout:
        return digest, None


def _sweep_select(
    epubs,
    only: str,
    root: Path,
    checks: dict,
    *,
    quiet: bool,
    epubveri_binary: str | None = None,
    digests: dict[Path, str] | None = None,
):
    """Candidate selection driven by a live sweep of the selected oracle.

    Each result is cached in `checks` so process_book reuses it as the book's
    `before` measurement instead of running the validator twice. A book the oracle
    cannot read stays a candidate (it cannot be proven clean); process_book will
    classify it as an error."""
    for epub in epubs:
        if not quiet:
            tqdm.write(f"[sweep] {_sweep_display_path(epub, root)}", file=sys.stderr)
        digest, counts = _sweep_measure(epub, epubveri_binary)
        if counts is not None:
            checks[epub] = counts
            if digests is not None and digest is not None:
                digests[epub] = digest
        if only == "fatals":
            if counts is not None and counts.fatals == 0:
                continue
        elif counts == CheckResult(0, 0, 0):  # only == "all": skip clean books
            continue
        yield epub


def _sweep_select_parallel(
    epubs,
    only: str,
    root: Path,
    checks: dict,
    *,
    quiet: bool,
    workers: int,
    epubveri_binary: str | None = None,
    digests: dict[Path, str] | None = None,
):
    """--workers N: k concurrent validator workers over the sweep pass.

    The validator runs in a subprocess that releases the GIL, so threads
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

    with ThreadPoolExecutor(max_workers=workers) as ex:
        progress = (
            None if quiet else tqdm(total=len(todo), desc="Sweeping", unit="book")
        )
        try:
            for start in range(0, len(todo), workers):
                window = todo[start : start + workers]
                futures = [
                    ex.submit(_sweep_measure, epub, epubveri_binary) for epub in window
                ]
                for epub, fut in zip(window, futures, strict=True):
                    digest, c = fut.result()
                    if not quiet:
                        tqdm.write(
                            f"[sweep] {_sweep_display_path(epub, root)}",
                            file=sys.stderr,
                        )
                        progress.update(1)
                    if c is not None:
                        checks[epub] = c
                        if digests is not None and digest is not None:
                            digests[epub] = digest
                    if only == "fatals":
                        keep = c is None or c.fatals > 0
                    else:  # only == "all": skip clean books
                        keep = c != CheckResult(0, 0, 0)
                    if keep:
                        yield epub
        finally:
            if progress is not None:
                progress.close()


# Everything a run did not (or could not) auto-repair; the --manual-list export.
_MANUAL_STATUSES = frozenset(
    {"nochange", "equal", "partial", "reject", "error", "unreadable"}
)


_ARCHIVE_READ_ERRORS = (zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError)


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
    if isinstance(e, zlib.error) or "CRC" in msg:
        return "corrupt_entry"
    if isinstance(e, EOFError) or "truncated" in msg.lower():
        return "truncated"
    if isinstance(e, zipfile.BadZipFile) and "not a zip file" in msg:
        return "not_a_zip"
    return "unreadable"


def _has_id_tokens(id_csv: str) -> bool:
    """An explicit --id value must name at least one book."""
    return any(part.strip() for part in id_csv.split(","))


def _parse_calibre_ids(id_csv: str) -> tuple[list[int], list[tuple[str, str]]]:
    """Comma-separated book ids, each once in the order given, and the refused
    ones with the reason: `not a number` or `out of range`."""
    ids: dict[int, None] = {}
    refused: list[tuple[str, str]] = []
    for raw in filter(None, (part.strip() for part in id_csv.split(","))):
        try:
            book_id = int(raw)
        except ValueError:
            refused.append((raw, "not a number"))
            continue
        # SQLite binds signed 64-bit integers, and Python reads wider ones.
        if -(2**63) <= book_id < 2**63:
            ids[book_id] = None
        else:
            refused.append((raw, "out of range"))
    return list(ids), refused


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
    try:
        ids, refused = _parse_calibre_ids(id_csv)
        for raw, reason in refused:
            print(f"warning: --id {raw!r} is {reason}; skipped", file=sys.stderr)
        for bid in ids:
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
                "unreadable/partial books; a no-change or equal book whose "
                "sweep measurement found errors or fatals, warnings-only "
                "stays clean; unscoped phase3 "
                "sweep); audit: usage/environment errors; argparse usage "
                "errors; missing vir_tui/cquarry on Python < 3.14",
                "3": "audit: findings PLUS a failed --json/--tag write",
                "130": "interrupted",
                "per_verb": {
                    "config": "0 displayed or saved; 1 configuration error",
                    "doctor": "0 always; the output reports diagnostics",
                    "repair": "0 clean/probed/written (a probe writes "
                    "nothing, not even the sibling; partial writes, exit 0); "
                    "1 trouble or invocation problem; never 2",
                    "audit": "0 clean; 1 findings; 2 usage/environment; "
                    "3 findings + failed report write",
                    "library": "0 clean; 2 trouble (rejected/error/"
                    "unreadable/partial; a measured no-change or equal "
                    "residual; recovery mode: unresolved journals remain "
                    "or a guard refused); "
                    "1 invocation problem (recovery: the environment "
                    "blocks the door)",
                    "run phase1": "0 clean; 2 trouble (audit-flagged, "
                    "rejected, partial, measured no-change or equal residual, "
                    "accepted repair with remaining errors, error, "
                    "unreadable); 1 invocation",
                    "observe": "0 artifact written; 1 invocation problem "
                    "(no EPUBs, toolchain missing, output inside the scanned "
                    "root, --against schema mismatch); 2 the census harness "
                    "failed mid-run",
                    "run phase3": "the library contract: 0 clean; 2 trouble "
                    "(rejected/error/unreadable/partial; the library's "
                    "measured no-change or equal residual rule) and an "
                    "unscoped sweep; 1 invocation problem",
                    "fast-sweep": "0 swept (a missing audit row warns on "
                    "stderr; the books stay candidates; missing optional epubveri "
                    "warns and falls back to epubcheck); 1 invocation problem "
                    "(including a failed epubveri version probe)",
                    "inspect": "0 inspected (a damaged book reports as "
                    "evidence, not a failure); 1 could not inspect "
                    "(unreadable archive); 2 usage (missing path, --doc "
                    "naming no inspected document)",
                    "verify": "0 compared with no unapproved loss; 1 loss "
                    "under --strict (unless the candidate digest is "
                    "approved) or a file that cannot be compared; 2 usage "
                    "(missing path, --json naming a directory or a "
                    "non-directory parent)",
                    "capabilities": "0 emitted the contract; 1 could not "
                    "open the book; 2 usage (path is not a file)",
                    "search": "0 searched (no-match is a valid answer, "
                    "coverage says so, and lists what a slow --regex left "
                    "unsearched); 1 could not open the book or write --json; 2 "
                    "usage (path is not a file, pattern does not compile)",
                    "plan": "draft: 0 written, 1 the book could not be read or "
                    "the plan written; check: 0 valid, 1 invalid or unreadable; "
                    "2 usage",
                    "split": "0 the new EPUB was written; 1 refused, or a file "
                    "could not be read or written; 2 usage (including an "
                    "--output that exists)",
                    "deltas": "0 compared; 1 the --json report could not be "
                    "written; 2 usage (including a missing record or one that "
                    "is not EPUBCheck JSON)",
                    "repair-plan": "0 written; 1 the book could not be read or "
                    "the plan written; 2 usage (including an unknown repair "
                    "name or a repair without consent)",
                    "audit quality": "0 graded, whatever the grade; 1 a book "
                    "could not be opened or the report written; 2 usage "
                    "(unlike the other audits, 1 never means findings)",
                },
            },
            "calibre_gates": [
                "audit --tag",
                "library --apply --install-to-calibre",
                "run phase3 (transitively: it wraps library --apply "
                "--install-to-calibre)",
                "library --apply --recover",
                "library --acknowledge-held TX --apply",
            ],
            "subcommands": [],
            "repair_reference": [
                {
                    "group": title,
                    "flags": [
                        {
                            "dest": spec.dest,
                            "summary": spec.summary,
                            "reference": spec.reference,
                            "codes": list(spec.codes),
                        }
                        for spec in rows
                    ],
                }
                for title, rows in _REPAIR_SPECS.items()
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

        for name, sub in subparsers.choices.items() if subparsers else []:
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
            nested = next(
                (a for a in sub._actions if isinstance(a, argparse._SubParsersAction)),
                None,
            )
            if nested is None:
                continue
            nested_helps = {pa.dest: pa.help for pa in nested._choices_actions}
            entry = payload["subcommands"][-1]
            entry["subcommands"] = [
                {
                    "name": child_name,
                    "help": " ".join((nested_helps.get(child_name) or "").split()),
                    "flags": sub_flags(child),
                }
                for child_name, child in nested.choices.items()
            ]
            if name == "run":
                # The name this list had before `plan` also had subcommands.
                entry["slices"] = entry["subcommands"]
        print(json.dumps(payload, indent=1, sort_keys=True))
        raise SystemExit(0)


def _repair_prerequisites(args, root: Path) -> tuple[Path | None, str | None]:
    backup_dir = Path(args.backup).expanduser() if args.backup else None
    if backup_dir is not None and backup_dir.resolve().is_relative_to(root.resolve()):
        raise ConfigError(
            "--backup directory is inside the library root; its copies would be "
            "swept as candidates on the next run. Use a directory outside the library."
        )
    epubveri_binary = _epubveri_for_gate(args)
    if not args.no_validate and epubveri_binary is None and not epubcheck_available():
        raise ConfigError("epubcheck not found. install it or pass --no-validate.")
    return backup_dir, epubveri_binary


# `library` options that choose, back up, install, or report on repaired books.
# Recovery mode does none of that, so each would be silently ignored.
_SWEEP_ONLY_DESTS = (
    "id",
    "sweep",
    "audit",
    "only",
    "limit",
    "iterative",
    "backup",
    "backup_inplace",
    "backup_keep",
    "manual_list",
    "install_to_calibre",
    "receipts",
)


def _run_recovery_mode(args, root: Path) -> int:
    """Catalog-write recovery (issues #350 and #352): the repair walk's
    escape hatch when cquarry refuses writes over an unresolved journal.

    Dry run by default: `--recover` lists every interrupted journal with
    cquarry's verdict. `--recover --apply` replays the converged ones
    through the write tier; held records are never replayed. And
    `--acknowledge-held TX --apply` releases exactly one held record
    after a person has read it. Exit 0 only when no unresolved journal
    remains; 2 otherwise (or on a refused acknowledge); 1 when the
    environment blocks the door."""
    recover = getattr(args, "recover", False)
    ack = getattr(args, "acknowledge_held", None)
    if ack is not None and not ack.strip():
        print(
            "error: --acknowledge-held names no transaction; pass the id "
            "`library --recover` lists",
            file=sys.stderr,
        )
        return 2
    if recover and ack:
        print(
            "error: --recover and --acknowledge-held are mutually exclusive",
            file=sys.stderr,
        )
        return 2
    if ack and not args.apply:
        print(
            "error: --acknowledge-held needs --apply (it releases a held "
            "catalog-write journal)",
            file=sys.stderr,
        )
        return 2
    if getattr(args, "json", None):
        print(
            "error: --json cannot be combined with --recover/--acknowledge-held",
            file=sys.stderr,
        )
        return 2
    if ignored := [
        "--" + dest.replace("_", "-")
        for dest in _SWEEP_ONLY_DESTS
        if (value := getattr(args, dest, None)) is not None
        and value is not False
        and (dest, value) != ("only", "all")
    ]:
        print(
            f"error: {', '.join(ignored)} cannot be combined with "
            "--recover/--acknowledge-held, which act on the whole library's "
            "interrupted writes and repair no book",
            file=sys.stderr,
        )
        return 2
    db_path = root / "metadata.db"
    if not db_path.is_file():
        print("error: recovery needs metadata.db in the library root", file=sys.stderr)
        return 1
    if args.apply:
        rc = _require_closed_calibre(
            "catalog-write recovery (--recover/--acknowledge-held)"
        )
        if rc:
            return rc

    from .library import acknowledge_held, recover_interrupted, recovery_plan

    replayed = 0
    if recover and args.apply:
        try:
            # The report's verdict is the OUTCOME: "recovered" means the
            # journal was replayed; "held" (or a foreign verdict) means it
            # was not, and only the leftovers listing below speaks for it.
            for report in recover_interrupted(db_path):
                if report.verdict != "recovered":
                    print(
                        f"not replayed: tx {report.tx_id} "
                        f"{report.verdict} ({len(report.ops)} op(s))"
                    )
                    continue
                replayed += 1
                print(f"replayed tx {report.tx_id} ({len(report.ops)} op(s))")
        except ModuleNotFoundError:
            raise  # main()'s dispatch guard owns the missing-stack surface
        except Exception as e:
            print(f"error: recovery replay failed: {e}", file=sys.stderr)
            return 2
    if ack:
        try:
            released = acknowledge_held(db_path, ack)
        except ModuleNotFoundError:
            raise  # main()'s dispatch guard owns the missing-stack surface
        except Exception as e:
            print(f"error: cannot acknowledge {ack}: {e}", file=sys.stderr)
            return 2
        if not released:
            print(
                f"error: no held transaction {ack!r} in this library",
                file=sys.stderr,
            )
            return 2
        print(f"acknowledged held transaction {ack}")

    try:
        records = recovery_plan(db_path)
    except ModuleNotFoundError:
        raise  # main()'s dispatch guard owns the missing-stack surface
    except Exception as e:
        print(f"error: cannot read the recovery journals: {e}", file=sys.stderr)
        return 1
    for rec in records:
        reasons = rec.get("reasons") or []
        reason = f"  {reasons[0]}" if reasons else ""
        print(f"unresolved tx {rec.get('tx_id')}: {rec.get('verdict')}{reason}")
    if records:
        print(
            f"{len(records)} unresolved journal(s) remain; a held record "
            "needs `--acknowledge-held TX --apply` after a person has read it",
            file=sys.stderr,
        )
        return 2
    if not replayed and not ack:
        print("no interrupted catalog-write journals")
    return 0


def run_library(args, *, phase1: bool = False, json_sink: dict | None = None) -> int:
    root = Path(args.path).expanduser()
    if getattr(args, "receipts", None) and not args.install_to_calibre:
        print(
            "error: --receipts records catalog installs; it needs --install-to-calibre",
            file=sys.stderr,
        )
        return 2
    if (
        getattr(args, "recover", False)
        or getattr(args, "acknowledge_held", None) is not None
    ):
        # An explicit empty value (an unset shell variable) stays in recovery
        # mode and is refused there; it must never widen into the sweep.
        return _run_recovery_mode(args, root)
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
    if args.no_validate and args.iterative:
        print("error: --iterative requires validation", file=sys.stderr)
        return 1
    if args.sweep and args.no_validate:
        print(
            "error: --sweep runs the repair oracle; drop --no-validate", file=sys.stderr
        )
        return 1
    if args.sweep and args.only == "ncx":
        print(
            "error: --sweep does not apply to --only ncx (NCX-001 detection "
            "needs no epubcheck data)",
            file=sys.stderr,
        )
        return 1

    validate = not args.no_validate
    try:
        backup_dir, epubveri_binary = _repair_prerequisites(args, root)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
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
    if audit_path is not None:
        try:
            audit, rejected_rows = _load_audit(audit_path)
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            # Issue #195: an unreadable census is a usage error, not a
            # traceback from the middle of the run; nothing has been read
            # yet, so no book can have been touched.
            print(f"error: cannot read audit CSV {audit_path}: {exc}", file=sys.stderr)
            return 1
        if rejected_rows:
            # Issue #214: a partially corrupt census must not silently
            # exclude its damaged rows' books from --only selection.
            print(
                f"warning: {audit_path}: skipped {rejected_rows} malformed census "
                f"row(s); their books are not --only candidates",
                file=sys.stderr,
            )
    else:
        audit = None
    wants_backup = backup_dir is not None or args.backup_inplace
    if wants_backup and not args.apply:
        print(
            "note: dry run, so --backup/--backup-inplace do nothing without --apply",
            file=sys.stderr,
        )
    if (
        args.apply
        and not wants_backup
        and (
            args.all
            or args.strip_pagination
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
    # Issue #193: a report destination that resolves onto a scanned book is
    # refused here, before any book is touched; the report writer would
    # replace the EPUB wholesale at the end of the run. The --audit CSV is
    # an input too: consuming it and then writing the report onto it would
    # destroy the census the run just read.
    # Issue #213: the library catalogue is report-protected too; a report
    # resolving onto metadata.db would replace the database wholesale.
    catalog_path = root / "metadata.db"
    protected: tuple[Path, ...] = (*all_epubs, catalog_path)
    if audit_path is not None:
        protected = (*protected, audit_path)
    for report_flag in ("json", "manual_list"):
        destination = getattr(args, report_flag, None)
        if not destination:
            continue
        flag = "--manual-list" if report_flag == "manual_list" else "--json"
        if problem := destination_problem(destination):
            print(
                f"error: cannot write {flag} {destination}: {problem}", file=sys.stderr
            )
            return 1
        hit = report_collision(destination, protected)
        if hit is not None:
            if audit_path is not None and hit == audit_path:
                kind = "the audit CSV"
            elif hit == catalog_path:
                kind = "the library catalogue (metadata.db)"
            else:
                kind = "the scanned EPUB"
            print(
                f"error: refusing the {flag} destination {destination}: "
                f"it would overwrite {kind} {hit}",
                file=sys.stderr,
            )
            return 1
    # Issue #215: two report flags sharing one destination would have the
    # second write replace the first report wholesale.
    if args.json and args.manual_list:
        hit = report_collision(args.manual_list, (Path(args.json),))
        if hit is not None:
            print(
                f"error: refusing --manual-list {args.manual_list}: "
                f"it would overwrite the --json report at the same path",
                file=sys.stderr,
            )
            return 1
    if getattr(args, "receipts", None):
        keep_out: list[tuple[str, Path]] = [
            ("the library catalogue (metadata.db)", catalog_path),
            *(("the scanned EPUB", epub) for epub in all_epubs),
        ]
        if audit_path is not None:
            keep_out.append(("the audit CSV", audit_path))
        for flag, report in (
            ("--json", args.json),
            ("--manual-list", args.manual_list),
        ):
            if report:
                keep_out.append((f"the {flag} report", Path(report).expanduser()))
        if _refuse_destination("--receipts", args.receipts, keep_out, appends=True):
            return 1
    checks: dict[Path, CheckResult] = {}
    digests: dict[Path, str] = {}  # the bytes each sweep measurement describes

    workers = getattr(args, "workers", 1)
    if workers is None:
        workers = 1
    if workers < 1:
        print(f"error: --workers must be >= 1, got {workers}", file=sys.stderr)
        return 1
    # The daemon pool grows with the worker count: N workers on one warm JVM
    # serialized behind its pipe, so --workers N silently degraded to serial
    # exactly when epubcheck was present (reported 2026-09-08).
    if epubveri_binary is None:
        set_daemon_pool_size(workers)
    if not args.sweep and workers > 1:
        print(
            "note: --workers applies to the --sweep candidate pass; ignored here.",
            file=sys.stderr,
        )
    if args.sweep:
        if workers > 1:
            selected = _sweep_select_parallel(
                all_epubs,
                args.only,
                root,
                checks,
                quiet=args.quiet,
                workers=workers,
                epubveri_binary=epubveri_binary,
                digests=digests,
            )
        else:
            iterator = (
                all_epubs
                if args.quiet
                else tqdm(all_epubs, desc="Sweeping", unit="book")
            )
            selected = _sweep_select(
                iterator,
                args.only,
                root,
                checks,
                quiet=args.quiet,
                epubveri_binary=epubveri_binary,
                digests=digests,
            )
    else:
        selected = _select(all_epubs, args.only, audit, checks)
    if args.limit is not None:
        if args.limit < 1:
            print(f"error: --limit must be >= 1 (got {args.limit})", file=sys.stderr)
            return 1
        # islice keeps the scan lazy: draining it pulls at most `limit` candidates, so
        # --only ncx --limit 20 still stops opening archives after the 20th instead of
        # probing every book in the tree. Draining it here (rather than iterating it in
        # the loop) is what lets the progress line show the real denominator: a tree
        # with 3 candidates under --limit 20 used to count "[1/20]".
        with closing(selected):
            candidates = list(islice(selected, args.limit))
        header = f"limit={args.limit}"
    else:
        candidates = list(selected)
        header = f"{len(candidates)} candidate book(s)"

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"Bindery {mode}: {header}, only={args.only}, validate={validate}\n")
    if epubveri_binary is not None:
        print("Repair oracle: epubveri\n")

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
                    before_digest=digests.get(epub),
                    epubveri_binary=epubveri_binary,
                    diagnostic=phase1,
                )
                if getattr(args, "iterative", False):
                    o = _iterate_repair(
                        o, work, _flags_from_args(args), epubveri_binary
                    )
            except _ARCHIVE_READ_ERRORS as e:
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
                measured = f"{o.before} -> {o.after}  " if o.after else ""
                tqdm.write(f"  REJECT  {rel}\n            {measured}{o.summary}")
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
                        make_backup(
                            epub,
                            backup_dir,
                            keep=args.backup_keep,
                            expected_digest=o.source_sha256,
                        )
                    if args.install_to_calibre:
                        # The id comes from cquarry's metadata.db view — accurate
                        # even when the (id) directory was renamed.
                        receipts_store = None
                        if getattr(args, "receipts", None):
                            from cquarry.preservation import PreservationStore

                            receipts_store = PreservationStore(
                                str(Path(args.receipts).expanduser())
                            )
                        install_format(
                            epub,
                            work / "repaired.epub",
                            id_resolver,
                            expected_target=o.source_sha256,
                            expected_source=o.candidate_sha256,
                            receipts=receipts_store,
                        )
                    else:
                        atomic_replace(
                            epub,
                            work / "repaired.epub",
                            expected_target=o.source_sha256,
                            expected_source=o.candidate_sha256,
                        )
                except OSError as e:
                    failure = str(e)
                    if isinstance(e, FormatInstallError):
                        try:
                            retained = Path(tempfile.mkdtemp(prefix="bindery-repair-"))
                            candidate = (work / "repaired.epub").replace(
                                retained / epub.name
                            )
                        except OSError as save_error:
                            failure += (
                                f". Could not retain repaired EPUB ({save_error})"
                            )
                        else:
                            failure += f". Repaired EPUB kept at {candidate}"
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
                            f"apply failed: {failure}",
                            fixes=o.fixes,
                            ncx_uid_synced=o.ncx_uid_synced,
                            watermark_refusals=o.watermark_refusals,
                            source_sha256=o.source_sha256,
                            candidate_sha256=o.candidate_sha256,
                        )
                    )
                    tqdm.write(
                        f"  ERROR   {rel}\n            apply failed: {failure}; not applied"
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

    if audit is not None and not checks:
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
    engine = "epubveri" if epubveri_binary else "epubcheck"
    print(f"{engine} errors:{errors}")
    print(f"unreadable:      {unreadable}")
    for reason in sorted(reasons):
        print(f"  {reason}:      {reasons[reason]}")
    print(f"REJECTED:        {rejected}")
    if still_fatal:
        print(f"\nimproved but STILL FATAL ({len(still_fatal)}), manual follow-up:")
        for rel, after in still_fatal:
            print(f"  {after}  {rel}")
    if not args.apply:
        print("\n(dry run: no files written. re-run with --apply to replace in place.)")

    reports_written = True
    if args.manual_list:
        manual = [o for o in records if o.status in _MANUAL_STATUSES]
        path = Path(args.manual_list).expanduser()
        try:
            write_text(path, "".join(f"{o.epub}\n" for o in manual))
        except OSError as exc:
            print(
                f"error: cannot write --manual-list {path}: {exc.strerror or exc}",
                file=sys.stderr,
            )
            reports_written = False
        else:
            print(
                f"manual list: {len(manual)} book(s) -> {args.manual_list}",
                file=sys.stderr,
            )
    if args.json or json_sink is not None:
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
                library_record(o, applied=o.epub in applied_paths) for o in records
            ],
        }
        if epubveri_binary is not None:
            payload["oracle"] = "epubveri"
        if json_sink is not None:
            # Issue #227: the internal phase captures ride the sink instead
            # of a temp report file; the public --json writer is unchanged.
            json_sink["payload"] = payload
        if args.json and not _write_json_report(args.json, payload):
            reports_written = False
    if not reports_written:
        return 1

    # 2 lets scripts and cron distinguish "ran fine but some books are in trouble"
    # from a clean sweep (0) and a usage error (1).
    # Exit codes per the documented contract, unified on "trouble" (Brandon's
    # option-A call, 2026-09-10): a partial book (improved but still unable
    # to open) IS trouble -- the run itself succeeded, but a book still needs
    # a human. phase1 already mapped partial to 2; library and phase3 (which
    # propagates this rc) now agree with it.
    # A no-change or equal book whose sweep measurement found errors or
    # fatals is trouble too (issue #62; issue #191 extends the rule to
    # equal, whose fixes fired but measured no gain): the sweep selected
    # the book BECAUSE the oracle flagged it, and reporting it as clean
    # exit 0 told the operator a flagged finding was absent. Warnings-only
    # residuals stay clean, matching the contract's trouble set. The rule
    # itself lives in _reports.measured_residual (issue #201); this counts
    # the records it flags.
    residual_measured = sum(
        1
        for o in records
        if measured_residual(
            o.status,
            o.before.fatals if o.before else None,
            o.before.errors if o.before else None,
        )
    )
    return (
        2 if (rejected + errors + unreadable + partials + residual_measured) > 0 else 0
    )


def _print_repair_diff(
    src: Path, repaired: Path, cap: int = 3000, *, renames: dict[str, str] | None = None
) -> None:
    """Preview candidate entry changes without decompressing binary assets."""
    suffixes = (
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
        ".smil",
    )

    def entries(archive: zipfile.ZipFile) -> tuple[set[str], set[str]]:
        files = {name for name in archive.namelist() if not name.endswith("/")}
        text = {
            name
            for name in files
            if name == "mimetype" or name.lower().endswith(suffixes)
        }
        opf = _locate_opf(archive)
        if opf:
            text.add(opf)
            types = _manifest_media_type_map(
                archive.read(opf).decode("utf-8", "replace"), posixpath.dirname(opf)
            )
            content = {
                norm_path(name)
                for name, media in types.items()
                if media.lower() in ("application/xhtml+xml", "text/html")
            }
            text.update(name for name in files if norm_path(name) in content)
        return files, text

    def lines(archive: zipfile.ZipFile, name: str | None) -> list[str]:
        return (
            archive.read(name).decode("utf-8", "replace").splitlines() if name else []
        )

    try:
        with zipfile.ZipFile(src) as before, zipfile.ZipFile(repaired) as after:
            old, old_text = entries(before)
            new, new_text = entries(after)
            removed, added = old - new, new - old
            pairs: list[tuple[str | None, str | None]] = [
                (name, name) for name in sorted((old & new) & (old_text | new_text))
            ]
            for previous, current in sorted((renames or {}).items()):
                if previous in removed and current in added:
                    pairs.append((previous, current))
                    removed.remove(previous)
                    added.remove(current)
            pairs.extend((name, None) for name in sorted(removed))
            pairs.extend((None, name) for name in sorted(added))
            for previous, current in pairs:
                if previous and current and previous != current:
                    print(f"Renamed {previous} -> {current}")
                elif previous is None and current not in new_text:
                    print(f"Added {current}")
                elif current is None and previous not in old_text:
                    print(f"Deleted {previous}")
                if previous not in old_text and current not in new_text:
                    continue
                a = lines(before, previous if previous in old_text else None)
                b = lines(after, current if current in new_text else None)
                if not a and not b and previous != current:
                    if previous is None:
                        print(f"Added {current}")
                    elif current is None:
                        print(f"Deleted {previous}")
                diff = difflib.unified_diff(
                    a,
                    b,
                    fromfile=f"a/{previous}" if previous else "/dev/null",
                    tofile=f"b/{current}" if current else "/dev/null",
                    lineterm="",
                )
                head = list(islice(diff, cap + 1))
                if len(head) > cap:
                    head = head[:cap] + [f"... (diff truncated at {cap} lines)"]
                if head:
                    print("\n".join(head))
    except (
        zipfile.BadZipFile,
        OSError,
        RuntimeError,
        NotImplementedError,
        zlib.error,
        EOFError,
    ):
        return


_MAX_REPAIR_REPLAYS = 6


def _retry_rejected_repair(
    outcome: Outcome,
    work: Path,
    flags: RepairFlags,
    epubveri_binary: str | None,
) -> tuple[Outcome, str | None]:
    """Try each bounded single-flag omission through the existing gate."""
    if (
        outcome.status != "reject"
        or outcome.before is None
        or outcome.after is None  # refused before a candidate existed
    ):
        return outcome, None
    fired = fired_repair_specs(flags, outcome.fixes, outcome.renamed_entries)
    if len(fired) < 2:
        return outcome, None
    # Repair flags interact, so prefix verdicts are not monotone. Try a
    # single omission at a time, keeping the other repairs in each replay.
    with tempfile.TemporaryDirectory(dir=work) as directory:
        scratch = Path(directory)
        for spec in fired[:_MAX_REPAIR_REPLAYS]:
            field_name = spec.flag_field or spec.dest
            retry = process_book(
                outcome.epub,
                scratch,
                validate=True,
                flags=replace(flags, **{field_name: False}),
                before=outcome.before,
                before_digest=outcome.source_sha256,
                epubveri_binary=epubveri_binary,
            )
            if retry.status == "error":
                break
            if retry.status == "accept":
                (scratch / "repaired.epub").replace(work / "repaired.epub")
                flag = "--" + spec.dest.replace("_", "-")
                retry.summary += f" (accepted after omitting {flag})"
                return retry, flag
    return outcome, None


def _iterate_repair(
    outcome: Outcome, work: Path, flags: RepairFlags, epubveri_binary: str | None
) -> Outcome:
    return repair_iteratively(
        outcome,
        work,
        flags,
        partial(
            process_book,
            validate=True,
            epubveri_binary=epubveri_binary,
            evidence=True,
        ),
    )


def _plan_oracle_version(args, epubveri_binary: str | None) -> str:
    """The version a repair plan is held to: the installed validator's, or,
    when nothing will validate, the one the caller states."""
    from bindery._deltas import PlanError, _version_key

    stated = str(getattr(args, "oracle_version", "") or "")
    if args.no_validate:
        return stated
    binary = epubveri_binary or "epubcheck"
    installed = _probe_version([binary, "--version"], timeout=60)
    if installed is None:
        raise PlanError(f"cannot read the installed version of {binary}")
    if stated.strip() and _version_key(stated) != _version_key(installed):
        raise PlanError(
            f"--oracle-version says {stated!r}, but {installed!r} is installed"
        )
    return installed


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

    # Issue #193: the report writer resolves aliases and replaces whatever
    # sits at the destination, so a report pointed at a book path destroys
    # the book while the console says nothing was written. Refuse before
    # any work runs, for the input and for an explicit output alike.
    if getattr(args, "json_path", None):
        hit = report_collision(args.json_path, (src,))
        if hit is not None:
            print(
                f"error: refusing the --json report {args.json_path}: "
                f"it would overwrite the input EPUB {hit}",
                file=sys.stderr,
            )
            return 1
        if dst is not None:
            hit = report_collision(args.json_path, (dst,))
            if hit is not None:
                print(
                    f"error: refusing the --json report {args.json_path}: "
                    f"it would overwrite the output EPUB {hit}",
                    file=sys.stderr,
                )
                return 1
        if getattr(args, "plan", None):
            plan_file = Path(args.plan).expanduser()
            if report_collision(args.json_path, (plan_file,)) is not None:
                print(
                    f"error: refusing the --json report {args.json_path}: "
                    f"it would overwrite the repair plan {plan_file}",
                    file=sys.stderr,
                )
                return 1

    if args.no_validate and getattr(args, "bisect_on_reject", False):
        print("error: --bisect-on-reject requires validation", file=sys.stderr)
        return 1
    if args.no_validate and getattr(args, "iterative", False):
        print("error: --iterative requires validation", file=sys.stderr)
        return 1
    if getattr(args, "plan", None) is not None:
        for dest in ("iterative", "bisect_on_reject"):
            if getattr(args, dest, False):
                print(
                    f"error: --plan runs exactly the reviewed repairs; drop "
                    f"--{dest.replace('_', '-')}, which would run a different set",
                    file=sys.stderr,
                )
                return 1
    if args.no_validate and getattr(args, "evidence", False):
        print("error: --evidence requires validation", file=sys.stderr)
        return 1

    epubveri_binary = _epubveri_for_gate(args)
    if not args.no_validate and epubveri_binary is None and not epubcheck_available():
        print(
            "error: epubcheck not found. install it or pass --no-validate.",
            file=sys.stderr,
        )
        return 1

    def emit(record: RepairRecord) -> bool:
        if epubveri_binary is not None:
            record["oracle"] = "epubveri"
        destination = getattr(args, "json_path", None)
        return not destination or _write_json_report(destination, record)

    # The #315 plan gate: a --plan pins the bytes, the oracle, and the
    # exact reviewed flag selection; anything stale or unconsented
    # refuses before a single transform runs.
    if getattr(args, "plan", None) is not None:
        from bindery._deltas import PlanError, replay_plan

        # What will run, not what was typed: --all enables flags whose own
        # argument stays False.
        effective = _flags_from_args(args)
        try:
            plan_text = Path(args.plan).expanduser().read_text(encoding="utf-8")
            replay_plan(
                json.loads(plan_text),
                source_path=src,
                oracle=str(getattr(args, "oracle", None) or configured_oracle()),
                oracle_version=_plan_oracle_version(args, epubveri_binary),
                enabled_flags={
                    spec.dest: bool(getattr(effective, spec.flag_field or spec.dest))
                    for spec in _REPAIRS
                },
            )
        except PlanError as e:
            print(f"error: repair plan refused: {e}", file=sys.stderr)
            return 1
        except (OSError, ValueError, RecursionError) as e:
            print(f"error: plan unreadable: {e}", file=sys.stderr)
            return 1

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        try:
            flags = _flags_from_args(args)
            o = process_book(
                src,
                work,
                validate=not args.no_validate,
                flags=flags,
                epubveri_binary=epubveri_binary,
                evidence=getattr(args, "evidence", False),
            )
            reverted = None
            if getattr(args, "bisect_on_reject", False):
                o, reverted = _retry_rejected_repair(o, work, flags, epubveri_binary)
            elif getattr(args, "iterative", False):
                o = _iterate_repair(o, work, flags, epubveri_binary)
        except _ARCHIVE_READ_ERRORS as e:
            print(f"error: cannot read {src}: {e}", file=sys.stderr)
            record = repair_record(Outcome(src, "error", None, None, ""), dst)
            record["error"] = f"{type(e).__name__}: {e}"
            emit(record)
            return 1
        refused = o.status == "reject" and o.after is None
        if getattr(args, "diff", None) and o.status != "error" and not refused:
            _print_repair_diff(
                work / f"source{src.suffix}",
                work / "repaired.epub",
                renames=o.renamed_entries,
            )
        base_record = repair_record(o, dst)
        if reverted is not None:
            base_record["reverted_flags"] = [reverted]
        if o.status == "nochange":
            print("no applicable fixes; nothing written.")
            return 0 if emit(base_record) else 1
        if o.status == "reject":
            if refused:
                print(f"repair REFUSED ({o.summary}); nothing written.")
            else:
                print(
                    f"repair REJECTED (regression): {o.before} -> {o.after}; "
                    "nothing written."
                )
            # Issue #226: the opt-in evidence names the oracle's first FATAL
            # or ERROR finding from the measurement the gate rejected
            # against; null when the validator returned counts alone.
            if getattr(args, "evidence", False):
                base_record["evidence"] = o.after.finding if o.after else None
            emit(base_record)
            return 1
        if o.status == "error":
            engine = "epubveri" if epubveri_binary else "epubcheck"
            print(
                f"{o.oracle_error or engine + ' failed'}; nothing written "
                "(pass --no-validate to skip the gate).",
                file=sys.stderr,
            )
            if o.oracle_error:
                base_record["error"] = o.oracle_error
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
            return 0 if emit(base_record) else 1
        if o.status == "equal":
            # Issue #42: the gate measured no gain, so there is nothing to
            # write. The probe and the library sweep already write and apply
            # nothing on equal; this form was the odd one out.
            print(
                f"equal: {ba}{o.summary}\nnothing written: the gate measured no gain."
            )
            return 0 if emit(base_record) else 1
        # Copy the exact bytes the gate accepted. Re-repairing src here would silently
        # drop the opt-in flags (--fix-ids, --reserialize, --strip-bad-attrs) and write
        # a file that differs from the one the gate validated. The copy stages beside
        # the destination and installs with a rename (issue #200): a mid-copy failure
        # must leave the previous bytes in place, never a truncated EPUB. A symlinked
        # destination keeps the old copyfile semantics (referent updated, link
        # preserved), so the rename targets the referent.
        install = dst.resolve() if dst.is_symlink() else dst
        try:
            atomic_replace(
                install,
                work / "repaired.epub",
                expected_source=o.candidate_sha256,
            )
        except OSError as exc:
            print(f"error: cannot write {dst}: {exc}", file=sys.stderr)
            base_record["status"] = "error"
            base_record["error"] = f"{type(exc).__name__}: {exc}"
            emit(base_record)
            return 1
        base_record["applied"] = True
        report_written = emit(base_record)
        if o.status == "partial":
            # The file is a real improvement and worth writing, but calling it
            # "repaired" would read as fixed; it still will not open.
            print(
                f"PARTIAL (still has fatals; needs manual work): {ba}{o.summary}\n"
                f"wrote {dst}"
            )
        else:
            print(f"repaired: {ba}{o.summary}\nwrote {dst}")
    return 0 if report_written else 1


def _library_argv(argv: list[str]) -> argparse.Namespace:
    """Parse a constructed argv through the real subparser so a run verb
    drives the shipped library runner with exactly the flags a user's
    equivalent command would carry."""
    return build_parser().parse_args(argv)


def _run_phase1_audit(root: Path) -> tuple[list[dict], int]:
    """Stage 1: the read-only audit battery (corruption sweep, content
    battery, monolithic, completeness spot-check) exactly as
    `bindery audit all DIR` runs it, with the report captured in memory
    (issue #227) instead of a temp-file round trip."""
    captured: dict = {}
    rc = run_directory(
        root, list(ALL), DEFAULT_MIN_CHARS, DEFAULT_THIN_CHARS, json_sink=captured
    )
    payload = captured.get("payload") or {}
    return payload.get("books", []), rc


def _repair_sweep(argv: list[str], *, phase1: bool = False) -> tuple[dict, int]:
    """Drive the shipped library runner and capture its report payload in
    memory (issue #227); the public `--json` writer is untouched."""
    captured: dict = {}
    rc = run_library(_library_argv(argv), phase1=phase1, json_sink=captured)
    return captured.get("payload") or {}, rc


_JAVA_VERSION_RE = re.compile(r'(?:openjdk|java) version "(\d+)(?:\.(\d+))?')


def _probe_version(cmd: list[str], timeout: int = 15) -> str | None:
    """Return the version line, never a JVM environment preamble."""
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if r.returncode:
        return None
    lines = [
        line.strip()
        for stream in (r.stdout, r.stderr)
        for line in stream.splitlines()
        if line.strip()
    ]
    if cmd[0] == "java":
        # JAVA_TOOL_OPTIONS, JDK_JAVA_OPTIONS and _JAVA_OPTIONS can precede
        # the actual version on stderr, and may contain sensitive arguments.
        return next((line for line in lines if _JAVA_VERSION_RE.match(line)), None)
    return next(
        (
            line
            for line in lines
            if not line.startswith(("Picked up ", "NOTE: Picked up "))
        ),
        None,
    )


def run_config(args) -> int:
    selected = args.oracle
    if selected is None:
        selected = configured_oracle()
        destination = config_path()
    else:
        destination = save_oracle(selected)
    print(f"Repair oracle: {selected}\nConfig: {destination}")
    return 0


# Verbs that need neither the Calibre stack nor a validator.
_REVIEW_VERBS = (
    "audit_quality",
    "capabilities",
    "deltas",
    "inspect",
    "plan",
    "repair_plan",
    "search",
    "split",
    "verify",
)


def _doctor_capabilities(diagnosis: dict) -> dict:
    """Report prerequisites, not a promise that a particular book/run will work."""
    tools = diagnosis["tools"]
    selected = diagnosis["repair_oracle"]
    stack = diagnosis["stack"]
    missing = stack["missing"]
    library = diagnosis["library"]["found"]

    core = [] if stack["python_supported"] else ["Python 3.12 or newer required"]
    oracle = [] if selected["available"] else ["selected repair oracle unavailable"]
    batch = [
        *(
            ["Java version probe unavailable"]
            if not tools["java"]["available"]
            else []
            if tools["java"]["source_launcher"] is True
            else ["Java 11+ source launcher not established"]
        ),
        *([] if tools["epubcheck_jar"]["available"] else ["epubcheck JAR unavailable"]),
    ]
    full = [f"missing {name}" for name in missing]
    catalogue = [] if library else ["no discovered metadata.db"]

    def capability(*requirements: list[str]) -> dict:
        reasons = [reason for group in requirements for reason in group]
        return {"ready": not reasons, "reasons": reasons}

    census = batch if selected["name"] == "epubcheck" else oracle
    # The default run also previews repairs, which needs the validator command.
    preview = oracle if selected["name"] == "epubcheck" else []
    return {
        "repair": capability(core, oracle),
        "directory_library_sweep": capability(core, oracle),
        "reserialize": capability(
            core,
            oracle,
            [] if tools["html5lib"]["available"] else ["html5lib unavailable"],
        ),
        "fast_sweep": capability(core, batch),
        "observe": capability(core, census, preview),
        "observe_no_preview": capability(core, census),
        "warm_epubcheck": capability(core, batch),
        "audit": capability(core, full),
        "calibre_library_id": capability(core, full, catalogue, oracle),
        "calibre_install": capability(core, full, catalogue, oracle),
        "run_phase1": capability(core, full, oracle),
        "run_phase3": capability(core, full, catalogue, oracle),
        **{name: capability(core) for name in _REVIEW_VERBS},
    }


def _collect_doctor() -> dict:
    """Take one read-only snapshot; both doctor renderers consume it."""
    problems: list[str] = []
    try:
        selected = configured_oracle()
    except ConfigError as exc:
        selected = None
        problems.append(str(exc))

    py = sys.version.split()[0]
    python_supported = tuple(int(part) for part in py.split(".")[:2]) >= (3, 12)
    missing = [
        module
        for module in ("vir_tui", "cquarry")
        if importlib.util.find_spec(module) is None
    ]
    if not missing:
        tier = "full"
    elif py.startswith(("3.12", "3.13")):
        tier = "core"
    else:
        tier = "incomplete"
        problems.append(
            f"Missing {', '.join(missing)}. Install Bindery with its full Python 3.14+ dependencies."
        )

    # An executable on PATH is distinct from a successful version probe.
    # Keep unknown values as null rather than fabricating a version or path.
    check_found = epubcheck_available()
    check_path = shutil.which("epubcheck") if check_found else None
    check_version = _probe_version(["epubcheck", "--version"]) if check_found else None
    check_error = None
    if check_found and check_version is None:
        check_error = "epubcheck is on PATH but its version probe failed."
        problems.append(check_error)
    elif not check_found:
        check_error = "epubcheck not found on PATH"
        if selected == "epubcheck":
            problems.append(
                "epubcheck is the selected repair oracle and was not found on PATH. "
                "Install it or select epubveri."
            )

    # An explicit EPUBCHECK_JAR can make batch commands usable even when the
    # launcher is absent. Otherwise keep the historical skipped-probe behavior.
    jar = None
    jar_error = None
    jar_checked = check_found or bool(os.environ.get("EPUBCHECK_JAR"))
    if jar_checked:
        try:
            jar = str(fastsweep.find_jar(None))
        except (fastsweep.FastSweepError, OSError, UnicodeError) as exc:
            jar_error = str(exc)
            problems.append(
                "The batch verbs cannot discover the epubcheck JAR behind the "
                "launcher. Set EPUBCHECK_JAR to the epubcheck.jar path, or "
                "pass --jar to fast-sweep. Ordinary repair does not need it."
            )

    verifier = None
    veri_error = None
    try:
        verifier = probe_epubveri()
    except OracleSetupError as exc:
        veri_error = str(exc)
        if selected == "epubveri":
            problems.append(veri_error)
    if verifier is None and veri_error is None and selected == "epubveri":
        problems.append("epubveri is the selected repair oracle and was not found")

    java_path = shutil.which("java")
    java_version = _probe_version(["java", "-version"]) if java_path else None
    java_error = None
    if java_path and java_version is None:
        java_error = "java is on PATH but its version probe failed."
        problems.append(java_error)

    # Batch and warm modes use JEP 330's Java 11+ single-source launcher.
    # An unrecognized version line is not evidence of this prerequisite.
    java_major = None
    if java_version:
        match = _JAVA_VERSION_RE.match(java_version)
        if match:
            java_major = int(match[2] if match[1] == "1" and match[2] else match[1])

    html5lib = importlib.util.find_spec("html5lib") is not None
    root = resolve_library_root()
    tools = {
        "epubcheck": {
            "found": check_found,
            "available": check_version is not None,
            "path": check_path,
            "version": check_version,
            "problem": check_error,
        },
        "epubcheck_jar": {
            "checked": jar_checked,
            "available": jar is not None if jar_checked else None,
            "path": jar,
            "problem": jar_error,
        },
        "epubveri": {
            "found": verifier is not None or veri_error is not None,
            "available": verifier is not None,
            "path": verifier[0] if verifier else None,
            "version": verifier[1] if verifier else None,
            "problem": veri_error,
        },
        "java": {
            "found": java_path is not None,
            "available": java_version is not None,
            "path": java_path,
            "version": java_version,
            "major": java_major,
            "source_launcher": java_major >= 11 if java_major is not None else None,
            "problem": java_error,
        },
        "html5lib": {"available": html5lib},
    }
    diagnosis = {
        "schema": "bindery.doctor.v1",
        "tool": "bindery",
        "version": __version__,
        "python": {"version": py, "executable": sys.executable, "minimum": "3.12"},
        "stack": {
            "tier": tier,
            "missing": missing,
            "python_supported": python_supported,
        },
        "tools": tools,
        "repair_oracle": {
            "name": selected,
            "available": tools[selected]["available"]
            if selected is not None
            else False,
            "version": tools[selected]["version"] if selected is not None else None,
        },
        "library": {
            "found": root is not None,
            "root": str(root) if root is not None else None,
        },
        "problems": problems,
    }
    diagnosis["capabilities"] = _doctor_capabilities(diagnosis)
    return diagnosis


def _print_doctor(diagnosis: dict) -> None:
    """Render the existing human-readable diagnostic from the same snapshot."""
    py = diagnosis["python"]
    stack = diagnosis["stack"]
    tools = diagnosis["tools"]
    selected = diagnosis["repair_oracle"]["name"]
    print("bindery doctor")
    print()
    print(f"python:      {py['version']} (floor 3.12)  [{py['executable']}]")
    if stack["tier"] == "full":
        print("stack:       full (vir_tui + cquarry importable)")
    elif stack["tier"] == "core":
        print("stack:       stack-free core (vir_tui and cquarry install on 3.14+)")
        print(
            "             repair, observe, fast-sweep, config, and directory library sweeps are available"
        )
        print(
            "             audit, run phase1/phase3, library --id, and native Calibre install need the full stack"
        )
    else:
        print("stack:       MISSING (see note)")
    print()

    check = tools["epubcheck"]
    if check["found"]:
        print(
            f"epubcheck:   {check['version'] or '(version probe failed)'}  [{check['path'] or ''}]"
        )
    elif selected == "epubcheck":
        print("epubcheck:   NOT FOUND (selected repair oracle)")
    else:
        print("epubcheck:   NOT FOUND (required for fast-sweep and epubcheck runs)")
    jar = tools["epubcheck_jar"]
    if jar["checked"]:
        if jar["available"]:
            ready = diagnosis["capabilities"]["fast_sweep"]["ready"]
            status = "batch verbs ready" if ready else "batch prerequisites incomplete"
            print(f"epubcheck jar: {jar['path']} ({status})")
        else:
            print(f"epubcheck jar: not discoverable ({jar['problem']})")

    veri = tools["epubveri"]
    if veri["problem"] is not None:
        print(f"epubveri:    unavailable ({veri['problem']})")
    elif veri["available"]:
        print(f"epubveri:    {veri['version']}  [{veri['path']}]")
    else:
        print(
            f"epubveri:    not found (optional, requires {MIN_EPUBVERI_VERSION_TEXT}+)"
        )
    print(f"repair oracle: {selected or 'unavailable (invalid config)'}")
    print()

    java = tools["java"]
    if java["found"]:
        print(f"java:        {java['version'] or '(version probe failed)'}")
    else:
        print(
            "java:        not found (optional: runs fall back to the per-book "
            "epubcheck subprocess)"
        )
    if tools["html5lib"]["available"]:
        print("html5lib:    present (--reserialize works)")
    else:
        print(
            "html5lib:    not installed (optional: only --reserialize needs it; "
            'uv tool install "bindery-cli[reserialize]")'
        )
    print()

    library = diagnosis["library"]
    if library["found"]:
        print(f"library:     {library['root']} (metadata.db found)")
    else:
        print(
            "library:     no metadata.db in this directory (run audit/library "
            "from a Calibre library, or pass a directory to audit)"
        )
    print()
    problems = diagnosis["problems"]
    if problems:
        for problem in problems:
            print(f"problem: {problem}")
        print(f"\n{len(problems)} problem(s) found; everything else works.")
    else:
        print("no problems found for this installation.")


def run_doctor(args) -> int:
    """Diagnose the environment without installing, writing, or failing on findings."""
    diagnosis = _collect_doctor()
    if getattr(args, "json_output", False):
        print(json.dumps(diagnosis, indent=2))
    else:
        _print_doctor(diagnosis)
    return 0


# The two oracle scales, stated in every acquisition payload (#188, observe's
# #13 vocabulary): fatals/errors/warnings are epubcheck's aggregated unique
# JSON messages (the scale the gate measures), while the *_occurrences fields
# are per-site sums matching epubcheck's text summary. Occurrences are absent
# wherever the oracle does not report them: the epubveri engine and the
# summary-line fallback.
_COUNTING_NOTE = {
    "fatals_errors_warnings": (
        "aggregated unique epubcheck JSON messages; the scale the repair gate measures"
    ),
    "occurrences": (
        "per-site counts summed from each message's locations; matches epubcheck's "
        "text summary; absent when the oracle does not report them (epubveri, the "
        "summary-line fallback)"
    ),
}


def run_phase1(args) -> int:
    root = Path(args.path).expanduser()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 1
    epubs = list(iter_epubs(root))
    if not epubs:
        print(f"error: no .epub files under {root}", file=sys.stderr)
        return 1
    # Issue #193: same refusal as the library runner, before either stage
    # runs; the wrapper's own report would replace a scanned book at the end.
    if args.json:
        if problem := destination_problem(args.json):
            print(f"error: cannot write --json {args.json}: {problem}", file=sys.stderr)
            return 1
        hit = report_collision(args.json, epubs)
        if hit is not None:
            print(
                f"error: refusing the --json destination {args.json}: "
                f"it would overwrite the scanned EPUB {hit}",
                file=sys.stderr,
            )
            return 1
    apply = args.apply_lossy
    if args.backup and not apply:
        print(
            "note: dry run, so --backup does nothing without --apply-lossy",
            file=sys.stderr,
        )
    root_arg = str(root)
    if root_arg.startswith("-"):
        root_arg = f"./{root_arg}"
    argv = ["library", root_arg, "--sweep", "--only", "all", "--all"]
    if getattr(args, "oracle", None):
        argv += ["--oracle", args.oracle]
    if apply:
        argv += ["--apply"]
        if args.backup:
            argv += [f"--backup={args.backup}"]
    try:
        _repair_prerequisites(_library_argv(argv), root)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    mode = "APPLY-LOSSY" if apply else "READ-ONLY"
    print(f"Bindery run phase1 ({mode}): {root}\n")

    print(
        "== stage 1/2: audit battery (corruption sweep, content battery, monolithic, completeness) =="
    )
    audit_records, audit_rc = _run_phase1_audit(root)

    print(
        "\n== stage 2/2: gated repair sweep (validation, watermarks, repairability) =="
    )
    repair_payload, repair_rc = _repair_sweep(argv, phase1=True)
    if repair_rc == 1 and not repair_payload:
        return 1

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
            "counting": _COUNTING_NOTE,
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
        if repair_payload.get("oracle") == "epubveri":
            payload["oracle"] = "epubveri"
        if not _write_json_report(args.json, payload):
            return 1

    # Exit codes per the library contract: a flagged or rejected book is
    # trouble (2), a broken invocation is (1), an all-clean run is (0).
    if repair_rc == 1:
        return 1
    if trouble or audit_rc != 0 or repair_rc != 0:
        return 2
    return 0


def run_phase3(args) -> int:
    ids_csv = (getattr(args, "ids", "") or "").strip()
    if not _has_id_tokens(ids_csv):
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
    # Issue #193: the wrapper's report must never resolve onto a scoped
    # book; the sweep applies through atomic writes, the report would not.
    # Issue #213: the catalogue is report-protected here like the scoped
    # books; a report resolving onto metadata.db would replace it.
    catalog_path = root / "metadata.db"
    if args.json:
        if problem := destination_problem(args.json):
            print(f"error: cannot write --json {args.json}: {problem}", file=sys.stderr)
            return 1
        hit = report_collision(args.json, (*scoped, catalog_path))
        if hit is not None:
            kind = (
                "the library catalogue (metadata.db)"
                if hit == catalog_path
                else f"the scoped EPUB {hit}"
            )
            print(
                f"error: refusing the --json destination {args.json}: "
                f"it would overwrite {kind}",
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
    if getattr(args, "oracle", None):
        argv += ["--oracle", args.oracle]
    repair_payload, repair_rc = _repair_sweep(argv)
    if repair_rc == 1 and not repair_payload:
        return 1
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
            "counting": _COUNTING_NOTE,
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
        if repair_payload.get("oracle") == "epubveri":
            payload["oracle"] = "epubveri"
        if not _write_json_report(args.json, payload):
            return 1

    if repair_rc == 1:
        return 1
    return 2 if repair_rc != 0 else 0


def _calibre_running() -> bool:
    """pgrep -x calibre. Fail-closed: this gates a metadata.db write, and
    an unrunnable or timed-out pgrep means "can't tell", so the safe
    answer is running (refusing costs a closed-Calibre re-run; guessing
    wrong writes underneath a live Calibre). A completed status other than
    pgrep's own 0 (match) and 1 (no match) also says nothing about Calibre
    -- a 2 or 3 is a pgrep problem, not an empty process table -- so it
    reads "can't tell" too (issue #217)."""
    try:
        proc = subprocess.run(
            ["pgrep", "-x", "calibre"], capture_output=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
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


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _open_book(path: Path, action: str) -> tuple[Book, str, int] | None:
    """The loaded book with its sha256 and size, or None after one stderr line.

    Hashing and loading fail together here: a file the user cannot read fails
    at the first open, before the loader's own handling starts."""
    try:
        sha, size = _file_digest(path)
        return load_book(path), sha, size
    except Exception as e:
        reason = " ".join(str(e).split())
        print(
            f"error: cannot {action} {path.name}: {type(e).__name__}: {reason}",
            file=sys.stderr,
        )
        return None


def _run_quality(args: argparse.Namespace) -> int:
    """The #288 profile-aware quality grade: one EPUB or a directory of
    them, read-only, reusing the audit battery's single-pass evidence.
    Exit codes: 0 graded, 1 the book could not be opened, 2 usage
    (bad profile, bad validator record, path missing). Never prompts."""
    from bindery._quality import grade_quality, load_validator_record

    if args.id is not None:
        print(
            "error: quality does not accept --id. Pass an EPUB file or directory.",
            file=sys.stderr,
        )
        return 2
    if args.tag:
        print(
            "error: quality is read-only grading; --tag writes, so the "
            "combination is refused",
            file=sys.stderr,
        )
        return 2
    try:
        record = load_validator_record(args.validator_report)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    root = Path(args.path).expanduser() if args.path else None
    if root is None:
        print("error: quality grades a file or a directory of EPUBs.", file=sys.stderr)
        return 2
    if root.is_file():
        books = [root]
    elif root.is_dir():
        if record is not None:
            print(
                "error: quality --validator-report describes one EPUB; pass a file, not a directory",
                file=sys.stderr,
            )
            return 2
        books = list(iter_epubs(root))
        if not books:
            print(f"error: no EPUB files under {root}.", file=sys.stderr)
            return 2
    else:
        print(f"error: {root} is neither a file nor a directory.", file=sys.stderr)
        return 2
    if args.json:
        if not root.is_file():
            print(
                "error: quality --json reports one EPUB; pass a file, not a directory",
                file=sys.stderr,
            )
            return 2
        inputs = [("the graded EPUB", root)]
        if args.validator_report:
            inputs.append(("the validator report", Path(args.validator_report)))
        if _refuse_destination("--json", args.json, inputs, create_parent=True):
            return 2
    rc = 0
    for path in books:
        opened = _open_book(path, "grade")
        if opened is None:
            rc = 1
            continue
        book, sha, size = opened
        try:
            result = grade_quality(
                book,
                profile_override=args.profile,
                validator_record=record,
                max_doc_chars=args.max_doc_chars,
                min_chars=args.min_chars,
                thin_chars=args.thin_chars,
            )
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        envelope = {
            "tool": "bindery",
            "version": __version__,
            "source": {"path": str(path), "sha256": sha, "bytes": size},
            "grade": result,
        }
        if args.json and not _write_workbench_json(args.json, envelope):
            return 1
        dims = result["dimensions"]
        known = ", ".join(
            f"{name}={dims[name]['score']:.0f}" for name in dims if dims[name]["known"]
        )
        print(
            f"{path.name}: grade {result['grade']} ({result['score']:.1f}) "
            f"profile={result['profile']} confidence={result['confidence']:.2f} "
            f"[{known}]"
        )
        for name, row in dims.items():
            for reason in row["reasons"][:2]:
                print(f"    {name}: {reason}")
        for rec in result["recommendations"][:2]:
            print(f"    -> {rec}")
    return rc


def run_audit_cmd(args: argparse.Namespace) -> int:
    # Issue #218 (Option A): directory mode never tags -- the tag writer is
    # wired to the catalog-backed runners only, so accepting --tag there ran
    # the closed-Calibre guard and then tagged nothing. Refuse the
    # combination before the guard and the scan.
    if (
        getattr(args, "tag", None)
        and getattr(args, "path", None) is not None
        and getattr(args, "id", None) is None
    ):
        print(
            "error: --tag audits catalog-backed books; drop the directory "
            "argument, or scope the run with --id",
            file=sys.stderr,
        )
        return 2
    selected = list(ALL) if args.mode == "all" else [args.mode]
    if args.mode == "quality":
        return _run_quality(args)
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
    book_ids: list[int] = []
    rc = 0
    if args.id is not None:
        if args.path:
            print(
                "ERROR: --id audits a library book; drop the directory argument.",
                file=sys.stderr,
            )
            return 2
        book_ids, refused = _parse_calibre_ids(str(args.id))
        if not book_ids and not refused:
            print("ERROR: --id requires at least one book id.", file=sys.stderr)
            return 2
        for raw, reason in refused:
            print(f"ERROR: --id {raw!r} is {reason}.", file=sys.stderr)
            rc = 2
        if args.json and len(book_ids) > 1:
            # Each run_single writes the file wholesale; two ids would leave
            # only the second book's report behind with no warning.
            print(
                "ERROR: --json with --id supports exactly one book id.",
                file=sys.stderr,
            )
            return 2
        if not book_ids:
            return rc
    # Usage errors come first: closing Calibre would not fix any of them.
    if getattr(args, "tag", None):
        locked = _require_closed_calibre("audit --tag")
        if locked:
            return locked
    if args.id is not None:
        for bid in book_ids:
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


def run_inspect(args: argparse.Namespace) -> int:
    """The read-only structural inspection (#312): one digest-bound
    evidence graph per book, human tree or --json. Floor-clean: no
    vir-tui, no cquarry, nothing here writes. A damaged book is
    inspected like any other -- its damage is evidence, not a refusal --
    so exit 1 is reserved for files that cannot be opened at all."""
    path = Path(args.path).expanduser()
    if not path.is_file():
        print(f"error: {path} is not a file.", file=sys.stderr)
        return 2
    opened = _open_book(path, "inspect")
    if opened is None:
        return 1
    book, sha, size = opened
    graph = build_graph(book)
    if args.doc is not None:
        rows = [row for row in graph["documents"] if row["path"] == args.doc]
        if not rows:
            print(
                f"error: --doc {args.doc!r} names no inspected document.",
                file=sys.stderr,
            )
            return 2
    envelope = {
        "tool": "bindery",
        "version": __version__,
        "source": {"path": str(path), "sha256": sha, "bytes": size},
        "graph": graph,
    }
    if args.json:
        print(json.dumps(envelope, indent=1))
        return 0
    _render_inspect_tree(envelope, doc=args.doc)
    return 0


def run_capabilities(args: argparse.Namespace) -> int:
    """The restoration-workbench capability contract (#318), read-only
    and floor-clean like inspect: the profile vocabulary, the operation
    x feature impact matrix, and the fixture plan, plus -- when a book
    is named -- its declared profile and every operation's effective
    classification under that profile's holds."""
    from bindery._capabilities import capabilities_document

    book = None
    source = None
    if args.path is not None:
        path = Path(args.path).expanduser()
        if not path.is_file():
            print(f"error: {path} is not a file.", file=sys.stderr)
            return 2
        opened = _open_book(path, "classify")
        if opened is None:
            return 1
        book, sha, size = opened
        source = {"path": str(path), "sha256": sha, "bytes": size}
    doc = capabilities_document(book)
    if source is not None:
        doc["source"] = source
    doc["version"] = __version__
    if args.json:
        print(json.dumps(doc, indent=1))
        return 0
    counts: dict[str, int] = {}
    for row in doc["operations"]:
        counts[row["classification"]] = counts.get(row["classification"], 0) + 1
    print(f"restoration-workbench contract v{doc['contract_version']}")
    print(
        f"operations: {len(doc['operations'])} ("
        + ", ".join(f"{name}: {count}" for name, count in sorted(counts.items()))
        + ")"
    )
    reviewed = [
        row for row in doc["operations"] if row["family"] != "mechanical-repair"
    ]
    if reviewed:
        print("reviewed surgery:")
        for row in reviewed:
            print(f"  {row['operation']} [{row['classification']}]: {row['summary']}")
    shipped = [row for row in doc["fixtures"] if row["status"] == "shipped"]
    print(
        f"fixtures: {len(doc['fixtures'])} planned "
        f"({len(shipped)} shipped, {len(doc['fixtures']) - len(shipped)} planned lanes)"
    )
    if doc.get("profile"):
        p = doc["profile"]
        print(f"profile: {p['declared_version'] or 'undeclared'} -> {p['profile']}")
        if p["variants"]:
            print(f"  variants: {', '.join(p['variants'])}")
        for hold in p["holds"]:
            print(f"  hold: {hold}")
        downgrades = [
            row for row in doc["effective"] if row["effective"] != row["declared"]
        ]
        if downgrades:
            print("effective downgrades under holds:")
            for row in downgrades:
                print(f"  {row['operation']}: {row['declared']} -> {row['effective']}")
        else:
            print("  no effective downgrades under holds")
    return 0


def run_search(args: argparse.Namespace) -> int:
    """The bounded passage search (#313): hit rows with reproducible
    locators plus a coverage block that separates no-match from
    did-not-look. Read-only and floor-clean like inspect."""
    from bindery._passages import (
        DEFAULT_CONTEXT_CHARS,
        DEFAULT_HITS,
        REGEX_SECONDS,
        SearchHelperError,
        search_passages,
    )

    path = Path(args.path).expanduser()
    if not path.is_file():
        print(f"error: {path} is not a file.", file=sys.stderr)
        return 2
    if args.json and _refuse_destination(
        "--json", args.json, [("the searched EPUB", path)], create_parent=True
    ):
        return 2
    opened = _open_book(path, "search")
    if opened is None:
        return 1
    book, sha, size = opened
    try:
        result = search_passages(
            book,
            args.query,
            regex=args.regex,
            case_sensitive=args.case_sensitive,
            max_hits=args.max_hits if args.max_hits is not None else DEFAULT_HITS,
            context_chars=(
                args.context if args.context is not None else DEFAULT_CONTEXT_CHARS
            ),
        )
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except SearchHelperError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    envelope = {
        "tool": "bindery",
        "version": __version__,
        "source": {"path": str(path), "sha256": sha, "bytes": size},
        "result": result,
    }
    if args.json and not _write_workbench_json(args.json, envelope):
        return 1
    coverage = result["coverage"]
    print(
        f"query {args.query!r}: {result['matches_total']} hit(s) across "
        f"{coverage['docs_scanned']}/{coverage['spine_docs']} spine documents"
    )
    for hit in result["hits"][:40]:
        context = " ".join(hit["context"].split())
        if len(context) > 160:
            context = context[:160] + "..."
        heading = hit["heading"] or ""
        print(
            f"  {hit['member']}:{hit['offset']}"
            + (f" [{heading}]" if heading else "")
            + f" {context}"
        )
    shown = len(result["hits"][:40])
    if result["matches_total"] > shown:
        print(f"  ... {result['matches_total'] - shown} more (--json FILE carries all)")
    if coverage["hit_cap_reached"]:
        print(
            "  hit cap reached: "
            f"{coverage['docs_not_scanned_hit_cap']} document(s) after the cap were NOT scanned"
        )
    if coverage["time_limit_reached"]:
        late = coverage["not_scanned_time_limit"]
        print(
            f"  the pattern ran past its {REGEX_SECONDS}-second limit: "
            f"{len(late)} document(s) were NOT searched"
        )
        for member in late[:10]:
            print(f"    {member}")
        if len(late) > 10:
            print(f"    ... {len(late) - 10} more (--json FILE carries all)")
    if coverage["docs_skipped_undecodable"]:
        print(
            f"  skipped undecodable: {coverage['docs_skipped_undecodable']} document(s)"
        )
    if coverage["no_match"]:
        print("  no match in any scanned document")
    return 0


def run_deltas(args: argparse.Namespace) -> int:
    """The per-code finding delta (#315 slice 1): two records in, one
    bounded classification out."""
    from bindery._deltas import finding_delta, findings_from_record

    if args.json and _refuse_destination(
        "--json",
        args.json,
        [
            (f"the {label} record", Path(getattr(args, label)).expanduser())
            for label in ("before", "after")
        ],
        create_parent=True,
    ):
        return 2
    rows = []
    for label in ("before", "after"):
        path = Path(getattr(args, label)).expanduser()
        if not path.is_file():
            print(f"error: {label} {path} is not a file.", file=sys.stderr)
            return 2
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            findings_from_record(record)
        except (OSError, ValueError, RecursionError) as e:
            print(f"error: {label} record is unreadable: {e}", file=sys.stderr)
            return 2
        rows.append(record)
    delta = finding_delta(rows[0], rows[1])
    if args.json and not _write_workbench_json(args.json, delta):
        return 1
    counts = delta["counts"]
    print(
        f"codes: {delta['total_codes']} "
        f"(resolved {counts['resolved']}, new {counts['new']}, "
        f"unmasked {counts['new_unmasked']}, persisting {counts['persisting']})"
        + (" [TRUNCATED]" if delta["truncated"] else "")
    )
    for row in delta["rows"][:40]:
        locs = ",".join(row["locations"][:3])
        print(f"  {row['status']:<13} {row['code']:<12} {row['severity']:<8} {locs}")
    if delta["total_codes"] > 40:
        print(f"  ... {delta['total_codes'] - 40} more (--json FILE carries all)")
    return 0


def run_repair_plan(args: argparse.Namespace) -> int:
    """Export a reviewed repair plan (#315): bytes, oracle, flags,
    expectations, and named consent."""
    from bindery._deltas import export_plan

    source = Path(args.path).expanduser()
    if not source.is_file():
        print(f"error: {source} is not a file.", file=sys.stderr)
        return 2
    if _refuse_destination(
        "--json", args.json, [("the source EPUB", source)], create_parent=True
    ):
        return 2
    flags = [f.strip() for f in args.flags.split(",") if f.strip()]
    if not flags:
        print(
            "error: --flags names no repair; a plan needs at least one", file=sys.stderr
        )
        return 2
    expected = {}
    for pair in args.expected.split(","):
        if not pair:
            continue
        flag, _, code = pair.partition("=")
        if not flag or not code:
            print(
                f"error: --expected pairs must be FLAG=CODE, got {pair!r}",
                file=sys.stderr,
            )
            return 2
        expected[flag.strip()] = code.strip()
    consent = {}
    for pair in args.consent.split(","):
        if not pair:
            continue
        flag, _, name = pair.partition("=")
        if not flag.strip() or not name.strip():
            print(
                f"error: --consent pairs must be FLAG=NAME, got {pair!r}",
                file=sys.stderr,
            )
            return 2
        consent[flag.strip()] = name.strip()
    known = {spec.dest for spec in _REPAIRS}
    if unknown := sorted({*flags, *expected, *consent} - known):
        print(
            f"error: unknown repair(s) {', '.join(unknown)}; write names like "
            "fix_ids, as `bindery capabilities --json` lists them",
            file=sys.stderr,
        )
        return 2
    unconsented = [f for f in flags if f not in consent]
    if unconsented:
        print(
            f"error: flags {unconsented} carry no consent entry; every "
            "flag needs a named human reviewer",
            file=sys.stderr,
        )
        return 2
    try:
        plan = export_plan(
            source_path=source,
            oracle=args.oracle,
            oracle_version=args.oracle_version,
            flags={f: True for f in flags},
            expected_codes=expected,
            consent=consent,
        )
    except OSError as e:
        print(f"error: cannot read {source.name}: {e}", file=sys.stderr)
        return 1
    if not _write_workbench_json(args.json, plan):
        return 1
    print(
        f"plan written: {len(flags)} flag(s) bound to {source.name} "
        f"({plan['source_sha256'][:12]}...), oracle {args.oracle} "
        f"{args.oracle_version}; replay with `bindery repair --plan "
        f"{args.json}` and the same flags"
    )
    return 0


def run_plan_draft(args: argparse.Namespace) -> int:
    """Authoring half of #290: a DRAFT plan from the document's heading
    anchors. Read-only; approvals stay false because a draft is not a
    decision."""
    from bindery._splitplan import PlanError, draft_plan

    path = Path(args.path).expanduser()
    if not path.is_file():
        print(f"error: {path} is not a file.", file=sys.stderr)
        return 2
    if _refuse_destination(
        "--json", args.json, [("the source EPUB", path)], create_parent=True
    ):
        return 2
    opened = _open_book(path, "plan")
    if opened is None:
        return 1
    book, sha, _size = opened
    try:
        plan = draft_plan(
            book,
            doc=args.doc,
            reviewer=args.reviewer,
            levels=tuple(int(x) for x in args.levels.split(",") if x),
        )
    except (PlanError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    plan["source_sha256"] = sha
    if not _write_workbench_json(args.json, plan):
        return 1
    count = len(plan["splits"][0]["boundaries"])
    print(
        f"draft plan written: {count} boundary candidate(s) in {args.doc}; "
        "every one is UNAPPROVED. Edit titles, set approved/approver "
        "per boundary, then `bindery plan check`."
    )
    if skipped := plan["nested_headings_skipped"]:
        print(
            f"{skipped} heading(s) skipped: they sit inside another element, "
            "such as a <div>, and cannot be split points."
        )
    return 0


def run_plan_check(args: argparse.Namespace) -> int:
    """Validation half of #290: the plan against the actual bytes."""
    from bindery._splitplan import PlanError, load_plan, validate_plan

    plan_path = Path(args.plan)
    source = Path(args.path).expanduser()
    if not plan_path.is_file() or not source.is_file():
        print("error: plan and source must both be files.", file=sys.stderr)
        return 2
    try:
        plan = load_plan(plan_path)
    except PlanError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    opened = _open_book(source, "check the plan against")
    if opened is None:
        return 1
    book, sha, _size = opened
    try:
        docs = validate_plan(plan, source_sha256=sha, book=book)
    except (PlanError, ValueError) as e:
        print(f"INVALID: {e}", file=sys.stderr)
        return 1
    boundaries = sum(len(s["boundaries"]) for s in plan["splits"])
    approved = sum(
        1 for s in plan["splits"] for b in s["boundaries"] if b.get("approved")
    )
    print(
        f"valid: {boundaries} boundar(y) plan across {len(docs)} document(s) "
        f"({', '.join(docs)}); {approved} approved, all must be approved "
        "to run; bound to " + sha[:12] + "..."
    )
    return 0


def run_split(args: argparse.Namespace) -> int:
    """Execution half of #291: the validated plan becomes a candidate
    EPUB. This writes ONE new file; it never installs, never tags, and
    refuses plans the validator rejects."""
    from bindery._protection import ProtectedBook
    from bindery._splitengine import split_book
    from bindery._splitplan import PlanError, load_plan, plan_digest, validate_plan

    plan_path = Path(args.plan).expanduser()
    source = Path(args.path).expanduser()
    output = Path(args.output).expanduser()
    if not plan_path.is_file() or not source.is_file():
        print("error: plan and source must both be files.", file=sys.stderr)
        return 2
    if os.path.lexists(output):
        print(
            f"error: {output} already exists; pick a new candidate path.",
            file=sys.stderr,
        )
        return 2
    inputs = [("the source EPUB", source), ("the split plan", plan_path)]
    if _refuse_destination("--output", output, inputs):
        return 2
    if args.json and _refuse_destination(
        "--json",
        args.json,
        [*inputs, ("the candidate EPUB", output)],
        create_parent=True,
    ):
        return 2
    try:
        plan = load_plan(plan_path)
    except PlanError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    opened = _open_book(source, "split")
    if opened is None:
        return 1
    book, sha, _size = opened
    try:
        docs = validate_plan(plan, source_sha256=sha, book=book)
    except (PlanError, ValueError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1
    try:
        result = split_book(source, plan, docs=docs, output=output)
    except (ValueError, KeyError, ProtectedBook) as e:
        print(f"error: the engine refused: {e}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error) as e:
        print(f"error: cannot write the candidate: {e}", file=sys.stderr)
        return 1
    receipt = {
        "tool": "bindery",
        "version": __version__,
        "source": {"path": str(source), "sha256": sha},
        "plan_sha256": plan_digest(plan),
        "candidate": {"path": str(output), "sha256": result.candidate_sha256},
        "result": result.to_dict(),
    }
    if args.json and not _write_workbench_json(args.json, receipt):
        return 1
    print(
        f"candidate written: {output} ({len(result.outputs)} outputs, "
        f"{result.references_rewritten} reference(s) remapped, "
        f"{result.untouched_entries} entries copied byte-identical)"
    )
    print(
        "next: `bindery verify` the candidate against the source, run "
        "the epubcheck gate, and only then talk about install. This "
        "verb stops here by design."
    )
    return 0


def run_verify(args: argparse.Namespace) -> int:
    """The source/candidate preservation proof (#314): ordered text
    alignment, asset inventory, package metadata, markup semantics,
    linked targets, and nav mapping between two EPUBs. Read-only;
    floor-clean like inspect (no vir-tui, no cquarry, nothing writes).
    Exit codes: 0 compared with no unapproved loss, 1 loss detected
    (strict) or a file that cannot be compared, 2 usage errors. Never
    prompts."""
    from ._verify import VerifyRefused, compare_books

    source = Path(args.source).expanduser()
    candidate = Path(args.candidate).expanduser()
    for label, path in (("source", source), ("candidate", candidate)):
        if not path.is_file():
            print(f"error: {label} {path} is not a file.", file=sys.stderr)
            return 2
    if args.max_rows < 0:
        print("error: --max-rows cannot be negative", file=sys.stderr)
        return 2
    if args.json_path and _refuse_destination(
        "--json",
        args.json_path,
        [("the source EPUB", source), ("the candidate EPUB", candidate)],
    ):
        return 2
    try:
        report = compare_books(
            source,
            candidate,
            strict=args.strict,
            approve_candidate=args.approve_candidate,
            max_rows=args.max_rows,
        )
    except VerifyRefused as e:
        print(f"error: cannot compare: {e}", file=sys.stderr)
        return 1
    envelope = {"tool": "bindery", "version": __version__, "report": report}
    if args.json_path and not _write_json_report(args.json_path, envelope):
        return 1
    _render_verify_summary(report)
    loss = report["verdict"] == "loss"
    if args.strict and loss and not report["approved"]:
        print("exit: strict gate refused the candidate.", file=sys.stderr)
        return 1
    return 0


def _render_verify_summary(report: dict) -> None:
    """The bounded human view: verdict, the counts that matter, and the
    first rows of any loss. The full report carries everything."""
    text = report["text"]
    assets = report["assets"]
    src = report["source"]
    cand = report["candidate"]
    print(f"source    {src['path']}  sha256 {src['sha256'][:16]}")
    print(f"candidate {cand['path']}  sha256 {cand['sha256'][:16]}")
    verdict = report["verdict"]
    if report["approved"]:
        verdict += " (approved by candidate digest)"
    print(
        f"verdict: {verdict}  units {text['source_units']} -> "
        f"{text['candidate_units']}  preserved {text['preserved']}  "
        f"restructured {text['restructured']}  reordered {text['reordered']}"
    )
    if text["lost_total"]:
        print(f"LOST {text['lost_total']} text unit(s):")
        for row in text["lost"]:
            snippet = row["text"][:100]
            print(f"  {row['doc']}#{row['index']} ({row['kind']}): {snippet}")
        if text["lost_total"] > len(text["lost"]):
            print(f"  ... {text['lost_total'] - len(text['lost'])} more (see --json)")
    if text["added_total"]:
        print(f"added {text['added_total']} text unit(s)")
    if text["duplicated"]:
        print(f"duplicated {text['duplicated']} added unit(s)")
    if text["whitespace_sensitive"]["pre_changed"]:
        print(
            f"pre-formatted blocks changed: {text['whitespace_sensitive']['pre_changed']}"
        )
    if assets["missing_total"]:
        print(
            f"missing images: {assets['missing_total']}  {', '.join(assets['missing'])}"
        )
    if assets["changed_total"]:
        print(
            f"changed images: {assets['changed_total']}  (cover resize is reported, not gated)"
        )
    if assets["added_total"]:
        print(f"added images: {assets['added_total']}")
    if report["metadata"]["identical"]:
        print("metadata: identical")
    else:
        print("metadata: differs (see --json)")
    markup = report["markup"]
    if markup["losses_total"]:
        print(f"MARKUP LOSS {markup['losses_total']} unit(s):")
        for row in markup["losses"]:
            kinds = ",".join(row["kinds"])
            print(f"  {row['doc']}#{row['index']} [{kinds}]: {row['text'][:80]}")
        if markup["losses_total"] > len(markup["losses"]):
            print(
                f"  ... {markup['losses_total'] - len(markup['losses'])} more (see --json)"
            )
    elif markup["changed_units"]:
        print(
            f"markup re-wrapped in {markup['changed_units']} unit(s) (reported, not gated)"
        )
    links = report["links"]
    if links["lost_total"]:
        print(f"LINK TARGETS LOST {links['lost_total']}:")
        for row in links["lost"]:
            print(f"  {row['from_candidate_doc']} -> {row['target']} x{row['missing']}")
    if links["unmapped_links"]:
        print(
            f"coverage: {links['unmapped_links']} link(s) in unmapped documents (see --json)"
        )
    nav = report["nav"]
    if nav["lost_total"]:
        print(f"NAV ENTRIES LOST {nav['lost_total']}:")
        for row in nav["lost"]:
            print(f"  {row['label']} -> {row['target']}")
    if nav["added_total"]:
        print(f"nav entries added: {nav['added_total']} (reported, not gated)")
    if report["multiplicity"]["changed_total"]:
        print(
            f"image multiplicity changed: {report['multiplicity']['changed_total']} digest(s) (reported, not gated)"
        )
    coverage = text["coverage"]
    if coverage["source_docs_truncated"] or coverage["candidate_docs_truncated"]:
        print("coverage: unit budget truncated some documents (see --json)")
    print(
        "coverage: rendering fidelity is not compared; markup losses gate, "
        "re-wrapping is reported"
    )


def _render_inspect_tree(envelope: dict, doc: str | None) -> None:
    """The human view of the evidence graph: a compact tree, plain text
    (floor-clean, so no _ui palette here)."""
    graph = envelope["graph"]
    source = envelope["source"]
    print(f"{source['path']}  sha256 {source['sha256'][:16]}  {source['bytes']} bytes")
    print(f"rootfiles: {', '.join(graph['rootfiles']) or '(none)'}")
    if not graph["opf_parsed"]:
        print("package: PARSE FAILED (see coverage)")
    spine = graph["spine"]
    resolved = sum(1 for row in spine if row["resolved"])
    print(f"spine: {len(spine)} itemref(s), {resolved} resolved")
    for side in ("nav", "ncx"):
        entry = graph[side]
        if entry["path"] is None:
            continue
        if entry["parsed"] is False:
            print(f"{side}: {entry['path']}  PARSE FAILED")
            continue
        if entry["parsed"] is None:
            print(f"{side}: {entry['path']}  (unreadable)")
            continue
        entries = _count_toc_entries(entry["toc"])
        depth = _toc_depth(entry["toc"])
        print(
            f"{side}: {entry['path']}  ({entries} entr{'y' if entries == 1 else 'ies'}, "
            f"depth {depth})"
        )
    docs = graph["documents"]
    print(
        f"documents: {sum(1 for d in docs if d['source'] == 'spine')} spine, "
        f"{sum(1 for d in docs if d['source'] == 'extra')} off-spine readable"
    )
    orphans = graph["orphans"]
    if orphans["count"]:
        shown = ", ".join(orphans["records"][:3])
        more = f" (+{orphans['count'] - 3})" if orphans["count"] > 3 else ""
        print(f"orphans: {orphans['count']}: {shown}{more}")
    unlisted = graph["unlisted"]
    if unlisted["count"]:
        shown = ", ".join(unlisted["records"][:3])
        more = f" (+{unlisted['count'] - 3})" if unlisted["count"] > 3 else ""
        print(f"unlisted entries: {unlisted['count']}: {shown}{more}")
    dups = graph["duplicates"]
    print(
        f"duplicates: archive {dups['archive_names']['count']}, "
        f"manifest ids {dups['manifest_ids']['count']}, "
        f"html ids {dups['html_ids']['count']}"
    )
    refs = graph["references"]
    print(
        f"references: {refs['count']} (unresolved {refs['unresolved']}, "
        f"external {refs['external']}, in-page {refs['in_page']})"
    )
    for row in refs["records"]:
        if row.get("in_page"):
            continue
        if not row.get("external") and not row.get("resolves"):
            print(f"  unresolved: {row['target']}  <- {row['from']} ({row['kind']})")
    if doc is not None:
        row = next(d for d in docs if d["path"] == doc)
        print(f"document {doc} ({row['source']}):")
        print(
            f"  decoded {row['decoded_chars']} chars"
            + (
                f", visible {row['visible_chars']}"
                if row["visible_chars"] is not None
                else ""
            )
        )
        for heading in row["outline"][:100]:
            print(
                f"  {'  ' * (heading['level'] - 1)}h{heading['level']}: {heading['text']}"
            )


def _count_toc_entries(tree: list) -> int:
    count = 0
    for node in tree:
        if node.get("href"):
            count += 1
        count += _count_toc_entries(node.get("children") or [])
    return count


def _toc_depth(tree: list) -> int:
    depth = 0
    for node in tree:
        depth = max(depth, 1 + _toc_depth(node.get("children") or []))
    return depth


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
        root = args.root.expanduser() if args.root is not None else None
        from_file = args.from_file
        out = args.out.expanduser() if args.out is not None else None
        oracle_out = (
            args.oracle_out.expanduser() if args.oracle_out is not None else None
        )
        # Check a missing input before probing the validator toolchain.
        paths = fastsweep.collect_paths(root, from_file)
        if out is not None or oracle_out is not None:
            protected = {Path(path).expanduser().resolve() for path in paths}
            if from_file and from_file != "-":
                protected.add(Path(from_file).expanduser().resolve())
            catalogue = (root / "metadata.db").resolve() if root is not None else None
            for flag, destination, inputs in (
                ("--out", out, "input paths"),
                ("--oracle-out", oracle_out, "input and --out paths"),
            ):
                if destination is None:
                    continue
                if problem := destination_problem(destination):
                    raise fastsweep.FastSweepError(
                        f"cannot write {flag} {destination}: {problem}"
                    )
                target = destination.resolve()
                # A hard link to the catalogue is still the catalogue's name.
                if catalogue is not None and (
                    target == catalogue
                    or (
                        target.exists()
                        and catalogue.exists()
                        and target.samefile(catalogue)
                    )
                ):
                    raise fastsweep.FastSweepError(
                        f"{flag} must differ from the library catalogue (metadata.db)"
                    )
                if target in protected:
                    raise fastsweep.FastSweepError(f"{flag} must differ from {inputs}")
                protected.add(target)
        jar = fastsweep.find_jar(args.jar)
        binary = fastsweep.find_epubveri() if args.epubveri else None
        if binary is None:
            if args.epubveri:
                print(
                    "warning: epubveri not found; running epubcheck only",
                    file=sys.stderr,
                )
            lines = fastsweep.run(paths, args.mode, jar)
            if oracle_out is not None:
                # Issue #225: the comparison branch writes the epubveri
                # sidecar; the epubcheck-only fallback cannot, and the skip
                # used to be silent.
                print(
                    f"warning: --oracle-out {args.oracle_out} skipped: "
                    "epubveri is unavailable, so there is no sidecar to write",
                    file=sys.stderr,
                )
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
            if oracle_out is not None:
                rows = fastsweep.epubveri_output(veri)
                write_text(oracle_out, "\n".join(rows) + ("\n" if rows else ""))
        if out is not None:
            write_text(out, "\n".join(lines) + ("\n" if lines else ""))
    except (
        subprocess.CalledProcessError,
        OSError,
        RuntimeError,
        UnicodeError,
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


def _add_oracle_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--oracle",
        choices=ORACLES,
        help="override the configured repair validator for this run",
    )


_ITERATIVE_HELP = (
    "when the combined repair is rejected, still has fatals, or gains nothing "
    "while errors remain, try each enabled flag by itself and keep every one that "
    "passes the gate. Slow: up to "
    f"{MAX_ATTEMPTS} validations and {MAX_SECONDS // 60} minutes per book. "
    "Requires validation"
)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="bindery",
        description="Repair EPUBs with a validator-gated repair pass.",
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
        help="vir-tui theme preset for the audit console. VIR_TUI_THEME is "
        "the default when this flag is absent. A non-empty NO_COLOR disables "
        "color. Python 3.12 and 3.13 accept the 'default' preset.",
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
        description="Repair one EPUB with the validator-gated core pass: the "
        "five well-formedness fixes, the NCX pipeline, and the mimetype fix "
        "run always; every other repair is opt-in (grouped below) and "
        "judged by the selected repair oracle. Without "
        "an output path the verb is a probe: the gate runs and the report "
        "says what would change, and nothing is written anywhere. Never "
        "prompts. Exit codes: 0 clean, probed, or written (a PARTIAL repair "
        "writes its best output and exits 0; the --json record's status "
        "says so), 1 trouble (repair refused by the gate, validator "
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
        "summary. A successful --bisect-on-reject retry also lists reverted_flags.",
    )
    retry = rc.add_mutually_exclusive_group()
    retry.add_argument("--iterative", action="store_true", help=_ITERATIVE_HELP)
    retry.add_argument(
        "--bisect-on-reject",
        action="store_true",
        help="on validation rejection, retry up to six times while omitting one "
        "fired opt-in flag at a time. Requires validation",
    )
    rc.add_argument(
        "--evidence",
        action="store_true",
        help="with --json on a REJECTED repair, name the oracle's first fatal or "
        "error finding (code, severity, member, line) from the measurement the "
        "gate rejected against; null when the validator reported only counts. "
        "Requires validation",
    )
    r.add_argument(
        "--diff",
        action="store_true",
        help="show added, deleted, renamed, or changed entries (unified diff "
        "for text, names only for binary changes; the diff is display "
        "material and never part of the gate)",
    )
    _add_repair_flags(r)
    _add_oracle_option(r)
    r.add_argument(
        "--plan",
        metavar="FILE",
        default=None,
        help="run only under a #315 reviewed repair plan: the plan's "
        "source sha256, oracle identity, and flag selection are "
        "validated before any transform runs; a stale or unconsented "
        "plan refuses the repair",
    )
    r.add_argument(
        "--oracle-version",
        default="",
        help="with --plan: the validator version you expect. The installed "
        "validator's own version is always checked against the plan, and a "
        "different value here is refused. Required with --no-validate, where "
        "no validator runs",
    )
    r.set_defaults(func=run_repair)

    doc = sub.add_parser(
        "doctor",
        help="check the environment: Python stack tier, repair validators, Java, "
        "html5lib, and Calibre-library discovery",
        description="Check the environment and exit 0 ALWAYS: the output "
        "is the diagnosis, never a failure (run this first). Checks: the "
        "Python stack tier, repair validators, Java, html5lib, and Calibre-library "
        "discovery.",
    )
    doc.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="print a single machine-readable diagnostic object to stdout; exit 0 even with problems",
    )
    doc.set_defaults(func=run_doctor)

    cfg = sub.add_parser("config", help="show or save the default repair oracle")
    cfg.add_argument(
        "--oracle", choices=ORACLES, help="save the default repair validator"
    )
    cfg.set_defaults(func=run_config)

    audit = sub.add_parser(
        "audit",
        help="audit EPUB body text to detect non-schema content flaws (OCR damage, hardcoded page numbers, empty books, non-English text)",
        description="Read-only audit of content, archive integrity, and accessibility. "
        "Library mode resolves the Calibre "
        "library from the CURRENT DIRECTORY's metadata.db, or pass a "
        "directory, or --id for specific books (--id plus --json takes "
        "exactly one id). Exit codes are the audit inverse: 0 clean, "
        "1 FINDINGS (flagged books), 2 usage or environment errors, "
        "3 findings plus a failed --json/--tag write. Never prompts.",
    )
    audit.add_argument(
        "mode",
        choices=(*ALL, "all", "quality"),
        help="which audit to run ('quality' is the #288 profile-aware grade)",
    )
    audit.add_argument(
        "path",
        nargs="?",
        help="vet loose .epub files under this directory instead of the library",
    )
    audit.add_argument(
        "--profile",
        default=None,
        metavar="NAME",
        help="quality mode: force a profile (reflowable, prose-monolith, "
        "fixed-layout, epub2-legacy); default auto-detects from the "
        "declared version and fixed-layout signals",
    )
    audit.add_argument(
        "--validator-report",
        default=None,
        metavar="FILE",
        help="quality mode (one EPUB only): score the conformance dimension from a "
        "validator record a prior sweep wrote (JSON); without it the "
        "dimension is UNKNOWN and lowers confidence",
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
        "via cquarry's write module (catalog-backed modes only: a directory "
        "argument refuses it; Calibre must be closed; books are queued "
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

    inspect = sub.add_parser(
        "inspect",
        help="read-only structural inspection: container, manifest, spine, navigation, references as a digest-bound evidence graph",
        description="Report one EPUB's authoritative structure: rootfiles, "
        "manifest items, spine resolution, nav/NCX hierarchies, document "
        "outlines, and every outbound reference with its resolution state. "
        "Pure evidence: a damaged book is reported, not refused, and "
        "nothing here writes. Human tree by default; --json prints the "
        "digest-bound machine graph. Exit codes: 0 inspected, 1 the file "
        "could not be inspected, 2 usage errors. Never prompts.",
    )
    inspect.add_argument(
        "path",
        help="the EPUB file to inspect",
    )
    inspect.add_argument(
        "--json",
        action="store_true",
        help="print the machine-readable evidence graph as JSON instead of "
        "the human tree (source sha256-bound; list sections carry explicit "
        "truncation flags)",
    )
    inspect.add_argument(
        "--doc",
        metavar="ARCHIVE_PATH",
        default=None,
        help="print one document's detail (outline and outbound references) "
        "instead of the whole-book summary",
    )
    inspect.set_defaults(func=run_inspect)

    capabilities = sub.add_parser(
        "capabilities",
        help="read-only restoration-workbench contract: profile vocabulary, operation matrix, fixture plan (#318)",
        description="Emit the restoration-workbench capability contract as one "
        "machine document: the declared profile vocabulary, the operation x "
        "feature impact matrix (derived from the repair registry, so a new "
        "RepairSpec needs no edit here), the reviewed-surgery rows with their "
        "classification and owning issues, and the conformance fixture plan. With a book path, "
        "the declared profile classification and the per-operation effective "
        "classifications (profile holds downgrade affected operations) ride "
        "along. Pure evidence: nothing here writes or executes an operation. "
        "Exit codes: 0 emitted the contract, 1 the book could not be opened, "
        "2 usage errors. Never prompts.",
    )
    capabilities.add_argument(
        "path",
        nargs="?",
        default=None,
        help="an optional EPUB to classify (declared profile + effective classifications)",
    )
    capabilities.add_argument(
        "--json",
        action="store_true",
        help="print the full contract document as JSON (the default human view is a summary)",
    )
    capabilities.set_defaults(func=run_capabilities)

    verify = sub.add_parser(
        "verify",
        help="read-only source/candidate preservation proof: text alignment, markup semantics, links/nav, assets, metadata",
        description="Compare an original EPUB with a derived candidate and "
        "report what the derivation did to the reading content (#314): "
        "block-level text aligned in spine order (split/merge aware, "
        "pre-formatted blocks byte-exact), every image entry hashed "
        "(cover-marked entries reported, not gated), package metadata "
        "compared, markup semantics compared on aligned "
        "pairs (emphasis, inline code, verse, heading levels, alt text: "
        "full losses gate, re-wrapping is reported), internal link "
        "target equivalence and the reading TOC (nav or ncx) mapped "
        "through the text alignment, and per-digest image multiplicity "
        "reported. --strict turns loss into a non-zero exit; "
        "--approve-candidate binds the pass to one exact candidate "
        "SHA-256. Read-only; nothing writes; rendering fidelity is "
        "reported as coverage, not compared. Exit codes: 0 compared "
        "with no unapproved loss, 1 loss detected under --strict or a "
        "file that cannot be compared, 2 usage errors. Never prompts.",
    )
    verify.add_argument("source", help="the original EPUB file")
    verify.add_argument("candidate", help="the derived EPUB file to check")
    verify.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 when the candidate loses text, markup meaning (emphasis, "
        "code, verse, heading level, alt text), a link target, a table of "
        "contents entry, or a noncover image, unless --approve-candidate names this exact file",
    )
    verify.add_argument(
        "--approve-candidate",
        metavar="SHA256",
        default=None,
        help="a reviewed candidate digest the strict gate accepts; any "
        "other file still refuses",
    )
    verify.add_argument(
        "--json",
        metavar="FILE",
        dest="json_path",
        default=None,
        help="also write the full report as JSON to FILE",
    )
    verify.add_argument(
        "--max-rows",
        type=int,
        default=40,
        metavar="N",
        help="how many lost/added/image rows to include (default 40)",
    )
    verify.set_defaults(func=run_verify)

    search = sub.add_parser(
        "search",
        help="read-only bounded passage search with reproducible evidence locators (#313)",
        description="Search one EPUB's rendered spine text for a passage "
        "and report bounded hit rows (member, spine index, codepoint "
        "offsets into the document's visible text, a bounded context "
        "window, and an advisory heading) plus a coverage block that "
        "separates no-match from did-not-look (undecodable documents are "
        "named; a hit cap stops the scan mid-book and says so). Literal "
        "substring by default (case-insensitive unless --case-sensitive); "
        "--regex compiles a length-capped pattern. Read-only and "
        "stack-free like inspect; never prompts. Exit codes: 0 searched "
        "(no-match is a valid answer), 1 the file could not be opened, "
        "2 usage errors.",
    )
    search.add_argument("query", help="the passage to find")
    search.add_argument("path", help="the EPUB file to search")
    search.add_argument(
        "--regex",
        action="store_true",
        help="treat the query as a bounded regular expression",
    )
    search.add_argument(
        "--case-sensitive",
        action="store_true",
        help="do not casefold the query",
    )
    search.add_argument(
        "--max-hits",
        type=int,
        default=None,
        metavar="N",
        help="stop after N hits (default 100, cap 500)",
    )
    search.add_argument(
        "--context",
        type=int,
        default=None,
        metavar="N",
        help="context characters around each hit (default 120, cap 400)",
    )
    search.add_argument(
        "--json",
        metavar="FILE",
        default=None,
        help="write the digest-bound envelope as JSON to FILE",
    )
    search.set_defaults(func=run_search)

    plan = sub.add_parser(
        "plan",
        help="author and validate a reviewed split plan (#290); execution is `bindery split`",
        description="Draft a split plan from a document's heading anchors, "
        "or validate an edited plan against the exact source bytes. A plan "
        "is evidence of a human decision: every boundary carries its own "
        "approved flag and approver, the whole plan is bound to the "
        "source file's sha256, and every offset carries a context "
        "fingerprint re-verified at run time. Subcommands: draft PATH "
        "--doc DOC [--reviewer NAME] [--levels 1,2,3]; check PLAN PATH. "
        "Read-only. Exit codes: 0 done (check passes), 1 invalid or "
        "unreadable, 2 usage. Never prompts.",
    )
    plan_subs = plan.add_subparsers(dest="plan_cmd", required=True)
    plan_draft = plan_subs.add_parser(
        "draft",
        help="emit an unapproved draft plan from heading anchors",
    )
    plan_draft.add_argument("path", help="the EPUB to plan against")
    plan_draft.add_argument(
        "--doc",
        required=True,
        help="the spine document to split (archive path)",
    )
    plan_draft.add_argument("--reviewer", default="", help="who is authoring")
    plan_draft.add_argument(
        "--levels",
        default="1,2,3",
        help="heading levels to offer as boundaries (default 1,2,3)",
    )
    plan_draft.add_argument(
        "--json",
        metavar="FILE",
        required=True,
        help="write the draft plan JSON here",
    )
    plan_draft.set_defaults(func=run_plan_draft)
    plan_check = plan_subs.add_parser(
        "check",
        help="validate an edited plan against the source bytes",
    )
    plan_check.add_argument("plan", help="the plan JSON file")
    plan_check.add_argument("path", help="the EPUB the plan binds to")
    plan_check.set_defaults(func=run_plan_check)

    split = sub.add_parser(
        "split",
        help="execute an approved split plan into a NEW candidate EPUB (#291)",
        description="Cut the planned document at its approved heading "
        "boundaries into a new candidate EPUB: whole-element cuts sharing "
        "the original head, fragment references remapped to the outputs, "
        "manifest and spine fanned out, every other entry byte-identical. "
        "Refuses unapproved or stale plans; writes only the candidate "
        "path you name; install is a separate conversation behind the "
        "library gates. Exit codes: 0 the candidate was written, 1 the "
        "engine refused or a file could not be read, 2 usage. Never prompts.",
    )
    split.add_argument("--plan", required=True, help="the plan JSON file")
    split.add_argument("path", help="the source EPUB (must match the plan's sha256)")
    split.add_argument(
        "--output",
        required=True,
        help="the candidate EPUB to write (must not exist)",
    )
    split.add_argument(
        "--json",
        metavar="FILE",
        default=None,
        help="write the execution receipt as JSON to FILE",
    )
    split.set_defaults(func=run_split)

    deltas = sub.add_parser(
        "deltas",
        help="per-code validator finding delta between two records of the same book (#315)",
        description="Diff two validator records (epubcheck JSON or the "
        "sweep-summary shape) code by code: every code is RESOLVED, NEW, "
        "or PERSISTING, with occurrence deltas and locations; a NEW "
        "finding whose family had a fatal before is NEW-UNMASKED: the "
        "fatal hid it, and its reappearance is not a new defect. Read-only "
        "over two files; never prompts. Exit codes: 0 emitted the delta, "
        "1 the --json report could not be written, 2 usage (missing or "
        "unparseable records, or JSON that is not a validator record).",
    )
    deltas.add_argument("before", help="the validator record BEFORE the repair")
    deltas.add_argument("after", help="the validator record AFTER the repair")
    deltas.add_argument(
        "--json",
        metavar="FILE",
        default=None,
        help="write the delta envelope as JSON to FILE",
    )
    deltas.set_defaults(func=run_deltas)

    repairplan = sub.add_parser(
        "repair-plan",
        help="export a reviewed repair plan bound to the source bytes and oracle (#315)",
        description="Export a #315 repair plan: source sha256, oracle "
        "identity and version, the exact flag selection, per-flag "
        "expected codes, and per-flag NAMED human consent. `bindery "
        "repair --plan` with the same flags replays only this selection on "
        "the same input and refuses anything stale or unconsented. Exit "
        "codes: 0 exported, 1 the EPUB could not be read or the plan file could "
        "not be written, 2 usage (an unknown repair name included). "
        "Never prompts.",
    )
    repairplan.add_argument("path", help="the source EPUB the plan binds to")
    repairplan.add_argument(
        "--flags",
        required=True,
        help="comma-separated repair flag dests (the reviewed selection)",
    )
    repairplan.add_argument(
        "--expected",
        default="",
        help="comma-separated FLAG=CODE pairs: the code each flag is expected to clear",
    )
    repairplan.add_argument(
        "--consent",
        required=True,
        help="comma-separated FLAG=NAME pairs: the human who reviewed each flag",
    )
    repairplan.add_argument(
        "--oracle",
        choices=ORACLES,
        default="epubcheck",
        help="the oracle the plan is authored for",
    )
    repairplan.add_argument(
        "--oracle-version",
        required=True,
        help="the oracle's version string (replay refuses a change)",
    )
    repairplan.add_argument(
        "--json",
        metavar="FILE",
        required=True,
        help="write the plan JSON here",
    )
    repairplan.set_defaults(func=run_repair_plan)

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
        "  bindery library ~/MyLibrary --sweep\n"
        "  bindery library ~/MyLibrary --id 1234 --apply "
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
    rc.add_argument("--iterative", action="store_true", help=_ITERATIVE_HELP)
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
        help="concurrent validator workers for the --sweep candidate pass "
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
        help="select candidates via a live sweep with the selected validator instead of an "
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
    rec = lib.add_argument_group("catalog recovery and evidence")
    rec.add_argument(
        "--recover",
        action="store_true",
        help="catalog-write recovery mode instead of the repair walk: list "
        "the library's interrupted write journals with cquarry's verdict "
        "(dry run); with --apply, replay the ones classified as converged. "
        "Held records are never replayed: they stay for an explicit "
        "--acknowledge-held. Exit 0 when no unresolved journal remains, "
        "2 otherwise",
    )
    rec.add_argument(
        "--acknowledge-held",
        metavar="TX_ID",
        help="with --apply, acknowledge ONE held journal by its transaction "
        "id, releasing the books it names after a person has read it. "
        "Unknown id: exit 2",
    )
    rec.add_argument(
        "--receipts",
        metavar="PATH",
        help="append preservation receipts (cquarry.preservation JSONL) for "
        "this run's catalog installs to the ledger at PATH; needs "
        "--install-to-calibre. A ledger failure warns, it never fails the "
        "install",
    )
    _add_repair_flags(lib)
    _add_oracle_option(lib)
    lib.set_defaults(func=run_library)

    obs = sub.add_parser(
        "observe",
        help="read-only whole-library census: one versioned .observe artifact",
        usage="bindery observe [options] path",
        description="Validate every EPUB under a tree with the configured oracle "
        "(counts and finding IDs together), tabulate the census "
        "(severity histogram, dominant error-code classes, worst offenders), "
        "optionally compose the gated repair preview (what `bindery library "
        "--apply` would write: a dry-run over the default flag set), and "
        "write one self-describing .observe artifact for comparisons with "
        "--against. Strictly read-only: the only file written is the "
        "artifact, and the writer refuses to land it inside the scanned "
        "root. Exit codes: 0 artifact written, 1 invocation problem (no "
        "EPUBs, toolchain missing, output inside the scanned root, --against "
        "schema mismatch), 2 the census harness failed mid-run.",
        epilog="examples:\n"
        "  bindery observe ~/MyLibrary --output base.observe\n"
        "  bindery observe ~/MyLibrary --output next.observe "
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
        help="compare against a previous .observe artifact: trends with the same "
        "validator, or compare per-book finding IDs between validators",
    )
    oc = obs.add_argument_group("run control")
    oc.add_argument(
        "--workers",
        type=int,
        default=1,
        metavar="N",
        help="concurrent workers for the preview and epubveri census (default 1); "
        "the epubcheck census is parallel inside its own JVM",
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
    _add_oracle_option(obs)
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
        "files: corruption sweep, validation, content battery, monolithic, "
        "watermark detection, repairability. Read-only without --apply-lossy. "
        "Exit codes: 0 clean, 2 trouble (including accepted repairs with "
        "remaining errors, flagged, rejected, partial or unreadable books "
        "and processing errors), 1 invocation problem",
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
    _add_oracle_option(p1)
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
    _add_oracle_option(p3)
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
        "  bindery fast-sweep ~/MyLibrary --mode audit "
        "--out census.csv\n"
        "  bindery library ~/MyLibrary --audit census.csv --only fatals   # consume it\n"
        "  bindery fast-sweep ~/epubs --mode extract --summary\n"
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
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ModuleNotFoundError as e:
        # The VirInvictus stack (vir-tui, cquarry) is marker-gated to Python
        # 3.14+ since the v0.40.0 floor drop: a 3.12/3.13 install runs the
        # repair core and filesystem-only sweeps. Commands that use either
        # missing module report the requirement here.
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
