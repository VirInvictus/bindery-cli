"""Pure epubcheck result parsing and the shared no-worse predicate."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class CheckResult:
    fatals: int
    errors: int
    warnings: int
    first_error: str | None = field(default=None, compare=False, repr=False)
    # Per-site counts (#188), in epubcheck's text-summary scale: each JSON
    # message entry aggregates one unique message, so the fatals/errors/
    # warnings above are unique-message counts, not occurrences. None means
    # the oracle did not report them (epubveri, the summary-line regex
    # fallback, or a JSON document without a messages array). compare=False:
    # the gate and every equality assertion measure the aggregated scale.
    fatals_occurrences: int | None = field(default=None, compare=False)
    errors_occurrences: int | None = field(default=None, compare=False)
    warnings_occurrences: int | None = field(default=None, compare=False)
    # The opt-in evidence finding (#226): the first FATAL or ERROR message
    # with its code, severity, and available member/line, structured and
    # bounded to one entry. Populated only when the measurement was asked
    # for it; never part of gate comparisons.
    finding: dict | None = field(default=None, compare=False, repr=False)

    def __str__(self) -> str:
        return f"{self.fatals}f/{self.errors}e/{self.warnings}w"


def occurrences_from_messages(messages: object) -> tuple[int, int, int] | None:
    """Sum per-site totals from an epubcheck JSON messages array.

    Each entry is one unique message; its `locations` array carries the
    sites, and epubcheck 5.4's per-message cap means an entry may also
    carry `additionalLocations` for the overflow. An entry with no
    location data still happened once. Mirrors the daemon's
    messageOccurrences() helper, which observe pinned under #13; returns
    None when no messages array exists (the scale is unknown, not zero).
    """
    if not isinstance(messages, list):
        return None
    totals = {"FATAL": 0, "ERROR": 0, "WARNING": 0}
    for message in messages:
        if not isinstance(message, dict):
            continue
        severity = message.get("severity")
        if severity not in totals:
            continue
        locations = message.get("locations")
        count = len(locations) if isinstance(locations, list) else 0
        extra = message.get("additionalLocations")
        if type(extra) is int and extra > 0:
            count += extra
        totals[severity] += max(count, 1)
    return totals["FATAL"], totals["ERROR"], totals["WARNING"]


def first_error(messages: object) -> str | None:
    """One diagnostic for display, independent of the aggregated gate counts."""
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict) or message.get("severity") != "ERROR":
            continue
        code = message.get("ID")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z]{3}-\d{3}", code):
            continue
        locations = message.get("locations")
        for loc in locations if isinstance(locations, list) else ():
            if not isinstance(loc, dict):
                continue
            path = loc.get("path")
            line = loc.get("line")
            if isinstance(path, str) and path:
                suffix = f" line {line}" if type(line) is int and line > 0 else ""
                return f"{code} in {path!r}{suffix}"
        return code
    return None


def first_finding(messages: object) -> dict | None:
    """The first FATAL or ERROR finding, structured and bounded to one entry
    (issue #226): the candidate finding a rejected repair's report can name
    without retaining the whole message array. The code is the stable part,
    so an entry without a usable location still answers with a null member;
    a located entry carries the member and a positive line when it has one."""
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict):
            continue
        severity = message.get("severity")
        if severity not in ("FATAL", "ERROR"):
            continue
        code = message.get("ID")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z]{3}-\d{3}", code):
            continue
        finding: dict = {"code": code, "severity": severity, "member": None}
        locations = message.get("locations")
        for loc in locations if isinstance(locations, list) else ():
            if not isinstance(loc, dict):
                continue
            path = loc.get("path")
            if not isinstance(path, str) or not path:
                continue
            finding["member"] = path
            line = loc.get("line")
            if type(line) is int and line > 0:
                finding["line"] = line
            break
        return finding
    return None


def epubveri_summary_counts(summary: object) -> tuple[int, int, int] | None:
    """Reject partial counts and suppressed findings that affect the verdict."""
    if not isinstance(summary, dict):
        return None
    counts = (summary.get("fatal"), summary.get("error"), summary.get("warning"))
    suppressed = summary.get("suppressed", [])
    if (
        any(type(count) is not int or count < 0 for count in counts)
        or not isinstance(suppressed, list)
        or any(level not in ("info", "usage") for level in suppressed)
    ):
        return None
    return counts


def first_epubveri_finding(items: object) -> dict | None:
    """`first_finding` for epubveri's convention 0.7 `items` (issue #254)."""
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "finding":
            continue
        code, severity = item.get("code"), item.get("severity")
        if severity not in ("fatal", "error") or not isinstance(code, str) or not code:
            continue
        member = item.get("location")
        located = isinstance(member, str) and bool(member)
        finding: dict = {
            "code": code,
            "severity": severity.upper(),
            "member": member if located else None,
        }
        position = item.get("position")
        line = position.get("line") if isinstance(position, dict) else None
        if located and type(line) is int and line > 0:
            finding["line"] = line
        return finding
    return None


def counts_from_json(
    stdout: str, *, diagnostic: bool = False, evidence: bool = False
) -> CheckResult | None:
    """Parse counts from epubcheck's locale-independent `--json -` output.

    epubcheck 5.x puts the totals under "checker" (nFatal/nError/nWarning,
    verified against 5.3.0). Anything unexpected returns None so the caller
    can fall back to the summary-line regex.
    """
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    checker = data.get("checker") if isinstance(data, dict) else None
    if not isinstance(checker, dict):
        return None
    try:
        errors = int(checker["nError"])
        occurrences = occurrences_from_messages(data.get("messages"))
        fatals_o, errors_o, warnings_o = (
            occurrences if occurrences is not None else (None, None, None)
        )
        return CheckResult(
            int(checker["nFatal"]),
            errors,
            int(checker["nWarning"]),
            first_error(data.get("messages")) if diagnostic and errors else None,
            fatals_o,
            errors_o,
            warnings_o,
            first_finding(data.get("messages")) if evidence else None,
        )
    except (KeyError, TypeError, ValueError):
        return None


def no_worse(before: CheckResult, after: CheckResult) -> bool:
    """The acceptance bar for a repair whose gain epubcheck cannot see: the three
    lossy strips (page numbers, broken tags, watermarks; the dropped-marker count
    rides them) and --fix-cover, whose cover wiring is not a schema finding. Unlike
    `gate`, it does not demand a measured improvement; it only forbids a
    regression: no net-new fatals, and no new errors unless fatals were already
    masking them. The bar the absorbed oceanstrip tool used: 'no more fatals or
    errors than the original'."""
    if after.fatals > before.fatals:
        return False
    if before.fatals == 0 and after.errors > before.errors:
        return False
    return True
