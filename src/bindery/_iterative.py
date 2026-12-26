"""Build a repair one flag at a time after the combined candidate fails."""

from __future__ import annotations

import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ._repair_options import _REPAIRS
from ._reports import Attempt, IterativeReport, Outcome, counts_record
from .epub import RepairFlags, spine_resolution
from .validate import repair_verdict

MAX_ATTEMPTS = 24
MAX_SECONDS = 900

_KEPT = ("accept", "partial")


def repair_iteratively(
    outcome: Outcome,
    work: Path,
    flags: RepairFlags,
    process: Callable[..., Outcome],
    *,
    max_attempts: int = MAX_ATTEMPTS,
    max_seconds: float = MAX_SECONDS,
) -> Outcome:
    """Salvage a repair that failed as a whole by trying each enabled flag alone.

    It runs on a rejected or partial repair, and on one without a measured gain
    while errors remain, where one flag's harm can cancel another's gain.

    `process` is `process_book` bound to the run's validator, and `work` still
    holds the source and candidate that it judged. Every attempt starts from the
    last accepted state and passes the usual gate against it. The result must
    also pass against the original book, so a series of small steps cannot
    reach a state that one step could not. The better file replaces
    `work/repaired.epub`; otherwise the original outcome stands.
    """
    if (
        outcome.status not in ("reject", "partial", "equal")
        or outcome.before is None
        or outcome.after is None  # refused before a candidate existed
    ):
        return outcome
    if outcome.status == "equal" and not (outcome.after.fatals or outcome.after.errors):
        return outcome
    original = work / f"source{outcome.epub.suffix}"
    original_spine = spine_resolution(original)
    resumed = outcome.status == "partial"
    measured = outcome.after if resumed else outcome.before
    digest = outcome.candidate_sha256 if resumed else outcome.source_sha256
    fixes = Counter(outcome.fixes if resumed else {})
    renames = dict(outcome.renamed_entries) if resumed else {}
    uid_synced = resumed and outcome.ncx_uid_synced
    refusals = outcome.watermark_refusals
    status = outcome.status

    # The default fixes run in every attempt, so they go first by themselves, and
    # become the starting point even without a measured gain. A later flag that
    # changes nothing is then a no-op that costs no validation.
    steps: list[tuple[str | None, RepairFlags]] = [(None, RepairFlags())]
    for spec in _REPAIRS:
        name = spec.flag_field or spec.dest
        if getattr(flags, name):
            flag = "--" + spec.dest.replace("_", "-")
            steps.append((flag, replace(RepairFlags(), **{name: True})))

    attempts: list[Attempt] = []
    kept: list[str] = []
    tried: dict[str | None, str | None] = {}
    seen = {outcome.source_sha256, digest}
    no_ops = passes = 0
    stop = "converged"
    deadline = time.monotonic() + max_seconds

    with tempfile.TemporaryDirectory(dir=work) as directory:
        scratch = Path(directory)
        state = scratch / f"state{outcome.epub.suffix}"
        # A copy: a partial candidate is still the answer if nothing improves it.
        shutil.copyfile(work / "repaired.epub" if resumed else original, state)
        # A flag is tried again only after the book has changed under it.
        while stop == "converged" and any(tried.get(f, "") != digest for f, _ in steps):
            passes += 1
            for flag, one in steps:
                if tried.get(flag, "") == digest:
                    continue
                if len(attempts) >= max_attempts:
                    stop = "attempt_budget"
                    break
                if time.monotonic() >= deadline:
                    stop = "time_budget"
                    break
                tried[flag] = digest
                result = process(
                    state, scratch, flags=one, before=measured, before_digest=digest
                )
                if result.status == "nochange":
                    no_ops += 1
                    continue
                reason = None
                overall = "reject"
                if result.status == "error" or result.after is None:
                    stop = "validator_error"
                elif result.status not in _KEPT:
                    reason = (
                        "no measurable gain"
                        if result.status == "equal"
                        else "worse than the last accepted state"
                    )
                elif result.candidate_sha256 in seen:
                    reason = "returns to an earlier state"
                else:
                    overall, *_ = repair_verdict(
                        outcome.before,
                        result.after,
                        dict(fixes + Counter(result.fixes)),
                        original_spine,
                        spine_resolution(scratch / "repaired.epub"),
                    )
                    if overall not in _KEPT:
                        reason = "no better than the original book"
                accepted = overall in _KEPT
                attempt: Attempt = {
                    "flag": flag,
                    "result": "accepted"
                    if accepted
                    else "error"
                    if stop == "validator_error"
                    else "equal"
                    if result.status == "equal"
                    else "rejected",
                    "before": counts_record(measured),
                    "after": counts_record(result.after),
                    "fixes": result.fixes,
                }
                if reason:
                    attempt["reason"] = reason
                if result.after is not None and result.after.finding:
                    attempt["finding"] = result.after.finding
                attempts.append(attempt)
                if stop == "validator_error":
                    break
                if accepted:
                    status = overall
                    kept.append(flag or "default fixes")
                elif flag is not None:
                    continue
                elif result.status != "equal":
                    stop = "default_fixes_rejected"
                    break
                (scratch / "repaired.epub").replace(state)
                measured = result.after
                digest = result.candidate_sha256
                seen.add(digest)
                fixes.update(result.fixes)
                uid_synced |= result.ncx_uid_synced
                renames = _compose(renames, result.renamed_entries)
        report: IterativeReport = {
            "attempts": attempts,
            "no_op": no_ops,
            "passes": passes,
            "stop_reason": stop,
        }
        if not kept:
            return replace(outcome, iterative=report)
        state.replace(work / "repaired.epub")

    summary = ", ".join(f"{name}:{count}" for name, count in fixes.items())
    failed = sum(1 for attempt in attempts if attempt["result"] == "rejected")
    summary += f" (iterative: kept {', '.join(dict.fromkeys(kept))}; {failed} rejected)"
    return replace(
        outcome,
        status=status,
        after=measured,
        summary=summary,
        fixes=dict(fixes),
        ncx_uid_synced=uid_synced,
        watermark_refusals=refusals,
        renamed_entries=renames,
        candidate_sha256=digest,
        iterative=report,
    )


def _compose(first: dict[str, str], second: dict[str, str]) -> dict[str, str]:
    """Entry renames from the original names, through both steps."""
    out = {old: second.get(new, new) for old, new in first.items()}
    middle = set(first.values())
    out.update((old, new) for old, new in second.items() if old not in middle)
    return out
