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

Scope: any number of spine documents per plan, in spine order, split at
heading elements only (h1..h3 -- the chapter grammar the #289 census
already reports). Reordering, merges, and nav hierarchy rebuilds are
refused here with explicit messages.

The offsets are RAW character offsets into the decoded document text
(``book.docs[doc]``) -- the same string the engine slices -- and every
offset points AT a heading start tag, so an executed split never cuts
inside an element. A heading inside another element (a ``<div>`` or
``<section>`` wrapper) is not a split point: cutting there would leave the
wrapper open in one output and closed in the next. The scanner mirrors the
graph's tag-soup tolerance: an unparseable document reports what it found
and flags partial.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._capabilities import SPLIT_REFUSALS, classify_profile, surgery_refusals
from ._verify import VOID_TAGS

if TYPE_CHECKING:
    from bindery._audit_book import Book

PLAN_VERSION = 1
_HEADING_RE = re.compile(r"^h[1-3]$", re.IGNORECASE)
_CONTEXT_CHARS = 60
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

__all__ = [
    "PLAN_VERSION",
    "HeadingAnchor",
    "DocumentScan",
    "scan_document",
    "scan_heading_anchors",
    "draft_plan",
    "load_plan",
    "validate_plan",
    "PlanError",
    "approval_problem",
]


class PlanError(ValueError):
    """A plan the schema or the source bytes refuse."""


@dataclass(frozen=True)
class HeadingAnchor:
    offset: int  # raw char offset of the heading's START TAG
    level: int
    text: str  # collapsed heading text
    id: str | None


class DocumentScan(HTMLParser):
    """One pass over a content document: the body's bounds, the raw offset
    of every h1..h3 start tag and the element it is nested in, and each
    heading's collapsed text and id. Offsets index the text as given, so
    comments, CDATA, and scripts never pose as markup. Tolerates tag
    soup like the graph's DocScan; a failed scan keeps what it found
    and flags partial."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.text = text
        self.line_starts = [0]
        for i, ch in enumerate(text):
            if ch == "\n":
                self.line_starts.append(i + 1)
        # The body's tag, content, and end: None when it has none.
        self.body_tag: int | None = None
        self.body_start: int | None = None
        self.body_end: int | None = None
        # Every h1..h3 start tag's offset -> the innermost element open
        # around it inside the body, or None for a direct child.
        self.heading_parents: dict[int, str | None] = {}
        self._elements: list[str] = []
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
        if low == "body" and self.body_tag is None:
            self.body_tag = self._offset()
            self.body_start = self.body_tag + len(self.get_starttag_text() or "")
            return
        if _HEADING_RE.match(low):
            attr = dict(attrs)
            self._open = (self._offset(), int(low[1]), attr.get("id"), [])
            self.heading_parents[self._offset()] = (
                self._elements[-1] if self._elements else None
            )
        if self.body_tag is not None and low not in VOID_TAGS:
            self._elements.append(low)

    def handle_endtag(self, tag):
        low = tag.lower()
        if low == "body":
            self.body_end = self._offset()
        elif self._elements and low not in VOID_TAGS:
            # Only a properly nested document has cuttable headings: after a
            # stray end tag everything that follows reads as nested.
            if self._elements[-1] == low:
                self._elements.pop()
        if _HEADING_RE.match(tag.lower()) and self._open is not None:
            offset, level, anchor_id, chunks = self._open
            self._open = None
            text = " ".join("".join(chunks).split())
            if text:
                self.anchors.append(HeadingAnchor(offset, level, text, anchor_id))

    def handle_data(self, data):
        if self._open is not None:
            self._open[3].append(data)

    def starts_empty(self, offset: int) -> bool:
        """True when nothing but whitespace and comments sits between the
        start of the body and `offset`."""
        lead = self.text[self.body_start or 0 : offset]
        return not _COMMENT_RE.sub("", lead).strip()

    def feed_text(self) -> None:
        try:
            self.feed(self.text)
            self.close()
        except Exception:
            self.partial = True


def scan_document(doc_text: str) -> DocumentScan:
    """The scan drafting, validation, and the engine all read."""
    scanner = DocumentScan(doc_text)
    scanner.feed_text()
    return scanner


def scan_heading_anchors(doc_text: str) -> tuple[list[HeadingAnchor], bool]:
    """(anchors, partial) for one decoded document, in document order."""
    scanner = scan_document(doc_text)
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
    engine refuses anything else. Headings nested in another element
    cannot be split points: they are left out and counted."""
    if book.opf is None:
        raise PlanError("the book's package does not parse; nothing to plan against")
    _refuse_unsafe(book)
    if doc not in book.spine:
        raise PlanError(f"{doc!r} is not a spine document of this book")
    _refuse_navigation(doc, book)
    doc_text = book.docs.get(doc, "")
    scan = scan_document(doc_text)
    # A boundary at the very start of the body would cut an EMPTY first
    # chapter (the census has the same rule: the document's first
    # heading IS its start, not a split point).
    candidates = [
        a for a in scan.anchors if a.level in levels and not scan.starts_empty(a.offset)
    ]
    chosen = [a for a in candidates if scan.heading_parents[a.offset] is None]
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
        "partial_scan": scan.partial,
        "nested_headings_skipped": len(candidates) - len(chosen),
        "note": "draft: approve boundaries explicitly before running",
    }


def _stem_of(doc: str) -> str:
    """The document's own name in the characters a plan's output_stem allows."""
    stem = doc.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-")


def _refuse_navigation(doc: str, book: Book) -> None:
    if doc == book.nav:
        raise PlanError(
            f"{doc!r} is the book's navigation document, and a package can "
            "declare only one"
        )


def load_plan(path: str | Path) -> dict[str, Any]:
    """Read a plan file. JSON syntax and the top-level shape are
    checked here; byte-binding and fingerprints are `validate_plan`."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise PlanError(f"cannot read plan {path}: {e.strerror or e}") from None
    except (ValueError, RecursionError) as e:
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
    if plan.get("kind", "split") != "split":
        raise PlanError(f"this is a {plan['kind']} plan; `bindery restructure` runs it")
    if plan.get("source_sha256") != source_sha256:
        raise PlanError(
            "the plan's source_sha256 does not match this file: the plan is "
            "bound to the exact bytes it was authored against"
        )
    _refuse_unsafe(book)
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
        _refuse_navigation(doc, book)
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


def approval_problem(row: dict[str, Any]) -> str | None:
    """Why one planned change lacks a named person's approval, or None."""
    if row.get("approved") is not True:
        return (
            " is not approved. A plan runs only on explicit approval of each "
            "change; there is no approve-all."
        )
    approver = row.get("approver")
    if not isinstance(approver, str) or not approver.strip():
        return ".approver must name who approved it"
    return None


def _refuse_unsafe(book: Book) -> None:
    """Scripts, synchronized audio, and a second package each depend on
    positions or files a cut would change (#318)."""
    if refusals := surgery_refusals(classify_profile(book), SPLIT_REFUSALS):
        raise PlanError(f"this book cannot be split: {'; '.join(refusals)}")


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
    scan = scan_document(doc_text)
    if scan.body_start is None or scan.body_end is None:
        raise PlanError(f"{where}: {doc!r} has no complete <body>; nothing to split")
    prev = -1
    for index, boundary in enumerate(boundaries):
        where_b = f"{where}.boundaries[{index}]"
        if not isinstance(boundary, dict):
            raise PlanError(f"{where_b} must be an object")
        offset = boundary.get("offset")
        if type(offset) is not int or offset <= prev:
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
        if not scan.body_start <= offset < scan.body_end:
            raise PlanError(f"{where_b}: the offset is outside the document body")
        if offset not in scan.heading_parents:
            raise PlanError(
                f"{where_b}: the offset does not point at a heading start "
                "tag; splits happen at heading elements only"
            )
        parent = scan.heading_parents[offset]
        if parent is not None:
            raise PlanError(
                f"{where_b}: the heading is inside a <{parent}> element, and "
                "a cut there would break the markup; splits happen only at "
                "headings directly under <body>"
            )
        if scan.starts_empty(offset):
            raise PlanError(
                f"{where_b}: the offset sits at the start of the document "
                "body; that boundary would cut an empty first chapter"
            )
        if problem := approval_problem(boundary):
            raise PlanError(f"{where_b}{problem}")
        title = boundary.get("title")
        if not isinstance(title, str) or not title.strip():
            raise PlanError(f"{where_b}.title names the output chapter title")
