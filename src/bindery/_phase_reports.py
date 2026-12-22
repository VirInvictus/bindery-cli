"""Summaries and decisions from the acquisition run records."""

from ._repair_options import LOSSY_FIX_MARKERS
from ._reports import measured_residual

# Repair outcomes that mean a phase-1 book is in trouble: the gate rejected the
# candidate repair, the oracle failed, the file could not be read, or the book
# improved but still will not open (partial). A plain reject is a normal, good
# outcome for the repair sweep itself, but in a vetting report it is trouble:
# the book ships as-is and needs eyes before import.
_PHASE1_REPAIR_TROUBLE = frozenset({"reject", "partial"})
_PHASE1_REPAIR_ERROR = frozenset({"error", "unreadable"})


def _accepted_errors(rec: dict) -> int:
    """An accepted candidate can still have errors, even after a fatal clears."""
    if rec.get("status") != "accept":
        return 0
    return (rec.get("after") or {}).get("errors", 0)


def _measured_residual(rec: dict) -> bool:
    """A no-change or equal book whose sweep measurement found errors or
    fatals (issues #62, #191): the oracle flagged it and nothing measurably
    improved -- for nochange no fix applied, for equal the fired fixes
    gained nothing -- so the phase-1 vocabulary must say problem while the
    exit says trouble -- a clean-labeled batch that still exits 2 names
    nothing (review of v1.3.2). The rule itself lives in
    _reports.measured_residual (issue #201); this adapts the serialized
    record to it."""
    before = rec.get("before")
    if not isinstance(before, dict):
        return False
    return measured_residual(
        rec.get("status", ""), before.get("fatals"), before.get("errors")
    )


def _phase1_status(audit_rec: dict | None, repair_rec: dict | None) -> str:
    if audit_rec is not None and audit_rec.get("status") == "error":
        return "error"
    if repair_rec is not None and repair_rec["status"] in _PHASE1_REPAIR_ERROR:
        return "error"
    if repair_rec is not None and (
        repair_rec["status"] in _PHASE1_REPAIR_TROUBLE
        or _measured_residual(repair_rec)
        or _accepted_errors(repair_rec)
    ):
        return "problem"
    if audit_rec is not None and audit_rec.get("status") == "problem":
        return "problem"
    return "clean"


def _phase1_decisions(books: list[dict], apply: bool) -> list[dict]:
    """Open questions a human would be asked, for the calling agent. The run
    verbs never prompt; --non-interactive only declares what is already
    true off a TTY."""
    decisions: list[dict] = []
    manual_wm: list[str] = []
    residuals: dict[str, str] = {}
    for book in books:
        repair = book["repair"]
        if not repair or (apply and not repair.get("applied")):
            continue
        if errors := _accepted_errors(repair):
            label = "error" if errors == 1 else "errors"
            sample = repair.get("first_error")
            residuals[book["path"]] = (
                f"{book['path']!r} still has {errors} validation {label}"
                + (f" (including {sample})" if sample else "")
                + "."
            )
    if not apply:
        pending: list[str] = []
        plain_pending: list[str] = []
        watermarked: list[str] = []
        for b in books:
            r = b["repair"]
            if r is None:
                continue
            fixes = r.get("fixes") or {}
            if r.get("watermark_refusals"):
                manual_wm.append(b["path"])
            if r["status"] in ("accept", "partial"):
                if fixes.get("stripped_watermarks") or fixes.get("dropped_marker"):
                    watermarked.append(b["path"])
                if any(fixes.get(k) for k in LOSSY_FIX_MARKERS):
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
        for decision in decisions:
            issues = [residuals[p] for p in decision["books"] if p in residuals]
            if issues:
                decision["detail"] = (
                    "The repair gate accepted these changes, but validation errors "
                    "remain in the preview. "
                    + " ".join(issues)
                    + " "
                    + decision["detail"]
                )
    else:
        if residuals:
            decisions.append(
                {
                    "decision": "manual_repair",
                    "detail": "Review the applied repairs. "
                    + " ".join(residuals.values()),
                    "books": sorted(residuals),
                }
            )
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
    # Occurrence totals (#188) ride beside the aggregated ones when the run's
    # oracle reported them; a key with no contributing record stays absent,
    # because an absent measurement is not a zero.
    occurrence_fields = (
        "fatals_occurrences",
        "errors_occurrences",
        "warnings_occurrences",
    )

    def measured(b: dict, key: str) -> dict | None:
        v = b.get(key)
        return v if isinstance(v, dict) else None

    def summed(records: list[dict]) -> dict:
        out: dict = {f: sum(d[f] for d in records) for f in fields}
        for f in occurrence_fields:
            # A partially reported scale states no total at all: a sum over
            # only the contributors would read as whole, and a partial total
            # is exactly the mis-tally class #188 closes.
            if records and all(f in d for d in records):
                out[f] = sum(d[f] for d in records)
        return out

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
    return (summed(before), summed(after), summed(projected))
