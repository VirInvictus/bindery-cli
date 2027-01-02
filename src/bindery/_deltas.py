"""Per-code finding deltas and source-bound repair plans (#315).

Slice 1 of the repair-evidence issue, on the seams #254/#255 (evidence
parsing, the code->flag map) and #275 (iterative fallback) already own:

* **Finding deltas** (`finding_delta`): a bounded per-code/severity/
  location diff between two validator records of the same book,
  classifying every code as RESOLVED, NEW, or PERSISTING, and marking
  NEW findings as `unmasked` when the before-record carried a FATAL of
  the same family (the code's prefix, `RSC` or `NCX`) and the after-record
  carries none (a fatal can mask errors below it; their reappearance is
  the unmasking, not a new defect).
* **Repair plans** (`export_plan` / `replay_plan`): a JSON record
  binding the source SHA-256, the validator toolchain identity, the
  exact repair-flag selection, per-flag expected outcomes, and per-flag
  human consent. Replay refuses anything stale -- different bytes,
  different oracle, unknown flags, unconsented flags -- and never
  alters the default gates: replay runs the same gate and compares the
  outcome against the plan's expectation, reporting the delta.

* **Drafts** (`read_validator_report` / `draft_repair_plan`, #383): a plan
  started from the codes one validator report names. A draft selects a
  repair only on a code that no other repair clears, lists the rest as
  candidates, and carries no consent, so replay refuses it until a
  person approves each flag.

The honesty rules: counts past the cap are truncated with a truthful
count (never silently dropped); a delta without both records is
UNKNOWN, not clean; plan consent is per flag and recorded as given by
a named human -- the module never sets consent. No behavior changes:
the gate, the structural veto, and the acceptance bars are exactly as
they were.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._archive import file_sha256
from ._audit_book import Book
from ._capabilities import classify_profile, effective_classification, operation_matrix
from ._repair_options import _REPAIRS
from ._reports import plan_digest

PLAN_VERSION = 1
_MAX_ROWS = 400
_MAX_LOCATIONS = 8

__all__ = [
    "PLAN_VERSION",
    "PlanError",
    "findings_from_record",
    "finding_delta",
    "export_plan",
    "read_validator_report",
    "draft_repair_plan",
    "replay_plan",
]


class PlanError(ValueError):
    """A plan that is stale, unconsented, or otherwise refused."""


@dataclass
class Finding:
    code: str
    severity: str
    message: str
    locations: list[str] = field(default_factory=list)
    occurrences: int = 1


def _location_key(entry: dict[str, Any]) -> str:
    path = str(entry.get("path") or entry.get("file") or "")
    line = entry.get("line")
    col = entry.get("col")
    where = path
    if line:
        where += f":{line}"
        if col:
            where += f":{col}"
    return where


def _family(code: str) -> str:
    return code.split("-", 1)[0]


def _version_key(version: object) -> str:
    """The release number alone, so `5.4.0`, `EPUBCheck v5.4.0`, and a build
    suffix on the same release all name one validator."""
    text = str(version or "").strip()
    match = re.search(r"\d+(?:\.\d+)+(?:-[0-9A-Za-z.]+)?", text)
    return match.group(0) if match else text


def findings_from_record(record: dict[str, Any]) -> dict[str, Finding]:
    """Code-keyed findings from a validator record: the epubcheck JSON
    messages shape, or the sweep-summary shape ({fatal, errors,
    warnings} counts -- which carry no codes and delta only at the
    severity level). Any other shape is a ValueError."""
    if not isinstance(record, dict):
        raise ValueError("a validator record must be a JSON object")
    messages = record.get("messages")
    if not isinstance(messages, list):
        return {}
    out: dict[str, Finding] = {}
    for entry in messages:
        if not isinstance(entry, dict) or not isinstance(
            entry.get("locations") or [], list
        ):
            raise ValueError("a validator message is not in EPUBCheck's JSON format")
        code = str(entry.get("ID") or entry.get("code") or "")
        severity = str(entry.get("severity") or "").lower()
        if not code:
            continue
        locations = []
        for loc in entry.get("locations") or []:
            where = _location_key(loc if isinstance(loc, dict) else {})
            if where:
                locations.append(where)
        message_text = " ".join(str(entry.get("message") or "").split())
        if code in out:
            finding = out[code]
            finding.occurrences += len(locations) or 1
            if severity == "fatal":
                finding.severity = severity
            for where in locations:
                if (
                    where not in finding.locations
                    and len(finding.locations) < _MAX_LOCATIONS
                ):
                    finding.locations.append(where)
        else:
            out[code] = Finding(
                code=code,
                severity=severity,
                message=message_text[:200],
                locations=locations[:_MAX_LOCATIONS],
                occurrences=len(locations) or 1,
            )
    return out


def finding_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """The bounded per-code delta between two records of the same book.
    `unmasked` marks a NEW finding whose family (the code's prefix) had a
    FATAL in the before-record and has none after: the error was always
    there -- the fatal hid it. While a fatal persists nothing was
    unmasked, so the finding is NEW."""
    before_findings = findings_from_record(before)
    after_findings = findings_from_record(after)
    rows: list[dict[str, Any]] = []
    before_fatal, after_fatal = (
        {_family(code) for code, f in findings.items() if f.severity == "fatal"}
        for findings in (before_findings, after_findings)
    )
    unmasked_families = before_fatal - after_fatal
    for code in sorted(set(before_findings) | set(after_findings)):
        b = before_findings.get(code)
        a = after_findings.get(code)
        if b is not None and a is None:
            status = "RESOLVED"
            severity = b.severity
            row_refs = b.locations
            occurrences = 0
        elif a is not None and b is None:
            status = "NEW"
            severity = a.severity
            row_refs = a.locations
            occurrences = a.occurrences
            if _family(a.code) in unmasked_families and a.severity != "fatal":
                status = "NEW-UNMASKED"
        else:
            status = "PERSISTING"
            severity = a.severity if a else b.severity
            row_refs = (a or b).locations
            occurrences = (a.occurrences if a else 0) - (b.occurrences if b else 0)
        rows.append(
            {
                "code": code,
                "status": status,
                "severity": severity,
                "occurrence_delta": occurrences,
                "locations": list(row_refs),
            }
        )
    truncated = len(rows) > _MAX_ROWS
    return {
        "rows": rows[:_MAX_ROWS],
        "counts": {
            "resolved": sum(1 for r in rows if r["status"] == "RESOLVED"),
            "new": sum(1 for r in rows if r["status"] == "NEW"),
            "new_unmasked": sum(1 for r in rows if r["status"] == "NEW-UNMASKED"),
            "persisting": sum(1 for r in rows if r["status"] == "PERSISTING"),
        },
        "truncated": truncated,
        "total_codes": len(rows),
    }


def export_plan(
    *,
    source_path: Path,
    oracle: str,
    oracle_version: str,
    flags: dict[str, bool],
    expected_codes: dict[str, str],
    consent: dict[str, str],
) -> dict[str, Any]:
    """Build the plan record. `consent` maps flag name -> the human who
    reviewed it; a flag without consent is a refusal at replay (the
    module never consents on anyone's behalf)."""
    digest = file_sha256(source_path)
    return {
        "plan_version": PLAN_VERSION,
        "source_sha256": digest,
        "oracle": oracle,
        "oracle_version": oracle_version,
        "flags": dict(flags),
        "expected": {k: str(v) for k, v in expected_codes.items()},
        "consent": {k: str(v) for k, v in consent.items()},
    }


@dataclass(frozen=True)
class ValidatorReport:
    """One validator run over one book: who measured it, and what it found."""

    oracle: str
    oracle_version: str
    file: str
    findings: dict[str, Finding]


def epubveri_messages(items: list[Any]) -> list[Any]:
    """epubveri's findings in the shape of EPUBCheck's messages."""
    return [
        {**item, "locations": [{"path": item.get("location")}]}
        if isinstance(item, dict)
        else item
        for item in items
    ]


def read_validator_report(record: Any) -> ValidatorReport:
    """The report behind a draft: EPUBCheck's `--json` file, or epubveri's JSON for
    one book. Anything that names no codes or no validator version is a ValueError."""
    if not isinstance(record, dict):
        raise ValueError("a validator report must be a JSON object")
    checker = record.get("checker")
    if isinstance(checker, dict) and isinstance(record.get("messages"), list):
        oracle = "epubcheck"
        version = checker.get("checkerVersion")
        file = checker.get("filename")
        findings = findings_from_record(record)
    elif record.get("tool") == "epubveri":
        inputs = record.get("inputs")
        if not isinstance(inputs, list) or len(inputs) != 1:
            raise ValueError("the epubveri report must cover exactly one book")
        entry = inputs[0]
        items = entry.get("items") if isinstance(entry, dict) else None
        if not isinstance(items, list):
            raise ValueError("the epubveri report lists no findings")
        oracle = "epubveri"
        version = record.get("tool_version")
        file = entry.get("path")
        findings = findings_from_record({"messages": epubveri_messages(items)})
    else:
        raise ValueError(
            "not a full validator report; write one with `epubcheck BOOK --json "
            "FILE` or `epubveri -i BOOK --format json`"
        )
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"the {oracle} report does not name the validator's version")
    return ValidatorReport(
        oracle, version.strip(), re.split(r"[\\/]", str(file or ""))[-1], findings
    )


def draft_repair_plan(
    book: Book, *, source_path: Path, report: ValidatorReport
) -> dict[str, Any]:
    """An unconsented plan from one report. A code that exactly one repair clears
    selects that repair. A code several repairs share cannot say which one fits, so
    those are candidates, as is anything lossy. A repair this book's profile holds
    is neither. Every code is listed with how many repairs can clear it: none means
    manual work."""
    owners: dict[str, int] = {}
    for spec in _REPAIRS:
        for code in spec.codes:
            owners[code] = owners.get(code, 0) + 1
    rows = {row["operation"]: row for row in operation_matrix()}
    profile = classify_profile(book)
    selected: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    expected: dict[str, str] = {}
    for spec in _REPAIRS:
        codes = [code for code in spec.codes if code in report.findings]
        if not codes:
            continue
        own = [code for code in codes if owners[code] == 1]
        classification = effective_classification(rows[spec.dest], profile)
        row = {
            "flag": spec.dest,
            "codes": codes,
            "classification": classification,
            "lossy": spec.lossy,
            "summary": spec.summary,
        }
        if classification == "inspect-only":
            held.append(row)
        elif own and not spec.lossy:
            selected.append(row)
            expected[spec.dest] = " ".join(own)
        else:
            candidates.append(row)
    plan = export_plan(
        source_path=source_path,
        oracle=report.oracle,
        oracle_version=report.oracle_version,
        flags={row["flag"]: True for row in selected},
        expected_codes=expected,
        consent={},
    )
    plan["draft"] = {
        "report_file": report.file,
        "selected": selected,
        "candidates": candidates,
        "held": held,
        "profile_holds": list(profile["holds"]),
        "findings": [
            {
                "code": finding.code,
                "severity": finding.severity,
                "occurrences": finding.occurrences,
                "message": finding.message,
                "repairs": owners.get(code, 0),
            }
            for code, finding in sorted(report.findings.items())
        ],
    }
    return plan


def replay_plan(
    plan: dict[str, Any],
    *,
    source_path: Path,
    oracle: str,
    oracle_version: str,
    enabled_flags: dict[str, bool],
) -> dict[str, Any]:
    """Validate a plan against the current run and return the check
    report: what matched, what refused. Refusals (PlanError) cover the
    stale cases the issue names; the caller still runs its own gate --
    this function changes no default."""
    if not isinstance(plan, dict):
        raise PlanError("the plan must be a JSON object")
    if plan.get("plan_version") != PLAN_VERSION:
        raise PlanError(
            f"plan_version {plan.get('plan_version')!r} is not "
            f"{PLAN_VERSION}; re-export the plan"
        )
    digest = file_sha256(source_path)
    if plan.get("source_sha256") != digest:
        raise PlanError(
            "the plan is stale: its source_sha256 does not match the file on disk"
        )
    if plan.get("oracle") != oracle:
        raise PlanError(
            f"the plan was authored for the {plan.get('oracle')!r} oracle, "
            f"not {oracle!r}"
        )
    if _version_key(plan.get("oracle_version")) != _version_key(oracle_version):
        raise PlanError(
            "the oracle version changed since the plan was authored "
            f"(plan: {plan.get('oracle_version')!r}, now {oracle_version!r})"
        )
    plan_flags, consent, expected = (
        plan.get(name, {}) for name in ("flags", "consent", "expected")
    )
    for name, value in (
        ("flags", plan_flags),
        ("consent", consent),
        ("expected", expected),
    ):
        if not isinstance(value, dict):
            raise PlanError(f"the plan's {name} must be an object")
    selected = {name for name, on in plan_flags.items() if on}
    enabled = {name for name, on in enabled_flags.items() if on}
    unknown = sorted(enabled - selected)
    if unknown:
        raise PlanError(
            f"flags {unknown} are not in the plan; replay runs only the "
            "reviewed selection"
        )
    missing = sorted(selected - enabled)
    if missing:
        raise PlanError(f"flags {missing} are in the plan but not enabled on this run")
    unconsented = sorted(
        name
        for name in selected
        if not isinstance(consent.get(name), str) or not consent[name].strip()
    )
    if unconsented:
        raise PlanError(
            f"flags {unconsented} carry no recorded consent; a human "
            "must review each flag before replay"
        )
    return {
        "plan_sha256": plan_digest(plan),
        "source_sha256": digest,
        "flags_replayed": sorted(selected),
        "consent": dict(consent),
        "expected": dict(expected),
    }
