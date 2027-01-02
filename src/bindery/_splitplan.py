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
block elements. The draft proposes headings only (h1..h3 -- the chapter
grammar the #289 census already reports); for a document without usable
headings (#292) it can list every block as evidence, and a person picks
the cuts. A cut that starts no chapter is a ``continuation`` and has no
title. A document can also be marked ``keep`` or ``re-source``: leaving a
book alone is a reviewed result too. Reordering, merges, and the table of
contents belong to `_structure`.

The offsets are RAW character offsets into the decoded document text
(``book.docs[doc]``) -- the same string the engine slices -- and every
offset points AT a block's start tag, so an executed split never cuts
inside an element. A block inside another element (a ``<section>``, or one
``<div>`` of several) is not a split point: cutting there would leave the
wrapper open in one output and closed in the next. The one exception is a
plain ``<div>`` around the whole document, which every output repeats as
it repeats the body. The scanner mirrors the
graph's tag-soup tolerance: an unparseable document reports what it found
and flags partial.
"""

from __future__ import annotations

import html
import json
import posixpath
import re
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import unquote

from ._archive import resolve_href
from ._capabilities import SPLIT_REFUSALS, classify_profile, surgery_refusals
from ._graph import build_graph
from ._verify import VOID_TAGS

if TYPE_CHECKING:
    from bindery._audit_book import Book

PLAN_VERSION = 1
_HEADING_RE = re.compile(r"^h[1-3]$", re.IGNORECASE)
_CONTEXT_CHARS = 60
_MAX_WRAPPERS = 4
_MEANING_ATTRS = frozenset({"epub:type", "role", "itemscope", "aria-label"})
# A cut before an inline element could divide a sentence.
_BLOCK_TAGS = frozenset(
    "address article aside blockquote center details div dl fieldset figure footer "
    "form h1 h2 h3 h4 h5 h6 header hgroup hr main nav ol p pre section table "
    "ul".split()
)
_MAX_EXCERPT = 70
_IMAGE_RE = re.compile(r"<(?:img|(?:\w+:)?image)\b", re.I)
_BREAK_RE = re.compile(r"(?:page-)?break-(?:before|after)\s*:\s*(?!auto|avoid)", re.I)
DECISIONS = ("split", "keep", "re-source")
BOUNDARY_KINDS = ("chapter", "continuation")
# Attributes that name an element of the same file by id.
_LOCAL_REFERENCE_RE = re.compile(
    r"""\s(?:aria-(?:activedescendant|controls|describedby|details|errormessage"""
    r"""|flowto|labelledby|owns)|for|headers|list|usemap)\s*=\s*"""
    r"""(?:"([^"]*)"|'([^']*)')|url\(\s*["']?#([^"')]+)|"""
    r"""<(?:[\w.-]+:)?use\b[^>]*?\s(?:xlink:)?href\s*=\s*["']#([^"']+)"""
)
_ID_RE = re.compile(r"""\s(?:xml:)?(?:id|name)\s*=\s*["']([^"']*)["']""")
_TAGS_RE = re.compile(r"<[^>]*>")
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


class Block(NamedTuple):
    """One element a cut may start at."""

    offset: int
    tag: str
    attrs: dict[str, str | None]


class DocumentScan(HTMLParser):
    """One pass over a content document: the body's bounds, the raw offset
    of every h1..h3 start tag and the element it is nested in, and each
    heading's collapsed text and id. Offsets index the text as given, so
    comments, CDATA, and scripts never pose as markup. Tolerates tag
    soup like the graph's DocScan; a failed scan keeps what it found
    and flags partial.

    The frame is what every piece of a split repeats: the body, and each
    plain <div> that holds the whole content of the one around it. A cut
    happens only between elements directly inside the frame."""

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
        self.frame_start: int | None = None
        self.frame_end: int | None = None
        # The elements directly inside the frame, in order.
        self.blocks: list[Block] = []
        # Open elements as (tag, offset); the offset names the element.
        self._elements: list[tuple[str, int]] = []
        self._children: dict[int | None, list[Block]] = {}
        self._loose_text: set[int | None] = set()
        self._ends: dict[int, int] = {}
        self._contents: dict[int, int] = {}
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
                self._elements[-1][0] if self._elements else None
            )
        if self.body_tag is None or self.body_end is not None:
            return
        offset = self._offset()
        if len(self._elements) <= _MAX_WRAPPERS:
            holder = self._elements[-1][1] if self._elements else None
            self._children.setdefault(holder, []).append(
                Block(offset, low, dict(attrs))
            )
            self._contents[offset] = offset + len(self.get_starttag_text() or "")
        if low not in VOID_TAGS:
            self._elements.append((low, offset))

    def handle_endtag(self, tag):
        low = tag.lower()
        if low == "body":
            self.body_end = self._offset()
        elif self._elements and low not in VOID_TAGS:
            # Only a properly nested document has cuttable headings: after a
            # stray end tag everything that follows reads as nested.
            if self._elements[-1][0] == low:
                self._ends[self._elements.pop()[1]] = self._offset()
        if _HEADING_RE.match(tag.lower()) and self._open is not None:
            offset, level, anchor_id, chunks = self._open
            self._open = None
            text = " ".join("".join(chunks).split())
            if text:
                self.anchors.append(HeadingAnchor(offset, level, text, anchor_id))

    def handle_data(self, data):
        if self._open is not None:
            self._open[3].append(data)
        inside = self.body_tag is not None and self.body_end is None
        if inside and len(self._elements) <= _MAX_WRAPPERS and data.strip():
            self._loose_text.add(self._elements[-1][1] if self._elements else None)

    def starts_empty(self, offset: int) -> bool:
        """True when nothing but whitespace and comments sits between the
        start of the frame and `offset`."""
        lead = self.text[self.frame_start or 0 : offset]
        return not _COMMENT_RE.sub("", lead).strip()

    def end_of(self, block: Block) -> int:
        """Where a recorded block's start tag ends."""
        return self._contents[block.offset]

    def feed_text(self) -> None:
        try:
            self.feed(self.text)
            self.close()
        except Exception:
            self.partial = True
        self._find_frame()

    def _find_frame(self) -> None:
        self.frame_start, self.frame_end = self.body_start, self.body_end
        holder: int | None = None
        for _ in range(_MAX_WRAPPERS):
            inside = self._children.get(holder, [])
            if len(inside) != 1 or holder in self._loose_text:
                break
            offset, tag, attrs = inside[0]
            # A wrapper with a role of its own would mean something twice.
            if tag != "div" or any(a in _MEANING_ATTRS for a in attrs):
                break
            if offset not in self._ends or offset not in self._children:
                break
            holder = offset
            self.frame_start = self._contents[offset]
            self.frame_end = self._ends[offset]
        self.blocks = self._children.get(holder, [])
        for block in self.blocks:
            if block.offset in self.heading_parents:
                self.heading_parents[block.offset] = None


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
    blocks: bool = False,
) -> dict[str, Any]:
    """A DRAFT plan for one spine document: every heading anchor at the
    chosen levels becomes an UNAPPROVED boundary (``approved`` is false
    because a draft is evidence, not a decision). The caller -- a human
    -- deletes boundaries, edits titles, and sets approvals; the
    engine refuses anything else. Headings nested in another element
    cannot be split points: they are left out and counted. `blocks` adds
    the facts a person needs to choose cuts without headings."""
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
    plan: dict[str, Any] = {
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
    if blocks:
        plan["evidence"] = _block_evidence(book, doc, scan)
    return plan


def _destinations(book: Book, doc: str) -> tuple[dict[str, list[str]], Counter[str]]:
    """(contents entry labels, other references) per id of `doc`; the empty
    id stands for the document as a whole."""
    graph = build_graph(book)
    labels: dict[str, list[str]] = {}

    def walk(nodes: list[dict[str, Any]], member: str) -> None:
        for node in nodes:
            path, _, fragment = (node["href"] or "").partition("#")
            if path and resolve_href(path, posixpath.dirname(member)) == doc:
                found = labels.setdefault(unquote(fragment), [])
                if node["label"] not in found:
                    found.append(node["label"])
            walk(node["children"], member)

    for side in ("nav", "ncx"):
        walk(graph[side]["toc"], graph[side]["path"] or "")
    links: Counter[str] = Counter()
    for row in graph["references"]["records"]:
        inside = row.get("in_page") and row["from"] == doc
        if (row.get("path") == doc or inside) and row["kind"] not in ("nav", "ncx"):
            links[unquote(row.get("fragment") or "")] += 1
    return labels, links


def _plain(markup: str) -> str:
    text = _TAGS_RE.sub(" ", _COMMENT_RE.sub("", markup))
    return " ".join(html.unescape(text).split())


def _block_evidence(book: Book, doc: str, scan: DocumentScan) -> dict[str, Any]:
    """Facts about every place `doc` can be cut. Nothing here says that a
    place is a chapter: that is the reader's decision."""
    text = scan.text
    labels, links = _destinations(book, doc)
    ends = [block.offset for block in scan.blocks[1:]] + [scan.frame_end or len(text)]
    rows = []
    patterns: Counter[str] = Counter()
    for block, end in zip(scan.blocks, ends, strict=True):
        markup = text[block.offset : end]
        words = _plain(markup)
        classes = ".".join((block.attrs.get("class") or "").split())
        name = block.tag + (f".{classes}" if classes else "")
        patterns[name] += 1
        ids = [html.unescape(i) for i in _ID_RE.findall(markup)]
        row = {
            "offset": block.offset,
            "context": text[block.offset : block.offset + _CONTEXT_CHARS],
            "element": name,
            "visible_chars": len(words),
            "text": words[:_MAX_EXCERPT],
            "can_cut": block.tag in _BLOCK_TAGS and not scan.starts_empty(block.offset),
        }
        facts = {
            "contents_entries": [label for i in ids for label in labels.get(i, ())],
            "links_here": sum(links[i] for i in ids),
            "images": len(_IMAGE_RE.findall(markup)),
            "tables": len(re.findall(r"<table\b", markup, re.I)),
            "page_break": bool(
                _BREAK_RE.search(text[block.offset : scan.end_of(block)])
            ),
            "no_words": not any(ch.isalnum() for ch in words),
        }
        rows.append(row | {key: value for key, value in facts.items() if value})
    return {
        "doc": doc,
        "chars": len(text),
        "visible_chars": sum(row["visible_chars"] for row in rows),
        "contents_entries": sum(len(found) for found in labels.values()),
        "contents_labels_for_the_whole_document": labels.get("", []),
        "headings": [
            {"offset": a.offset, "level": a.level, "text": a.text} for a in scan.anchors
        ],
        "patterns": [
            {"element": name, "count": n} for name, n in patterns.most_common(30)
        ],
        "blocks": rows,
    }


def describe_split(plan: dict[str, Any], book: Book) -> list[str]:
    """Each planned document before and after, for a person."""
    lines = []
    for split in plan["splits"]:
        doc = split["doc"]
        decision = split.get("decision", "split")
        scan = scan_document(book.docs[doc])
        whole = len(_plain(scan.text[scan.frame_start or 0 : scan.frame_end]))
        labels, links = _destinations(book, doc)
        lines.append(
            f"{doc}: {whole} characters, {sum(map(len, labels.values()))} contents "
            f"entries, {sum(links.values())} links"
        )
        if decision != "split":
            what = "stays whole" if decision == "keep" else "needs another copy"
            lines.append(f"  {what}: {split['note']} [{split['approver']}]")
            continue
        boundaries = split["boundaries"]
        edges = [scan.frame_start, *(b["offset"] for b in boundaries), scan.frame_end]
        seen: set[str] = set()
        suffix = posixpath.splitext(doc)[1] or ".xhtml"
        for number, (start, end) in enumerate(pairwise(edges), 1):
            markup = scan.text[start:end]
            ids = {html.unescape(i) for i in _ID_RE.findall(markup)} - seen
            seen |= ids
            row = boundaries[number - 2] if number > 1 else {}
            continued = row.get("kind") == "continuation"
            title = "(continues)" if continued else row.get("title", "(start)")
            by = f" [{row['approver']}]" if row else ""
            words = _plain(markup)
            lines.append(
                f"  {split['output_stem']}-{number:03d}{suffix}  {title}  "
                f"{len(words)} characters{by}"
            )
            lines.append(f"      {words[:_MAX_EXCERPT]}")
            # a reference to no id of the document reaches its first piece
            reach = ids | (
                {"", *labels, *links} - _all_ids(scan) if number == 1 else set()
            )
            if entries := [label for i in sorted(reach) for label in labels.get(i, ())]:
                lines.append(f"      contents: {'; '.join(entries[:5])}")
            if count := sum(links[i] for i in reach):
                lines.append(f"      links here: {count}")
    return lines


def _all_ids(scan: DocumentScan) -> set[str]:
    return {html.unescape(i) for i in _ID_RE.findall(scan.text)}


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
        _validate_split(split, book, where=f"{where}")
        if split.get("decision", "split") == "split":
            planned.append(doc)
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
    decision = split.get("decision", "split")
    if decision not in DECISIONS:
        raise PlanError(
            f'{where}.decision must be "split", "keep", or "re-source", not '
            f"{decision!r}"
        )
    if decision != "split":
        if boundaries:
            raise PlanError(f"{where}: a document that is not split has no boundaries")
        if problem := approval_problem(split):
            raise PlanError(f"{where}{problem}")
        if not str(split.get("note") or "").strip():
            raise PlanError(f"{where}.note must say why the document stays whole")
        return
    if not isinstance(boundaries, list) or not boundaries:
        raise PlanError(f"{where} carries no boundaries: nothing to split")
    doc_text = book.docs.get(doc, "")
    scan = scan_document(doc_text)
    if scan.body_start is None or scan.body_end is None:
        raise PlanError(f"{where}: {doc!r} has no complete <body>; nothing to split")
    blocks = {block.offset for block in scan.blocks if block.tag in _BLOCK_TAGS}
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
        parent = scan.heading_parents.get(offset)
        if parent is not None:
            raise PlanError(
                f"{where_b}: the heading is inside a <{parent}> element, and "
                "a cut there would break the markup; splits happen only at "
                "blocks directly under <body>"
            )
        if offset not in blocks:
            raise PlanError(
                f"{where_b}: the offset does not point at the start tag of a "
                "block directly under <body>"
            )
        if scan.starts_empty(offset):
            raise PlanError(
                f"{where_b}: the offset sits at the start of the document "
                "body; that boundary would cut an empty first chapter"
            )
        if problem := approval_problem(boundary):
            raise PlanError(f"{where_b}{problem}")
        kind = boundary.get("kind", "chapter")
        if kind not in BOUNDARY_KINDS:
            raise PlanError(
                f'{where_b}.kind must be "chapter" or "continuation", not {kind!r}'
            )
        title = boundary.get("title") or ""
        if not isinstance(title, str) or (kind == "chapter" and not title.strip()):
            raise PlanError(f"{where_b}.title names the output chapter title")
        if kind == "continuation" and title.strip():
            raise PlanError(
                f"{where_b}: a continuation belongs to the chapter before it and "
                "has no title of its own"
            )
    _check_local_references(doc_text, scan, boundaries, where)


def _check_local_references(
    text: str, scan: DocumentScan, boundaries: list[dict[str, Any]], where: str
) -> None:
    """Refuse a cut between an element and something it names by id: a label,
    a table header, an image map. Only links can reach another file."""
    edges = [scan.frame_start, *(b["offset"] for b in boundaries), scan.frame_end]
    pieces = [text[a:b] for a, b in pairwise(edges)]
    home: dict[str, int] = {}
    for index, piece in enumerate(pieces):
        for element_id in _ID_RE.findall(_COMMENT_RE.sub("", piece)):
            home.setdefault(html.unescape(element_id), index)
    for index, piece in enumerate(pieces):
        tags = " ".join(_TAGS_RE.findall(_COMMENT_RE.sub("", piece)))
        for m in _LOCAL_REFERENCE_RE.finditer(tags):
            names = html.unescape(next(g for g in m.groups() if g is not None))
            for name in names.lstrip("#").split():
                there = home.get(name, index)
                if there != index:
                    raise PlanError(
                        f"{where}.boundaries[{max(there, index) - 1}]: the cut would "
                        f"separate id {name!r} from an element that depends on it"
                    )
