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

    def __str__(self) -> str:
        return f"{self.fatals}f/{self.errors}e/{self.warnings}w"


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


def counts_from_json(stdout: str, *, diagnostic: bool = False) -> CheckResult | None:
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
        return CheckResult(
            int(checker["nFatal"]),
            errors,
            int(checker["nWarning"]),
            first_error(data.get("messages")) if diagnostic and errors else None,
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
