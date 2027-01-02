"""`bindery review` (#317): decide on repairs or plan rows in a terminal, then
build an edited copy, and install it only in a second, separate step.

The screen is only a way to fill in a plan. Decisions go into the same plan
files that `repair --plan`, `split`, and `restructure` read, and those commands
build the copy, so the terminal and the command line cannot disagree. Nothing
is accepted for the person: a row they did not accept is not applied.

The install builds the copy again from the saved plan, under the same gates,
and goes ahead only if the result is byte for byte the copy that was reviewed.

vir-tui draws the queue, so this needs Python 3.14; the rest of the module does
not import it.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import difflib
import io
import json
import re
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._archive import EpubArchive, file_sha256, file_sha256_and_size
from ._audit_book import Book, load_book
from ._checks import CheckResult, no_worse
from ._listings import printable
from ._repair_options import _REPAIRS
from ._reports import counts_record, file_record, plan_digest, review_record, write_json

CONTRACT_VERSION = 1
SESSION, PLAN, CANDIDATE = "review.json", "plan.json", "candidate.epub"
_SPECS = {spec.dest: spec for spec in _REPAIRS}
_MAX_TREE = 30
_MAX_FINDINGS = 30
_MAX_DIFF_LINES = 120
_MAX_DIFF_WIDTH = 400
_TEXT_SUFFIXES = (".xhtml", ".html", ".htm", ".opf", ".ncx", ".css", ".xml", ".svg")


class ReviewError(Exception):
    """The review cannot go on; the message is the whole explanation."""


@dataclass
class Row:
    """One decision. `place` is the plan row it approves, if there is a plan."""

    id: str
    label: str
    detail: str
    diff: tuple[str, str, str] | None = None
    place: dict[str, Any] | None = None


@dataclass
class Measured:
    """A validator's report on one file, in EPUBCheck's shape."""

    counts: CheckResult
    record: dict[str, Any]
    version: str


@dataclass
class Built:
    """The edited copy, and whether it passed."""

    status: str
    ready: bool
    reason: str
    candidate_sha256: str | None = None
    records: dict[str, Any] = field(default_factory=dict)


# --- measuring -----------------------------------------------------------


def measure(path: Path, oracle: str) -> Measured:
    from ._deltas import epubveri_messages
    from ._doctor import _probe_version
    from ._oracle_launcher import probe_epubveri
    from .validate import (
        OracleFailure,
        OracleTimeout,
        epubcheck_record,
        run_epubveri_report,
    )

    try:
        if oracle == "epubcheck":
            counts, record = epubcheck_record(path)
            version = _probe_version(["epubcheck", "--version"], timeout=60)
            return Measured(counts, record, version or "")
        probed = probe_epubveri()
        if probed is None:
            raise ReviewError("a supported epubveri was not found")
        report = run_epubveri_report(path, binary=probed[0], report_failure=True)
    except (OracleFailure, OracleTimeout) as e:
        raise ReviewError(str(e)) from e
    assert report is not None  # report_failure raises instead
    counts, entry = report
    messages = epubveri_messages(entry.get("items") or [])
    return Measured(counts, {"messages": messages}, probed[1])


# --- what the person sees ------------------------------------------------


def overview(path: Path, book: Book, measured: Measured, draft: dict) -> str:
    """The book, its contents, and what the validator found."""
    from ._capabilities import classify_profile
    from ._graph import table_entries

    profile = classify_profile(book)
    lines = [
        path.name,
        f"  profile: {profile['profile']}",
        *(f"  hold: {hold}" for hold in profile["holds"]),
        f"  reading order: {len(book.spine)} document(s)",
    ]
    for kind in ("nav", "ncx"):
        table = table_entries(book, kind)
        if table and table[1]:
            entries = table[1]
            lines.append(f"  table of contents: {len(entries)} entries")
            lines += [
                f"    {'  ' * (level - 1)}{label}"
                for label, _target, level in entries[:_MAX_TREE]
            ]
            if len(entries) > _MAX_TREE:
                lines.append(f"    and {len(entries) - _MAX_TREE} more")
            break
    counts = measured.counts
    lines.append(
        f"  validator: {counts.fatals} fatal, {counts.errors} error(s), "
        f"{counts.warnings} warning(s)"
    )
    findings = draft["findings"]
    for row in findings[:_MAX_FINDINGS]:
        repairs = row["repairs"]
        help_ = f"{repairs} repair(s)" if repairs else "no repair, needs manual work"
        lines.append(f"    {row['code']} x{row['occurrences']} [{help_}]")
        lines.append(f"      {row['message']}")
    if len(findings) > _MAX_FINDINGS:
        lines.append(f"    and {len(findings) - _MAX_FINDINGS} more codes")
    for row in draft["held"]:
        lines.append(f"  not offered for this book: {_flag(row['flag'])}")
    return "\n".join(lines)


def _flag(dest: str) -> str:
    return "--" + dest.replace("_", "-")


def repair_rows(source: Path, draft: dict, work: Path) -> tuple[list[Row], int]:
    """One row for each repair that fits a finding and changes this book, and
    how many others fit a finding but would change nothing."""
    rows: list[Row] = []
    idle = 0
    suggested = {row["flag"] for row in draft["selected"]}
    messages = {row["code"]: row for row in draft["findings"]}
    base = work / "base.epub"
    _try_repair(source, base, None)
    for entry in [*draft["selected"], *draft["candidates"]]:
        dest = entry["flag"]
        spec = _SPECS[dest]
        marks = ["suggested"] if dest in suggested else ["one of several"]
        if spec.lossy:
            marks = ["removes content"]
        lines = [spec.reference, "", "Clears:"]
        for code in entry["codes"]:
            found = messages[code]
            lines.append(f"  {code} x{found['occurrences']}: {found['message']}")
        trial = work / "trial.epub"
        problem = _try_repair(source, trial, spec.flag_field or dest)
        diff, changed = None, []
        if not problem and base.is_file():
            diff, changed = _difference(base, trial)
        trial.unlink(missing_ok=True)
        if problem:
            lines += ["", f"The preview failed: {problem}"]
        elif not changed:
            idle += 1
            continue
        else:
            lines += ["", f"Changes {len(changed)} file(s):"]
            lines += [f"  {name}" for name in changed[:20]]
        label = f"{_flag(dest)}  [{', '.join(marks)}]  {spec.summary}"
        rows.append(Row(dest, label, "\n".join(lines), diff))
    return rows, idle


def _try_repair(source: Path, target: Path, flag: str | None) -> str:
    """Repair a scratch copy with one flag. Returns what went wrong, if anything."""
    from .epub import RepairFlags, repair_epub

    flags = RepairFlags(**({flag: True} if flag else {}))
    try:
        repair_epub(source, target, flags)
    except Exception as e:
        target.unlink(missing_ok=True)
        return f"{type(e).__name__}: {e}"
    return ""


def _difference(a: Path, b: Path) -> tuple[tuple[str, str, str] | None, list[str]]:
    """The first changed text file as (old, new, name), and every changed file."""
    shown, changed = None, []
    with EpubArchive(a, cache_bytes=0) as old, EpubArchive(b, cache_bytes=0) as new:
        before, after = dict.fromkeys(old.namelist()), dict.fromkeys(new.namelist())
        for name in {**before, **after}:
            sides = [
                z.read(name) if name in names else b""
                for z, names in ((old, before), (new, after))
            ]
            if sides[0] == sides[1]:
                continue
            changed.append(name)
            if shown is None and name.lower().endswith(_TEXT_SUFFIXES):
                texts = [side.decode("utf-8", "replace") for side in sides]
                shown = (*_changed_lines(*texts), name)
    return shown, changed


def _changed_lines(old: str, new: str) -> tuple[str, str]:
    """Both texts cut down to the changed lines. Books often put a chapter on
    one line, so each tag starts a line here."""
    a, b = (re.sub(r">\s*<", ">\n<", text).splitlines() for text in (old, new))
    left: list[str] = []
    right: list[str] = []
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=len(a) > 5000)
    for group in matcher.get_grouped_opcodes(1):
        left += a[group[0][1] : group[-1][2]]
        right += b[group[0][3] : group[-1][4]]
        if max(len(left), len(right)) > _MAX_DIFF_LINES:
            break
    return (
        "\n".join(line[:_MAX_DIFF_WIDTH] for line in left[:_MAX_DIFF_LINES]),
        "\n".join(line[:_MAX_DIFF_WIDTH] for line in right[:_MAX_DIFF_LINES]),
    )


def plan_rows(plan: dict[str, Any], book: Book) -> list[Row]:
    """One row for each change that the plan asks a person to approve."""
    rows: list[Row] = []

    def add(label: str, place: dict[str, Any], *details: str) -> None:
        note = str(place.get("note") or "")
        detail = "\n".join([*details, *([f"Note: {note}"] if note else [])])
        rows.append(Row(f"r{len(rows) + 1}", label, detail, place=place))

    if plan.get("kind", "split") == "split":
        for split in plan["splits"]:
            doc = split["doc"]
            if split.get("decision", "split") != "split":
                add(f"Leave {doc} whole ({split['decision']})", split)
            for cut in split.get("boundaries") or []:
                text = book.docs.get(doc, "")
                offset = cut.get("offset")
                where = ""
                if type(offset) is int and 0 <= offset <= len(text):
                    where = (
                        text[max(0, offset - 300) : offset]
                        + "\n\n======== cut here ========\n\n"
                        + text[offset : offset + 300]
                    )
                title = cut.get("title") or cut.get("context") or ""
                kind = f" ({cut['kind']})" if cut.get("kind") else ""
                add(f"Cut {doc} at {offset}: {title}{kind}", cut, where)
        return rows
    for index, row in enumerate(plan["spine"], 1):
        if row.get("change") or row.get("merge"):
            joined = row.get("merge") or []
            what = row.get("change") or "join"
            heads = [f"Joins: {', '.join(map(str, joined))}"] if joined else []
            text = book.visible_texts()
            if row["path"] in book.spine:
                heads.append(text[book.spine.index(row["path"])][:600])
            add(f"{what} at place {index}: {row['path']}", row, *heads)
    contents = plan.get("contents") or {}
    for row in contents.get("entries") or []:
        if row.get("change"):
            where = f"{row.get('label')} -> {row.get('target')}"
            add(f"{row['change']} contents entry: {where}", row)
    for row in plan.get("mappings") or []:
        if str(row.get("to") or "").strip():
            add(f"{row['where']} reference: {row['from']} -> {row['to']}", row)
    return rows


# --- from decisions to a plan --------------------------------------------


def decided_repair_plan(
    source: Path, draft: dict, accepted: list[str], oracle: str, version: str, who: str
) -> dict[str, Any]:
    from ._deltas import export_plan

    codes = {
        row["flag"]: " ".join(row["codes"])
        for row in [*draft["selected"], *draft["candidates"]]
    }
    return export_plan(
        source_path=source,
        oracle=oracle,
        oracle_version=version,
        flags={dest: True for dest in accepted},
        expected_codes={dest: codes[dest] for dest in accepted},
        consent={dest: who for dest in accepted},
    )


def decide_plan(plan: dict, rows: list[Row], accepted: set[str], who: str) -> None:
    """Write the decisions into the plan. A cut that was not accepted leaves the
    plan. A structure plan is one new order, so it needs every row."""
    split = plan.get("kind", "split") == "split"
    left_out = [row for row in rows if row.id not in accepted]
    if left_out and not split:
        raise ReviewError(
            f"{len(left_out)} change(s) were not accepted. A structure plan "
            "describes one new order, so edit the plan to leave a change out"
        )
    for row in rows:
        assert row.place is not None
        yes = row.id in accepted
        row.place["approved"] = yes
        row.place["approver"] = who if yes else ""
    plan["reviewer"] = who
    if split:
        for entry in plan["splits"]:
            entry["boundaries"] = [
                cut for cut in entry.get("boundaries") or [] if cut["approved"] is True
            ]
        plan["splits"] = [
            entry
            for entry in plan["splits"]
            if entry["boundaries"] or entry.get("approved") is True
        ]


# --- building ------------------------------------------------------------


def build(
    source: Path,
    kind: str,
    plan_path: Path,
    folder: Path,
    oracle: str,
    before: Measured,
) -> Built:
    """Run the real command on the saved plan, then check what it wrote."""
    from ._deltas import finding_delta
    from ._verify import VerifyRefused, compare_books
    from .cli import build_parser

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    candidate, receipt = folder / CANDIDATE, folder / "build.json"
    saved = ["--json", str(receipt)]
    flags = sorted(name for name, on in (plan.get("flags") or {}).items() if on)
    if kind == "repair":
        argv = ["repair", str(source), str(candidate), "--plan", str(plan_path)]
        argv += ["--oracle", oracle, *map(_flag, flags), *saved]
    else:
        command = "split" if kind == "split" else "restructure"
        argv = [command, "--plan", str(plan_path), str(source)]
        argv += ["--output", str(candidate), *saved]
    args = build_parser().parse_args(argv)
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        code = args.func(args)
    message = " ".join(said.getvalue().split())
    status = "written"
    if kind == "repair" and receipt.is_file():
        status = json.loads(receipt.read_text(encoding="utf-8"))["status"]
    if code or not candidate.is_file():
        return Built(status if status != "written" else "refused", False, message)
    digest = file_sha256(candidate)
    after = measure(candidate, oracle)
    try:
        proof = compare_books(source, candidate)
    except VerifyRefused as e:
        return Built(status, False, str(e), digest)
    records = {
        "after.json": after.record,
        "deltas.json": finding_delta(before.record, after.record),
        "verify.json": proof,
    }
    lossy = [name for name in flags if _SPECS[name].lossy]
    reason = ""
    if after.counts.fatals:
        reason = "the copy still has fatal errors, so it needs manual work"
    elif not no_worse(before.counts, after.counts):
        reason = "the copy has more errors than the original"
    elif proof["verdict"] == "loss" and not lossy:
        reason = "the copy lost content; see verify.json"
    summary = {
        "status": status,
        "before": counts_record(before.counts),
        "after": counts_record(after.counts),
        "content": proof["verdict"],
    }
    return Built(status, not reason, reason, digest, records | {"summary": summary})


def result_lines(built: Built, accepted: list[str]) -> list[str]:
    """The checks on the copy, with what each accepted repair cleared."""
    if "summary" not in built.records:
        return [f"No copy to install: {built.reason}"]
    summary = built.records["summary"]
    lines = ["The edited copy:"]
    for side in ("before", "after"):
        counts = summary[side]
        lines.append(
            f"  {side}: {counts['fatals']} fatal, {counts['errors']} error(s), "
            f"{counts['warnings']} warning(s)"
        )
    lines.append(f"  content check: {summary['content']}")
    rows = {row["code"]: row for row in built.records["deltas.json"]["rows"]}
    for dest in accepted:
        if dest in _SPECS:
            codes = [
                f"{code} {rows[code]['status'].lower()}"
                for code in _SPECS[dest].codes
                if code in rows
            ]
            lines.append(f"  {_flag(dest)}: {', '.join(codes) or 'no code changed'}")
    lines += [
        f"  new: {code}"
        for code, row in rows.items()
        if row["status"].startswith("NEW")
    ]
    lines.append("  ready to install" if built.ready else f"  on hold: {built.reason}")
    return lines


# --- the two steps -------------------------------------------------------


def _ask(question: str) -> str:
    try:
        return input(question).strip()
    except EOFError:
        return ""


def _library_root(path: Path) -> Path | None:
    parents = path.resolve().parents
    return next((p for p in parents if (p / "metadata.db").is_file()), None)


def _say(text: str) -> None:
    print(printable(text))


def review(args: argparse.Namespace, source: Path, folder: Path, oracle: str) -> int:
    """The first step: decide, save the plan, and build the edited copy."""
    from vir_tui import DiffView, ReviewItem, review_queue

    from ._deltas import draft_repair_plan, read_validator_report
    from ._graph import manifest_items
    from ._protection import require_repairable

    sha, size = file_sha256_and_size(source)
    book = load_book(source)
    with EpubArchive(source, cache_bytes=0) as archive:
        items = manifest_items(book.opf, book.opf_path)
        require_repairable(archive, {i.path: i.media_type.lower() for i in items})
    plan, kind = None, "repair"
    if args.plan:
        plan = _load_plan(Path(args.plan).expanduser(), sha)
        kind = "structure" if plan.get("kind", "split") != "split" else "split"
    print("Measuring the book and trying each repair...", file=sys.stderr)
    before = measure(source, oracle)
    report = read_validator_report(
        {**before.record, "checker": {"checkerVersion": before.version or "unknown"}}
    )
    draft = draft_repair_plan(book, source_path=source, report=report)["draft"]
    _say(overview(source, book, before, draft))
    if plan is None:
        with tempfile.TemporaryDirectory(prefix="bindery-review-") as scratch:
            rows, idle = repair_rows(source, draft, Path(scratch))
        if idle:
            _say(f"  left out: {idle} repair(s) that change nothing in this book")
    else:
        rows = plan_rows(plan, book)
    if not rows:
        _say("There is nothing to decide.")
        return 0
    if _ask(f"\n{len(rows)} to review. Press Enter to start, or q to stop: ") != "":
        print("Stopped. Nothing was written.")
        return 0
    results = review_queue(
        f"Review {source.name}",
        [
            ReviewItem(
                row.id, row.label, row.detail, DiffView(*row.diff) if row.diff else None
            )
            for row in rows
        ],
    )
    if results is None:
        print("Cancelled. Nothing was written.")
        return 0
    decisions = {result.id: result.decision.value for result in results}
    accepted = [row.id for row in rows if decisions[row.id] == "accept"]
    if not accepted:
        print("Nothing was accepted. Nothing was written.")
        return 0
    if file_sha256(source) != sha:
        raise ReviewError("the book changed while you reviewed it; nothing was written")
    if plan is None:
        plan = decided_repair_plan(
            source, draft, accepted, oracle, before.version, args.reviewer
        )
    else:
        decide_plan(plan, rows, set(accepted), args.reviewer)
    folder.mkdir(parents=True, exist_ok=True)
    write_json(folder / PLAN, plan)
    write_json(folder / "before.json", before.record)
    print("Building the edited copy...", file=sys.stderr)
    built = build(source, kind, folder / PLAN, folder, oracle, before)
    for name, record in built.records.items():
        if name.endswith(".json"):
            write_json(folder / name, record)
    session = review_record(
        contract_version=CONTRACT_VERSION,
        kind=kind,
        reviewer=args.reviewer,
        oracle=oracle,
        source=file_record(source, sha, size),
        decisions=[
            {"id": row.id, "label": row.label, "decision": decisions[row.id]}
            for row in rows
        ],
        plan_sha256=plan_digest(plan),
        candidate_sha256=built.candidate_sha256,
        ready=built.ready,
        reason=built.reason,
        checks=built.records.get("summary"),
    )
    write_json(folder / SESSION, session)
    _say("\n".join(result_lines(built, accepted)))
    _say(f"Saved in {folder}. The original book is unchanged.")
    if built.ready:
        _say(
            "To install the copy, run this command again with --install and "
            "--backup DIR."
        )
        return 0
    return 1


def _load_plan(path: Path, sha: str) -> dict[str, Any]:
    from ._splitplan import PlanError, load_plan

    try:
        plan = copy.deepcopy(load_plan(path))
    except PlanError as e:
        raise ReviewError(str(e)) from e
    if plan.get("source_sha256") != sha:
        raise ReviewError("the plan was made for another version of this book")
    rows = plan.get("spine" if plan.get("kind", "split") != "split" else "splits")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ReviewError("the plan has no rows to review")
    return plan


def install(source: Path, folder: Path, backup: Path) -> int:
    """The second step: build again, compare, ask, back up, and replace."""
    from .library import atomic_replace, make_backup

    session = _load_session(folder)
    sha = session["source"]["sha256"]
    if file_sha256(source) != sha:
        raise ReviewError("the book is not the version that was reviewed")
    plan = json.loads((folder / PLAN).read_text(encoding="utf-8"))
    if plan_digest(plan) != session["plan_sha256"]:
        raise ReviewError("the plan changed after the review")
    if session["ready"] is not True:
        raise ReviewError(f"the copy did not pass its checks: {session['reason']}")
    root = _library_root(source)
    if root is not None and backup.resolve().is_relative_to(root):
        raise ReviewError("--backup must be outside the Calibre library")
    print("Building and checking the copy again...", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="bindery-review-") as scratch:
        work = Path(scratch)
        before = measure(source, session["oracle"])
        built = build(
            source, session["kind"], folder / PLAN, work, session["oracle"], before
        )
        if not built.ready:
            raise ReviewError(f"the copy does not pass now: {built.reason}")
        wanted = session["candidate_sha256"]
        if (
            built.candidate_sha256 != wanted
            or file_sha256(folder / CANDIDATE) != wanted
        ):
            raise ReviewError("the copy is not the one that was reviewed")
        flags = [name for name, on in (plan.get("flags") or {}).items() if on]
        _say("\n".join(result_lines(built, flags)))
        _say(f"This replaces {source}\nand keeps the original in {backup}.")
        if _ask("Type INSTALL to replace the book: ") != "INSTALL":
            print("Not installed. Nothing was changed.")
            return 0
        saved = make_backup(source, backup, expected_digest=sha)
        atomic_replace(
            source, work / CANDIDATE, expected_target=sha, expected_source=wanted
        )
    _say(f"Installed. The original is {saved}")
    return 0


def _load_session(folder: Path) -> dict[str, Any]:
    try:
        session = json.loads((folder / SESSION).read_text(encoding="utf-8"))
        known = session["contract_version"] == CONTRACT_VERSION
        types: list[tuple[str, Callable[[Any], bool]]] = [
            ("source", lambda v: isinstance(v["sha256"], str)),
            ("kind", lambda v: v in ("repair", "split", "structure")),
            ("oracle", lambda v: v in ("epubcheck", "epubveri")),
            ("plan_sha256", lambda v: isinstance(v, str)),
            ("ready", lambda v: isinstance(v, bool)),
            ("reason", lambda v: isinstance(v, str)),
        ]
        good = all(check(session[name]) for name, check in types)
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ReviewError(f"{folder} holds no review that can be used") from e
    if not (known and good):
        raise ReviewError(f"{folder} holds a review from another version of Bindery")
    return session


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def run_review(args: argparse.Namespace) -> int:
    from ._config import configured_oracle
    from ._protection import ProtectedBook

    # Absolute, because a name that starts with a dash would read as an option.
    source = Path(args.path).expanduser().absolute()
    folder = Path(args.work).expanduser().absolute()
    problem = ""
    if args.id is not None:
        source, problem = _by_id(source, args.id)
    if problem:
        pass
    elif not source.is_file():
        problem = f"{source} is not a file."
    elif source.is_symlink() and args.install:
        problem = f"{source} is a link; name the book itself."
    elif not args.install and not args.reviewer.strip():
        problem = "--reviewer must name who decides."
    elif args.install and not args.backup:
        problem = "--install needs --backup DIR for the original."
    elif args.install and args.plan:
        problem = "--install uses the reviewed plan; drop --plan."
    elif not args.install and args.backup:
        problem = "--backup belongs to --install."
    elif not args.install and _library_root(folder / SESSION) is not None:
        problem = "--work must be outside the Calibre library."
    elif (
        not args.install
        and folder.exists()
        and (not folder.is_dir() or any(folder.iterdir()))
    ):
        problem = f"--work {folder} must be a new or empty folder."
    elif not interactive():
        problem = "review needs a terminal, because a person has to decide."
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    try:
        if args.install:
            return install(source, folder, Path(args.backup).expanduser())
        return review(args, source, folder, args.oracle or configured_oracle())
    except (ReviewError, ProtectedBook) as e:
        print(f"error: {printable(' '.join(str(e).split()))}", file=sys.stderr)
    except Exception as e:
        reason = printable(" ".join(str(e).split()))
        print(f"error: cannot go on: {type(e).__name__}: {reason}", file=sys.stderr)
    return 1


def _by_id(root: Path, book_id: int) -> tuple[Path, str]:
    """The EPUB of one Calibre book, as the catalog has it."""
    from cquarry.db import CalibreDB

    catalog = root / "metadata.db"
    if not catalog.is_file():
        return root, f"{root} is not a Calibre library."
    try:
        db = CalibreDB(str(catalog))
        try:
            return Path(db.get_format_path(book_id, "EPUB", verify=True)), ""
        finally:
            db.close()
    except Exception as e:
        return root, f"book {book_id}: {e}"
