"""The reviewed reading-order plan (#316): restore an unlisted document,
move a document, or join the fragments of one, and write the result as a
new candidate EPUB.

The plan holds the whole reading order, one row per document. A row that
differs from the source says how in ``change`` and carries its own approval;
taking those rows away must leave the source order exactly, so a change
nobody marked is refused instead of noticed later. A document cannot be
dropped, and nothing here proposes a position: the draft lists what the book
says about each unlisted document and a person decides.

Joining is allowed only where the book itself shows the files are one unit:
they are neighbours, share a head, and the later one has no heading and is
not a destination of its own.

The plan's table of contents and broken references are `_contents`.

The engine edits the package document in place, copies every other entry
byte for byte, and stops at the candidate. It shares the split engine's
reference rewriting, so there is one rule for how a link follows content.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._archive import EpubArchive, resolve_href, safe_xml_parse
from ._capabilities import classify_profile, runs_script, surgery_refusals
from ._contents import (
    ContentsEdit,
    apply_mappings,
    draft_contents,
    new_nav,
    new_ncx,
    rebuild_nav,
    rebuild_ncx,
    validate_contents,
)
from ._graph import (
    OPF_NS,
    ManifestItem,
    build_graph,
    manifest_items,
    scan_content,
)
from ._protection import require_repairable
from ._splitengine import (
    _COMMENT_RE,
    _REFERRER_SUFFIXES,
    _REFERRER_TYPES,
    SplitResult,
    _attribute,
    _collect_ids,
    _find_opf,
    _mask,
    _Moves,
    _relative,
    _rewrite_references,
    _set_attributes,
    _tags,
    _write_candidate,
)
from ._splitplan import PLAN_VERSION, PlanError, approval_problem, scan_document
from .transforms import _attr_escape

if TYPE_CHECKING:
    from bindery._audit_book import Book

PLAN_KIND = "structure"
CHANGES = ("", "restore", "move", "linear")
_XHTML = "application/xhtml+xml"
_TITLE_RE = re.compile(r"<title\b.*?</title\s*>|<title\s*/>", re.I | re.S)


@dataclass
class Step:
    """One approved row of the new reading order."""

    path: str
    linear: bool
    change: str
    approver: str
    merge: list[str] = field(default_factory=list)


@dataclass
class Review:
    """A validated plan: the whole reading order, and the navigation edit."""

    steps: list[Step]
    contents: ContentsEdit


@dataclass
class StructureResult(SplitResult):
    """A split result plus where every source document went."""

    reading_order: list[dict[str, Any]] = field(default_factory=list)
    locations: list[dict[str, Any]] = field(default_factory=list)
    contents: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__()

    def to_dict(self) -> dict[str, Any]:
        return {
            "reading_order": self.reading_order,
            "references_rewritten": self.references_rewritten,
            "untouched_entries": self.untouched_entries,
            "candidate_sha256": self.candidate_sha256,
            "contents": self.contents,
            "locations": self.locations,
            "positions_changed": sum(
                row["source_index"] != row["candidate_index"]
                or row["status"] == "merged"
                for row in self.locations
            ),
        }


def _itemrefs(book: Book) -> list[tuple[str, bool]]:
    """The source reading order as (path, linear), or a PlanError when the
    spine itself is too damaged to reason about."""
    if book.opf is None:
        raise PlanError("the book's package does not parse; nothing to plan against")
    by_id = {item.id: item.path for item in manifest_items(book.opf, book.opf_path)}
    rows = []
    for itemref in book.opf.iter(OPF_NS + "itemref"):
        path = by_id.get(itemref.get("idref") or "")
        if path is None or path not in book.docs:
            raise PlanError(
                f"the reading order names {itemref.get('idref')!r}, which the book "
                "does not contain; repair the reading order first"
            )
        rows.append((path, (itemref.get("linear") or "yes") != "no"))
    repeated = [path for path, n in Counter(path for path, _ in rows).items() if n > 1]
    if repeated:
        raise PlanError(f"the reading order lists {repeated[0]!r} more than once")
    return rows


def refuse_unsafe(book: Book) -> None:
    """Every hold the capability contract says blocks structural edits."""
    refusals = surgery_refusals(classify_profile(book))
    if refusals:
        raise PlanError(f"this book cannot be restructured: {'; '.join(refusals)}")


def _text(markup: str) -> str:
    body = markup[scan_document(markup).body_start or 0 :]
    return " ".join(re.sub(r"<[^>]*>", " ", _COMMENT_RE.sub("", body)).split())


def draft_structure_plan(book: Book, *, reviewer: str = "") -> dict[str, Any]:
    """The source reading order as an unchanged plan, and what the book says
    about each document the reading order leaves out."""
    refuse_unsafe(book)
    order = _itemrefs(book)
    graph = build_graph(book)
    declared = {item.path: item for item in manifest_items(book.opf, book.opf_path)}
    headings = {row["path"]: row["outline"] for row in graph["documents"]}
    listed_text = {_text(book.docs[path]): path for path, _ in order}
    listed_text.pop("", None)
    listed_headings = {
        heading["text"]: path for path, _ in order for heading in headings[path]
    }
    unlisted = []
    for path, markup in book.extra_docs.items():
        if path == book.nav:
            continue
        heading = next((h["text"] for h in headings[path] if h["text"]), "")
        text = _text(markup)
        unlisted.append(
            {
                "path": path,
                "declared": path in declared,
                "heading": heading,
                "visible_chars": len(text),
                "linked_from": sorted(
                    {
                        row["from"]
                        for row in graph["references"]["records"]
                        if row.get("path") == path and row["from"] != path
                    }
                ),
                "contents_neighbours": _contents_neighbours(graph, path),
                "same_text_as": listed_text.get(text),
                "same_heading_as": listed_headings.get(heading) if heading else None,
            }
        )
    return {
        "plan_version": PLAN_VERSION,
        "kind": PLAN_KIND,
        "source_sha256": "",
        "created": "",
        "reviewer": reviewer,
        "spine": [
            {
                "path": path,
                "linear": linear,
                "change": "",
                "merge": [],
                "approved": False,
                "approver": "",
                "note": "",
            }
            for path, linear in order
        ],
        "unlisted": unlisted,
        "unlisted_truncated": book.extra_docs_truncated,
        **draft_contents(book, graph),
        "note": "draft: nothing is changed yet; mark and approve each changed row",
    }


def _contents_neighbours(graph: dict[str, Any], path: str) -> list[str | None] | None:
    """The documents the table of contents lists before and after `path`, or
    None when it does not list `path`."""
    for side in ("nav", "ncx"):
        order: list[str] = []
        base = posixpath.dirname(graph[side]["path"] or "")

        def walk(nodes: list[dict], base: str = base, order: list[str] = order) -> None:
            for node in nodes:
                if node["href"]:
                    target = resolve_href(node["href"].partition("#")[0], base)
                    if target not in order:
                        order.append(target)
                walk(node["children"])

        walk(graph[side]["toc"])
        if path in order:
            at = order.index(path)
            before = order[at - 1] if at else None
            return [before, order[at + 1] if at + 1 < len(order) else None]
    return None


def validate_structure_plan(
    plan: dict[str, Any], *, source_sha256: str, book: Book
) -> Review:
    """The approved plan, or a PlanError that names the row."""
    if plan.get("kind") != PLAN_KIND:
        raise PlanError(
            "this is not a structure plan; `bindery split` runs split plans"
        )
    if plan.get("source_sha256") != source_sha256:
        raise PlanError(
            "the plan's source_sha256 does not match this file: the plan is "
            "bound to the exact bytes it was authored against"
        )
    refuse_unsafe(book)
    source = _itemrefs(book)
    linear_of = dict(source)
    order = [path for path, _ in source]
    rows = plan.get("spine")
    if not isinstance(rows, list) or not rows:
        raise PlanError("the plan carries no spine rows")
    steps: list[Step] = []
    placed: set[str] = set()
    for index, row in enumerate(rows):
        where = f"spine[{index}]"
        step = _read_row(row, where)
        for path in (step.path, *step.merge):
            if path in placed:
                raise PlanError(f"{where}: {path!r} is placed twice")
            placed.add(path)
        if step.change == "restore":
            _check_restore(step, book, order, where)
        elif step.path not in linear_of:
            raise PlanError(
                f"{where}: {step.path!r} is not in the reading order; adding it "
                'needs "change": "restore"'
            )
        elif step.linear != linear_of[step.path] and not step.change:
            raise PlanError(
                f'{where}: changing "linear" needs "change": "linear" and an approval'
            )
        elif step.change == "linear" and step.linear == linear_of[step.path]:
            raise PlanError(f'{where}: "linear" is not changed')
        if step.merge:
            _check_merge(step, book, order, linear_of, where)
        if step.change or step.merge:
            problem = approval_problem(row)
            if problem:
                raise PlanError(f"{where}{problem}")
        steps.append(step)
    if dropped := [path for path in order if path not in placed]:
        raise PlanError(
            f"the plan leaves out {dropped[0]!r}; a document cannot be removed from "
            "the reading order"
        )
    _check_order(steps, order)
    contents = validate_contents(
        plan, book, {p: step.path for step in steps for p in (step.path, *step.merge)}
    )
    if not contents and not any(step.change or step.merge for step in steps):
        raise PlanError("the plan changes nothing; the book can stay as it is")
    return Review(steps, contents)


def _read_row(row: object, where: str) -> Step:
    if not isinstance(row, dict):
        raise PlanError(f"{where} must be an object")
    path, linear = row.get("path"), row.get("linear", True)
    change, merge = row.get("change", ""), row.get("merge", [])
    if not isinstance(path, str) or not path:
        raise PlanError(f"{where}.path must name a document")
    if type(linear) is not bool:
        raise PlanError(f"{where}.linear must be true or false")
    if change not in CHANGES:
        raise PlanError(
            f'{where}.change must be "", "restore", "move", or "linear", not {change!r}'
        )
    if not isinstance(merge, list) or not all(isinstance(m, str) for m in merge):
        raise PlanError(f"{where}.merge must be a list of documents")
    return Step(path, linear, change, str(row.get("approver") or ""), list(merge))


def _check_order(steps: list[Step], order: list[str]) -> None:
    """Rows nobody marked as moved or restored must keep the source order."""
    at = {path: i for i, path in enumerate(order)}
    last = -1
    for index, step in enumerate(steps):
        if step.change in ("restore", "move"):
            continue
        if at[step.path] < last:
            raise PlanError(
                f"spine[{index}]: {step.path!r} is out of its original order; mark "
                'the document you moved with "change": "move"'
            )
        last = at[step.path]
    new = [path for step in steps for path in (step.path, *step.merge)]
    kept = [path for path in new if path in at]
    for index, step in enumerate(steps):
        if step.change == "move":
            # Without this row, would its old neighbours still be its neighbours?
            others = [path for path in order if path != step.path]
            others.insert(kept.index(step.path), step.path)
            if others == order:
                raise PlanError(f"spine[{index}]: {step.path!r} has not moved")


def _check_restore(step: Step, book: Book, order: list[str], where: str) -> None:
    path = step.path
    if path in order:
        raise PlanError(f"{where}: {path!r} is already in the reading order")
    if path == book.nav:
        raise PlanError(f"{where}: {path!r} is the book's navigation document")
    markup = book.extra_docs.get(path)
    if markup is None:
        raise PlanError(
            f"{where}: {path!r} is not a readable document in this book. Missing "
            "text cannot be restored from a plan; find another copy of the book"
        )
    declared = {item.path: item for item in manifest_items(book.opf, book.opf_path)}
    if path in declared and declared[path].media_type.lower() != _XHTML:
        raise PlanError(
            f"{where}: {path!r} is declared as {declared[path].media_type!r}, which "
            "cannot be read as a chapter"
        )
    scan = scan_document(markup)
    if scan.partial or scan.body_start is None or scan.body_end is None:
        raise PlanError(f"{where}: {path!r} has no complete <body>")
    if runs_script(markup):
        raise PlanError(f"{where}: {path!r} contains a script")
    text = _text(markup)
    for listed in order:
        if text and _text(book.docs[listed]) == text:
            raise PlanError(
                f"{where}: {path!r} repeats the text of {listed!r}, which is already "
                "in the reading order"
            )


def _check_merge(
    step: Step, book: Book, order: list[str], linear_of: dict[str, bool], where: str
) -> None:
    """Refuse a join unless the files are provably one unit."""
    if step.change == "restore":
        raise PlanError(
            f"{where}: restore {step.path!r} first; join it in a second plan"
        )
    first = step.path
    start = order.index(first)
    if order[start + 1 : start + 1 + len(step.merge)] != step.merge:
        raise PlanError(
            f"{where}.merge must list the documents that directly follow {first!r}, "
            "in order"
        )
    head = _frame(book.docs[first])
    ids = Counter(_collect_ids(book.docs[first]))
    declared = {item.path: item for item in manifest_items(book.opf, book.opf_path)}
    package_refs = _package_references(book)
    destinations = _whole_document_destinations(book)
    for path in step.merge:
        problem = None
        markup = book.docs[path]
        if posixpath.dirname(path) != posixpath.dirname(first):
            problem = "is in another folder"
        elif linear_of[path] != linear_of[first]:
            problem = 'has a different "linear" value'
        elif head is None or _frame(markup) != head:
            problem = "has a different head, language, or body style"
        elif scan_content(markup).headings:
            problem = "has a heading of its own"
        elif path in destinations:
            problem = f"is a destination of its own, linked from {destinations[path]}"
        elif declared[path].id in package_refs:
            problem = "is named by another part of the package"
        elif set(declared[path].properties.split()) - set(
            declared[first].properties.split()
        ):
            problem = "declares features the first document does not"
        ids.update(_collect_ids(markup))
        if not problem and (shared := [i for i, n in ids.items() if n > 1]):
            problem = f"shares the id {shared[0]!r}"
        if problem:
            raise PlanError(
                f"{where}.merge: {path!r} {problem}, so it cannot be shown to be "
                f"part of {first!r}"
            )


def _frame(markup: str) -> str | None:
    """Everything before the body's content, without the title."""
    scan = scan_document(markup)
    if scan.partial or scan.body_start is None or scan.body_end is None:
        return None
    return " ".join(_TITLE_RE.sub("", markup[: scan.body_start]).split())


def _package_references(book: Book) -> set[str]:
    """Every manifest id the package names outside the reading order."""
    names: set[str] = set()
    for element in book.opf.iter():
        for key in ("fallback", "fallback-style", "media-overlay", "refines"):
            if value := element.get(key):
                names.add(value.lstrip("#"))
    return names


def _whole_document_destinations(book: Book) -> dict[str, str]:
    """Documents something links to without a fragment -> who links."""
    return {
        row["path"]: row["from"]
        for row in _all_references(build_graph(book))
        if row.get("path") and not row.get("fragment") and row["from"] != row["path"]
    }


def _all_references(graph: dict[str, Any]) -> Iterable[dict[str, Any]]:
    if graph["references"]["truncated"]:
        raise PlanError("the book holds more links than can be checked for a join")
    return graph["references"]["records"]


def describe(steps: list[Step], order: list[str]) -> list[str]:
    """One line per document of the new reading order, for a person."""
    at = {path: i for i, path in enumerate(order, 1)}
    lines = []
    for number, step in enumerate(steps, 1):
        notes = []
        if step.change == "restore":
            notes.append("restored")
        elif step.change == "move":
            notes.append(f"moved from {at[step.path]}")
        elif step.change == "linear":
            notes.append("now in" if step.linear else "now outside")
            notes[-1] += " the main reading order"
        if step.merge:
            notes.append(f"joined with {', '.join(step.merge)}")
        mark = "*" if notes else " "
        by = f" [{step.approver}]" if notes else ""
        lines.append(
            f"{mark} {number:>3}. {step.path}"
            + (f" ({'; '.join(notes)})" if notes else "")
            + by
        )
    return lines


def _new_navigation(
    opf_text: str, package: Any, opf_name: str, names: list[str], kind: str
) -> tuple[str, str, str]:
    """(the package that declares it, its name, its empty text) for the table
    of contents an EPUB `kind` requires and this book does not have."""
    if kind == "nav":
        stem, suffix, text = "nav", ".xhtml", new_nav(package)
        media_type, extra = _XHTML, ' properties="nav"'
    else:
        stem, suffix, text = "toc", ".ncx", new_ncx(package)
        media_type, extra = "application/x-dtbncx+xml", ""
    folder = posixpath.dirname(opf_name)
    number, name = 1, posixpath.join(folder, stem + suffix)
    while name in names:
        number += 1
        name = posixpath.join(folder, f"{stem}-{number}{suffix}")
    used = set(re.findall(r"""\sid\s*=\s*["']([^"']*)""", opf_text))
    item_id = stem
    while item_id in used:
        item_id += "x"
    masked = _mask(opf_text)
    close = re.search(r"\s*</((?:[\w.-]+:)?)manifest\s*>", masked)
    spine = re.search(r"<(?:[\w.-]+:)?spine(?=[\s/>])", masked)
    if close is None or spine is None:
        raise ValueError("the package has no manifest or spine")
    item = (
        f'\n<{close[1]}item id="{item_id}" href="{_relative(name, opf_name)}" '
        f'media-type="{media_type}"{extra}/>'
    )
    if kind == "ncx":
        at = spine.end()
        opf_text = f'{opf_text[:at]} toc="{item_id}"{opf_text[at:]}'
    return opf_text[: close.start()] + item + opf_text[close.start() :], name, text


def _edit_navigation(
    texts: dict[str, str],
    edit: ContentsEdit,
    package: Any,
    opf_name: str,
    nav: str | None,
    ncx: str | None,
    names: list[str],
) -> tuple[int, str | None]:
    """Apply `edit` to the package, navigation document, and NCX in `texts`.
    Returns the references changed and the name of a file it had to create."""
    created = None
    if edit.entries is not None:
        epub3 = (package.get("version") or "").startswith("3")
        if (epub3 and nav is None) or (not epub3 and ncx is None):
            kind = "nav" if epub3 else "ncx"
            texts[opf_name], created, text = _new_navigation(
                texts[opf_name], package, opf_name, names, kind
            )
            texts[created] = text
            nav, ncx = (created, ncx) if epub3 else (nav, created)
    count = 0
    for name in list(texts):
        texts[name], changed = apply_mappings(texts[name], name, edit)
        count += changed
    if edit.entries is not None:
        if nav:
            texts[nav] = rebuild_nav(texts[nav], nav, edit)
        if ncx:
            texts[ncx] = rebuild_ncx(texts[ncx], ncx, edit)
    return count, created


def restructure_book(source: Path, review: Review, *, output: Path) -> StructureResult:
    """Write the candidate for a validated plan. `output` must not exist, and
    appears only once it is complete."""
    if os.path.lexists(output):
        raise ValueError(f"refusing to overwrite {output}; pick a new candidate path")
    result = StructureResult()
    steps, edit = review.steps, review.contents
    with EpubArchive(source, cache_bytes=0) as zin:
        opf_name = _find_opf(zin)
        opf_data = zin.read(opf_name) if opf_name else b""
        package = safe_xml_parse(opf_data) if opf_data else None
        if opf_name is None or package is None:
            raise ValueError("the book has no readable package document")
        items = manifest_items(package, opf_name)
        media_types = {item.path: item.media_type.lower() for item in items}
        require_repairable(zin, media_types)

        names = zin.namelist()
        order = [
            {item.id: item.path for item in items}[ref.get("idref")]
            for ref in package.iter(OPF_NS + "itemref")
        ]
        written: dict[str, list[tuple[str, bytes]]] = {}
        replaced: dict[str, bytes] = {}
        moves = _Moves()
        joined: dict[str, str] = {}
        for step in steps:
            if not step.merge:
                continue
            texts = {p: zin.read(p).decode("utf-8") for p in (step.path, *step.merge)}
            moves.add(step.path, [(step.path, texts[step.path])])
            for path in step.merge:
                moves.add(path, [(step.path, texts[path])])
                written[path] = []
            joined.update(texts)

        def rewrite(text: str, referrer: str, holder: str) -> str:
            text, count = _rewrite_references(
                text, lambda href: moves.retarget(href, referrer, holder)
            )
            result.references_rewritten += count
            return text

        for step in steps:
            if not step.merge:
                continue
            parts = []
            for path in (step.path, *step.merge):
                raw = joined[path]
                scan = scan_document(raw)
                if path == step.path:
                    parts.append(raw[: scan.body_end].rstrip())
                    tail = raw[scan.body_end :]
                else:
                    parts.append(raw[scan.body_start : scan.body_end].strip())
            text = "\n".join(
                rewrite(part, path, step.path)
                for part, path in zip(parts, (step.path, *step.merge), strict=True)
            )
            replaced[step.path] = f"{text}\n{tail}".encode()

        opf_text = opf_data.decode("utf-8", "surrogateescape")
        opf_text = _edit_package(
            opf_text, package, opf_name, steps, lambda path: zin.read(path)
        )
        nav = next((i.path for i in items if "nav" in i.properties.split()), None)
        ncx = next(
            (
                i.path
                for i in items
                if media_types[i.path] == "application/x-dtbncx+xml"
            ),
            None,
        )
        edited = {opf_name: opf_text}
        created = None
        if edit:
            edited |= {n: zin.read(n).decode("utf-8") for n in (nav, ncx) if n}
            result.references_rewritten, created = _edit_navigation(
                edited, edit, package, opf_name, nav, ncx, names
            )
        if moves.outputs:
            edited = {name: rewrite(text, name, name) for name, text in edited.items()}
            for name in sorted(set(names) - written.keys() - {*edited, *replaced}):
                if (
                    name.lower().endswith(_REFERRER_SUFFIXES)
                    or media_types.get(name) in _REFERRER_TYPES
                ):
                    before = result.references_rewritten
                    text = zin.read(name).decode("utf-8", "surrogateescape")
                    text = rewrite(text, name, name)
                    if result.references_rewritten != before:
                        replaced[name] = text.encode("utf-8", "surrogateescape")
        for name, text in edited.items():
            replaced[name] = text.encode("utf-8", "surrogateescape")
        if created:
            written[opf_name] = [(name, replaced[name]) for name in (opf_name, created)]
        _write_candidate(zin, output, written, replaced, result)
    _record(result, steps, order)
    result.contents = edit.to_dict()
    if edit:
        result.contents["files"] = sorted(name for name in edited if name)
    return result


def _record(result: StructureResult, steps: list[Step], order: list[str]) -> None:
    old = {path: i for i, path in enumerate(order)}
    for index, step in enumerate(steps):
        result.reading_order.append(
            {
                "path": step.path,
                "linear": step.linear,
                "change": step.change,
                "merged": step.merge,
                "source_index": old.get(step.path),
                "approver": step.approver if step.change or step.merge else "",
            }
        )
        for path in (step.path, *step.merge):
            if path not in old:
                continue
            status = "merged" if path in step.merge else "kept"
            result.locations.append(
                {
                    "source": path,
                    "source_index": old[path],
                    "candidate": step.path,
                    "candidate_index": index,
                    "status": status,
                }
            )
    result.locations.sort(key=lambda row: row["source_index"])


def _edit_package(
    opf_text: str, package: Any, opf_name: str, steps: list[Step], read: Any
) -> str:
    """The package with the planned manifest and spine. Tags are moved as
    they are written, so attributes nobody planned to change survive."""
    used = {element.get("id") for element in package.iter()}
    masked = _mask(opf_text)
    refs = {_attribute(m[2], "idref"): m for m in _tags(masked, "itemref")}
    items: dict[str, ManifestItem] = {}
    for item in manifest_items(package, opf_name):
        # A file can be declared twice; the spine's own declaration counts.
        if item.path not in items or item.id in refs:
            items[item.path] = item
    sample = next(iter(refs.values()))
    new_items, new_refs = [], []
    for step in steps:
        item = items.get(step.path)
        if item is None:
            item_id = _new_id(step.path, used)
            properties = _needed_properties(
                read(step.path).decode("utf-8", "replace"), package
            )
            new_items.append(
                f'<{sample[1]}item id="{item_id}" '
                f'href="{_attr_escape(_relative(step.path, opf_name), chr(34))}" '
                f'media-type="{_XHTML}"{properties}/>'
            )
        else:
            item_id = item.id
        match = refs.get(item_id)
        if match is None:
            tag = f'<{sample[1]}itemref idref="{_attr_escape(item_id, chr(34))}"/>'
        else:
            tag = opf_text[match.start() : match.end()]
        new_refs.append(_set_linear(tag, step.linear))
    merged = {path for step in steps for path in step.merge}
    merged_ids = {
        item.id for item in manifest_items(package, opf_name) if item.path in merged
    }
    edits = [
        (m.start(), m.end(), "")
        for m in _tags(masked, "item")
        if _attribute(m[2], "id") in merged_ids
    ]
    slots = sorted(refs.values(), key=lambda m: m.start())
    separator = re.search(r"\s*\Z", opf_text[: slots[0].start()])[0]
    for index, slot in enumerate(slots):
        tags = new_refs[index : index + 1]
        if slot is slots[-1]:
            tags = new_refs[index:]
        edits.append((slot.start(), slot.end(), separator.join(tags)))
    if new_items:
        close = re.search(r"\s*</(?:[\w.-]+:)?manifest\s*>", masked)
        if close is None:
            raise ValueError("the package has no manifest to add a document to")
        gap = re.search(r"\s*\Z", opf_text[: next(_tags(masked, "item")).start()])[0]
        edits.append((close.start(), close.start(), gap + gap.join(new_items)))
    for start, end, text in sorted(edits, reverse=True):
        if not text:
            # a removed tag takes the space before it along
            start = len(opf_text[:start].rstrip())
        opf_text = opf_text[:start] + text + opf_text[end:]
    return opf_text


def _new_id(path: str, used: set[str | None]) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", posixpath.splitext(path)[0]).strip("-.")
    new = f"restored-{stem}"
    while new in used:
        new += "x"
    used.add(new)
    return new


def _needed_properties(markup: str, package: Any) -> str:
    """The manifest properties EPUB 3 requires for a document nobody declared."""
    if not (package.get("version") or "").startswith("3"):
        return ""
    found = [
        name
        for name, element in (("svg", "svg"), ("mathml", "math"))
        if re.search(rf"<(?:[\w.-]+:)?{element}[\s>]", _mask(markup))
    ]
    return f' properties="{" ".join(found)}"' if found else ""


def _set_linear(tag: str, linear: bool) -> str:
    """`tag` with the wanted reading role; untouched when it already has it."""
    head = re.match(r"""<[\w:.-]+((?:"[^"]*"|'[^']*'|[^>"'])*+)>""", tag)
    value = _attribute(head[1], "linear")
    if linear == ((value or "yes") != "no"):
        return tag
    wanted = "yes" if linear else "no"
    if value is not None:
        changed = _set_attributes(head[1], {"linear": wanted})
    else:
        body = head[1].rstrip("/").rstrip()
        changed = f'{body} linear="{wanted}"' + head[1][len(head[1].rstrip("/")) :]
    return tag.replace(head[1], changed, 1)
