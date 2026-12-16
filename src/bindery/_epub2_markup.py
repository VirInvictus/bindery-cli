"""Byte-preserving edits for narrow XHTML 1.1 content-model violations."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from xml.parsers import expat

_XHTML = "http://www.w3.org/1999/xhtml"
_XML_ID = "http://www.w3.org/XML/1998/namespace\x1fid"
_INLINE = frozenset(
    "a abbr acronym b bdo big br cite code del dfn em i img input ins kbd label "
    "map object q rb rbc rp rt rtc ruby samp select small span strong sub sup "
    "textarea tt var".split()
)
_TABLE_SECTIONS = frozenset({"table", "tbody", "thead", "tfoot"})
_FILEPOS = re.compile(
    rb"""<(?:[\w.-]+:)?a\s+id\s*=\s*(?:"filepos[0-9]+"|'filepos[0-9]+')"""
    rb"""\s*>\s*</(?:[\w.-]+:)?a\s*>"""
)


@dataclass
class _Element:
    name: str
    prefix: str
    start: int
    anchor_id: str | None
    children: list[_Element | int] = field(default_factory=list)
    close: int = -1


class _UnsupportedMarkup(Exception):
    """A document declares an internal DTD subset."""


def _read_elements(text: str) -> tuple[list[_Element], Counter[str]]:
    parser = expat.ParserCreate(namespace_separator="\x1f")
    parser.namespace_prefixes = True
    stack: list[_Element] = []
    elements: list[_Element] = []
    ids: Counter[str] = Counter()
    namespace = ""
    cdata_start: int | None = None

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal namespace
        parts = name.split("\x1f")
        uri, local = parts[:2] if len(parts) > 1 else ("", name)
        if not stack:
            if local != "html" or uri not in ("", _XHTML):
                raise _UnsupportedMarkup
            namespace = uri
        if uri != namespace:
            local = ""
        prefix = f"{parts[2]}:" if len(parts) == 3 else ""
        anchor_id = attrs.get("id") if local == "a" else None
        ids.update(
            v
            for v in {
                attrs.get("id"),
                attrs.get(_XML_ID),
                attrs.get("name") if local == "a" else None,
            }
            if v
        )
        node = _Element(local, prefix, parser.CurrentByteIndex, anchor_id)
        if stack:
            stack[-1].children.append(node)
        stack.append(node)
        elements.append(node)

    def end(_name: str) -> None:
        stack.pop().close = parser.CurrentByteIndex

    def data(value: str) -> None:
        if stack and value.strip(" \t\r\n"):
            offset = parser.CurrentByteIndex if cdata_start is None else cdata_start
            children = stack[-1].children
            if not children or not isinstance(children[-1], int):
                children.append(offset)

    def start_cdata() -> None:
        nonlocal cdata_start
        cdata_start = parser.CurrentByteIndex

    def end_cdata() -> None:
        nonlocal cdata_start
        cdata_start = None

    def doctype(_name, _system_id, _public_id, internal_subset) -> None:
        if internal_subset:
            raise _UnsupportedMarkup

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.StartCdataSectionHandler = start_cdata
    parser.EndCdataSectionHandler = end_cdata
    parser.StartDoctypeDeclHandler = doctype
    parser.Parse(text, True)
    return elements, ids


def repair_epub2_markup(
    text: str, *, wrap_quotes: bool, move_anchors: bool
) -> tuple[str, dict[str, int]]:
    wrap_quotes = wrap_quotes and "blockquote" in text
    move_anchors = move_anchors and "filepos" in text
    if not (wrap_quotes or move_anchors):
        return text, {}
    try:
        elements, ids = _read_elements(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, {}

    raw = text.encode("utf-8")
    edits: list[tuple[int, int, bytes]] = []
    counts: Counter[str] = Counter()
    for node in elements:
        if wrap_quotes and node.name == "blockquote":
            boundary = _Element("", "", node.close, None)
            run_start = None
            tag = f"{node.prefix}div".encode()
            for child in [*node.children, boundary]:
                if isinstance(child, int) or child.name in _INLINE:
                    if run_start is None:
                        run_start = child if isinstance(child, int) else child.start
                elif run_start is not None:
                    edits.extend(
                        [
                            (run_start, run_start, b"<" + tag + b">"),
                            (child.start, child.start, b"</" + tag + b">"),
                        ]
                    )
                    counts["blockquote_inline_runs_wrapped"] += 1
                    run_start = None

        if move_anchors and node.name in _TABLE_SECTIONS:
            cell = None
            for child in node.children:
                if isinstance(child, _Element) and child.name == "tr":
                    last = child.children[-1] if child.children else None
                    cell = (
                        last
                        if isinstance(last, _Element) and last.name in {"td", "th"}
                        else None
                    )
                    if cell and not raw.startswith(
                        f"</{cell.prefix}{cell.name}".encode(), cell.close
                    ):
                        cell = None
                    continue
                if isinstance(child, _Element) and child.anchor_id and cell:
                    match = _FILEPOS.match(raw, child.start)
                    if match and ids[child.anchor_id] == 1:
                        edits.append((cell.close, cell.close, match[0]))
                        edits.append((child.start, match.end(), b""))
                        counts["table_filepos_anchors_relocated"] += 1
                        continue
                cell = None

    if not edits:
        return text, {}
    parts: list[bytes] = []
    position = 0
    for start, end, replacement in sorted(edits, key=lambda edit: edit[0]):
        parts.extend((raw[position:start], replacement))
        position = end
    parts.append(raw[position:])
    return b"".join(parts).decode("utf-8"), dict(counts)
