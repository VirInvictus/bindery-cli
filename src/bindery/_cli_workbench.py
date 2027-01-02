"""The single-book review verbs: what each one loads, prints, and exits with.

Runs without the optional packages, so it imports neither `vir-tui` nor `cquarry`."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import zipfile
import zlib
from collections import Counter
from pathlib import Path

from . import __version__
from ._archive import file_sha256_and_size
from ._audit_book import Book, load_book
from ._graph import build_graph
from ._listings import printable
from ._repair_options import _REPAIRS
from ._reports import (
    file_record,
    plan_digest,
    refuse_destination,
    review_record,
    write_json_report,
)
from .library import iter_epubs

_MAX_CONSOLE_HEADINGS = 20
_MAX_CONSOLE_BLOCKS = 40
_MAX_CONSOLE_PATTERNS = 12


def _write_workbench_json(destination: str, payload: object) -> bool:
    """`write_json_report` for the verbs that create the report directory."""
    parent = Path(destination).expanduser().parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"error: cannot write --json {destination}: {exc.strerror or exc}",
            file=sys.stderr,
        )
        return False
    return write_json_report(destination, payload)


def _open_book(path: Path, action: str) -> tuple[Book, str, int] | None:
    """The loaded book with its sha256 and size, or None after one stderr line.

    Hashing and loading fail together here: a file the user cannot read fails
    at the first open, before the loader's own handling starts."""
    try:
        sha, size = file_sha256_and_size(path)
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
        if refuse_destination("--json", args.json, inputs, create_parent=True):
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
        envelope = review_record(source=file_record(path, sha, size), grade=result)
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
    envelope = review_record(source=file_record(path, sha, size), graph=graph)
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
        source = file_record(path, sha, size)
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
    print(f"sample books: {len(shipped)} of {len(doc['fixtures'])} built")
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


def run_render(args: argparse.Namespace) -> int:
    """The optional rendering comparison (#321)."""
    from bindery._render import KINDS, compare_rendering

    source = Path(args.source).expanduser()
    candidate = Path(args.candidate).expanduser()
    for label, path in (("source", source), ("candidate", candidate)):
        if not path.is_file():
            print(f"error: {label} {path} is not a file.", file=sys.stderr)
            return 2
    expect = {k.strip() for each in args.expect for k in each.split(",")} - {""}
    size = re.fullmatch(r"(\d{2,4})x(\d{2,4})", args.viewport)
    shots = Path(args.screenshots).expanduser() if args.screenshots else None
    problem = ""
    if unknown := sorted(expect - set(KINDS)):
        problem = (
            f"--expect does not know {', '.join(unknown)}. Kinds: {', '.join(KINDS)}"
        )
    elif size is None:
        problem = "--viewport must look like 800x1200"
    elif args.max_documents < 1:
        problem = "--max-documents must be at least 1"
    elif shots and shots.exists() and (not shots.is_dir() or any(shots.iterdir())):
        problem = f"--screenshots {shots} is not an empty folder"
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    books = [("the source EPUB", source), ("the candidate EPUB", candidate)]
    if args.json and refuse_destination("--json", args.json, books, create_parent=True):
        return 2
    try:
        records = {
            label: file_record(path, *file_sha256_and_size(path))
            for label, path in (("source", source), ("candidate", candidate))
        }
        result = compare_rendering(
            source,
            candidate,
            browser_path=args.browser,
            viewport=(int(size[1]), int(size[2])),
            expect=frozenset(expect),
            max_documents=args.max_documents,
            screenshots=shots,
        )
    except Exception as e:
        reason = " ".join(str(e).split())
        print(f"error: cannot compare: {type(e).__name__}: {reason}", file=sys.stderr)
        return 1
    envelope = review_record(**records, result=result)
    if args.json and not _write_workbench_json(args.json, envelope):
        return 1
    if result["status"] == "skipped":
        print(f"skipped: {result['reason']}. Nothing was compared.", file=sys.stderr)
        return 3
    print(printable("\n".join(_render_lines(result))))
    return int(args.strict and result["verdict"] not in ("same", "expected"))


def _render_lines(result: dict) -> list[str]:
    documents, passages = result["documents"], result["passages"]
    environment = result["environment"]
    width, height = environment["viewport"]
    lines = [
        f"verdict: {result['verdict']}  ({environment['browser']}, {width}x{height})",
        f"documents: {documents['unchanged']} unchanged, "
        f"{documents['source_rendered']} rendered before, "
        f"{documents['candidate_rendered']} after",
        f"passages compared: {passages['compared']} of {passages['source']} before, "
        f"{passages['candidate']} after",
    ]
    changes = result["summary"]["records"]
    for row in changes[:_MAX_CONSOLE_BLOCKS]:
        what = (
            f"{row['kind']}: {row['before'] or '(none)'} -> {row['after'] or '(none)'}"
        )
        expected = " (expected)" if row["expected"] else ""
        lines.append(f"  {row['count']} x {what[:200]}{expected}")
        if first := row.get("first"):
            lines.append(f"      first at {first['document']}: {first['text']}")
    if len(changes) > _MAX_CONSOLE_BLOCKS:
        lines.append(f"  {len(changes) - _MAX_CONSOLE_BLOCKS} more with --json")
    for side, name in (("source", "before"), ("candidate", "after")):
        if count := passages[f"only_in_{side}"]["count"]:
            lines.append(f"not compared: {count} passage(s) found only {name}")
        if left := documents[f"{side}_not_rendered"]:
            lines.append(f"not rendered {name}: {', '.join(left[:5])} ({len(left)})")
    lines += [f"note: {note}" for note in result["coverage"]]
    return lines


def run_listings(args: argparse.Namespace) -> int:
    """The code-listing and companion-file inventory (#322). Read-only."""
    from bindery._listings import inventory, listing_text

    path = Path(args.path).expanduser()
    if not path.is_file():
        print(f"error: {path} is not a file.", file=sys.stderr)
        return 2
    if args.json and refuse_destination(
        "--json", args.json, [("the EPUB", path)], create_parent=True
    ):
        return 2
    opened = _open_book(path, "list")
    if opened is None:
        return 1
    book, sha, size = opened
    if args.show:
        found = listing_text(path, book, args.show.upper())
        if found is None:
            print(f"error: no listing has the id {args.show!r}", file=sys.stderr)
            return 2
        text, cut = found
        print(printable(text))
        if cut:
            print("(cut short)", file=sys.stderr)
        if not args.json:
            return 0
    result = inventory(path, book)
    envelope = review_record(source=file_record(path, sha, size), result=result)
    if args.json and not _write_workbench_json(args.json, envelope):
        return 1
    if not args.show:
        print(printable("\n".join(_listing_lines(result))))
    return 0


def _listing_lines(result: dict) -> list[str]:
    listings, inline = result["listings"], result["inline"]
    kinds = Counter(
        row["kind"] + (" (uncertain)" if row["uncertain"] else "")
        for row in listings["records"]
    )
    lines = [
        f"{listings['count']} listing(s)"
        + (
            f": {', '.join(f'{n} {k}' for k, n in kinds.most_common())}"
            if kinds
            else ""
        )
        + f"; {inline['count']} piece(s) of inline code"
    ]
    for row in listings["records"][:_MAX_CONSOLE_BLOCKS]:
        facts = [row["kind"] + (" (uncertain)" if row["uncertain"] else "")]
        facts += [row[key] for key in ("language", "filename") if row[key]]
        if "lines" in row:
            facts.append(f"{row['lines']} line(s)")
            if row["same_text_as"]:
                facts.append(f"same text as {row['same_text_as']}")
        lines.append(
            f"  {row['id']:<5} {row['member']}:{row['offset']}  {', '.join(facts)}"
        )
        if label := row["caption"] or row["heading"]:
            lines.append(f"        {label}")
        if row["notes"]:
            lines.append(f"        note: {'; '.join(row['notes'])}")
    if listings["count"] > _MAX_CONSOLE_BLOCKS:
        lines.append(f"  {listings['count'] - _MAX_CONSOLE_BLOCKS} more with --json")
    for row in result["companions"]["records"][:_MAX_CONSOLE_BLOCKS]:
        used = "linked" if row["linked_from"] else "not linked"
        lines.append(f"  file  {row['path']}  {row['bytes']} bytes, {used}")
    links = result["links"]
    for row in links["records"][:_MAX_CONSOLE_BLOCKS]:
        lines.append(f"  link  {row['target']}  {row['status']}, {row['reason']}")
    for section, name in ((result["companions"], "files"), (links, "links")):
        if section["count"] > _MAX_CONSOLE_BLOCKS:
            lines.append(f"  {section['count'] - _MAX_CONSOLE_BLOCKS} more {name}")
    coverage = result["coverage"]
    unread = [*coverage["unreadable"], *coverage["partly_read"]]
    unread += coverage["stylesheets_unread"]
    if unread:
        lines.append(f"not read completely: {', '.join(unread[:10])}")
    if coverage["monospace_spans"]:
        lines.append(
            f"{coverage['monospace_spans']} more piece(s) of text only look like code"
        )
    return lines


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
    if args.json and refuse_destination(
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
    envelope = review_record(source=file_record(path, sha, size), result=result)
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

    if args.json and refuse_destination(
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


def _draft_repair_plan(args: argparse.Namespace, source: Path) -> int:
    """`repair-plan --from-validator` (#383): draft from a report, approve nothing."""
    from bindery._deltas import draft_repair_plan, read_validator_report
    from bindery._quality import load_validator_record

    stated = [
        f"--{dest.replace('_', '-')}"
        for dest in ("flags", "expected", "consent", "oracle", "oracle_version")
        if getattr(args, dest)
    ]
    if stated:
        print(
            f"error: --from-validator takes the repairs and the validator from the "
            f"report; drop {', '.join(stated)}",
            file=sys.stderr,
        )
        return 2
    report_path = Path(args.from_validator).expanduser()
    if refuse_destination(
        "--json",
        args.json,
        [("the source EPUB", source), ("the validator report", report_path)],
        create_parent=True,
    ):
        return 2
    try:
        report = read_validator_report(load_validator_record(str(report_path)))
    except (OSError, ValueError) as e:
        print(f"error: cannot use the validator report: {e}", file=sys.stderr)
        return 2
    opened = _open_book(source, "draft a plan for")
    if opened is None:
        return 1
    try:
        plan = draft_repair_plan(opened[0], source_path=source, report=report)
    except OSError as e:
        print(f"error: cannot read {source.name}: {e}", file=sys.stderr)
        return 1
    if not _write_workbench_json(args.json, plan):
        return 1
    if report.file and report.file != source.name:
        print(
            f"warning: the report measured {report.file}, not {source.name}; check "
            "that it describes the same file",
            file=sys.stderr,
        )
    draft = plan["draft"]
    print(
        f"draft written: {args.json}, from {len(report.findings)} code(s) in the "
        f"{report.oracle} {report.oracle_version} report. Nothing is approved yet."
    )
    for row in draft["findings"]:
        manual = "" if row["repairs"] else " [no opt-in repair clears this]"
        print(
            f"  {row['code']} ({row['severity']}, {row['occurrences']}){manual}: "
            f"{row['message']}"
        )
    for name, title in (
        ("selected", "selected, because no other repair clears the code"),
        ("candidates", "candidates, for you to choose from"),
        ("held", "held back by this book's profile"),
    ):
        if draft[name]:
            print(f"{title}:")
        for row in draft[name]:
            lossy = " [lossy]" if row["lossy"] else ""
            print(
                f"  {row['flag']} ({', '.join(row['codes'])}){lossy}: {row['summary']}"
            )
    if draft["held"]:
        print(f"  reason: {'; '.join(draft['profile_holds'])}")
    if draft["selected"] or draft["candidates"]:
        print(
            "next: run `bindery repair-plan` again with the --flags you accept and a "
            f"name for each in --consent, plus --oracle {report.oracle} "
            f"--oracle-version {report.oracle_version}"
        )
    return 0


def run_repair_plan(args: argparse.Namespace) -> int:
    """Export a reviewed repair plan (#315): bytes, oracle, flags,
    expectations, and named consent. With --from-validator, draft one."""
    from bindery._deltas import export_plan

    source = Path(args.path).expanduser()
    if not source.is_file():
        print(f"error: {source} is not a file.", file=sys.stderr)
        return 2
    if args.from_validator is not None:
        return _draft_repair_plan(args, source)
    missing = [
        f"--{dest.replace('_', '-')}"
        for dest in ("flags", "consent", "oracle_version")
        if getattr(args, dest) is None
    ]
    if missing:
        print(
            f"error: repair-plan needs {', '.join(missing)}, or --from-validator "
            "REPORT to draft a plan",
            file=sys.stderr,
        )
        return 2
    oracle = args.oracle or "epubcheck"
    if refuse_destination(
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
            oracle=oracle,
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
        f"({plan['source_sha256'][:12]}...), oracle {oracle} "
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
    if refuse_destination(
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
            blocks=args.blocks,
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
    if args.blocks:
        _print_blocks(path, plan["evidence"])
    return 0


def _print_blocks(path: Path, evidence: dict) -> None:
    """What a person needs to choose cuts; the plan file has every block."""
    with zipfile.ZipFile(path) as archive:
        entry = archive.getinfo(evidence["doc"])
    print(
        f"{evidence['doc']}: {entry.file_size} bytes ({entry.compress_size} "
        f"compressed), {evidence['visible_chars']} characters of text, "
        f"{len(evidence['headings'])} heading(s), {evidence['contents_entries']} "
        "contents entries"
    )
    print("elements:")
    for row in evidence["patterns"][:_MAX_CONSOLE_PATTERNS]:
        print(f"  {row['count']:>6}  {row['element']}")
    facts = (
        ("contents_entries", "contents entry"),
        ("links_here", "linked"),
        ("page_break", "page break"),
        ("no_words", "no words"),
        ("images", "image"),
        ("tables", "table"),
    )
    marked = [
        (row, [name for key, name in facts if key in row])
        for row in evidence["blocks"]
        if row["can_cut"]
    ]
    shown = [(row, names) for row, names in marked if names]
    print(f"{len(marked)} place(s) can be cut; {len(shown)} have more to say:")
    for row, names in shown[:_MAX_CONSOLE_BLOCKS]:
        print(f"  {row['offset']:>9}  {row['element']}  {', '.join(names)}")
        if row["text"]:
            print(f"             {row['text']}")
    if len(shown) > _MAX_CONSOLE_BLOCKS:
        print(f"  {len(shown) - _MAX_CONSOLE_BLOCKS} more in the plan file")


def run_plan_structure(args: argparse.Namespace) -> int:
    """The reading order as an unchanged plan, with what the book says about
    each document it leaves out (#316)."""
    from bindery._splitplan import PlanError
    from bindery._structure import draft_structure_plan

    path = Path(args.path).expanduser()
    if not path.is_file():
        print(f"error: {path} is not a file.", file=sys.stderr)
        return 2
    if refuse_destination(
        "--json", args.json, [("the source EPUB", path)], create_parent=True
    ):
        return 2
    opened = _open_book(path, "plan")
    if opened is None:
        return 1
    book, sha, _size = opened
    try:
        plan = draft_structure_plan(book, reviewer=args.reviewer)
    except PlanError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    plan["source_sha256"] = sha
    if not _write_workbench_json(args.json, plan):
        return 1
    print(
        f"draft plan written: {args.json}, {len(plan['spine'])} document(s) in the "
        "reading order. Nothing is changed or approved yet."
    )
    for row in plan["unlisted"]:
        heading = f' "{row["heading"]}"' if row["heading"] else ""
        print(
            f"  not listed: {row['path']}{heading}, {row['visible_chars']} characters"
        )
        if row["contents_neighbours"]:
            before, after = row["contents_neighbours"]
            print(
                "    the table of contents lists it between "
                f"{before or 'the start'} and {after or 'the end'}"
            )
        if row["linked_from"]:
            print(f"    linked from {', '.join(row['linked_from'][:5])}")
        if row["same_text_as"]:
            print(f"    same text as {row['same_text_as']}")
        elif row["same_heading_as"]:
            print(f"    same heading as {row['same_heading_as']}")
    if plan["unlisted_truncated"]:
        print("  the book holds more unlisted documents than could be read")
    contents = plan["contents"]
    if not contents["readable"]:
        print("  the table of contents cannot be read, so it cannot be edited")
    else:
        print(f"table of contents: {len(contents['entries'])} entries")
    for row in contents["entries"]:
        if row.get("problem"):
            print(
                f"  broken entry: {row['label']} -> {row['target']}, {row['problem']}"
            )
    for row in contents["only_in_ncx"]:
        print(f"  only in the NCX: {row['label']} -> {row['target']}")
    headings = contents["headings_not_listed"]
    for row in headings[:_MAX_CONSOLE_HEADINGS]:
        where = row["target"] or "no id, so no entry can point to it"
        print(f'  heading without an entry: "{row["text"]}" ({where})')
    if len(headings) > _MAX_CONSOLE_HEADINGS:
        print(f"  {len(headings) - _MAX_CONSOLE_HEADINGS} more in the plan file")
    for row in plan["mappings"]:
        print(f"  broken {row['where']} reference: {row['from']}, {row['problem']}")
    return 0


def _check_structure(plan: dict, sha: str, book: Book) -> str:
    """The new reading order as text, for `plan check`."""
    from bindery._contents import describe_contents
    from bindery._structure import describe, validate_structure_plan

    review = validate_structure_plan(plan, source_sha256=sha, book=book)
    steps, edit = review.steps, review.contents
    changed = sum(bool(step.change or step.merge) for step in steps)
    changed += sum(bool(e.change) for e in [*(edit.entries or []), *edit.removed])
    changed += len(edit.mappings)
    lines = describe(steps, book.spine)
    lines += describe_contents(edit, book, [step.path for step in steps])
    return "\n".join(
        [f"valid: {changed} approved change(s), bound to {sha[:12]}...", *lines]
    )


def run_restructure(args: argparse.Namespace) -> int:
    """Write the candidate for an approved structure plan (#316). Never
    installs, and never touches the source."""
    from bindery._protection import ProtectedBook
    from bindery._splitplan import PlanError, load_plan
    from bindery._structure import restructure_book, validate_structure_plan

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
    inputs = [("the source EPUB", source), ("the structure plan", plan_path)]
    if refuse_destination("--output", output, inputs):
        return 2
    if args.json and refuse_destination(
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
    opened = _open_book(source, "restructure")
    if opened is None:
        return 1
    book, sha, _size = opened
    try:
        review = validate_structure_plan(plan, source_sha256=sha, book=book)
    except PlanError as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1
    try:
        result = restructure_book(source, review, output=output)
    except (ValueError, KeyError, ProtectedBook) as e:
        print(f"error: the book cannot be restructured: {e}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error) as e:
        print(f"error: cannot write the candidate: {e}", file=sys.stderr)
        return 1
    record = result.to_dict()
    receipt = review_record(
        source=file_record(source, sha),
        plan_sha256=plan_digest(plan),
        candidate=file_record(output, result.candidate_sha256),
        result=record,
    )
    if args.json and not _write_workbench_json(args.json, receipt):
        return 1
    changed = sum(
        bool(row["change"] or row["merged"]) for row in record["reading_order"]
    )
    print(
        f"candidate written: {output} ({changed} change(s) to the reading order, "
        f"{result.untouched_entries} entries copied unchanged)"
    )
    if record["contents"]["changed"]:
        rows = record["contents"]["entries"]
        kept = sum(row["change"] != "remove" for row in rows)
        edited = sum(bool(row["change"]) for row in rows)
        print(f"table of contents: {kept} entries, {edited} change(s)")
    if record["contents"]["mappings"]:
        print(f"references repaired: {len(record['contents']['mappings'])}")
    if record["positions_changed"]:
        print(
            f"{record['positions_changed']} document(s) changed position, so bookmarks "
            "and highlights in them may not carry over. `bindery verify --locations "
            "FILE` lists where each passage went."
        )
    if any(row["change"] == "restore" for row in record["reading_order"]):
        if not record["contents"]["changed"]:
            print(
                "the table of contents was not changed; restored documents may be "
                "missing from it"
            )
    print("next: run `bindery verify --strict` and your validator on the new file")
    return 0


def run_plan_check(args: argparse.Namespace) -> int:
    """Validation half of #290: the plan against the actual bytes."""
    from bindery._splitplan import (
        PlanError,
        describe_split,
        load_plan,
        validate_plan,
    )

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
        if plan.get("kind", "split") != "split":
            print(_check_structure(plan, sha, book))
            return 0
        docs = validate_plan(plan, source_sha256=sha, book=book)
    except (PlanError, ValueError) as e:
        print(f"INVALID: {e}", file=sys.stderr)
        return 1
    boundaries = sum(len(s.get("boundaries") or []) for s in plan["splits"])
    if docs:
        print(
            f"valid: {boundaries} boundar{'y' if boundaries == 1 else 'ies'} across "
            f"{len(docs)} document(s) ({', '.join(docs)}), all approved, bound to "
            f"{sha[:12]}..."
        )
    else:
        print(f"valid: every document stays whole, bound to {sha[:12]}...")
    print("\n".join(describe_split(plan, book)))
    return 0


def run_recover(args: argparse.Namespace) -> int:
    """What can be read from a damaged EPUB file, and a new EPUB of only that."""
    from bindery._protection import ProtectedBook
    from bindery._recover import RecoverRefused, recover_book

    source = Path(args.path).expanduser()
    output = Path(args.output).expanduser() if args.output else None
    if not source.is_file():
        print(f"error: {args.path} is not a file.", file=sys.stderr)
        return 2
    inputs = [("the damaged EPUB", source)]
    if output is not None:
        if os.path.lexists(output):
            print(f"error: {output} already exists; pick a new path.", file=sys.stderr)
            return 2
        if refuse_destination("--output", output, inputs):
            return 2
        inputs.append(("the new EPUB", output))
    if args.json and refuse_destination(
        "--json", args.json, inputs, create_parent=True
    ):
        return 2
    try:
        sha, size = file_sha256_and_size(source)
        result = recover_book(source, output)
        if file_sha256_and_size(source)[0] != sha:
            if output is not None and result["written"]:
                output.unlink()
            raise RecoverRefused("the file changed while it was read")
        candidate = None
        if output is not None and result["written"]:
            candidate = file_record(output, *file_sha256_and_size(output))
    except (ProtectedBook, RecoverRefused) as e:
        print(f"REFUSED: {printable(str(e))}", file=sys.stderr)
        return 1
    except Exception as e:
        reason = printable(" ".join(str(e).split()))
        print(f"error: cannot recover: {type(e).__name__}: {reason}", file=sys.stderr)
        return 1
    record = review_record(
        source=file_record(source, sha, size), candidate=candidate, result=result
    )
    if args.json and not _write_workbench_json(args.json, record):
        return 1
    print("\n".join(printable(line) for line in _recover_lines(result, output)))
    return {"partial": 3, "unrecoverable": 1}.get(result["status"], 0)


_MAX_RECOVER_ROWS = 50


def _recover_lines(result: dict, output: Path | None) -> list[str]:
    from bindery._recover import STATUSES

    lines = [f"{result['status']}: {STATUSES[result['status']]}"]
    if result["status"] == "undamaged":
        return lines
    rows = result["files"]
    kept = sum(row["status"] == "recovered" for row in rows)
    lines.append(f"  files recovered: {kept} of {len(rows)}")
    if result["reading_order"]:
        order = result["reading_order"]
        lines.append(
            f"  reading order: {order['recovered']} of {order['documents']} "
            "document(s) recovered"
        )
    others = [row for row in rows if row["status"] != "recovered"]
    lines += [
        f"  {row['status']}: {row['name']} ({row['reason']})"
        for row in others[:_MAX_RECOVER_ROWS]
    ]
    named = {row["name"] for row in others}
    unseen = [row for row in result["missing"] if row["path"] not in named]
    lines += [
        f"  missing: {row['path']} (the book names it, but it was not found)"
        for row in unseen[:_MAX_RECOVER_ROWS]
    ]
    hidden = max(0, len(others) - _MAX_RECOVER_ROWS)
    hidden += max(0, len(unseen) - _MAX_RECOVER_ROWS)
    if hidden:
        lines.append(f"  and {hidden} more; --json lists every file")
    if result["written"]:
        lines.append(f"written: {output}")
    elif output is None and result["status"] != "unrecoverable":
        lines.append("Nothing was written. Name a new file with --output to write it.")
    if result["status"] == "partial":
        lines.append("Text that is missing here can only come from another copy.")
    return lines


def run_split(args: argparse.Namespace) -> int:
    """Execution half of #291: the validated plan becomes a candidate
    EPUB. This writes ONE new file; it never installs, never tags, and
    refuses plans the validator rejects."""
    from bindery._protection import ProtectedBook
    from bindery._splitengine import split_book
    from bindery._splitplan import PlanError, load_plan, validate_plan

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
    if refuse_destination("--output", output, inputs):
        return 2
    if args.json and refuse_destination(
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
    if not docs:
        print(
            "REFUSED: the plan leaves every document whole; there is nothing to split",
            file=sys.stderr,
        )
        return 1
    try:
        result = split_book(source, plan, docs=docs, output=output)
    except (ValueError, KeyError, ProtectedBook) as e:
        print(f"error: the engine refused: {e}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error) as e:
        print(f"error: cannot write the candidate: {e}", file=sys.stderr)
        return 1
    receipt = review_record(
        source=file_record(source, sha),
        plan_sha256=plan_digest(plan),
        candidate=file_record(output, result.candidate_sha256),
        result=result.to_dict(),
    )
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
    from ._verify import VerifyRefused, compare_books, location_map

    source = Path(args.source).expanduser()
    candidate = Path(args.candidate).expanduser()
    for label, path in (("source", source), ("candidate", candidate)):
        if not path.is_file():
            print(f"error: {label} {path} is not a file.", file=sys.stderr)
            return 2
    if args.max_rows < 0:
        print("error: --max-rows cannot be negative", file=sys.stderr)
        return 2
    books = [("the source EPUB", source), ("the candidate EPUB", candidate)]
    if args.json_path and refuse_destination("--json", args.json_path, books):
        return 2
    if args.locations:
        if args.json_path:
            books.append(("the --json report", Path(args.json_path).expanduser()))
        if refuse_destination("--locations", args.locations, books):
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
    envelope = review_record(report=report)
    if args.json_path and not write_json_report(args.json_path, envelope):
        return 1
    _render_verify_summary(report)
    if args.locations:
        locations = location_map(source, candidate)
        record = review_record(
            source=report["source"], candidate=report["candidate"], **locations
        )
        if not write_json_report(args.locations, record):
            return 1
        counts = locations["counts"]
        print(
            f"locations written: {args.locations} ({counts['same']} same, "
            f"{counts['relocated']} relocated, {counts['ambiguous']} ambiguous, "
            f"{counts['unmapped']} unmapped)"
        )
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
    for key, name in (("nav", "nav"), ("ncx", "NCX"), ("pages", "page list")):
        table = report[key]
        if table is None:
            continue
        if table["lost_total"]:
            print(f"{name.upper()} ENTRIES LOST {table['lost_total']}:")
            for row in table["lost"]:
                print(f"  {row['label']} -> {row['target']}")
        if table["added_total"]:
            print(f"{name} entries added: {table['added_total']} (reported, not gated)")
        if table["rearranged"]:
            print(f"{name} entries reordered or nested differently")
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
