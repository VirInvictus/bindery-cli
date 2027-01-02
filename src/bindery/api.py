"""Bindery's reading and checking commands as typed calls, for other programs.

    from bindery import api

    book = api.Source.of("book.epub")
    result = api.audit(book)
    if result.status != "done":
        print(result.reason)        # not checked, which is not the same as clean
    elif result.clean:
        ...

Every call reads only. It copies the book to a private temporary folder, checks
that the copy has the digest you gave, and works on that copy, so the answer is
about exactly those bytes. Nothing here repairs, tags, installs, saves a
report, changes settings, or uses the network, and nothing is printed.

A call does not raise for a bad book or a missing program: it returns a `Result`
whose `status` says what happened. `clean` is True only when the whole book was
checked and nothing was found.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from . import __version__

if TYPE_CHECKING:
    from ._audit_book import Book

__all__ = [
    "API_VERSION",
    "STATUSES",
    "Result",
    "Source",
    "audit",
    "capabilities",
    "deltas",
    "inspect",
    "listings",
    "quality",
    "render",
    "search",
    "validate",
    "verify",
]

API_VERSION = 1
MAX_SOURCE_BYTES = 2 * 1024 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024

Status = Literal[
    "done", "stale", "refused", "unavailable", "timeout", "too-large", "failed"
]
STATUSES: dict[str, str] = {
    "done": "the call finished; read `clean` and `incomplete`",
    "stale": "the file no longer has the digest you gave",
    "refused": "this file or argument is not accepted",
    "unavailable": "a program the call needs is missing or did not start",
    "timeout": "the validator ran out of time",
    "too-large": "the answer is over `max_bytes`",
    "failed": "the book could not be read, or the validator gave no usable report",
}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@dataclass(frozen=True)
class Source:
    """One EPUB, and the exact bytes you mean by it."""

    path: Path
    sha256: str

    @classmethod
    def of(cls, path: str | os.PathLike[str]) -> Source:
        """The file as it is now. Raises OSError if it cannot be read."""
        digest = hashlib.sha256()
        with _open_regular(Path(path)) as f:
            while chunk := f.read(1 << 20):
                digest.update(chunk)
        return cls(Path(path), digest.hexdigest())


@dataclass(frozen=True)
class Result:
    """What a call found, or why it found nothing."""

    operation: str
    status: Status
    reason: str
    # True: all of it was checked and nothing was found. False: something was.
    # None: the call does not judge, or it could not check everything.
    clean: bool | None
    # Parts of the book that the answer does not cover.
    incomplete: tuple[str, ...]
    sources: tuple[dict[str, str], ...]
    data: dict[str, Any] | None
    api_version: int = API_VERSION
    version: str = __version__

    def to_json(self) -> str:
        """The result as ASCII JSON, so no book text reaches a terminal raw."""
        return json.dumps(asdict(self), sort_keys=True)


class _Stop(Exception):
    """End the call with this status."""

    def __init__(self, status: Status, reason: str) -> None:
        super().__init__(reason)
        self.status: Status = status


@dataclass
class _Answer:
    data: dict[str, Any]
    incomplete: list[str]
    clean: bool | None = None


def _open_regular(path: Path):
    # Not blocking, so a pipe or device is refused and not waited for.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{path} is not a regular file")
    return os.fdopen(fd, "rb")


def _take(source: Source, target: Path) -> None:
    """Copy the source and check the copy, so no later change can matter."""
    digest, size = hashlib.sha256(), 0
    try:
        with _open_regular(Path(source.path)) as f, target.open("xb") as out:
            while chunk := f.read(1 << 20):
                size += len(chunk)
                if size > MAX_SOURCE_BYTES:
                    raise _Stop("refused", "the file is over the size limit")
                digest.update(chunk)
                out.write(chunk)
    except OSError as e:
        raise _Stop("refused", f"cannot read the file: {e.strerror or e}") from e
    if digest.hexdigest() != source.sha256.lower():
        raise _Stop("stale", "the file does not have the digest you gave")


def _call(
    operation: str,
    sources: tuple[Source, ...],
    work: Callable[..., _Answer],
    max_bytes: int = MAX_RESULT_BYTES,
) -> Result:
    from ._protection import ProtectedBook
    from ._verify import VerifyRefused
    from .validate import OracleFailure, OracleTimeout

    about = tuple({"path": str(s.path), "sha256": s.sha256} for s in sources)
    status: Status = "failed"
    with tempfile.TemporaryDirectory(prefix="bindery-api-") as directory:
        copies = [Path(directory) / f"book{i}.epub" for i in range(1, len(sources) + 1)]
        try:
            for source, copy in zip(sources, copies, strict=True):
                _take(source, copy)
            answer = work(*copies)
            data = _plain(answer.data)
            size = len(json.dumps(data))
            if size > max_bytes:
                raise _Stop(
                    "too-large",
                    f"the answer has {size} bytes; the limit is {max_bytes}",
                )
            return Result(
                operation,
                "done",
                "",
                answer.clean
                if answer.clean is False or not answer.incomplete
                else None,
                tuple(answer.incomplete),
                about,
                data,
            )
        except _Stop as e:
            status, problem = e.status, e
        except (ProtectedBook, ValueError) as e:
            status, problem = "refused", e
        except OracleTimeout as e:
            status, problem = "timeout", e
        except (OracleFailure, VerifyRefused) as e:
            problem = e
        except Exception as e:
            problem = RuntimeError(f"{type(e).__name__}: {e}")
        reason = " ".join(_ANSI_RE.sub("", str(problem)).split())
        for source, copy in zip(sources, copies, strict=True):
            reason = reason.replace(str(copy), str(source.path))
    return Result(operation, status, reason, None, (), about, None)


def _plain(value: Any) -> Any:
    """`value` as JSON types, without terminal colors."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        rows = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [_plain(v) for v in rows]
    if isinstance(value, str):
        return _ANSI_RE.sub("", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _load(path: Path) -> tuple[Book, list[str]]:
    """The book, and what in it could not be read."""
    from ._audit_book import load_book

    try:
        book = load_book(path)
    except Exception as e:
        problem = f"cannot read the book: {type(e).__name__}: {e}"
        raise _Stop("failed", problem) from e
    missing = []
    for rows, what in (
        (book.corrupt, "damaged"),
        (book.encrypted, "encrypted"),
    ):
        if rows:
            missing.append(f"{len(rows)} {what} file(s) in the book")
    if book.extra_docs_truncated:
        missing.append("some documents outside the reading order")
    return book, missing


def _cut(data: Any, where: str = "") -> list[str]:
    """The lists in `data` that say they were cut short."""
    found = []
    if isinstance(data, dict):
        if data.get("truncated") is True:
            found.append(f"{where or 'the answer'} is cut short")
        for key, value in data.items():
            found += _cut(value, f"{where}.{key}" if where else str(key))
    return found


def inspect(source: Source, *, max_bytes: int = MAX_RESULT_BYTES) -> Result:
    """The manifest, reading order, contents, and references, as `inspect` has them."""

    def work(path: Path) -> _Answer:
        from ._graph import build_graph

        book, missing = _load(path)
        graph = build_graph(book)
        return _Answer({"graph": graph}, missing + _cut(graph))

    return _call("inspect", (source,), work, max_bytes)


def capabilities(source: Source) -> Result:
    """What Bindery can safely do to this book, as `capabilities` has it."""

    def work(path: Path) -> _Answer:
        from ._capabilities import capabilities_document

        book, missing = _load(path)
        return _Answer(capabilities_document(book), missing)

    return _call("capabilities", (source,), work)


def search(
    source: Source,
    query: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
    max_hits: int | None = None,
    context_chars: int | None = None,
) -> Result:
    """Find a passage. No hits with an empty `incomplete` means it is not there."""

    def work(path: Path) -> _Answer:
        from ._passages import DEFAULT_CONTEXT_CHARS, DEFAULT_HITS, search_passages

        book, missing = _load(path)
        data = search_passages(
            book,
            query,
            regex=regex,
            case_sensitive=case_sensitive,
            max_hits=DEFAULT_HITS if max_hits is None else max_hits,
            context_chars=DEFAULT_CONTEXT_CHARS
            if context_chars is None
            else context_chars,
        )
        coverage = data["coverage"]
        if coverage["hit_cap_reached"]:
            missing.append("there are more hits than the limit")
        if coverage["time_limit_reached"]:
            missing.append("the pattern was too slow for some documents")
        return _Answer(data, missing)

    return _call("search", (source,), work)


def listings(source: Source, *, max_bytes: int = MAX_RESULT_BYTES) -> Result:
    """Code samples, sample files, and links to code. Holds no code."""

    def work(path: Path) -> _Answer:
        from ._listings import inventory

        book, missing = _load(path)
        data = inventory(path, book)
        coverage = data["coverage"]
        for key in ("unreadable", "partly_read", "stylesheets_unread"):
            if coverage[key]:
                missing.append(f"{len(coverage[key])} file(s) {key.replace('_', ' ')}")
        return _Answer(data, missing + _cut(data))

    return _call("listings", (source,), work, max_bytes)


def quality(
    source: Source,
    *,
    profile: str | None = None,
    validator_record: dict[str, Any] | None = None,
) -> Result:
    """The `audit quality` grade. A grade is not a verdict, so `clean` is None."""

    def work(path: Path) -> _Answer:
        from ._audit_shape import (
            DEFAULT_MAX_DOC_CHARS,
            DEFAULT_MIN_CHARS,
            DEFAULT_THIN_CHARS,
        )
        from ._quality import grade_quality

        book, missing = _load(path)
        grade = grade_quality(
            book,
            profile_override=profile,
            validator_record=validator_record,
            max_doc_chars=DEFAULT_MAX_DOC_CHARS,
            min_chars=DEFAULT_MIN_CHARS,
            thin_chars=DEFAULT_THIN_CHARS,
        )
        missing += [
            f"{name} is unknown"
            for name, row in grade["dimensions"].items()
            if not row["known"]
        ]
        return _Answer({"grade": grade}, missing)

    return _call("quality", (source,), work)


def audit(source: Source, checks: tuple[str, ...] | None = None) -> Result:
    """Run the content and archive checks: all of them, or those you name."""

    def work(path: Path) -> _Answer:
        from .audit import ALL, audit_book

        unknown = sorted(set(checks or ()) - set(ALL))
        if unknown:
            raise ValueError(f"no such check: {', '.join(unknown)}")
        book, missing = _load(path)
        record = audit_book(book, list(ALL if checks is None else checks))
        return _Answer(record, missing, record["status"] == "clean")

    return _call("audit", (source,), work)


def validate(
    source: Source, *, oracle: Literal["epubcheck", "epubveri"] = "epubcheck"
) -> Result:
    """Run an installed validator. `clean` means no fatal errors and no errors."""

    def work(path: Path) -> _Answer:
        from ._doctor import _probe_version
        from ._oracle_launcher import probe_epubveri
        from ._reports import counts_record
        from .validate import epubcheck_available, run_epubcheck, run_epubveri

        if oracle == "epubcheck":
            if not epubcheck_available():
                raise _Stop("unavailable", "epubcheck was not found")
            version = _probe_version(["epubcheck", "--version"])
            counts = run_epubcheck(path, evidence=True)
        elif oracle == "epubveri":
            probed = probe_epubveri()
            if probed is None:
                raise _Stop("unavailable", "a supported epubveri was not found")
            binary, version = probed
            counts = run_epubveri(
                path, binary=binary, report_failure=True, evidence=True
            )
        else:
            raise ValueError(f"no such validator: {oracle}")
        if counts is None:
            raise _Stop("failed", f"{oracle} gave no usable report")
        data = {
            "oracle": oracle,
            "oracle_version": version,
            "counts": counts_record(counts),
            "first_finding": counts.finding,
        }
        return _Answer(data, [], not (counts.fatals or counts.errors))

    return _call("validate", (source,), work)


def verify(source: Source, candidate: Source, *, max_rows: int = 40) -> Result:
    """Did an edit keep the content? `clean` is False when something was lost."""

    def work(before: Path, after: Path) -> _Answer:
        from ._verify import compare_books

        if max_rows < 0:
            raise ValueError("max_rows cannot be negative")
        report = compare_books(before, after, max_rows=max_rows)
        for key in ("source", "candidate"):
            del report[key]  # the copies; `sources` names the real files
        coverage = report["text"]["coverage"]
        missing = [
            f"some documents of the {side}"
            for side in ("source", "candidate")
            if coverage[f"{side}_docs_truncated"]
        ]
        return _Answer(report, missing, report["verdict"] != "loss")

    return _call("verify", (source, candidate), work)


def render(
    source: Source, candidate: Source, *, expect: frozenset[str] = frozenset()
) -> Result:
    """Does the same text still look the same, in an installed Chrome or Chromium?"""

    def work(before: Path, after: Path) -> _Answer:
        from ._render import KINDS, compare_rendering

        if unknown := sorted(set(expect) - set(KINDS)):
            raise ValueError(f"no such kind of change: {', '.join(unknown)}")
        for path in (before, after):
            _load(path)  # so that a damaged book is not called a missing browser
        data = compare_rendering(before, after, expect=frozenset(expect))
        if data["status"] == "skipped":
            raise _Stop("unavailable", data["reason"])
        missing = _cut(data)
        if data["verdict"] == "unproven":
            missing.append("some passages were not compared")
        return _Answer(data, missing, data["verdict"] != "changed")

    return _call("render", (source, candidate), work)


def deltas(before: dict[str, Any], after: dict[str, Any]) -> Result:
    """Compare two EPUBCheck JSON reports that you already have."""

    def work() -> _Answer:
        from ._deltas import finding_delta

        for record in (before, after):
            # Without `messages` a report would read as one with no findings.
            if not (
                isinstance(record, dict) and isinstance(record.get("messages"), list)
            ):
                raise ValueError("a report is not in EPUBCheck's JSON format")
        delta = finding_delta(before, after)
        return _Answer({"delta": delta}, _cut(delta))

    return _call("deltas", (), work)
