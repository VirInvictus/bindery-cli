"""What every command touches and what its results mean (#323), for programs
that must decide before they run one.

`--help-json` prints this table as `contracts`. The prose exit contracts stay
where they are; this says the same in fixed words. Tests pin it three ways:
against the parser (every command, every flag named here), against the exit
contracts, and by running commands and looking at what they changed.
"""

from __future__ import annotations

from typing import Any

CONTRACT_VERSION = 1

# Everything a command can change, apart from temporary files that it removes.
EFFECTS = {
    "report": "writes a file you name, and replaces one that is there",
    "new-file": "writes a file or folder you name, and refuses one that is in use",
    "default-file": "writes a file in the current directory unless you name one",
    "book": "replaces EPUB files in place",
    "backup": "writes copies of the original EPUB files",
    "catalog": "writes to Calibre's metadata.db",
    "receipts": "adds records to a store you name",
    "config": "writes Bindery's configuration file",
    "kept-candidate": "leaves a repaired EPUB in a new temporary folder when it "
    "could not be installed",
}

# What an exit code can mean. Only `clean` and `valid` say that nothing was found.
OUTCOMES = {
    "clean": "checked, and nothing was found",
    "valid": "the plan can be used",
    "done": "the command did its work; this says nothing about the book",
    "probed": "measured only, nothing was written",
    "written": "the result was written",
    "partial": "written, or reported, with problems left in the book",
    "findings": "the command worked and found problems",
    "loss": "the two books differ in a way that strict mode refuses",
    "refused": "the command would not do it",
    "invalid": "the plan cannot be used",
    "unreadable": "a book or file could not be read",
    "unwritable": "a report or result could not be written",
    "trouble": "at least one book was not handled",
    "failed": "the run itself failed",
    "usage": "the request was not valid",
    "unavailable": "a needed program is missing or failed",
}


def _effect(
    effect: str, flags: list[str], needs: list[str] | None = None
) -> dict[str, Any]:
    """`flags` cause it. Each flag in `needs` must be there as well."""
    return {"effect": effect, "flags": flags, "needs": needs or []}


_JSON = _effect("report", ["--json"])
_ORACLE = ["epubcheck", "epubveri"]
_REVIEW = {"0": ["done"], "1": ["unreadable", "unwritable"], "2": ["usage"]}


def _command(
    name: str,
    inputs: list[str],
    exits: dict[str, list[str]],
    *effects: dict[str, Any],
    runs: list[str] | None = None,
    json: str | None = "--json",
    fields: list[str] | None = None,
    version_field: str | None = "version",
    incomplete: list[str] | None = None,
    limits: dict[str, int] | None = None,
    prompts: bool = False,
) -> dict[str, Any]:
    return {
        "command": name,
        "inputs": inputs,
        "effects": list(effects),
        "read_only": not any(
            e["effect"] not in ("report", "new-file", "default-file") for e in effects
        ),
        "runs": runs or [],
        "network": False,
        "prompts": prompts,
        "exits": exits,
        # How to get JSON, its top-level fields, and the field that dates it.
        "json": {
            "flag": json,
            "fields": fields or [],
            "version_field": version_field if fields else None,
        },
        # Fields that say the answer does not cover everything.
        "incomplete_when": incomplete or [],
        "limits": limits or {},
    }


def command_contracts() -> list[dict[str, Any]]:
    """One row for each command. A mode with its own contract has its own row."""
    from ._listings import MAX_INLINE, MAX_LISTINGS, MAX_SHOWN_CHARS, MAX_SHOWN_LINES
    from ._passages import MAX_HITS, MAX_PATTERN_CHARS
    from ._render import MAX_DOCUMENTS, MAX_RECORDS, MAX_SCREENSHOTS

    envelope = ["tool", "version"]
    return [
        _command(
            "repair",
            ["one EPUB"],
            {
                "0": ["clean", "probed", "written", "partial"],
                "1": ["refused", "unreadable", "unavailable", "unwritable", "usage"],
                "2": ["usage"],
            },
            _effect("new-file", ["output"]),
            _effect("report", ["--force"], ["output"]),
            _JSON,
            runs=_ORACLE,
            fields=["mode", "path", "output", "status", "before", "after", "summary"],
            version_field=None,
        ),
        _command(
            "library",
            ["a Calibre library folder"],
            {
                "0": ["clean", "done"],
                "1": ["refused", "unavailable", "unwritable", "usage"],
                "2": ["trouble", "partial", "usage"],
            },
            _effect("book", ["--apply"]),
            _effect("backup", ["--backup", "--backup-inplace"], ["--apply"]),
            _effect("catalog", ["--install-to-calibre"], ["--apply"]),
            _effect("catalog", ["--recover"], ["--apply"]),
            _effect("catalog", ["--acknowledge-held"], ["--apply"]),
            _effect("receipts", ["--receipts"], ["--apply", "--install-to-calibre"]),
            _effect("kept-candidate", ["--install-to-calibre"], ["--apply"]),
            _effect("report", ["--manual-list"]),
            _JSON,
            runs=_ORACLE,
            fields=[
                "mode",
                "root",
                "only",
                "validate",
                "candidates",
                "summary",
                "books",
            ],
            version_field=None,
        ),
        _command(
            "run phase1",
            ["a folder of EPUBs"],
            {
                "0": ["clean"],
                "1": ["unavailable", "unwritable", "usage"],
                "2": ["findings", "trouble", "partial", "usage"],
            },
            _effect("book", ["--apply-lossy"]),
            _effect("backup", ["--backup"], ["--apply-lossy"]),
            _JSON,
            runs=_ORACLE,
            fields=["mode", "root", "summary", "books", "decisions_needed"],
            version_field=None,
        ),
        _command(
            "run phase3",
            ["Calibre book ids, run from the library folder"],
            {
                "0": ["clean", "done"],
                "1": ["refused", "unavailable", "unwritable", "usage"],
                "2": ["trouble", "partial", "usage"],
            },
            _effect("book", ["--ids"]),
            _effect("catalog", ["--ids"]),
            _effect("kept-candidate", ["--ids"]),
            _JSON,
            runs=_ORACLE,
            fields=["mode", "root", "ids", "summary", "books", "decisions_needed"],
            version_field=None,
        ),
        _command(
            "audit",
            ["a folder of EPUBs", "a Calibre library"],
            {
                "0": ["clean"],
                "1": ["findings", "unreadable"],
                "2": ["usage", "unwritable", "unavailable"],
                "3": ["findings", "unwritable"],
            },
            _effect("catalog", ["--tag"]),
            _JSON,
            fields=["mode", "root", "analyzers", "thresholds", "summary", "books"],
            version_field=None,
        ),
        _command(
            "audit quality",
            ["one EPUB", "a folder of EPUBs"],
            _REVIEW,
            _JSON,
            fields=[*envelope, "source", "grade"],
            incomplete=["grade.dimensions.*.known is false"],
        ),
        _command(
            "inspect",
            ["one EPUB"],
            {"0": ["done"], "1": ["unreadable"], "2": ["usage"]},
            fields=[*envelope, "source", "graph"],
            incomplete=["any truncated is true", "graph.coverage"],
        ),
        _command(
            "capabilities",
            ["one EPUB, or none"],
            {"0": ["done"], "1": ["unreadable"], "2": ["usage"]},
            fields=["contract_version", "operations", "version"],
        ),
        _command(
            "verify",
            ["two EPUBs"],
            {"0": ["done"], "1": ["loss", "unreadable", "unwritable"], "2": ["usage"]},
            _effect("report", ["--locations"]),
            _JSON,
            fields=[*envelope, "report"],
            incomplete=[
                "report.text.coverage.source_docs_truncated",
                "report.text.coverage.candidate_docs_truncated",
            ],
        ),
        _command(
            "render",
            ["two EPUBs"],
            {
                "0": ["done"],
                "1": ["loss", "unreadable", "unwritable"],
                "2": ["usage"],
                "3": ["unavailable"],
            },
            _effect("new-file", ["--screenshots"]),
            _JSON,
            runs=["chrome"],
            fields=[*envelope, "source", "candidate", "result"],
            incomplete=["result.verdict is unproven", "any truncated is true"],
            limits={
                "documents": MAX_DOCUMENTS,
                "records": MAX_RECORDS,
                "screenshots": MAX_SCREENSHOTS,
            },
        ),
        _command(
            "listings",
            ["one EPUB"],
            _REVIEW,
            _JSON,
            fields=[*envelope, "source", "result"],
            incomplete=["any truncated is true", "result.coverage"],
            limits={
                "listings": MAX_LISTINGS,
                "inline": MAX_INLINE,
                "shown_lines": MAX_SHOWN_LINES,
                "shown_chars": MAX_SHOWN_CHARS,
            },
        ),
        _command(
            "search",
            ["one EPUB"],
            _REVIEW,
            _JSON,
            fields=[*envelope, "source", "result"],
            incomplete=[
                "result.coverage.hit_cap_reached",
                "result.coverage.time_limit_reached",
                "result.coverage.skipped is not empty",
            ],
            limits={"hits": MAX_HITS, "pattern_chars": MAX_PATTERN_CHARS},
        ),
        _command(
            "plan draft",
            ["one EPUB"],
            _REVIEW,
            _JSON,
            fields=["plan_version", "source_sha256", "splits"],
            version_field="plan_version",
            incomplete=["partial_scan"],
        ),
        _command(
            "plan structure",
            ["one EPUB"],
            {
                "0": ["done"],
                "1": ["refused", "unreadable", "unwritable"],
                "2": ["usage"],
            },
            _JSON,
            fields=["plan_version", "kind", "source_sha256", "spine", "contents"],
            version_field="plan_version",
            incomplete=["unlisted_truncated is true"],
        ),
        _command(
            "plan check",
            ["a plan and its EPUB"],
            {"0": ["valid"], "1": ["invalid", "unreadable"], "2": ["usage"]},
            json=None,
        ),
        *(
            _command(
                name,
                ["a plan and its EPUB"],
                {
                    "0": ["written"],
                    "1": ["refused", "unreadable", "unwritable"],
                    "2": ["usage"],
                },
                _effect("new-file", ["--output"]),
                _JSON,
                fields=[*envelope, "source", "plan_sha256", "candidate", "result"],
            )
            for name in ("split", "restructure")
        ),
        _command(
            "recover",
            ["one damaged EPUB"],
            {
                "0": ["done", "written"],
                "1": ["refused", "unreadable", "unwritable"],
                "2": ["usage"],
                "3": ["partial"],
            },
            _effect("new-file", ["--output"]),
            _JSON,
            fields=[*envelope, "source", "candidate", "result"],
        ),
        _command(
            "review",
            [
                "one EPUB, or a Calibre library and a book id",
                "a split or structure plan",
            ],
            {
                "0": ["done", "written"],
                "1": ["refused", "unreadable", "unwritable", "unavailable", "loss"],
                "2": ["usage"],
            },
            _effect("new-file", ["--work"]),
            _effect("book", ["--install"], ["--work", "--backup"]),
            _effect("backup", ["--backup"], ["--install"]),
            runs=_ORACLE,
            json=None,
            prompts=True,
        ),
        _command(
            "deltas",
            ["two EPUBCheck JSON reports"],
            {"0": ["done"], "1": ["unwritable"], "2": ["usage", "unreadable"]},
            _JSON,
            fields=["rows", "counts", "truncated", "total_codes"],
            version_field=None,
            incomplete=["truncated is true"],
        ),
        _command(
            "repair-plan",
            ["one EPUB", "a validator report"],
            _REVIEW,
            _JSON,
            fields=["plan_version", "source_sha256", "flags", "oracle"],
            version_field="plan_version",
        ),
        _command(
            "observe",
            ["a folder of EPUBs"],
            {
                "0": ["done"],
                "1": ["unavailable", "unwritable", "usage"],
                "2": ["failed", "usage"],
            },
            _effect("default-file", ["--output"]),
            runs=_ORACLE,
            json="--output",
            fields=["schema", "oracle", "root", "books"],
            version_field="schema",
            incomplete=["books.*.unreadable is true"],
        ),
        _command(
            "fast-sweep",
            ["a folder of EPUBs", "a list of paths"],
            {
                "0": ["done"],
                "1": ["unavailable", "unwritable", "usage"],
                "2": ["usage"],
            },
            _effect("report", ["--out", "--oracle-out"]),
            runs=["java", "epubveri"],
            json=None,
        ),
        _command(
            "doctor",
            [],
            {"0": ["done"], "2": ["usage"]},
            runs=["java", "epubcheck", "epubveri"],
            fields=["schema", "version", "tools", "capabilities", "problems"],
            version_field="schema",
        ),
        _command(
            "config",
            [],
            {"0": ["done", "written"], "1": ["failed"], "2": ["usage"]},
            _effect("config", ["--oracle"]),
            json=None,
        ),
    ]
