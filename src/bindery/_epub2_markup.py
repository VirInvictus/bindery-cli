"""Byte-preserving edits for narrow XHTML content-model violations."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from xml.parsers import expat
from xml.sax.saxutils import escape

from .transforms import walk_attrs

_XHTML = "http://www.w3.org/1999/xhtml"
_OPS = "http://www.idpf.org/2007/ops"
_XML_ID = "http://www.w3.org/XML/1998/namespace\x1fid"
_INLINE = frozenset(
    "a abbr acronym b bdo big br cite code del dfn em i img input ins kbd label "
    "map object q rb rbc rp rt rtc ruby samp select small span strong sub sup "
    "textarea tt var".split()
)
# Legacy and SVG elements that lay out in a line, so they belong to a text run
# although the content model has no place for them.
_LINE_ONLY = frozenset("applet basefont font nobr s strike u".split())
_BODY_BLOCKS = frozenset(
    "address blockquote center del dir div dl fieldset form h1 h2 h3 h4 h5 h6 hr "
    "ins menu noscript ol p pre table ul".split()
)
_TABLE_SECTIONS = frozenset({"table", "tbody", "thead", "tfoot"})
_FILEPOS = re.compile(
    rb"""<(?:[\w.-]+:)?a\s+id\s*=\s*(?:"filepos[0-9]+"|'filepos[0-9]+')"""
    rb"""\s*>\s*</(?:[\w.-]+:)?a\s*>"""
)


# Legacy elements whose whole effect is one CSS declaration.
_DECORATED = {
    "strike": "text-decoration: line-through",
    "s": "text-decoration: line-through",
    "u": "text-decoration: underline",
}
_CLEAR = {"all": "both", "left": "left", "right": "right"}
# XHTML 1.1 elements with a `type` of their own; elsewhere it is not allowed. The
# list elements belong to --strip-presentational-attrs, where it sets the marker.
_TYPED = frozenset(
    "a button input li link object ol param script source style ul".split()
)
_LEGACY_HINT = re.compile(
    r"<(?:[\w.-]+:)?(?:strike|s|u)[\s/>]|\s(?:type|hidden|clear|start|name)\s*="
)
_NCNAME = re.compile(r"[A-Za-z_][\w.-]*")
_ANY_TAG = re.compile(rb"<[^>]*>")
_BODY_ROLE_HINT = re.compile(
    r"<(?:[\w.-]+:)?body(?=\s)(?:\"[^\"]*\"|'[^']*'|[^<>\"'])*?\srole\s*="
)
# DPUB-ARIA section roles whose `epub:type` has the same name.
_BODY_SEMANTICS = frozenset(
    "abstract acknowledgments afterword appendix bibliography chapter colophon "
    "conclusion cover credits dedication endnotes epigraph epilogue errata foreword "
    "glossary index introduction notice part preface prologue qna toc".split()
)
_EMPTY_ANCHOR = re.compile(
    rb"""<(?:[\w.-]+:)?a(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>"'])*+"""
    rb"""(?:(?<=/)>|(?<!/)>\s*</(?:[\w.-]+:)?a\s*>)"""
)
_START_TAG = re.compile(rb"""<[\w.:-]+(?:"[^"]*"|'[^']*'|[^>"'])*+>""")
_ID_VALUE = re.compile(rb"""\sid\s*=\s*("[^"]*"|'[^']*')""")
_CSS_NOISE = re.compile(
    r"""/\*.*?\*/|"(?:\\.|[^"\\])*+"|'(?:\\.|[^'\\])*+'""", re.DOTALL
)
# The lookbehind starts a match only where a selector can start, so a long run
# with no rule in it is read once rather than once per character.
_CSS_RULE = re.compile(r"(?<![^{};])([^{};]++)\{([^{}]*+)\}")
_CSS_BRACKETS = re.compile(r"\[[^\]]*\]")
_CSS_COMPOUND = re.compile(r"[^\s>+~]+")
# Selectors whose match depends on an element's place among its siblings.
_CSS_POSITION = re.compile(
    r"[+~]|:(?:nth-|only-|has\(|not\(|is\(|where\(|empty|(?:first|last)-(?:child|of-type))"
)
# `[type=x]`, `[epub|type]`, and `[epub\:type]` all test the name `type`.
_CSS_ATTRIBUTE = re.compile(r"\[\s*(?:[\w*-]*(?:\||\\:))?([\w-]+)")
_CSS_LAYOUT = {
    "display": "display",
    "clear": "clear",
    "text-decoration": "decoration",
    "text-decoration-line": "decoration",
}
# Declarations that repeat a new element's own defaults, as `property:value`.
_CSS_NEUTRAL = re.compile(
    r"(?:margin|padding|border|outline)[\w-]*:(?:(?:-?0*\.?0+(?:[a-z]+|%)?|none|auto)\s*)+"
    r"|(?:float|clear|text-decoration|background|background-image|content):none"
    r"|position:static|vertical-align:baseline|overflow:visible"
    r"|background(?:-color)?:transparent"
    r"|(?:color|font|line-height|letter|word|text-(?:align|indent|transform)|cursor)"
    r"[\w-]*:inherit|font-size:(?:100%|1em)"
)
_CSS_TEXT_ONLY = re.compile(
    r"(?:color|cursor|font|text|letter|word|line-height|hyphens|-webkit-text|orphans"
    r"|widows|quotes|speak|voice)[\w-]*"
)


def style_hazards(*sheets: str) -> frozenset[str]:
    """What the given CSS makes unsafe for the anchor and body-run repairs.

    - ``position``: a selector depends on sibling order, or on a child of body;
    - ``a``: a bare anchor is styled at all; ``a-box``: beyond its text;
    - ``span`` / ``div``: a new bare element of that name would be styled;
    - ``tag:x``: a selector names the legacy element ``x``;
    - ``attr:x``: a selector tests the attribute ``x``;
    - ``name-content``: CSS may hide or generate accessible label text;
    - ``display:t``, ``clear:t``, ``decoration:t``: a rule sets that property on
      the class ``.t``, the id ``#t``, the element ``t``, or ``*``.
    """
    found: set[str] = set()
    for sheet in sheets:
        css = _CSS_NOISE.sub(lambda m: "" if m[0][0] == "/" else "''", sheet)
        for selectors, body in _CSS_RULE.findall(css):
            selectors = selectors.strip().lower()
            if selectors.startswith("@"):
                continue
            if re.search(
                r"(?i)(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|content\s*:)",
                body,
            ):
                found.add("name-content")
            styled = [
                (name.strip().lower(), value.partition("!")[0].strip().lower())
                for name, colon, value in (d.partition(":") for d in body.split(";"))
                if colon
            ]
            layout = {_CSS_LAYOUT[n] for n, _ in styled if n in _CSS_LAYOUT}
            styled = [
                (n, v) for n, v in styled if not _CSS_NEUTRAL.fullmatch(f"{n}:{v}")
            ]
            boxed = any(not _CSS_TEXT_ONLY.fullmatch(name) for name, _ in styled)
            found.update(f"attr:{name}" for name in _CSS_ATTRIBUTE.findall(selectors))
            selectors = _CSS_BRACKETS.sub("[]", selectors)
            if _CSS_POSITION.search(selectors) or re.search(
                r"(?:^|[\s,])body[^\s,>]*\s*>", selectors
            ):
                found.add("position")
            for selector in selectors.split(","):
                parts = _CSS_COMPOUND.findall(selector)
                for i, part in enumerate(parts):
                    name = re.match(r"[\w-]*", part)[0]
                    if name in _DECORATED:
                        found.add(f"tag:{name}")
                    if layout and i == len(parts) - 1:
                        for token in re.findall(r"[.#][\w-]+", part) or [name or "*"]:
                            found.update(f"{prop}:{token}" for prop in layout)
                    if "." in part or ":link" in part or ":visited" in part:
                        continue
                    subject = i == len(parts) - 1
                    default = ("display", "block" if name == "div" else "inline")
                    if subject and not set(styled) - {default}:
                        continue
                    if name == "a":
                        found.add("a")
                        if boxed or not subject:
                            found.add("a-box")
                    elif name in ("span", "div"):
                        found.add(name)
                    elif not name and "#" not in part:  # `*`, `[...]`, `:hover`
                        found.add("div")
                        if boxed:
                            found.add("a-box")
    return frozenset(found)


@dataclass
class _Element:
    name: str
    prefix: str
    start: int
    anchor_id: str | None
    attrs: dict[str, str] = field(default_factory=dict)
    parent: _Element | None = None
    children: list[_Element | int] = field(default_factory=list)
    close: int = -1
    name_parts: list[_Element | str] = field(default_factory=list)


class _UnsupportedMarkup(Exception):
    """A document declares an internal DTD subset."""


def _read_elements(
    text: str, *, collect_names: bool = False
) -> tuple[list[_Element], Counter[str]]:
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
        node = _Element(
            local,
            prefix,
            parser.CurrentByteIndex,
            anchor_id,
            attrs,
            stack[-1] if stack else None,
        )
        if stack:
            stack[-1].children.append(node)
            if collect_names:
                stack[-1].name_parts.append(node)
        stack.append(node)
        elements.append(node)

    def end(_name: str) -> None:
        stack.pop().close = parser.CurrentByteIndex

    def data(value: str) -> None:
        if collect_names and stack:
            stack[-1].name_parts.append(value)
        if stack and value.strip(" \t\r\n"):
            offset = parser.CurrentByteIndex if cdata_start is None else cdata_start
            children = stack[-1].children
            if not children or not isinstance(children[-1], int):
                children.append(offset)

    def skipped_entity(_name: str, is_parameter: bool) -> None:
        if not is_parameter:
            if collect_names:
                raise _UnsupportedMarkup
            data("&")  # an undeclared reference is still visible text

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
    parser.SkippedEntityHandler = skipped_entity
    parser.StartCdataSectionHandler = start_cdata
    parser.EndCdataSectionHandler = end_cdata
    parser.StartDoctypeDeclHandler = doctype
    parser.Parse(text, True)
    return elements, ids


def _wrap_runs(
    node: _Element, children: list[_Element | int], line: frozenset[str]
) -> list[tuple[int, int, bytes]]:
    """A `div` around each run of text and `line` elements among the children."""
    edits = []
    run_start = None
    tag = f"{node.prefix}div".encode()
    for child in [*children, _Element("", "", node.close, None)]:
        if isinstance(child, int) or child.name in line:
            if run_start is None:
                run_start = child if isinstance(child, int) else child.start
        elif run_start is not None:
            edits.append((run_start, run_start, b"<" + tag + b">"))
            edits.append((child.start, child.start, b"</" + tag + b">"))
            run_start = None
    return edits


def _empty_anchor_end(raw: bytes, node: _Element) -> int | None:
    """Where an anchor with nothing at all inside it ends, else None."""
    match = _EMPTY_ANCHOR.match(raw, node.start)
    return match.end() if match and node.name == "a" else None


def _target_id(node: _Element, ids: Counter[str]) -> str | None:
    """The unique id of an anchor that carries nothing else (a `name` that
    repeats the id aside)."""
    value = node.attrs.get("id")
    if not value or ids[value] != 1 or set(node.attrs) - {"id", "name"}:
        return None
    return value if node.attrs.get("name", value) == value else None


def _as_span(raw: bytes, node: _Element) -> list[tuple[int, int, bytes]] | None:
    """The edits that turn a target-only anchor into a span with the same id."""
    tag = _START_TAG.match(raw, node.start)
    ident = _ID_VALUE.search(tag[0]) if tag else None
    if tag is None or ident is None:
        return None
    closed = tag[0].endswith(b"/>")
    span = f"{node.prefix}span".encode()
    edits = [
        (
            node.start,
            tag.end(),
            b"<%s id=%s%s" % (span, ident[1], b"/>" if closed else b">"),
        )
    ]
    if not closed:
        name = f"</{node.prefix}a".encode()
        if not raw.startswith(name, node.close):
            return None
        edits.append((node.close, node.close + len(name), b"</" + span))
    return edits


def _nested_anchor_edits(
    raw: bytes, elements: list[_Element], ids: Counter[str], hazards: frozenset[str]
) -> list[list[tuple[int, int, bytes]]]:
    """One edit list per anchor pair where one anchor is only a target.

    An empty target inside a link, or a target wrapped around nothing but a
    link, becomes a span. Two competing links are never touched.
    """
    if hazards & {"a-box", "span"}:
        return []
    repairs = []
    for node in elements:
        if node.name != "a" or _target_id(node, ids) is None:
            continue
        outer = node.parent
        while outer is not None and outer.name != "a":
            outer = outer.parent
        inside_link = (
            outer is not None
            and "href" in outer.attrs
            and _empty_anchor_end(raw, node) is not None
        )
        only = node.children[0] if len(node.children) == 1 else None
        around_link = (
            outer is None
            and "a" not in hazards
            and isinstance(only, _Element)
            and only.name == "a"
            and "href" in only.attrs
        )
        if (inside_link or around_link) and (edits := _as_span(raw, node)):
            repairs.append(edits)
    return repairs


def repair_markup(
    text: str,
    *,
    wrap_quotes: bool = False,
    move_anchors: bool = False,
    wrap_body: bool = False,
    drop_anchors: bool = False,
    nested_anchors: bool = False,
    hazards: Callable[[], frozenset[str]] = frozenset,
) -> tuple[str, dict[str, int]]:
    """Run the selected content-model repairs over one document.

    `hazards` answers `style_hazards` for the book and this document. It is
    called only when a repair that depends on the stylesheet has work to do.
    """
    wrap_quotes = wrap_quotes and "blockquote" in text
    move_anchors = move_anchors and "filepos" in text
    if not (wrap_quotes or move_anchors or wrap_body or drop_anchors or nested_anchors):
        return text, {}
    try:
        elements, ids = _read_elements(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, {}

    raw = text.encode("utf-8")
    edits: list[tuple[int, int, bytes]] = []
    counts: Counter[str] = Counter()
    scripted = any(node.name == "script" for node in elements)
    dropped: set[int] = set()
    if nested_anchors and not scripted and sum(n.name == "a" for n in elements) > 1:
        for repair in _nested_anchor_edits(raw, elements, ids, hazards()):
            edits.extend(repair)
            counts["nested_anchors_rewritten"] += 1
    body = next((node for node in elements if node.name == "body"), None)
    if drop_anchors and body is not None and not scripted:
        around = [None, *body.children, None]
        for before, child, after in zip(around, around[1:], around[2:], strict=False):
            if (
                isinstance(child, _Element)
                and not child.attrs
                and not isinstance(before, int)
                and not isinstance(after, int)
                and (end := _empty_anchor_end(raw, child)) is not None
            ):
                if hazards() & {"position", "a-box"}:
                    break
                edits.append((child.start, end, b""))
                dropped.add(child.start)
                counts["empty_body_anchors_removed"] += 1
    if wrap_body and body is not None and not scripted:
        kept = [
            child
            for child in body.children
            if isinstance(child, int) or child.start not in dropped
        ]
        line = _INLINE | _LINE_ONLY
        known = all(isinstance(c, int) or c.name in line | _BODY_BLOCKS for c in kept)
        wraps = _wrap_runs(body, kept, line) if known else []
        if wraps and not hazards() & {"position", "div"}:
            edits.extend(wraps)
            counts["body_inline_runs_wrapped"] += len(wraps) // 2
    for node in elements:
        if wrap_quotes and node.name == "blockquote":
            wraps = _wrap_runs(node, node.children, _INLINE)
            if wraps:
                edits.extend(wraps)
                counts["blockquote_inline_runs_wrapped"] += len(wraps) // 2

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
    return _join(raw, edits), dict(counts)


def _join(raw: bytes, edits: list[tuple[int, int, bytes]]) -> str:
    parts: list[bytes] = []
    position = 0
    for start, end, replacement in sorted(edits, key=lambda edit: edit[0]):
        parts.extend((raw[position:start], replacement))
        position = end
    parts.append(raw[position:])
    return b"".join(parts).decode("utf-8")


def convert_legacy_markup(
    text: str, hazards: Callable[[], frozenset[str]] = frozenset
) -> tuple[str, dict[str, int]]:
    """Replace the HTML 4 markup XHTML 1.1 dropped with what it means in CSS.

    Every conversion keeps the page looking the same. One is skipped when a
    stylesheet could tell the old form from the new, because an inline style
    outranks a rule that the old attribute gave way to.
    """
    if not _LEGACY_HINT.search(text):
        return text, {}
    try:
        elements, ids = _read_elements(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, {}
    if any(node.name == "script" for node in elements):
        return text, {}
    raw = text.encode("utf-8")
    edits: list[tuple[int, int, bytes]] = []
    counts: Counter[str] = Counter()
    css: frozenset[str] | None = None

    def ruled(node: _Element, prop: str) -> bool:
        """Whether some rule may already set `prop` on this element."""
        names = [f".{name}" for name in node.attrs.get("class", "").lower().split()]
        names += [f"#{node.attrs.get('id', '').lower()}", node.name, "*"]
        return any(f"{prop}:{name}" in css for name in names)

    for node in elements:
        attrs = node.attrs
        inline = attrs.get("style", "").lower()
        drop: set[str] = set()
        style = rename = None
        fired: list[str] = []
        if not node.name or not (node.name in _DECORATED or attrs):
            continue
        if css is None:
            css = hazards()
        if (
            node.name in _DECORATED
            and not css & {"span", f"tag:{node.name}"}
            and not ruled(node, "decoration")
        ):
            style, rename = _DECORATED[node.name], "span"
            fired.append("legacy_elements_styled")
        if "type" in attrs and node.name not in _TYPED and "attr:type" not in css:
            drop.add("type")
            fired.append("unqualified_types_removed")
        if (
            "hidden" in attrs
            and rename is None
            and attrs["hidden"].strip().lower() != "until-found"
            and "display" not in inline
            and "attr:hidden" not in css
            and not ruled(node, "display")
        ):
            drop.add("hidden")
            style = "display: none"
            fired.append("hidden_attrs_styled")
        if node.name == "br" and "clear" in attrs and "attr:clear" not in css:
            value = attrs["clear"].strip().lower()
            if value in ("", "none"):
                drop.add("clear")
                fired.append("br_clears_styled")
            elif value in _CLEAR and "clear" not in inline and not ruled(node, "clear"):
                drop.add("clear")
                style = f"clear: {_CLEAR[value]}"
                fired.append("br_clears_styled")
        if node.name == "ol" and attrs.get("start", "").strip() == "1":
            if "attr:start" not in css:  # numbering from one is the default
                drop.add("start")
                fired.append("default_list_starts_removed")
        new_id = None
        if node.name == "a" and "name" in attrs and "attr:name" not in css:
            name = attrs["name"]
            if ids[name] == 1 and _NCNAME.fullmatch(name):
                if attrs.get("id", name) == name and _XML_ID not in attrs:
                    drop.add("name")
                    new_id = None if "id" in attrs else name
                    fired.append("anchor_names_replaced")
        if not fired:
            continue
        rewritten = _retag(raw, node, rename, drop, style, new_id)
        if rewritten is not None:
            edits.extend(rewritten)
            counts.update(fired)
    return (_join(raw, edits), dict(counts)) if edits else (text, {})


def _retag(
    raw: bytes,
    node: _Element,
    rename: str | None,
    drop: set[str],
    style: str | None,
    new_id: str | None,
) -> list[tuple[int, int, bytes]] | None:
    """The edits that rename an element and change its attributes in place."""
    match = _START_TAG.match(raw, node.start)
    if match is None:
        return None
    tag = match[0].decode("utf-8")
    old_name = f"{node.prefix}{node.name}"
    cuts: list[tuple[int, int, str]] = []
    if rename:
        cuts.append((1, 1 + len(old_name), f"{node.prefix}{rename}"))
    for name, quote, value, start, end, value_start, _ in walk_attrs(tag, 1):
        if name in drop:
            if name == "name" and new_id is not None:
                cuts.append((start, end, f"id={quote}{value}{quote}"))
            else:
                while tag[start - 1].isspace():
                    start -= 1
                cuts.append((start, end, ""))
        elif name == "style" and style:
            joint = "; " if value.strip() else ""
            cuts.append((value_start, value_start, style + joint))
            style = None
    if style:
        at = 1 + len(old_name)
        cuts.append((at, at, f' style="{style}"'))
    for start, end, new in sorted(cuts, reverse=True):
        tag = tag[:start] + new + tag[end:]
    edits = [(node.start, match.end(), tag.encode("utf-8"))]
    if rename and not match[0].endswith(b"/>"):
        close = f"</{old_name}".encode()
        if not raw.startswith(close, node.close):
            return None
        edits.append(
            (node.close, node.close + len(close), f"</{node.prefix}{rename}".encode())
        )
    return edits


def _epub_type(attrs: dict[str, str]) -> frozenset[str]:
    for name, value in attrs.items():
        if name.split("\x1f")[:2] == [_OPS, "type"]:
            return frozenset(value.lower().split())
    return frozenset()


def dedupe_landmarks(
    text: str, resolve: Callable[[str], str | None]
) -> tuple[str, int]:
    """Drop a landmark that repeats an earlier one in the same list.

    Two entries match only when their target, `epub:type`, label, and every
    other attribute agree. `resolve` maps an href to its canonical target.
    """
    if "landmarks" not in text:
        return text, 0
    try:
        elements, _ids = _read_elements(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, 0
    if any(node.name == "script" for node in elements):
        return text, 0
    raw = text.encode("utf-8")
    seen: set[tuple] = set()
    edits: list[tuple[int, int, bytes]] = []

    def identity(node: _Element) -> tuple | None:
        parts: list[tuple] = []
        links = 0
        queue = [node]
        for item in queue:
            if item.name in ("", "ol", "ul"):
                return None
            attrs = dict(item.attrs)
            if item.name == "a":
                links += 1
                target = resolve(attrs.pop("href", ""))
                if target is None or not _epub_type(attrs):
                    return None
                parts.append((target, _epub_type(attrs)))
            plain = [
                (k, v.strip())
                for k, v in attrs.items()
                if k.split("\x1f")[:2] != [_OPS, "type"]
            ]
            parts.append((item.name, *sorted(plain)))
            queue.extend(child for child in item.children if type(child) is _Element)
        label = b" ".join(_ANY_TAG.sub(b"", raw[node.start : node.close]).split())
        return (*parts, label) if links == 1 else None

    for node in elements:
        parent = node.parent
        nav = parent.parent if parent else None
        if node.name != "li" or parent.name != "ol" or nav is None:
            continue
        if nav.name != "nav" or "landmarks" not in _epub_type(nav.attrs):
            continue
        key = identity(node)
        if key is None:
            continue
        key = (nav.start, *key)
        if key not in seen:
            seen.add(key)
            continue
        start, end = node.start, raw.index(b">", node.close) + 1
        while raw[start - 1 : start].isspace():
            start -= 1
        edits.append((start, end, b""))
    return (_join(raw, edits), len(edits)) if edits else (text, 0)


def fix_body_role(
    text: str, hazards: Callable[[], frozenset[str]] = frozenset
) -> tuple[str, int]:
    """Move a DPUB role the body may not carry into its `epub:type`.

    Each role in the map has an `epub:type` of the same name and meaning, so
    nothing is lost. Any other role is left for a person to place.
    """
    if not _BODY_ROLE_HINT.search(text):
        return text, 0
    try:
        elements, _ids = _read_elements(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, 0
    body = next((node for node in elements if node.name == "body"), None)
    if body is None or any(node.name == "script" for node in elements):
        return text, 0
    roles = body.attrs.get("role", "").lower().split()
    types = [role.removeprefix("doc-") for role in roles]
    if not roles or not all(
        role.startswith("doc-") and name in _BODY_SEMANTICS
        for role, name in zip(roles, types, strict=True)
    ):
        return text, 0
    present = _epub_type(body.attrs)
    missing = [name for name in dict.fromkeys(types) if name not in present]
    css = hazards()
    if "attr:role" in css or (missing and "attr:type" in css):
        return text, 0
    raw = text.encode("utf-8")
    match = _START_TAG.match(raw, body.start)
    root = _START_TAG.match(raw, elements[0].start)
    if match is None or root is None:
        return text, 0
    tag = match[0].decode("utf-8")
    bound = {
        name: value
        for source in (root[0].decode("utf-8"), tag)
        for name, _quote, value, *_ in walk_attrs(source, 1)
        if name.startswith("xmlns:")
    }
    type_name = next(
        (
            f"{name.split(chr(31))[2]}:type"
            for name in body.attrs
            if name.split("\x1f")[:2] == [_OPS, "type"]
        ),
        None,
    )
    declare = ""
    if missing and type_name is None:
        if bound.get("xmlns:epub", _OPS) != _OPS:
            return text, 0
        if "xmlns:epub" not in bound:
            declare = f'xmlns:epub="{_OPS}" '
    cuts: list[tuple[int, int, str]] = []
    for name, _quote, value, start, end, value_start, _ in walk_attrs(tag, 1):
        if name == type_name and missing:
            at = value_start + len(value)
            joint = " " if value.strip() else ""
            cuts.append((at, at, joint + " ".join(missing)))
        elif name == "role" and missing and type_name is None:
            cuts.append((start, end, f'{declare}epub:type="{" ".join(missing)}"'))
        elif name == "role":
            while tag[start - 1].isspace():
                start -= 1
            cuts.append((start, end, ""))
    for start, end, new in sorted(cuts, reverse=True):
        tag = tag[:start] + new + tag[end:]
    return _join(raw, [(body.start, match.end(), tag.encode("utf-8"))]), 1


_OPTIONAL_NAV_TYPES = frozenset({"landmarks", "page-list", "loa", "loi", "lot", "lov"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


# The two ARIA attributes a `nav` in the navigation document may not carry, and
# the attribute that carries the same name where the schema allows it.
_ARIA_LABELLEDBY = "aria-labelledby"
_ARIA_LABEL = "aria-label"
_NAV_NAME_ATTRS = frozenset({_ARIA_LABELLEDBY, _ARIA_LABEL})
_NAME_TARGETS = _HEADING_TAGS | {"p", "div", "span"}
_NAME_INLINE = frozenset(
    {"b", "em", "i", "span", "strong", "small", "code", "s", "sub", "sup"}
)
_NAME_ATTRS = frozenset({"id", _XML_ID})
# A name that runs longer than this is a section, not a name: the reference
# names something other than a label, so a person decides.
_NAME_LIMIT = 200


def _flat_name(value: str) -> str:
    return re.sub(r"[ \t\r\n]+", " ", value).strip(" \t\r\n")


def _element_text(node: _Element) -> str:
    """Decode a plain text label without guessing richer accessible names.

    Only ordinary text and unadorned inline formatting are supported. Text
    chunks retain their order and adjacency; XML entities are already decoded
    by the document parser. Hidden, explicitly named, or semantically rich
    descendants can change the accessible name and need human review.
    """
    if node.name not in _NAME_TARGETS or set(node.attrs) - _NAME_ATTRS:
        return ""
    parts: list[str] = []
    pending = list(reversed(node.name_parts))
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            parts.append(item)
        elif item.name in _NAME_INLINE and not item.attrs:
            pending.extend(reversed(item.name_parts))
        else:
            return ""
    return _flat_name("".join(parts))


def _aria_name(
    elements: list[_Element],
    ids: Counter[str],
    nav: _Element,
    labelledby: str,
) -> str:
    """The accessible name an `aria-labelledby` value computes to, or "".

    Refuses an unresolved reference, a duplicated id, a target that is the nav
    itself or one of its ancestors (that names the section, not the list), and
    a target without a plainly attributable text label.
    """
    tokens = _flat_name(labelledby).split(" ")
    if not tokens or len(set(tokens)) != len(tokens):
        return ""
    ancestors: set[int] = set()
    walker = nav.parent
    while walker is not None:
        ancestors.add(id(walker))
        walker = walker.parent
    parts: list[str] = []
    for token in tokens:
        if ids[token] != 1:
            return ""
        target = next(
            (
                node
                for node in elements
                if node.attrs.get("id") == token or node.attrs.get(_XML_ID) == token
            ),
            None,
        )
        if target is None or target is nav or id(target) in ancestors:
            return ""
        text = _element_text(target)
        if not text:
            return ""
        parts.append(text)
    name = " ".join(parts)
    return "" if len(name) > _NAME_LIMIT else name


def fix_nav_aria_name(
    text: str, hazards: Callable[[], frozenset[str]] = frozenset
) -> tuple[str, int]:
    """Carry a navigation document `nav`'s ARIA name into its `title`.

    EPUBCheck 5.4.0 rejects `aria-label` and `aria-labelledby` on any `nav` in
    the navigation document, and allows only `aria-expanded` among the ARIA
    attributes there. `title` is allowed and supplies the same author-level
    name, so the label moves rather than being dropped (issue #409).

    Only one nav at a time, and only when the name is unambiguous: the nav
    carries exactly one of the two attributes, has no `title` yet, every
    `aria-labelledby` token resolves to exactly one plain text label, and the
    name is short enough to be a name. Everything else stays for
    a person. A document with a `script`, or a stylesheet that selects on the
    attributes or may affect label content, is left alone.
    """
    if _ARIA_LABEL not in text:
        return text, 0
    try:
        elements, ids = _read_elements(text, collect_names=True)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, 0
    if any(node.name == "script" for node in elements):
        return text, 0
    css = hazards()
    if "name-content" in css or any(
        f"attr:{name}" in css for name in ("aria-labelledby", "aria-label", "title")
    ):
        return text, 0
    raw = text.encode("utf-8")
    edits: list[tuple[int, int, bytes]] = []
    for node in elements:
        if node.name != "nav":
            continue
        present = _NAV_NAME_ATTRS.intersection(node.attrs)
        if len(present) != 1 or "title" in node.attrs:
            continue
        attr = next(iter(present))
        if attr == _ARIA_LABELLEDBY:
            name = _aria_name(elements, ids, node, node.attrs[attr])
        else:
            name = _flat_name(node.attrs[attr])
            name = name if len(name) <= _NAME_LIMIT else ""
        if not name:
            continue
        quote = "'" if '"' in name and "'" not in name else '"'
        name = escape(name, {quote: "&quot;" if quote == '"' else "&apos;"})
        tag = _START_TAG.match(raw, node.start)
        if tag is None:
            continue
        start_tag = tag[0].decode("utf-8")
        cuts: list[tuple[int, int, str]] = []
        for name_, _q, _v, start, end, _vs, _ve in walk_attrs(start_tag, 1):
            if name_ == attr:
                # the whitespace before the attribute stays, so the rewritten
                # tag keeps every separator its neighbours rely on
                cuts.append((start, end, f"title={quote}{name}{quote}"))
        if not cuts:
            continue
        new_tag = start_tag
        for start, end, new in sorted(cuts, reverse=True):
            new_tag = new_tag[:start] + new + new_tag[end:]
        edits.append((node.start, tag.end(), new_tag.encode("utf-8")))
    if not edits:
        return text, 0
    return _join(raw, edits), len(edits)


def prune_empty_nav(text: str) -> tuple[str, int]:
    """Remove strictly empty optional EPUB 3 ``<nav>`` sections.

    Only recognized optional navigation types (``landmarks``, ``page-list``,
    ``loa``, ``loi``, ``lot``, ``lov``) qualify. The mandatory ``toc`` nav,
    unknown or untyped navs, any nav carrying visible text or a nonempty
    heading, any nav with an ``id``/``xml:id`` anywhere in its subtree, any
    nav containing comments/CDATA, or any nav with list items or links are
    left intact.
    """
    if "nav" not in text.lower():
        return text, 0
    try:
        elements, _ids = _read_elements(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, 0
    if any(node.name == "script" for node in elements):
        return text, 0
    raw = text.encode("utf-8")
    edits: list[tuple[int, int, bytes]] = []
    removed_spans: list[tuple[int, int]] = []

    def is_empty_optional(node: _Element) -> bool:
        if node.name != "nav":
            return False
        types = _epub_type(node.attrs)
        if not types or "toc" in types or not (types & _OPTIONAL_NAV_TYPES):
            return False
        queue = [node]
        while queue:
            cur = queue.pop()
            if cur.attrs.get("id") or cur.attrs.get(_XML_ID):
                return False
            for child in cur.children:
                if isinstance(child, int):
                    return False
                if child.name not in ("ol", *_HEADING_TAGS):
                    return False
                queue.append(child)
        return True

    for node in elements:
        if not is_empty_optional(node):
            continue
        if any(s <= node.start and node.start < e for s, e in removed_spans):
            continue
        open_end = raw.index(b">", node.start) + 1
        end = (
            open_end
            if raw[open_end - 2 : open_end] == b"/>"
            else raw.index(b">", node.close) + 1
        )
        span = raw[node.start : end]
        if b"<!--" in span or b"<![CDATA[" in span:
            continue
        start = node.start
        while start > 0 and raw[start - 1 : start].isspace():
            start -= 1
        edits.append((start, end, b""))
        removed_spans.append((node.start, end))
    return (_join(raw, edits), len(edits)) if edits else (text, 0)
