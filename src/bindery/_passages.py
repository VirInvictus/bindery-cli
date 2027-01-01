"""Bounded passage search with reproducible evidence locators (#313).

A read-only query over the loader's rendered spine text -- the same
visible-text surface the verify engine compares and the emptytext/OCR
audits measure, computed once per book by `Book.visible_texts()`. A
search answers with HIT ROWS and COVERAGE, never a full-book dump:
each hit names its archive member, spine index, codepoint offsets into
that document's visible text, a bounded context window, and an
advisory heading (the nearest preceding outline heading, located by a
monotone text scan; None when the heading text cannot be found on the
visible surface -- offsets stay the primary locator either way).

The honesty rules: offsets are codepoint indices into the DECODED
VISIBLE TEXT of one document, tied to the searched file's SHA-256 --
a locator is only as valid as the exact bytes it was computed from.
A hit cap stops the scan mid-book and the coverage block says exactly
which documents were scanned, which were skipped (undecodable: the
loader's corrupt/encrypted sets), and which were never reached --
"no match" and "did not look" are different answers. Element-id and
DOM-node locators, off-spine documents, and OCR-uncertainty classes
are later slices on the same engine (recorded here so nobody mistakes
this slice for the whole issue). Nothing writes; nothing executes.

The default match mode is literal (case-insensitive unless
`case_sensitive`), matched against the original text: folding the text
first would shift every offset after a character whose folded form is
longer. `regex=True` accepts any Python pattern up to the length cap.
Python's matcher backtracks and cannot be interrupted, so a pattern like
`(a+)+b` could run for hours on one paragraph: regex matching therefore
happens in a helper process that is stopped after REGEX_SECONDS. What it
found before that is kept, and the coverage block lists every document it
did not finish. Compile errors are strict ValueErrors, not silent empty
results.
"""

from __future__ import annotations

import json
import pickle
import re
import subprocess
import sys
from itertools import islice
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bindery._audit_book import Book

CONTRACT_VERSION = 1

MAX_PATTERN_CHARS = 200
MAX_HITS = 500
DEFAULT_HITS = 100
MAX_CONTEXT_CHARS = 400
DEFAULT_CONTEXT_CHARS = 120
REGEX_SECONDS = 5

__all__ = [
    "CONTRACT_VERSION",
    "MAX_PATTERN_CHARS",
    "MAX_HITS",
    "DEFAULT_HITS",
    "MAX_CONTEXT_CHARS",
    "DEFAULT_CONTEXT_CHARS",
    "REGEX_SECONDS",
    "SearchHelperError",
    "search_passages",
]

# Reads (pattern, flags, hit cap, texts) and prints one JSON line of [start, end]
# spans per text, in order, until the cap is passed.
_REGEX_HELPER = """
import json, pickle, re, sys
from itertools import islice
pattern, flags, cap, texts = pickle.load(sys.stdin.buffer)
matcher, total = re.compile(pattern, flags), 0
for text in texts:
    spans = [m.span() for m in islice(matcher.finditer(text), cap - total + 1)]
    print(json.dumps(spans), flush=True)
    total += len(spans)
    if total >= cap:
        break
"""


class SearchHelperError(RuntimeError):
    """The regex helper process did not run; nothing was searched."""


def _compile(pattern: str, regex: bool, case_sensitive: bool) -> re.Pattern[str]:
    """The matcher: an escaped literal or a bounded regex, ignoring case
    unless told otherwise. Strict on bad input."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern must be a non-empty string")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise ValueError(
            f"pattern of {len(pattern)} chars exceeds the "
            f"{MAX_PATTERN_CHARS}-char bound"
        )
    source = pattern if regex else re.escape(pattern)
    try:
        return re.compile(source, 0 if case_sensitive else re.IGNORECASE)
    except re.error as e:
        raise ValueError(f"pattern does not compile: {e}") from None


def _find_in_doc(
    matcher: re.Pattern[str], text: str, cap: int
) -> list[tuple[int, int]]:
    """Non-overlapping (start, end) spans in one document, at most `cap`."""
    return [m.span() for m in islice(matcher.finditer(text), cap)]


def _regex_spans(
    matcher: re.Pattern[str], texts: list[str], cap: int
) -> tuple[list[list[tuple[int, int]]], bool]:
    """Spans per text from the helper process, and whether time ran out.

    The list is shorter than `texts` when the hit cap or the clock stopped it."""
    payload = pickle.dumps((matcher.pattern, matcher.flags, cap, texts))
    timed_out = False
    try:
        with subprocess.Popen(
            [sys.executable, "-I", "-c", _REGEX_HELPER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as helper:
            try:
                out, err = helper.communicate(payload, timeout=REGEX_SECONDS)
            except subprocess.TimeoutExpired:
                timed_out = True
                helper.kill()
                out, err = helper.communicate()
            except BaseException:
                helper.kill()
                raise
    except OSError as e:
        raise SearchHelperError(f"cannot start the regex helper: {e}") from e
    if helper.returncode and not timed_out:
        detail = err.decode("utf-8", "replace").strip().splitlines()
        raise SearchHelperError(
            f"the regex helper failed: {detail[-1] if detail else 'no output'}"
        )
    # A kill can cut the last line short; only finished lines count.
    lines = out.split(b"\n")[:-1]
    return [[(a, b) for a, b in json.loads(line)] for line in lines], timed_out


def _nearest_heading(heading_texts: list[str], text: str, at: int) -> str | None:
    """The nearest outline heading at or before offset `at`, located by
    a monotone scan of the visible text (advisory context, never the
    primary locator). Both strings come from the same document, so the
    match is exact and its offset is comparable with `at`."""
    cursor = 0
    best: str | None = None
    for heading in heading_texts:
        if not heading:
            continue
        found = text.find(heading, cursor)
        if found < 0:
            continue
        if found > at:
            break
        best = heading
        cursor = found + len(heading)
    return best


def search_passages(
    book: Book,
    pattern: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
    max_hits: int = DEFAULT_HITS,
    context_chars: int = DEFAULT_CONTEXT_CHARS,
) -> dict[str, Any]:
    """Search one loaded book's rendered spine text. The returned
    envelope carries the query echo, the bounded hits, and the coverage
    block that separates no-match from did-not-look."""
    if type(max_hits) is not int or not 1 <= max_hits <= MAX_HITS:
        raise ValueError(f"max_hits must be 1..{MAX_HITS}")
    if type(context_chars) is not int or not 1 <= context_chars <= MAX_CONTEXT_CHARS:
        raise ValueError(f"context_chars must be 1..{MAX_CONTEXT_CHARS}")
    matcher = _compile(pattern, regex, case_sensitive)

    undecodable = set(book.corrupt) | set(book.encrypted)
    hits: list[dict[str, Any]] = []
    scanned: list[str] = []
    skipped = [
        {"member": doc, "reason": "undecodable"}
        for doc in book.spine
        if doc in undecodable
    ]
    truncated_hit_cap = timed_out = False
    visible = book.visible_texts() if book.spine else []
    spans_by_index: dict[int, list[tuple[int, int]]] = {}
    unfinished: set[int] = set()
    if regex:
        wanted = [
            (index, visible[index])
            for index, doc in enumerate(book.spine)
            if doc not in undecodable and index < len(visible) and visible[index]
        ]
        if wanted:
            found_spans, timed_out = _regex_spans(
                matcher, [text for _, text in wanted], max_hits
            )
            indexes = [index for index, _ in wanted]
            spans_by_index = dict(zip(indexes, found_spans, strict=False))
            if timed_out:
                unfinished = set(indexes[len(found_spans) :])
    for index, doc in enumerate(book.spine):
        if len(hits) >= max_hits:
            truncated_hit_cap = True
            break
        if doc in undecodable:
            continue
        if index in unfinished:
            continue
        text = visible[index] if index < len(visible) else ""
        scanned.append(doc)
        if not text:
            continue
        room = max_hits - len(hits) + 1
        found = (
            spans_by_index.get(index, [])
            if regex
            else _find_in_doc(matcher, text, room)
        )
        if len(hits) + len(found) > max_hits:
            found = found[: max_hits - len(hits)]
            truncated_hit_cap = True
        if not found:
            continue
        headings = _headings_for(book, doc)
        for start, end in found:
            lo = max(0, start - context_chars)
            hi = min(len(text), end + context_chars)
            hits.append(
                {
                    "member": doc,
                    "spine_index": index,
                    "offset": start,
                    "end": end,
                    "match": text[start:end],
                    "context": text[lo:hi],
                    "context_offset": lo,
                    "heading": _nearest_heading(headings, text, start),
                }
            )
    matches_total = len(hits)
    # Documents after the hit cap were not searched for that reason, even when
    # the clock also ran out on them.
    late = [] if truncated_hit_cap else [book.spine[i] for i in sorted(unfinished)]
    timed_out = bool(late)
    return {
        "query": {
            "pattern": pattern,
            "regex": regex,
            "case_sensitive": case_sensitive,
            "max_hits": max_hits,
            "context_chars": context_chars,
        },
        "hits": hits,
        "matches_total": matches_total,
        "coverage": {
            "contract_version": CONTRACT_VERSION,
            "surface": "visible_text_per_spine_doc",
            "spine_docs": len(book.spine),
            "docs_scanned": len(scanned),
            "docs_skipped_undecodable": len(skipped),
            "skipped": skipped,
            "docs_not_scanned_hit_cap": len(book.spine)
            - len(scanned)
            - len(skipped)
            - len(late),
            "hit_cap_reached": truncated_hit_cap,
            "docs_not_scanned_time_limit": len(late),
            "not_scanned_time_limit": late,
            "time_limit_reached": timed_out,
            "no_match": matches_total == 0 and not truncated_hit_cap and not timed_out,
            "locators": "member + spine_index + visible-text offsets; "
            "heading advisory; element-id and DOM-node locators are later slices",
        },
    }


def _headings_for(book: Book, doc: str) -> list[str]:
    """The document's outline heading texts. The loader retains decoded
    documents; the outline scan is the graph's, rebuilt here only when
    the caller did not hand one in (single scan per document, cached by
    the caller when searching repeatedly)."""
    from bindery._graph import scan_content

    text = book.docs.get(doc) or ""
    if not text:
        return []
    return [h.get("text", "") for h in scan_content(text).headings]
