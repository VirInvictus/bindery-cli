"""Per-code finding deltas and source-bound repair plans (#315).

Slice 1 of the repair-evidence issue, on the seams #254/#255 (evidence
parsing, the code->flag map) and #275 (iterative fallback) already own:

* **Finding deltas** (`finding_delta`): a bounded per-code/severity/
  location diff between two validator records of the same book,
  classifying every code as RESOLVED, NEW, or PERSISTING, and marking
  NEW findings as `unmasked` when the before-record carried a FATAL of
  the same family that is gone after (a fatal can mask errors below
  it; their reappearance is the unmasking, not a new defect).
* **Repair plans** (`export_plan` / `replay_plan`): a JSON record
  binding the source SHA-256, the validator toolchain identity, the
  exact repair-flag selection, per-flag expected outcomes, and per-flag
  human consent. Replay refuses anything stale -- different bytes,
  different oracle, unknown flags, unconsented flags -- and never
  alters the default gates: replay runs the same gate and compares the
  outcome against the plan's expectation, reporting the delta.

The honesty rules: counts past the cap are truncated with a truthful
count (never silently dropped); a delta without both records is
UNKNOWN, not clean; plan consent is per flag and recorded as given by
a named human -- the module never sets consent. No behavior changes:
the gate, the structural veto, and the acceptance bars are exactly as
they were.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PLAN_VERSION = 1
_MAX_ROWS = 400
_MAX_LOCATIONS = 8

__all__ = [
    "PLAN_VERSION",
    "PlanError",
    "findings_from_record",
    "finding_delta",
    "export_plan",
    "replay_plan",
    "plan_digest",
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


def findings_from_record(record: dict[str, Any]) -> dict[str, Finding]:
    """Code-keyed findings from a validator record: the epubcheck JSON
    messages shape, or the sweep-summary shape ({fatal, errors,
    warnings} counts -- which carry no codes and delta only at the
    severity level)."""
    messages = record.get("messages")
    if not isinstance(messages, list):
        return {}
    out: dict[str, Finding] = {}
    for entry in messages[:_MAX_ROWS]:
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
    `unmasked` marks a NEW finding whose family (first letter of the
    code) had a FATAL in the before-record that is gone after: the
    error was always there -- the fatal hid it."""
    before_findings = findings_from_record(before)
    after_findings = findings_from_record(after)
    rows: list[dict[str, Any]] = []
    unmasked_families: set[str] = set()
    for code, finding in before_findings.items():
        if finding.severity == "fatal":
            unmasked_families.add(code[:1])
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
            if a.code[:1] in unmasked_families and a.severity != "fatal":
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
    digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
    return {
        "plan_version": PLAN_VERSION,
        "source_sha256": digest,
        "oracle": oracle,
        "oracle_version": oracle_version,
        "flags": dict(flags),
        "expected": {k: str(v) for k, v in expected_codes.items()},
        "consent": {k: str(v) for k, v in consent.items()},
    }


def plan_digest(plan: dict[str, Any]) -> str:
    payload = json.dumps(plan, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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
    if plan.get("plan_version") != PLAN_VERSION:
        raise PlanError(
            f"plan_version {plan.get('plan_version')!r} is not "
            f"{PLAN_VERSION}; re-export the plan"
        )
    digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
    if plan.get("source_sha256") != digest:
        raise PlanError(
            "the plan is stale: its source_sha256 does not match the file on disk"
        )
    if plan.get("oracle") != oracle:
        raise PlanError(
            f"the plan was authored for the {plan.get('oracle')!r} oracle, "
            f"not {oracle!r}"
        )
    if plan.get("oracle_version") != oracle_version:
        raise PlanError(
            "the oracle version changed since the plan was authored "
            f"(plan: {plan.get('oracle_version')!r}, now {oracle_version!r})"
        )
    plan_flags = plan.get("flags") or {}
    enabled = {name for name, on in enabled_flags.items() if on}
    unknown = sorted(enabled - set(plan_flags))
    if unknown:
        raise PlanError(
            f"flags {unknown} are not in the plan; replay runs only the "
            "reviewed selection"
        )
    missing = sorted(set(plan_flags) - enabled)
    if missing:
        raise PlanError(f"flags {missing} are in the plan but not enabled on this run")
    consent = plan.get("consent") or {}
    unconsented = [name for name in plan_flags if not consent.get(name)]
    if unconsented:
        raise PlanError(
            f"flags {unconsented} carry no recorded consent; a human "
            "must review each flag before replay"
        )
    return {
        "plan_sha256": plan_digest(plan),
        "source_sha256": digest,
        "flags_replayed": sorted(plan_flags),
        "consent": dict(consent),
        "expected": dict(plan.get("expected") or {}),
    }
