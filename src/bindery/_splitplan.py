"""The reviewed split-plan contract (#290): authoring, validation, and
the schema both the authoring CLI and the execution engine (#291) read.

A plan is a JSON document that says WHERE one spine document splits and
WHAT each output chapter is titled, bound to the exact source bytes
(whole-file SHA-256) and to each boundary's raw text (a context
fingerprint re-verified at run time). A plan is EVIDENCE OF A HUMAN
DECISION: every boundary carries its own ``approved: true`` plus an
``approver`` -- the module refuses to mark a plan approved as a whole
(no blanket approve-all exists anywhere in this file, and no code path
ever sets ``approved`` for you).

Slice-1 scope, stated so nobody mistakes it for the whole issue: one
planned document per plan, split at heading elements only (h1..h3 --
the chapter grammar the #289 census already reports), original document
order preserved. Reordering, multi-document merges, and nav hierarchy
rebuilds are later slices and are refused here with explicit messages.

The offsets are RAW character offsets into the decoded document text
(``book.docs[doc]``) -- the same string the engine slices -- and every
offset points AT a heading start tag, so an executed split never cuts
inside an element. The scanner mirrors the graph's tag-soup tolerance:
an unparseable document reports what it found and flags partial.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bindery._audit_book import Book

PLAN_VERSION = 1
_HEADING_RE = re.compile(r"^h[1-3]$", re.IGNORECASE)
_CONTEXT_CHARS = 60

__all__ = [
    "PLAN_VERSION",
    "HeadingAnchor",
    "scan_heading_anchors",
    "draft_plan",
    "load_plan",
    "validate_plan",
    "PlanError",
]


class PlanError(ValueError):
    """A plan the schema or the source bytes refuse."""


@dataclass(frozen=True)
class HeadingAnchor:
    offset: int  # raw char offset of the heading's START TAG
    level: int
    text: str  # collapsed heading text
    id: str | None


class _HeadingOffsetScanner(HTMLParser):
    """One pass over a content document: the raw offset of every
    h1..h3 start tag, its collapsed text, and its id. Tolerates tag
    soup like the graph's DocScan; a failed scan keeps what it found
    and flags partial."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.text = text
        self.line_starts = [0]
        for i, ch in enumerate(text):
            if ch == "\n":
                self.line_starts.append(i + 1)
        self.anchors: list[HeadingAnchor] = []
        self.partial = False
        self._open: tuple[int, int, str | None, list[str]] | None = None

    def _offset(self) -> int:
        line, col = self.getpos()
        starts = self.line_starts
        base = starts[line - 1] if 0 < line <= len(starts) else 0
        return base + col

    def handle_starttag(self, tag, attrs):
        low = tag.lower()
        if _HEADING_RE.match(low):
            attr = dict(attrs)
            self._open = (self._offset(), int(low[1]), attr.get("id"), [])

    def handle_endtag(self, tag):
        if _HEADING_RE.match(tag.lower()) and self._open is not None:
            offset, level, anchor_id, chunks = self._open
            self._open = None
            text = " ".join("".join(chunks).split())
            if text:
                self.anchors.append(HeadingAnchor(offset, level, text, anchor_id))

    def handle_data(self, data):
        if self._open is not None:
            self._open[3].append(data)

    def feed_text(self) -> None:
        try:
            self.feed(self.text)
            self.close()
        except Exception:
            self.partial = True


def scan_heading_anchors(doc_text: str) -> tuple[list[HeadingAnchor], bool]:
    """(anchors, partial) for one decoded document, in document order."""
    scanner = _HeadingOffsetScanner(doc_text)
    scanner.feed_text()
    return scanner.anchors, scanner.partial


def draft_plan(
    book: Book,
    *,
    doc: str,
    reviewer: str = "",
    levels: tuple[int, ...] = (1, 2, 3),
) -> dict[str, Any]:
    """A DRAFT plan for one spine document: every heading anchor at the
    chosen levels becomes an UNAPPROVED boundary (``approved`` is false
    because a draft is evidence, not a decision). The caller -- a human
    -- deletes boundaries, edits titles, and sets approvals; the
    engine refuses anything else."""
    if book.opf is None:
        raise PlanError("the book's package does not parse; nothing to plan against")
    if doc not in book.spine:
        raise PlanError(f"{doc!r} is not a spine document of this book")
    doc_text = book.docs.get(doc, "")
    anchors, partial = scan_heading_anchors(doc_text)
    chosen = [a for a in anchors if a.level in levels]
    # A boundary at the very start of the body would cut an EMPTY first
    # chapter (the census has the same rule: the document's first
    # heading IS its start, not a split point).
    body_at = doc_text.lower().find("<body")
    body_start = doc_text.find(">", body_at) + 1 if body_at >= 0 else 0
    chosen = [
        a
        for a in chosen
        if a.offset > body_start and doc_text[body_start : a.offset].strip()
    ]
    return {
        "plan_version": PLAN_VERSION,
        "source_sha256": "",
        "created": "",
        "reviewer": reviewer,
        "splits": [
            {
                "doc": doc,
                "output_stem": _stem_of(doc) or "chapter",
                "boundaries": [
                    {
                        "offset": a.offset,
                        "level": a.level,
                        "context": doc_text[a.offset : a.offset + _CONTEXT_CHARS],
                        "title": a.text,
                        "approved": False,
                        "approver": "",
                        "note": "",
                    }
                    for a in chosen
                ],
            }
        ],
        "partial_scan": partial,
        "note": "draft: approve boundaries explicitly before running",
    }


def _stem_of(doc: str) -> str:
    base = doc.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0]


def load_plan(path: str | Path) -> dict[str, Any]:
    """Read a plan file. JSON syntax and the top-level shape are
    checked here; byte-binding and fingerprints are `validate_plan`."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise PlanError(f"plan {path} is not JSON: {e}") from None
    if not isinstance(data, dict):
        raise PlanError(f"plan {path} must be a JSON object")
    if data.get("plan_version") != PLAN_VERSION:
        raise PlanError(
            f"plan {path} carries plan_version {data.get('plan_version')!r}; "
            f"this tool speaks version {PLAN_VERSION}"
        )
    return data


def validate_plan(plan: dict[str, Any], *, source_sha256: str, book: Book) -> list[str]:
    """Full validation against the actual source bytes. Returns the
    planned documents' archive paths in plan order; every refusal is a
    PlanError that says exactly what is wrong. Document reordering
    stays refused (spine order is the reading order); a plan may now
    name SEVERAL spine documents (the #292/#316 slice: restructure a
    monolith and a second flattened doc in one reviewed run)."""
    if plan.get("source_sha256") != source_sha256:
        raise PlanError(
            "the plan's source_sha256 does not match this file: the plan is "
            "bound to the exact bytes it was authored against"
        )
    splits = plan.get("splits")
    if not isinstance(splits, list) or not splits:
        raise PlanError(
            f"the plan carries no splits ({len(splits) if isinstance(splits, list) else 'non-list'})"
        )
    spine_order = {doc: i for i, doc in enumerate(book.spine)}
    seen_docs: set[str] = set()
    last_spine_index = -1
    planned: list[str] = []
    for split_index, split in enumerate(splits):
        where = f"splits[{split_index}]"
        if not isinstance(split, dict):
            raise PlanError(f"{where} must be an object")
        doc = split.get("doc")
        if not isinstance(doc, str) or doc not in book.spine:
            raise PlanError(
                f"{where}: planned doc {doc!r} is not a spine document of this book"
            )
        if doc in seen_docs:
            raise PlanError(f"{where}: {doc!r} is planned twice")
        seen_docs.add(doc)
        if spine_order[doc] <= last_spine_index:
            raise PlanError(
                f"{where}: {doc!r} sits before the previously planned "
                "document in the spine; plans execute in spine order and "
                "never reorder the reading sequence"
            )
        last_spine_index = spine_order[doc]
        planned.append(doc)
        _validate_split(split, book, where=f"{where}")
    return planned


def _validate_split(split: dict[str, Any], book: Book, *, where: str) -> None:
    """One planned document's validation (the per-doc half of the old
    single-doc check; the error paths are unchanged)."""
    doc = split.get("doc")
    stem = split.get("output_stem")
    if not isinstance(stem, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", stem):
        raise PlanError(
            f"{where}.output_stem must be a non-empty [A-Za-z0-9._-]+ file-stem"
        )
    boundaries = split.get("boundaries")
    if not isinstance(boundaries, list) or not boundaries:
        raise PlanError(f"{where} carries no boundaries: nothing to split")
    doc_text = book.docs.get(doc, "")
    prev = -1
    for index, boundary in enumerate(boundaries):
        where_b = f"{where}.boundaries[{index}]"
        if not isinstance(boundary, dict):
            raise PlanError(f"{where_b} must be an object")
        offset = boundary.get("offset")
        if not isinstance(offset, int) or offset <= prev:
            raise PlanError(
                f"{where_b}.offset must be a positive integer, strictly "
                "greater than the previous boundary's"
            )
        prev = offset
        context = boundary.get("context")
        if not isinstance(context, str) or not context:
            raise PlanError(f"{where_b}.context must be a non-empty string")
        actual = doc_text[offset : offset + len(context)]
        if actual != context:
            raise PlanError(
                f"{where_b}: the context fingerprint does not match the "
                "document text at that offset; the plan is stale or the "
                "offset was hand-edited"
            )
        if offset >= len(doc_text) or not _at_heading_start(doc_text, offset):
            raise PlanError(
                f"{where_b}: the offset does not point at a heading start "
                "tag; splits happen at heading elements only"
            )
        if doc_text[:offset].strip() == "":
            raise PlanError(
                f"{where_b}: the offset sits at the start of the document "
                "body; that boundary would cut an empty first chapter"
            )
        if boundary.get("approved") is not True:
            raise PlanError(
                f"{where_b}: boundary is not approved. A split runs only "
                "on explicit per-boundary human approval -- there is no "
                "approve-all."
            )
        approver = boundary.get("approver")
        if not isinstance(approver, str) or not approver.strip():
            raise PlanError(f"{where_b}.approver must name who approved it")
        title = boundary.get("title")
        if not isinstance(title, str) or not title.strip():
            raise PlanError(f"{where_b}.title names the output chapter title")


def _at_heading_start(doc_text: str, offset: int) -> bool:
    """True when `offset` sits at the '<' of an h1..h3 start tag."""
    if doc_text[offset : offset + 2] != "<h":
        return False
    m = _HEADING_RE.match(doc_text[offset + 1 : offset + 3])
    if m is None:
        return False
    tail = doc_text[offset + 3 : offset + 4]
    return tail in (" ", ">", "\t", "\n", "\r")


def plan_digest(plan: dict[str, Any]) -> str:
    """A deterministic digest of the plan content, for receipts."""
    payload = json.dumps(plan, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
