"""Machine-readable reports shared by the CLI surfaces."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from . import __version__

if TYPE_CHECKING:
    from .validate import CheckResult


def plan_digest(plan: dict[str, Any]) -> str:
    """A deterministic digest of a split or repair plan, for receipts."""
    payload = json.dumps(plan, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def review_record(**body: Any) -> dict[str, Any]:
    """The envelope every single-book review verb puts around its JSON."""
    return {"tool": "bindery", "version": __version__, **body}


def file_record(path: Path, sha256: str, size: int | None = None) -> dict[str, Any]:
    """Which file, and exactly which bytes, a record describes."""
    record: dict[str, Any] = {"path": str(path), "sha256": sha256}
    return record if size is None else {**record, "bytes": size}


@dataclass
class Outcome:
    epub: Path
    status: str
    before: CheckResult | None
    after: CheckResult | None
    summary: str
    # Phase 1 and CalibreQuarry use this data directly for consent decisions.
    fixes: dict[str, int] = field(default_factory=dict)
    ncx_uid_synced: bool = False
    watermark_refusals: int = 0
    renamed_entries: dict[str, str] = field(default_factory=dict)
    oracle_error: str | None = None
    # The exact bytes the run read and the exact bytes the gate judged; an
    # install refuses anything else (issue #319).
    source_sha256: str | None = None
    candidate_sha256: str | None = None
    # What the opt-in iterative repair tried; None when it did not run.
    iterative: IterativeReport | None = None


class CheckCounts(TypedDict):
    fatals: int
    errors: int
    warnings: int
    # Per-site counts beside the aggregated ones (#188); present only when
    # the oracle reported them (the epubcheck paths, never epubveri).
    fatals_occurrences: NotRequired[int]
    errors_occurrences: NotRequired[int]
    warnings_occurrences: NotRequired[int]


class Attempt(TypedDict):
    """One validated candidate of an iterative repair."""

    flag: str | None  # None is the default fixes on their own
    result: Literal["accepted", "rejected", "equal", "error"]
    before: CheckCounts | None
    after: CheckCounts | None
    fixes: dict[str, int]
    reason: NotRequired[str]
    finding: NotRequired[dict]


class IterativeReport(TypedDict):
    attempts: list[Attempt]
    no_op: int
    passes: int
    stop_reason: str


class RepairMeasurements(TypedDict):
    before: CheckCounts | None
    after: CheckCounts | None
    summary: str
    fixes: dict[str, int]
    ncx_uid_synced: bool
    watermark_refusals: int
    source_sha256: str | None
    candidate_sha256: str | None
    iterative: NotRequired[IterativeReport]


class LibraryBookRecord(RepairMeasurements):
    path: str
    status: str
    applied: bool
    first_error: NotRequired[str]


class RepairRecord(LibraryBookRecord):
    mode: Literal["repair"]
    output: str | None
    error: NotRequired[str]
    oracle: NotRequired[Literal["epubveri"]]
    reverted_flags: NotRequired[list[str]]
    evidence: NotRequired[dict | None]


def counts_record(result: CheckResult | None) -> CheckCounts | None:
    if result is None:
        return None
    counts: CheckCounts = {
        "fatals": result.fatals,
        "errors": result.errors,
        "warnings": result.warnings,
    }
    if result.fatals_occurrences is not None:
        counts["fatals_occurrences"] = result.fatals_occurrences
    if result.errors_occurrences is not None:
        counts["errors_occurrences"] = result.errors_occurrences
    if result.warnings_occurrences is not None:
        counts["warnings_occurrences"] = result.warnings_occurrences
    return counts


def _measurements(outcome: Outcome) -> RepairMeasurements:
    measurements: RepairMeasurements = {
        "before": counts_record(outcome.before),
        "after": counts_record(outcome.after),
        "summary": outcome.summary,
        "fixes": outcome.fixes,
        "ncx_uid_synced": outcome.ncx_uid_synced,
        "watermark_refusals": outcome.watermark_refusals,
        "source_sha256": outcome.source_sha256,
        "candidate_sha256": outcome.candidate_sha256,
    }
    if outcome.iterative is not None:
        measurements["iterative"] = outcome.iterative
    return measurements


def measured_residual(status: str, fatals: int | None, errors: int | None) -> bool:
    """A flagged book the sweep did not measurably improve (issues #62, #191):
    a no-change or equal record whose sweep measurement carried errors or
    fatals. The oracle flagged the book and nothing measurably changed, so
    the trouble exit counts it and phase 1 reports the book problem.
    Warnings-only residuals stay clean, and a None measurement (the
    standalone probe's null-count nochange) never counts. This is the one
    place the rule lives; the library runner and the phase reports adapt
    their own representations to it (issue #201), so the next status the
    rule grows onto is a one-line change here.
    """
    if status not in ("nochange", "equal"):
        return False
    return (fatals is not None and fatals > 0) or (errors is not None and errors > 0)


def library_record(outcome: Outcome, *, applied: bool) -> LibraryBookRecord:
    record: LibraryBookRecord = {
        "path": str(outcome.epub),
        "status": outcome.status,
        **_measurements(outcome),
        "applied": applied,
    }
    # Only Phase 1 asks for this optional candidate diagnostic.
    if outcome.status == "accept" and outcome.after and outcome.after.first_error:
        record["first_error"] = outcome.after.first_error
    return record


def repair_record(outcome: Outcome, output: Path | None) -> RepairRecord:
    return {
        "mode": "repair",
        "path": str(outcome.epub),
        "output": str(output) if output is not None else None,
        "status": outcome.status,
        "applied": False,
        **_measurements(outcome),
    }


def destination_problem(path: str | Path) -> str | None:
    """Why a report could not be written there, checked before a long run."""
    try:
        target = Path(path).expanduser().resolve()
        if target.is_dir():
            return "it is a directory"
        if not target.parent.is_dir():
            return f"no such directory: {target.parent}"
        writable = target if target.exists() else target.parent
        if not os.access(writable, os.W_OK):
            return f"not writable: {writable}"
    except (OSError, RuntimeError) as exc:
        return str(exc)
    return None


def write_json(path: Path, payload: object) -> None:
    write_text(path, json.dumps(payload, indent=2) + "\n")


def write_text(path: Path, text: str) -> None:
    """Replace a report whole, so a failed write keeps the previous one."""
    try:
        target = path.resolve()
    except RuntimeError as exc:
        raise OSError(str(exc)) from exc
    if target.exists() and not (target.is_file() and os.access(target.parent, os.W_OK)):
        # A device, a pipe, or a file in a directory that takes no new names.
        target.write_text(text, encoding="utf-8")
        return
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            file.write(text)
            if mode is not None:
                temporary.chmod(mode)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def report_collision(json_path: str | Path, protected: Iterable[Path]) -> Path | None:
    """The protected path a report destination would overwrite, or None.

    write_json resolves its destination before replacing it, so a relative
    path or symlink alias reaches the same file as its target (issue #193);
    comparing resolved paths is the only comparison that matches the writer.
    """
    try:
        target = Path(json_path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    for path in protected:
        try:
            if path.resolve() == target:
                return path
        except (OSError, RuntimeError):
            continue
    return None


def write_json_report(destination: str, payload: object) -> bool:
    path = Path(destination).expanduser()
    try:
        write_json(path, payload)
    except OSError as exc:
        print(
            f"error: cannot write --json {path}: {exc.strerror or exc}", file=sys.stderr
        )
        return False
    return True


def refuse_destination(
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
