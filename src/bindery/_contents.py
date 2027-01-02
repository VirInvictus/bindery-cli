"""The reviewed table of contents (#316): the half of a structure plan that
says what the navigation document and the NCX list, and where the guide,
landmarks, and page lists point.

One approved list of entries writes both tables. An entry nobody changed
keeps its own markup, and the NCX keeps its own label for it. Every source
entry stays in the plan, marked ``remove`` when it goes, so an entry cannot
be lost by leaving it out. The draft lists headings that no entry reaches;
it never turns one into an entry.

The book's entries are read through `_graph`, the one navigation parser. The
scan here only finds where each of those entries sits in the file, and a
file where the two disagree is refused.
"""

from __future__ import annotations

import html
import posixpath
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from xml.parsers import expat

from ._graph import (
    _EXTERNAL_RE,
    OPF_NS,
    _fragment_found,
    _norm_toc_target,
    build_graph,
)
from ._splitengine import (
    _attribute,
    _collect_ids,
    _mask,
    _relative,
    _rewrite_references,
    _set_attributes,
    _tags,
)
from ._splitplan import PlanError, approval_problem
from .transforms import _attr_escape, _scan_doctype_span, fix_ncx_playorder

if TYPE_CHECKING:
    from bindery._audit_book import Book

ENTRY_CHANGES = ("", "add", "edit", "remove")
SECTIONS = ("guide", "landmarks", "page-list", "ncx")
_MAX_EVIDENCE = 1000
_ENTITY_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos);)[A-Za-z][\w.-]*;")
_DECLARATION_RE = re.compile(r"\A\ufeff?\s*(?:<\?xml\b.*?\?>)?", re.S)
_START_TAG_RE = re.compile(r"""<[^\s/>]+(?:"[^"]*"|'[^']*'|[^>"'])*+>""")


@dataclass
class Entry:
    """One table-of-contents entry. `source` counts from 1, or is None.
    `ncx` is the number of the same entry in the NCX beside a navigation
    document."""

    level: int
    label: str
    target: str
    source: int | None = None
    change: str = ""
    approver: str = ""
    ncx: int | None = None


@dataclass
class ContentsEdit:
    """What a validated plan changes about navigation."""

    kind: str
    source: list[Entry] = field(default_factory=list)
    # None when the plan leaves the entries alone
    entries: list[Entry] | None = None
    removed: list[Entry] = field(default_factory=list)
    mappings: dict[tuple[str, str], str] = field(default_factory=dict)
    approvals: list[dict[str, str]] = field(default_factory=list)
    ncx_entries: int = 0

    def __bool__(self) -> bool:
        return self.entries is not None or bool(self.mappings)

    def to_dict(self) -> dict[str, Any]:
        rows = [
            {
                "level": entry.level,
                "label": entry.label,
                "target": entry.target,
                "change": entry.change,
                "approver": entry.approver,
            }
            for entry in [*(self.entries or []), *self.removed]
        ]
        return {
            "changed": self.entries is not None,
            "entries": rows if self.entries is not None else [],
            "mappings": self.approvals,
        }


def _target(href: str | None, member: str) -> str:
    """An entry's destination as ``archive/path#fragment``."""
    href = (href or "").strip()
    if not href or _EXTERNAL_RE.match(href):
        return href
    path, fragment = _norm_toc_target(href, posixpath.dirname(member))
    return (path or member) + (f"#{fragment}" if fragment else "")


def _href(target: str, member: str) -> str:
    """The URL that reaches `target` from `member`."""
    if _EXTERNAL_RE.match(target):
        return target
    path, mark, fragment = target.partition("#")
    return _relative(path, member) + mark + quote(fragment, safe="%!$&'()*+,;=:@/?~")


def _flatten(nodes: list[dict], member: str, level: int = 1) -> list[Entry]:
    rows = []
    for node in nodes:
        rows.append(Entry(level, node["label"], _target(node["href"], member)))
        rows += _flatten(node["children"], member, level + 1)
    return rows


def _tables(
    graph: dict[str, Any],
) -> tuple[str, list[Entry] | None, list[Entry] | None]:
    """(the table a plan edits, its entries, the NCX's when it is the other
    one). Entries are None when the table cannot be read."""

    def read(kind: str) -> list[Entry] | None:
        side = graph[kind]
        if not side["parsed"] or side["truncated"]:
            return None
        rows = _flatten(side["toc"], side["path"])
        for number, row in enumerate(rows, 1):
            row.source = number
        return rows

    has_nav, has_ncx = bool(graph["nav"]["path"]), bool(graph["ncx"]["path"])
    if has_nav:
        return "nav", read("nav"), read("ncx") if has_ncx else []
    return ("ncx", read("ncx"), []) if has_ncx else ("none", [], [])


def _pair(entries: list[Entry], other: list[Entry]) -> list[Entry]:
    """Set `ncx` on each entry the NCX lists too, and return what it lists
    alone. The tables often spell one destination differently, as a file and
    as the id of its first heading, so the label decides when the target
    does not."""

    def path(entry: Entry) -> str:
        return entry.target.partition("#")[0]

    left = list(other)
    for key in (
        lambda e: (e.target, e.label),
        lambda e: e.target or None,
        lambda e: (path(e), e.label),
    ):
        waiting: dict[Any, list[Entry]] = {}
        for entry in left:
            waiting.setdefault(key(entry), []).append(entry)
        for entry in entries:
            if entry.ncx is None and key(entry) and waiting.get(key(entry)):
                found = waiting[key(entry)].pop(0)
                entry.ncx = found.source
                left.remove(found)
    # A heading without a target in one table has its first child's in the other.
    for entry in entries:
        if entry.ncx is None and not entry.target:
            if found := next((e for e in left if e.label == entry.label), None):
                entry.ncx = found.source
                left.remove(found)
    return left


def _problem(target: str, book: Book, ids: dict[str, Counter[str]]) -> str:
    """Why `target` leads nowhere, or an empty string."""
    if not target or _EXTERNAL_RE.match(target):
        return ""
    path, _, fragment = target.partition("#")
    markup = book.docs.get(path) or book.extra_docs.get(path)
    if markup is None:
        return "" if path in book.names else "the file is not in the book"
    if path not in ids:
        ids[path] = Counter(_collect_ids(markup))
    if fragment and not _fragment_found(fragment, ids[path]):
        return "the file has no such id"
    return ""


def draft_contents(book: Book, graph: dict[str, Any]) -> dict[str, Any]:
    """The source entries as unchanged rows, plus what the book says about
    headings no entry reaches and references that lead nowhere."""
    kind, rows, other = _tables(graph)
    ids: dict[str, Counter[str]] = {}
    entries = []
    for row in rows or []:
        entry = {
            "source": row.source,
            "level": row.level,
            "label": row.label,
            "target": row.target,
            "change": "",
            "approved": False,
            "approver": "",
            "note": "",
        }
        if problem := _problem(row.target, book, ids):
            entry["problem"] = problem
        entries.append(entry)
    only_ncx = _pair(rows or [], other or [])
    headings = _unlisted_headings(book, graph, rows or [])
    mappings, seen = [], set()
    for where, label, target in _section_entries(book):
        if where == "ncx" and kind == "ncx":
            continue  # those are the entries above
        problem = _problem(target, book, ids)
        if problem and (where, target) not in seen:
            seen.add((where, target))
            mappings.append(
                {
                    "where": where,
                    "label": label,
                    "from": target,
                    "to": "",
                    "problem": problem,
                    "approved": False,
                    "approver": "",
                }
            )
    return {
        "contents": {
            "from": kind,
            "readable": rows is not None and other is not None,
            "entries": entries,
            "only_in_ncx": [
                {"label": row.label, "target": row.target} for row in only_ncx
            ],
            "headings_not_listed": headings[:_MAX_EVIDENCE],
            "headings_truncated": len(headings) > _MAX_EVIDENCE,
        },
        "mappings": mappings,
    }


def _unlisted_headings(
    book: Book, graph: dict[str, Any], listed: list[Entry]
) -> list[dict[str, Any]]:
    targets = {entry.target for entry in listed}
    # An entry often points at an anchor inside or just before its heading.
    labels = {(entry.target.partition("#")[0], entry.label) for entry in listed}
    rows = []
    for document in graph["documents"]:
        path = document["path"]
        if path == book.nav:
            continue
        for index, heading in enumerate(document["outline"]):
            own = f"{path}#{heading['id']}" if heading.get("id") else None
            # An entry for the whole file lists the heading it opens with.
            if own in targets or (index == 0 and path in targets):
                continue
            if (path, heading["text"]) in labels:
                continue
            if heading["text"]:
                rows.append(
                    {
                        "level": heading["level"],
                        "text": heading["text"],
                        "target": own or (path if index == 0 else None),
                    }
                )
    return rows


def _section_entries(book: Book) -> list[tuple[str, str, str]]:
    """(section, label, target) for every reference outside the table of
    contents proper, and for the NCX's own entries."""
    rows = []
    if book.opf is not None:
        for reference in book.opf.iter(OPF_NS + "reference"):
            if href := reference.get("href"):
                label = reference.get("title") or reference.get("type") or ""
                rows.append(("guide", label, _target(href, book.opf_path)))
    for text, member in ((book.nav_html, book.nav), (book.ncx, book.ncx_path)):
        root = _scan(text) if text and member else None
        for where, node in _sections(text, root) if root else ():
            for holder in node.walk():
                label_node = href = None
                if holder.local == "a":
                    label_node, href = holder, _value(text, holder, "href")
                elif holder.local in ("navPoint", "pageTarget"):
                    label_node = holder.child("navLabel")
                    content = holder.child("content")
                    href = _value(text, content, "src") if content else None
                if href:
                    label = _plain(text, label_node) if label_node else ""
                    rows.append((where, label, _target(href, member)))
    return rows


def validate_contents(
    plan: dict[str, Any], book: Book, placed: dict[str, str]
) -> ContentsEdit:
    """The approved navigation edit, or a PlanError that names the row.
    `placed` maps each document of the new reading order to the file that
    will hold it."""
    graph = build_graph(book)
    kind, source, other = _tables(graph)
    edit = ContentsEdit(kind, source or [])
    ids: dict[str, Counter[str]] = {}

    def check_target(target: str, where: str) -> None:
        path, _, fragment = target.partition("#")
        if path not in placed:
            raise PlanError(f"{where}: {path!r} is not in the reading order")
        if problem := _problem(target, book, ids):
            raise PlanError(f"{where}: {target!r}: {problem}")
        if placed[path] != path and not fragment:
            raise PlanError(
                f"{where}: {path!r} is joined into {placed[path]!r}; name that "
                "document, or an id"
            )

    _read_mappings(plan.get("mappings"), book, kind, edit, check_target)
    contents = plan.get("contents")
    joins_nav = placed.get(book.nav, book.nav) != book.nav or any(
        to == book.nav and path != to for path, to in placed.items()
    )
    if joins_nav and (edit.mappings or contents):
        raise PlanError(f"{book.nav!r} is the navigation document and cannot be joined")
    rows = contents.get("entries") if isinstance(contents, dict) else None
    if contents is not None and not isinstance(rows, list):
        raise PlanError("contents.entries must be a list")
    entries = [_read_entry(row, i) for i, row in enumerate(rows or [])]
    if rows is None or (not any(e.change for e in entries) and source is None):
        return edit
    if source is None or other is None:
        raise PlanError(
            "the book's table of contents cannot be read; repair it before you edit it"
        )
    _check_entries(entries, source, rows, check_target)
    if not any(entry.change for entry in entries):
        return edit
    for row in other:
        row.target = edit.mappings.get(("ncx", row.target), row.target)
    left = _pair(source, other)
    for entry in entries:
        if entry.source:
            entry.ncx = source[entry.source - 1].ncx
    if left := _pair([entry for entry in entries if entry.source is None], left):
        raise PlanError(
            f"the NCX also lists {left[0].label!r} ({left[0].target}); add an entry "
            'for it, or a row for it with "change": "remove"'
        )
    edit.ncx_entries = len(other)
    edit.entries = [entry for entry in entries if entry.change != "remove"]
    edit.removed = [entry for entry in entries if entry.change == "remove"]
    _check_levels(edit.entries)
    return edit


def _read_entry(row: object, index: int) -> Entry:
    where = f"contents.entries[{index}]"
    if not isinstance(row, dict):
        raise PlanError(f"{where} must be an object")
    level, label, target = row.get("level"), row.get("label"), row.get("target")
    source, change = row.get("source"), row.get("change", "")
    if change not in ENTRY_CHANGES:
        raise PlanError(
            f'{where}.change must be "", "add", "edit", or "remove", not {change!r}'
        )
    if type(level) is not int or level < 1:
        raise PlanError(f"{where}.level must be 1 or more")
    if not isinstance(label, str) or not isinstance(target, str):
        raise PlanError(f"{where} needs a label and a target")
    if source is not None and type(source) is not int:
        raise PlanError(f"{where}.source must be a number, or null")
    if change in ("add", "edit") and not label.strip():
        raise PlanError(f"{where}.label is empty")
    return Entry(
        level,
        " ".join(label.split()),
        target.strip(),
        source,
        change,
        str(row.get("approver") or ""),
    )


def _check_entries(
    entries: list[Entry], source: list[Entry], rows: list[dict], check_target: Any
) -> None:
    """Every source entry is present once, and every difference is marked."""
    seen: set[int] = set()
    last = 0
    for index, entry in enumerate(entries):
        where = f"contents.entries[{index}]"
        if entry.source is None:
            if entry.change not in ("add", "remove"):
                raise PlanError(f'{where}: a new entry needs "change": "add"')
        elif entry.change == "add":
            raise PlanError(f"{where}: a new entry has no source number")
        elif not 1 <= entry.source <= len(source) or entry.source in seen:
            raise PlanError(f"{where}: source {entry.source} is unknown or repeated")
        else:
            seen.add(entry.source)
            old = source[entry.source - 1]
            same = (entry.level, entry.label, entry.target) == (
                old.level,
                old.label,
                old.target,
            )
            if not entry.change:
                if not same or entry.source < last:
                    raise PlanError(
                        f"{where}: {entry.label!r} differs from the source; mark it "
                        'with "change": "edit"'
                    )
                last = entry.source
        if entry.change:
            if problem := approval_problem(rows[index]):
                raise PlanError(f"{where}{problem}")
        if entry.change in ("add", "edit"):
            if entry.target:
                unchanged = (
                    entry.source and source[entry.source - 1].target == entry.target
                )
                if not (unchanged and _EXTERNAL_RE.match(entry.target)):
                    check_target(entry.target, where)
            elif not _has_child(entries, index):
                raise PlanError(
                    f"{where}: only an entry with entries under it can have no target"
                )
    if missing := sorted(set(range(1, len(source) + 1)) - seen):
        raise PlanError(
            f"the plan leaves out contents entry {missing[0]} "
            f'({source[missing[0] - 1].label!r}); keep its row with "change": "remove"'
        )


def _has_child(entries: list[Entry], index: int) -> bool:
    following = next((e for e in entries[index + 1 :] if e.change != "remove"), None)
    return following is not None and following.level > entries[index].level


def _check_levels(entries: list[Entry]) -> None:
    if not entries:
        raise PlanError("the plan removes every contents entry")
    above = 0
    for entry in entries:
        if entry.level > above + 1:
            raise PlanError(
                f"the contents entry {entry.label!r} is at level {entry.level}, but "
                f"the one before it is at level {above}"
            )
        above = entry.level


def _read_mappings(
    rows: object, book: Book, kind: str, edit: ContentsEdit, check_target: Any
) -> None:
    if rows is None:
        return
    if not isinstance(rows, list):
        raise PlanError("mappings must be a list")
    known = None
    for index, row in enumerate(rows):
        where = f"mappings[{index}]"
        if not isinstance(row, dict) or not isinstance(row.get("to", ""), str):
            raise PlanError(f"{where} must be an object with a target in `to`")
        target = row.get("to", "").strip()
        if not target:
            if row.get("approved") is True:
                raise PlanError(f"{where} is approved but names no target in `to`")
            continue  # a broken reference the reviewer leaves as it is
        key = (row.get("where"), row.get("from"))
        if known is None:
            known = {(section, old) for section, _, old in _section_entries(book)}
        if key not in known or (key[0] == "ncx" and kind == "ncx"):
            raise PlanError(f"{where}: the {key[0]} does not point to {key[1]!r}")
        if key in edit.mappings:
            raise PlanError(f"{where}: {key[1]!r} is mapped twice")
        if problem := approval_problem(row):
            raise PlanError(f"{where}{problem}")
        check_target(target, where)
        edit.mappings[key] = target
        edit.approvals.append(
            {
                "where": key[0],
                "from": key[1],
                "to": target,
                "approver": row["approver"].strip(),
            }
        )


def describe_contents(edit: ContentsEdit, book: Book, order: list[str]) -> list[str]:
    """The new table of contents and each moved reference, for a person."""
    lines = []
    if edit.entries is not None:
        lines.append("table of contents:")
        at = {path: index for index, path in enumerate(order)}
        highest = backwards = 0
        for entry in edit.entries:
            by = f" ({entry.change}ed) [{entry.approver}]" if entry.change else ""
            mark = "*" if entry.change else " "
            lines.append(
                f"{mark} {'  ' * entry.level}{entry.label} -> "
                f"{entry.target or '(no target)'}{by}"
            )
            place = at.get(entry.target.partition("#")[0])
            if place is not None:
                backwards += place < highest
                highest = max(highest, place)
        for entry in edit.removed:
            lines.append(f"-   {entry.label} -> {entry.target} [{entry.approver}]")
        if backwards:
            lines.append(
                f"note: {backwards} contents entr{'y is' if backwards == 1 else 'ies are'} "
                "not in reading order"
            )
    for row in edit.approvals:
        lines.append(
            f"* {row['where']}: {row['from']} -> {row['to']} [{row['approver']}]"
        )
    return lines


# --- finding entries in the files ------------------------------------------


class _Node:
    """One element, and where it sits in the text."""

    __slots__ = ("name", "start", "inner", "close", "end", "children")

    def __init__(self, name: str, start: int, inner: int) -> None:
        self.name = name
        self.start, self.inner = start, inner
        self.close = self.end = inner
        self.children: list[_Node] = []

    @property
    def local(self) -> str:
        return self.name.rpartition(":")[2]

    @property
    def prefix(self) -> str:
        return self.name[: len(self.name) - len(self.local)]

    def child(self, *names: str) -> _Node | None:
        return next((c for c in self.children if c.local in names), None)

    def walk(self):
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack += reversed(node.children)


def _scan(text: str) -> _Node | None:
    """The element tree of a well-formed document, or None. The parser sees
    a copy of the same length in which every character is one byte, so its
    byte offsets are offsets in `text`."""
    span = _scan_doctype_span(text)
    copy = text
    if span is not None:
        copy = copy[: span[0]] + " " * (span[1] - span[0]) + copy[span[1] :]
    copy = _DECLARATION_RE.sub(lambda m: " " * len(m[0]), copy, count=1)
    copy = _ENTITY_RE.sub(lambda m: "x" * len(m[0]), copy)
    copy = re.sub(r"[^\x00-\x7f]", "x", copy)
    parser = expat.ParserCreate()
    top = _Node("", 0, 0)
    stack = [top]

    def start(name: str, _attrs: dict[str, str]) -> None:
        at = parser.CurrentByteIndex
        node = _Node(name, at, _START_TAG_RE.match(copy, at).end())
        stack[-1].children.append(node)
        stack.append(node)

    def end(_name: str) -> None:
        node = stack.pop()
        if copy[node.inner - 2] != "/":
            node.close = parser.CurrentByteIndex
            node.end = copy.index(">", node.close) + 1

    parser.StartElementHandler, parser.EndElementHandler = start, end
    try:
        parser.Parse(copy.encode("ascii"), True)
    except expat.ExpatError:
        return None
    return top.children[0]


def _value(text: str, node: _Node, name: str) -> str | None:
    return _attribute(text[node.start : node.inner], name)


def _plain(text: str, node: _Node) -> str:
    inner = re.sub(r"<[^>]*>", "", _mask(text[node.inner : node.close]))
    return " ".join(html.unescape(inner).split())


def _sections(text: str, root: _Node) -> list[tuple[str, _Node]]:
    """Each region of a navigation file or package that a mapping can name."""
    found = []
    for node in root.walk():
        if node.local == "nav":
            kinds = (_value(text, node, "epub:type") or "").split()
            found += [(k, node) for k in ("landmarks", "page-list") if k in kinds]
        elif node.local in ("guide", "pageList", "navMap"):
            names = {"guide": "guide", "pageList": "page-list", "navMap": "ncx"}
            found.append((names[node.local], node))
    return found


# --- writing ---------------------------------------------------------------


def apply_mappings(text: str, member: str, edit: ContentsEdit) -> tuple[str, int]:
    """Point the planned guide, landmark, page-list, and NCX references in
    one file at their new targets."""
    if not edit.mappings:
        return text, 0
    root = _scan(text)
    if root is None:
        raise ValueError(f"{member} is not well-formed XML")
    total = 0
    spans = sorted(_sections(text, root), key=lambda row: row[1].start, reverse=True)
    for where, node in spans:

        def retarget(href: str, where: str = where) -> str | None:
            new = edit.mappings.get((where, _target(href, member)))
            return None if new is None else _href(new, member)

        part, count = _rewrite_references(text[node.start : node.end], retarget)
        text = text[: node.start] + part + text[node.end :]
        total += count
    return text, total


def _nested(entries: list[Entry]) -> list[tuple[Entry, list]]:
    top: list[tuple[Entry, list]] = []
    lists = [top]
    for entry in entries:
        del lists[entry.level :]
        children: list[tuple[Entry, list]] = []
        lists[-1].append((entry, children))
        lists.append(children)
    return top


def _retag(text: str, node: _Node, changes: dict[str, str | None]) -> str:
    return _set_attributes(text[node.start : node.inner], changes)


def rebuild_nav(text: str, member: str, edit: ContentsEdit) -> str:
    """`text` with its table-of-contents list written from the plan."""
    root = _scan(text)
    toc = next(
        (
            node
            for node in (root.walk() if root else ())
            if node.local == "nav"
            and "toc" in (_value(text, node, "epub:type") or "").split()
        ),
        None,
    )
    if toc is None:
        raise ValueError(f"{member} has no readable table of contents to rebuild")
    old: list[tuple[_Node, _Node | None, _Node | None]] = []

    def collect(holder: _Node) -> None:
        for item in holder.children:
            if item.local == "li":
                below = item.child("ol", "ul")
                old.append((item, item.child("a") or item.child("span"), below))
                if below:
                    collect(below)

    top = toc.child("ol", "ul")
    if top:
        collect(top)
    if edit.kind == "nav" and len(old) != len(edit.source):
        raise ValueError(f"{member} nests its entries in a way that cannot be rebuilt")
    p = toc.prefix

    def link(entry: Entry, node: _Node | None) -> str:
        label = html.escape(entry.label, quote=False)
        was = edit.source[entry.source - 1] if node and entry.source else None
        wanted = "a" if entry.target else "span"
        if was is None or node.local != wanted:
            if not entry.target:
                return f"<{p}span>{label}</{p}span>"
            href = _attr_escape(_href(entry.target, member), '"')
            return f'<{p}a href="{href}">{label}</{p}a>'
        opening = text[node.start : node.inner]
        if entry.target != was.target:
            opening = _retag(text, node, {"href": _href(entry.target, member)})
        inner = text[node.inner : node.close] if entry.label == was.label else label
        return opening + inner + text[node.close : node.end]

    def render(rows: list[tuple[Entry, list]], opening: str, pad: str) -> str:
        out = [opening]
        for entry, children in rows:
            item = anchor = below = None
            if edit.kind == "nav" and entry.source:
                item, anchor, below = old[entry.source - 1]
            tag = text[item.start : item.inner] if item else f"<{p}li>"
            body = link(entry, anchor)
            if children:
                start = f"<{p}ol>"
                if below and below.local == "ol":
                    start = text[below.start : below.inner]
                body += render(children, start, pad + "  ")
            out.append(f"{pad}  {tag}{body}</{p}li>")
        return "\n".join([*out, f"{pad}</{p}ol>"])

    rows = _nested(edit.entries or [])
    if top:
        opening = text[top.start : top.inner] if top.local == "ol" else f"<{p}ol>"
        opening = re.sub(r"\s*/>\Z", ">", opening)
        return text[: top.start] + render(rows, opening, "") + text[top.end :]
    return text[: toc.close] + render(rows, f"<{p}ol>", "") + text[toc.close :]


def rebuild_ncx(text: str, member: str, edit: ContentsEdit) -> str:
    """`text` with its navMap written from the plan, and renumbered."""
    root = _scan(text)
    navmap = root.child("navMap") if root else None
    if navmap and navmap.end == navmap.inner:  # <navMap/>
        opening = re.sub(r"\s*/>\Z", ">", text[navmap.start : navmap.inner])
        whole = f"{opening}</{navmap.name}>"
        return rebuild_ncx(
            text[: navmap.start] + whole + text[navmap.end :], member, edit
        )
    if navmap is None:
        raise ValueError(f"{member} has no readable navMap to rebuild")
    points = [node for node in navmap.walk() if node.local == "navPoint"]
    if len(points) != (len(edit.source) if edit.kind == "ncx" else edit.ncx_entries):
        raise ValueError(f"{member} nests its entries in a way that cannot be rebuilt")
    p = navmap.prefix
    used = set(re.findall(r"""\sid\s*=\s*["']([^"']*)""", _mask(text)))
    numbered = not points or "playOrder" in text
    new_ids = (i for n in range(1, 10**9) if (i := f"contents-{n}") not in used)

    def first_target(entry: Entry, children: list) -> str:
        return entry.target or first_target(*children[0])

    def render(rows: list[tuple[Entry, list]], pad: str) -> str:
        out = ""
        for entry, children in rows:
            number = entry.source if edit.kind == "ncx" else entry.ncx
            node = points[number - 1] if number else None
            target = first_target(entry, children)
            was = edit.source[entry.source - 1] if entry.source else None
            label = (
                f"<{p}navLabel><{p}text>{html.escape(entry.label, quote=False)}"
                f"</{p}text></{p}navLabel>"
            )
            content = (
                f'<{p}content src="{_attr_escape(_href(target, member), chr(34))}"/>'
            )
            if node is None:
                order = ' playOrder="0"' if numbered else ""
                opening = f'<{p}navPoint id="{next(new_ids)}"{order}>'
                body = label + content
            else:
                opening, body, labelled = text[node.start : node.inner], "", False
                keep = was is not None and was.label == entry.label
                for child in node.children:
                    part = text[child.start : child.end]
                    if child.local == "navLabel" and not keep:
                        part, labelled = "" if labelled else label, True
                    elif child.local == "content":
                        src = _target(_value(text, child, "src"), member)
                        same = was is not None and was.target == entry.target
                        part = part if same or src == target else content
                    elif child.local == "navPoint":
                        part = ""
                    body += part
            out += f"{pad}{opening}{body}"
            if children:
                out += render(children, pad + "  ") + pad
            out += f"</{p}navPoint>"
        return out

    body = render(_nested(edit.entries or []), "\n  ")
    top = [node for node in navmap.children if node.local == "navPoint"]
    start = top[0].start if top else navmap.close
    start = len(text[:start].rstrip())
    end = top[-1].end if top else navmap.close
    text = text[:start] + body + text[end:]
    depth = str(max(entry.level for entry in edit.entries or []))
    for m in _tags(_mask(text), "meta"):
        if _attribute(m[2], "name") == "dtb:depth":
            tag = _set_attributes(text[m.start() : m.end()], {"content": depth})
            text = text[: m.start()] + tag + text[m.end() :]
            break
    return fix_ncx_playorder(text, force=True)[0]


def _metadata(book_opf: Any, name: str) -> str:
    dc = "{http://purl.org/dc/elements/1.1/}"
    return next(
        (" ".join(e.text.split()) for e in book_opf.iter(dc + name) if e.text), ""
    )


def new_nav(package: Any) -> str:
    """An EPUB 3 navigation document with an empty list, for a book with none."""
    title = html.escape(_metadata(package, "title") or "Untitled", quote=False)
    language = _attr_escape(_metadata(package, "language") or "und", '"')
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        f'xmlns:epub="http://www.idpf.org/2007/ops" lang="{language}" '
        f'xml:lang="{language}">\n<head><title>{title}</title></head>\n'
        '<body><nav epub:type="toc" id="toc"><ol></ol></nav></body>\n</html>\n'
    )


def new_ncx(package: Any) -> str:
    """An EPUB 2 NCX with an empty navMap, for a book with none."""
    title = html.escape(_metadata(package, "title") or "Untitled", quote=False)
    wanted = package.get("unique-identifier")
    uid = next(
        (e.text or "" for e in package.iter() if wanted and e.get("id") == wanted), ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n<head>'
        f'<meta name="dtb:uid" content="{_attr_escape(uid.strip(), chr(34))}"/>'
        '<meta name="dtb:depth" content="1"/>'
        '<meta name="dtb:totalPageCount" content="0"/>'
        '<meta name="dtb:maxPageNumber" content="0"/></head>\n'
        f"<docTitle><text>{title}</text></docTitle>\n<navMap></navMap>\n</ncx>\n"
    )
