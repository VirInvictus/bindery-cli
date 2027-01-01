"""Byte-preserving XHTML and SVG markup repairs (issues #296, #300, #301, #302).

Stdlib-only and Python 3.11+ compatible so the Bindery Repair Calibre plugin
can vendor this module directly.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from xml.parsers import expat

from ._epub2_markup import _CSS_NOISE, _CSS_RULE
from .transforms import _attr_escape, walk_attrs

_XHTML_NS = "http://www.w3.org/1999/xhtml"
_SVG_NS = "http://www.w3.org/2000/svg"
_XML_NS = "http://www.w3.org/XML/1998/namespace"
_XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

_START_TAG_RE = re.compile(rb"""<[\w.:-]+(?:"[^"]*"|'[^']*'|[^>"'])*+>""")

# Basic BCP 47 syntax check (RFC 5646 primary subtag + optional subtags).
_BCP47_RE = re.compile(
    r"^[A-Za-z]{2,3}(?:-[A-Za-z]{3}){0,3}(?:-[A-Za-z]{4})?"
    r"(?:-(?:[A-Za-z]{2}|\d{3}))?(?:-(?:[A-Za-z0-9]{5,8}|\d[A-Za-z0-9]{3}))*"
    r"(?:-[0-9A-WY-Za-wy-z](?:-[A-Za-z0-9]{2,8})+)*"
    r"(?:-x(?:-[A-Za-z0-9]{1,8})+)?$"
    r"|^x(?:-[A-Za-z0-9]{1,8})+$"
)

_XSI_HINT_ATTRS = frozenset(
    {"schemaLocation", "noNamespaceSchemaLocation", "type", "nil"}
)
_BODY_LINK_ATTRS = frozenset({"link", "vlink", "alink"})
_CODE_ANCESTORS = frozenset({"pre", "code", "tt", "kbd", "samp"})
_SAFE_BREAK_CHARS = frozenset(" \t\r\n\f-/\u2010\u2013\u2014.,;:!?()[]{}")


class _UnsupportedMarkup(Exception):
    """Raised when a document declares an internal DTD subset or unexpected root."""


@dataclass
class _Node:
    uri: str
    local: str
    prefix: str
    start: int
    attrs: dict[str, str] = field(default_factory=dict)
    parent: _Node | None = None
    children: list[_Node | int] = field(default_factory=list)
    close: int = -1


def _parse_xml_nodes(
    text: str, *, allow_svg_root: bool = False
) -> tuple[list[_Node], bytes]:
    raw = text.encode("utf-8")
    parser = expat.ParserCreate(namespace_separator="\x1f")
    parser.namespace_prefixes = True
    stack: list[_Node] = []
    nodes: list[_Node] = []
    cdata_start: int | None = None

    def start(name: str, attrs: dict[str, str]) -> None:
        parts = name.split("\x1f")
        if len(parts) == 3:
            uri, local, pfx = parts
            prefix = f"{pfx}:"
        elif len(parts) == 2:
            uri, local = parts
            prefix = ""
        else:
            uri, local, prefix = "", name, ""

        if not stack:
            if local == "html" and uri in ("", _XHTML_NS):
                pass
            elif allow_svg_root and local == "svg" and uri in ("", _SVG_NS):
                pass
            else:
                raise _UnsupportedMarkup

        node = _Node(
            uri=uri,
            local=local,
            prefix=prefix,
            start=parser.CurrentByteIndex,
            attrs=attrs,
            parent=stack[-1] if stack else None,
        )
        if stack:
            stack[-1].children.append(node)
        stack.append(node)
        nodes.append(node)

    def end(_name: str) -> None:
        stack.pop().close = parser.CurrentByteIndex

    def data(value: str) -> None:
        if stack and value.strip(" \t\r\n"):
            off = parser.CurrentByteIndex if cdata_start is None else cdata_start
            ch = stack[-1].children
            if not ch or not isinstance(ch[-1], int):
                ch.append(off)

    def skipped_entity(_name: str, is_param: bool) -> None:
        if not is_param:
            data("&")

    def start_cdata() -> None:
        nonlocal cdata_start
        cdata_start = parser.CurrentByteIndex

    def end_cdata() -> None:
        nonlocal cdata_start
        cdata_start = None

    def doctype(_name, _sys, _pub, has_internal) -> None:
        if has_internal:
            raise _UnsupportedMarkup

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.SkippedEntityHandler = skipped_entity
    parser.StartCdataSectionHandler = start_cdata
    parser.EndCdataSectionHandler = end_cdata
    parser.StartDoctypeDeclHandler = doctype
    parser.Parse(raw, True)
    return nodes, raw


def _apply_byte_edits(raw: bytes, edits: list[tuple[int, int, bytes]]) -> str:
    if not edits:
        return raw.decode("utf-8")
    out = bytearray()
    cursor = 0
    for start, end, repl in sorted(edits, key=lambda item: (item[0], item[1])):
        out.extend(raw[cursor:start])
        out.extend(repl)
        cursor = end
    out.extend(raw[cursor:])
    return out.decode("utf-8")


def _node_end_byte(raw: bytes, node: _Node) -> int:
    open_end = raw.index(b">", node.start) + 1
    if raw[open_end - 2 : open_end] == b"/>":
        return open_end
    return raw.index(b">", node.close) + 1


def _has_script_element(nodes: list[_Node]) -> bool:
    return any(
        n.local.lower() == "script" and n.uri in ("", _XHTML_NS, _SVG_NS) for n in nodes
    )


def _rewrite_start_tag_attrs(
    tag: str,
    *,
    drop_names: set[str] | None = None,
    replace_values: dict[str, str] | None = None,
    rename_attrs: dict[str, str] | None = None,
    add_attrs: list[tuple[str, str]] | None = None,
) -> str | None:
    """Apply attribute deletions, value updates, renames, and additions to one
    start tag without disturbing unrelated formatting or quotes.

    `replace_values` and `add_attrs` carry decoded values, as expat reports
    them; they are escaped here for the quote they land in. An attribute that
    is only renamed keeps its source spelling."""
    drop = drop_names or set()
    repl_vals = replace_values or {}
    renames = rename_attrs or {}
    adds = add_attrs or []
    cuts: list[tuple[int, int, str]] = []
    changed = False

    for name, quote, value, start, end, _val_start, _val_end in walk_attrs(tag, 1):
        if name in drop:
            del_start = start
            while del_start > 1 and tag[del_start - 1].isspace():
                del_start -= 1
            cuts.append((del_start, end, ""))
            changed = True
            continue
        new_name = renames.get(name, name)
        q = quote or '"'
        new_val = _attr_escape(repl_vals[name], q) if name in repl_vals else value
        if new_name != name or new_val != value:
            cuts.append((start, end, f"{new_name}={q}{new_val}{q}"))
            changed = True

    if adds:
        insert_at = len(tag) - 2 if tag.endswith("/>") else len(tag) - 1
        addition = "".join(f' {k}="{_attr_escape(v, chr(34))}"' for k, v in adds)
        cuts.append((insert_at, insert_at, addition))
        changed = True

    if not changed:
        return None
    out = tag
    for s, e, rep in sorted(cuts, key=lambda item: (item[0], item[1]), reverse=True):
        out = out[:s] + rep + out[e:]
    return out


def _css_raw_selectors(sheets: tuple[str, ...]) -> list[tuple[str, str]]:
    """Return ``(selector_text, body_text)`` pairs from stylesheets with
    comments and strings stripped."""
    pairs: list[tuple[str, str]] = []
    for sheet in sheets:
        cleaned = _CSS_NOISE.sub(lambda m: "" if m[0][0] == "/" else "''", sheet)
        for sel, body in _CSS_RULE.findall(cleaned):
            sel_s = sel.strip()
            if sel_s and not sel_s.startswith("@"):
                pairs.append((sel_s, body))
    return pairs


_INLINE_STYLE_RE = re.compile(
    r"<(?:[\w.-]+:)?style(?=[\s>])(?:\"[^\"]*\"|'[^']*'|[^>\"'])*+>"
    r"(.*?)</(?:[\w.-]+:)?style\s*>",
    re.IGNORECASE | re.DOTALL,
)


def _extract_inline_styles(text: str) -> list[str]:
    return _INLINE_STYLE_RE.findall(text)


def _list_css_has_structural_hazard(sheets: tuple[str, ...]) -> bool:
    """Return True if any CSS rule uses child/sibling/positional selectors or
    CSS counters targeting ``ul``, ``ol``, or ``li``."""
    list_tok = re.compile(r"(?<![\w-])(?:ul|ol|li)(?![\w-])", re.IGNORECASE)
    struct_re = re.compile(
        r"[>+~]|:(?:nth-|first-|last-|only-|empty\b|has\(|not\(|is\(|where\()",
        re.IGNORECASE,
    )
    counter_re = re.compile(r"\bcounter-(?:reset|increment)\s*:", re.IGNORECASE)
    for sel, body in _css_raw_selectors(sheets):
        for part in sel.split(","):
            if not list_tok.search(part):
                continue
            if struct_re.search(part) or counter_re.search(body):
                return True
    return False


# ---------------------------------------------------------------------------
# Issue #300: XHTML language-attribute and direction-value repairs
# ---------------------------------------------------------------------------


def _xml_lang_attr(attrs: dict[str, str]) -> tuple[str | None, str | None]:
    """Return ``(qname, value)`` for ``xml:lang`` when present in expat attrs."""
    for key, val in attrs.items():
        parts = key.split("\x1f")
        if len(parts) >= 2 and parts[0] == _XML_NS and parts[1] == "lang":
            qname = f"{parts[2]}:lang" if len(parts) == 3 else "xml:lang"
            return qname, val
    return None, None


def fix_lang_dir(
    text: str,
    *,
    pkg_major: int,
    hazards: Callable[[], frozenset[str]] = frozenset,
) -> tuple[str, dict[str, int]]:
    """Repair provable XHTML/SVG language-attribute and ``dir`` casing issues
    (issue #300).

    - Lowercases case-only invalid ``dir`` values (``LTR``/``RTL`` on EPUB 2;
      ``LTR``/``RTL``/``AUTO`` on EPUB 3).
    - On EPUB 2: removes empty ``xml:lang=""`` / ``lang=""`` when no ancestor
      establishes a language to reset; promotes valid ``lang`` to ``xml:lang``
      when ``xml:lang`` is absent or empty; removes redundant bare ``lang``
      matching ``xml:lang``; refuses conflicting populated values.
    - On EPUB 3: synchronizes paired ``lang`` and ``xml:lang`` when one is
      populated with a valid BCP 47 tag and the other is empty on the same
      element; refuses conflicting populated values and leaves intentional
      single-attribute empty resets intact.
    """
    low = text.lower()
    if "lang" not in low and "dir" not in low:
        return text, {}
    try:
        nodes, raw = _parse_xml_nodes(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, {}
    if _has_script_element(nodes):
        return text, {}

    css = hazards()
    block_lang = "attr:lang" in css
    block_dir = "attr:dir" in css

    valid_dirs = frozenset({"ltr", "rtl"} if pkg_major < 3 else {"ltr", "rtl", "auto"})

    # Compute inherited explicit language per node (excluding self) so
    # intentional language resets inside a foreign-language ancestor stay safe.
    inherited_lang: dict[int, str | None] = {}
    for node in nodes:
        if node.parent is None:
            inherited_lang[node.start] = None
        else:
            p = node.parent
            _, p_xl = _xml_lang_attr(p.attrs)
            p_lang = ((p_xl or "") or p.attrs.get("lang", "")).strip()
            inherited_lang[node.start] = p_lang or inherited_lang.get(p.start)

    edits: list[tuple[int, int, bytes]] = []
    counts: dict[str, int] = {}

    for node in nodes:
        if node.uri not in ("", _XHTML_NS, _SVG_NS):
            continue
        is_xhtml = node.uri in ("", _XHTML_NS)
        has_dir = is_xhtml and "dir" in node.attrs
        has_lang = is_xhtml and "lang" in node.attrs
        xl_qname, xl_raw = _xml_lang_attr(node.attrs)
        has_xml_lang = xl_qname is not None
        if not (has_dir or has_lang or has_xml_lang):
            continue

        m = _START_TAG_RE.match(raw, node.start)
        if m is None:
            continue
        tag = m.group(0).decode("utf-8")

        drop_names: set[str] = set()
        replace_values: dict[str, str] = {}
        add_attrs: list[tuple[str, str]] = []
        local_counts: dict[str, int] = {}

        # 1. Case-only invalid `dir` attribute value
        if has_dir and not block_dir:
            raw_dir = node.attrs["dir"]
            low_dir = raw_dir.strip().lower()
            if low_dir in valid_dirs and raw_dir != low_dir:
                replace_values["dir"] = low_dir
                local_counts["dir_values_lowercased"] = 1

        # 2. Language attributes (`lang` and `xml:lang`)
        if (has_lang or has_xml_lang) and not block_lang:
            xl_val = (xl_raw or "").strip() if has_xml_lang else None
            l_val = node.attrs.get("lang", "").strip() if has_lang else None
            anc_lang = inherited_lang.get(node.start)
            can_drop_empty = anc_lang is None or node.uri == _SVG_NS

            if pkg_major < 3:
                # EPUB 2 (XHTML 1.1 / SVG 1.1): empty xml:lang="" is invalid
                # and bare `lang` is disallowed in XHTML 1.1.
                if has_lang and has_xml_lang and xl_qname is not None:
                    if l_val and xl_val:
                        if l_val.lower() == xl_val.lower():
                            drop_names.add("lang")
                            local_counts["lang_attrs_synced"] = 1
                        # Conflicting populated values: refuse!
                    elif l_val and not xl_val:
                        if _BCP47_RE.fullmatch(l_val):
                            replace_values[xl_qname] = l_val
                            drop_names.add("lang")
                            local_counts["lang_attrs_synced"] = 1
                    elif xl_val and not l_val:
                        drop_names.add("lang")
                        local_counts["empty_lang_removed"] = 1
                    else:
                        if can_drop_empty:
                            drop_names.add("lang")
                            drop_names.add(xl_qname)
                            local_counts["empty_lang_removed"] = 2
                elif has_xml_lang and not xl_val and xl_qname is not None:
                    if can_drop_empty:
                        drop_names.add(xl_qname)
                        local_counts["empty_lang_removed"] = 1
                elif has_lang:
                    if not l_val:
                        if can_drop_empty:
                            drop_names.add("lang")
                            local_counts["empty_lang_removed"] = 1
                    elif _BCP47_RE.fullmatch(l_val):
                        drop_names.add("lang")
                        add_attrs.append(("xml:lang", l_val))
                        local_counts["lang_attrs_synced"] = 1
            else:
                # EPUB 3 (XHTML5): empty single lang/xml:lang is valid, but a
                # paired populated + empty pair on the same element is RSC-005.
                if has_lang and has_xml_lang and xl_qname is not None:
                    if l_val and not xl_val and _BCP47_RE.fullmatch(l_val):
                        replace_values[xl_qname] = l_val
                        local_counts["lang_attrs_synced"] = 1
                    elif xl_val and not l_val and _BCP47_RE.fullmatch(xl_val):
                        replace_values["lang"] = xl_val
                        local_counts["lang_attrs_synced"] = 1
                    # Both populated and differing (case-insensitively): refuse!

        if not local_counts:
            continue
        new_tag = _rewrite_start_tag_attrs(
            tag,
            drop_names=drop_names,
            replace_values=replace_values,
            add_attrs=add_attrs,
        )
        if new_tag is not None:
            edits.append((node.start, m.end(), new_tag.encode("utf-8")))
            for k, v in local_counts.items():
                counts[k] = counts.get(k, 0) + v

    return (_apply_byte_edits(raw, edits), counts) if edits else (text, {})


# ---------------------------------------------------------------------------
# Issue #301: Malformed nested ol/ul list hierarchy repair
# ---------------------------------------------------------------------------


def fix_nested_lists(
    text: str,
    *,
    css_sheets: tuple[str, ...] = (),
) -> tuple[str, int]:
    """Attach a malformed direct-child ``<ol>``/``<ul>`` inside another list to
    its immediately preceding ``<li>`` sibling (issue #301).

    Moves the preceding ``<li>`` closing tag past any consecutive direct-child
    sub-lists so attributes, comments, whitespace, numbering (``start``/``value``),
    IDs, and nested structures remain byte-preserved. Refuses orphan sub-lists
    with no preceding ``<li>``, non-whitespace inter-sibling text, self-closing
    ``<li/>``, scripted documents, and stylesheets with structural list
    selectors or CSS list counters.
    """
    low = text.lower()
    if "<ul" not in low and "<ol" not in low:
        return text, 0
    try:
        nodes, raw = _parse_xml_nodes(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, 0
    if _has_script_element(nodes):
        return text, 0

    all_sheets = (*css_sheets, *_extract_inline_styles(text))
    if all_sheets and _list_css_has_structural_hazard(all_sheets):
        return text, 0

    edits: list[tuple[int, int, bytes]] = []
    attached = 0

    for node in nodes:
        if node.uri not in ("", _XHTML_NS) or node.local not in ("ul", "ol"):
            continue
        children = node.children
        idx = 0
        total_ch = len(children)
        while idx < total_ch:
            child = children[idx]
            if (
                isinstance(child, _Node)
                and child.uri in ("", _XHTML_NS)
                and child.local in ("ul", "ol")
            ):
                # Require an immediately preceding `li` sibling with no text
                # node between them.
                if idx == 0 or not isinstance(children[idx - 1], _Node):
                    idx += 1
                    continue
                prev_li = children[idx - 1]
                if prev_li.uri not in ("", _XHTML_NS) or prev_li.local != "li":
                    idx += 1
                    continue
                prev_open_end = raw.index(b">", prev_li.start) + 1
                if raw[prev_open_end - 2 : prev_open_end] == b"/>":
                    idx += 1
                    continue
                prev_close_start = prev_li.close
                prev_close_end = raw.index(b">", prev_close_start) + 1
                close_tag_bytes = raw[prev_close_start:prev_close_end]

                # Group consecutive direct-child ul/ol siblings under prev_li.
                run_end = idx
                while (
                    run_end + 1 < total_ch
                    and isinstance(children[run_end + 1], _Node)
                    and children[run_end + 1].uri in ("", _XHTML_NS)
                    and children[run_end + 1].local in ("ul", "ol")
                ):
                    run_end += 1
                last_sub = children[run_end]
                assert isinstance(last_sub, _Node)
                insert_pos = _node_end_byte(raw, last_sub)

                edits.append((prev_close_start, prev_close_end, b""))
                edits.append((insert_pos, insert_pos, close_tag_bytes))
                attached += run_end - idx + 1
                idx = run_end + 1
                continue
            idx += 1

    return (_apply_byte_edits(raw, edits), attached) if edits else (text, 0)


# ---------------------------------------------------------------------------
# Issue #302: Narrowly invalid legacy markup and redundant attributes
# ---------------------------------------------------------------------------


def _wbr_is_safe_to_remove(raw: bytes, node: _Node, node_end: int) -> bool:
    """Return True only when removing an EPUB 2 ``<wbr/>`` loses no meaningful
    line-break opportunity or attributes."""
    if node.attrs or node.children:
        return False
    cur = node.parent
    while cur is not None:
        if cur.local in _CODE_ANCESTORS:
            return False
        cur = cur.parent

    # Inspect immediate decoded character before node.start and after node_end.
    before_chunk = raw[max(0, node.start - 8) : node.start].decode("utf-8", "ignore")
    after_chunk = raw[node_end : min(len(raw), node_end + 8)].decode("utf-8", "ignore")
    prev_ch = before_chunk[-1] if before_chunk else ""
    next_ch = after_chunk[0] if after_chunk else ""
    # Safe at element boundary (`>` immediately before or `<` immediately after)
    # or adjacent to whitespace / natural break punctuation.
    if prev_ch in ("", ">") or next_ch in ("", "<"):
        return True
    return prev_ch in _SAFE_BREAK_CHARS or next_ch in _SAFE_BREAK_CHARS


def fix_legacy_attrs(
    text: str,
    *,
    pkg_major: int,
    hazards: Callable[[], frozenset[str]] = frozenset,
    css_sheets: tuple[str, ...] = (),
) -> tuple[str, dict[str, int]]:
    """Repair narrowly invalid legacy attributes and unsupported EPUB 2
    ``<wbr/>`` elements (issue #302).

    - Removes ``target`` on non-link ``<a>`` elements (no ``href``) in any EPUB
      version and redundant ``target`` on EPUB 2 ``<a>`` elements.
    - Removes invalid custom-element ``is`` attributes on EPUB 2 elements and
      non-hyphenated invalid ``is`` values on unscripted EPUB 3 elements.
    - Removes XML Schema validation hint attributes (``xsi:schemaLocation``,
      ``xsi:noNamespaceSchemaLocation``, ``xsi:type``, ``xsi:nil``) on XHTML
      content nodes without touching foreign namespaces.
    - Normalizes obsolete ``<meta name="Adept.resource" value="...">`` to
      ``content="..."`` (refusing conflicting ``content`` values).
    - Removes EPUB 2 unsupported ``<wbr/>`` only when adjacent to whitespace,
      punctuation, or element boundaries (preserving word-break-sensitive
      tokens, attributed elements, and any ``wbr`` a stylesheet selects).
    - Removes legacy ``<body link/vlink/alink>`` only when the document has no
      ``<a href>`` or ``<area href>`` links and CSS does not select them.
    """
    try:
        nodes, raw = _parse_xml_nodes(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, {}
    if _has_script_element(nodes):
        return text, {}

    css = hazards()
    has_doc_links = any(
        n.uri in ("", _XHTML_NS) and n.local in ("a", "area") and "href" in n.attrs
        for n in nodes
    )
    wbr_styled = any(
        re.search(r"(?<![\w-])wbr(?![\w-])", sel, re.IGNORECASE)
        for sel, _ in _css_raw_selectors((*css_sheets, *_extract_inline_styles(text)))
    )

    edits: list[tuple[int, int, bytes]] = []
    counts: dict[str, int] = {}

    for node in nodes:
        if node.uri not in ("", _XHTML_NS):
            continue

        # 1. EPUB 2 unsupported <wbr/>
        if pkg_major < 3 and node.local == "wbr" and not wbr_styled:
            node_end = _node_end_byte(raw, node)
            if _wbr_is_safe_to_remove(raw, node, node_end):
                edits.append((node.start, node_end, b""))
                counts["epub2_wbr_removed"] = counts.get("epub2_wbr_removed", 0) + 1
            continue

        if not node.attrs:
            continue

        m = _START_TAG_RE.match(raw, node.start)
        if m is None:
            continue
        tag = m.group(0).decode("utf-8")

        drop_names: set[str] = set()
        rename_attrs: dict[str, str] = {}
        local_counts: dict[str, int] = {}

        # 2. Redundant `target` on non-link <a> or EPUB 2 <a>
        if (
            node.local == "a"
            and "target" in node.attrs
            and "attr:target" not in css
            and ("href" not in node.attrs or pkg_major < 3)
        ):
            drop_names.add("target")
            local_counts["legacy_target_attrs_removed"] = 1

        # 3. Invalid custom-element `is` attribute
        if "is" in node.attrs and "attr:is" not in css:
            is_val = node.attrs["is"].strip()
            if pkg_major < 3 or "-" not in is_val:
                drop_names.add("is")
                local_counts["invalid_is_attrs_removed"] = 1

        # 4. XML Schema validation hints (`xsi:*`) on XHTML nodes
        xsi_found = 0
        for attr_key in node.attrs:
            parts = attr_key.split("\x1f")
            if len(parts) >= 2 and parts[0] == _XSI_NS and parts[1] in _XSI_HINT_ATTRS:
                qname = f"{parts[2]}:{parts[1]}" if len(parts) == 3 else parts[1]
                if f"attr:{parts[1].lower()}" not in css:
                    drop_names.add(qname)
                    xsi_found += 1
        if xsi_found:
            local_counts["xsi_attrs_removed"] = xsi_found

        # 5. Obsolete ADEPT metadata `<meta name="Adept.resource" value="...">`
        if (
            node.local == "meta"
            and node.parent is not None
            and node.parent.local == "head"
            and node.attrs.get("name", "").strip().lower() == "adept.resource"
            and "value" in node.attrs
            and "attr:value" not in css
            and "attr:content" not in css
        ):
            val = node.attrs["value"]
            if "content" not in node.attrs:
                rename_attrs["value"] = "content"
                local_counts["adept_meta_attrs_fixed"] = 1
            elif node.attrs["content"] == val:
                drop_names.add("value")
                local_counts["adept_meta_attrs_fixed"] = 1
            # Conflicting `content` and `value`: refuse!

        # 6. Legacy `<body link/vlink/alink>` when document has no links
        if node.local == "body" and not has_doc_links:
            body_dropped = 0
            for attr_name in _BODY_LINK_ATTRS:
                if attr_name in node.attrs and f"attr:{attr_name}" not in css:
                    drop_names.add(attr_name)
                    body_dropped += 1
            if body_dropped:
                local_counts["legacy_body_link_attrs_removed"] = body_dropped

        if not local_counts:
            continue
        new_tag = _rewrite_start_tag_attrs(
            tag,
            drop_names=drop_names,
            rename_attrs=rename_attrs,
        )
        if new_tag is not None:
            edits.append((node.start, m.end(), new_tag.encode("utf-8")))
            for k, v in local_counts.items():
                counts[k] = counts.get(k, 0) + v

    return (_apply_byte_edits(raw, edits), counts) if edits else (text, {})


# ---------------------------------------------------------------------------
# Issue #296: Namespace-aware SVG casing and FXL viewport meta casing
# ---------------------------------------------------------------------------

# Domain-grouped canonical SVG element names that HTML lowercasing mangles.
_SVG_CAMEL_ELEMENTS: dict[str, str] = {
    name.lower(): name
    for name in (
        # Gradients, clipping, text, embedded foreign content
        "linearGradient",
        "radialGradient",
        "clipPath",
        "textPath",
        "foreignObject",
        "glyphRef",
        "altGlyph",
        "altGlyphDef",
        "altGlyphItem",
        # Animation primitives
        "animateColor",
        "animateMotion",
        "animateTransform",
        # Filter primitives
        "feBlend",
        "feColorMatrix",
        "feComponentTransfer",
        "feComposite",
        "feConvolveMatrix",
        "feDiffuseLighting",
        "feDisplacementMap",
        "feDistantLight",
        "feDropShadow",
        "feFlood",
        "feFuncR",
        "feFuncG",
        "feFuncB",
        "feFuncA",
        "feGaussianBlur",
        "feImage",
        "feMerge",
        "feMergeNode",
        "feMorphology",
        "feOffset",
        "fePointLight",
        "feSpecularLighting",
        "feSpotLight",
        "feTile",
        "feTurbulence",
    )
}

# Domain-grouped canonical SVG attributes that HTML lowercasing mangles.
_SVG_CAMEL_ATTRS: dict[str, str] = {
    name.lower(): name
    for name in (
        # Viewport, coordinates, and scaling
        "viewBox",
        "preserveAspectRatio",
        "baseProfile",
        "zoomAndPan",
        "viewTarget",
        # Gradients, patterns, masks, clips, and markers
        "gradientUnits",
        "gradientTransform",
        "spreadMethod",
        "patternUnits",
        "patternContentUnits",
        "patternTransform",
        "clipPathUnits",
        "maskUnits",
        "maskContentUnits",
        "markerUnits",
        "markerWidth",
        "markerHeight",
        "refX",
        "refY",
        # Text and paths
        "textLength",
        "lengthAdjust",
        "startOffset",
        "pathLength",
        "glyphRef",
        # Filters and lighting
        "filterUnits",
        "primitiveUnits",
        "stdDeviation",
        "edgeMode",
        "baseFrequency",
        "numOctaves",
        "stitchTiles",
        "surfaceScale",
        "specularConstant",
        "specularExponent",
        "diffuseConstant",
        "kernelMatrix",
        "kernelUnitLength",
        "targetX",
        "targetY",
        "preserveAlpha",
        "xChannelSelector",
        "yChannelSelector",
        "pointsAtX",
        "pointsAtY",
        "pointsAtZ",
        "limitingConeAngle",
        "tableValues",
        # Conditional processing and animation
        "requiredFeatures",
        "requiredExtensions",
        "systemLanguage",
        "attributeName",
        "attributeType",
        "calcMode",
        "keyTimes",
        "keySplines",
        "keyPoints",
        "repeatCount",
        "repeatDur",
    )
}

_VIEWPORT_DIMS_RE = re.compile(
    r"^(?=.*\bwidth\s*=\s*\d)(?=.*\bheight\s*=\s*\d)", re.IGNORECASE | re.MULTILINE
)


def _css_selector_names(
    sheets: tuple[str, ...],
) -> tuple[frozenset[str], frozenset[str]]:
    """Collect exact-case element and attribute tokens appearing in CSS
    selectors so SVG casing fixes never break case-sensitive XML selectors."""
    tags: set[str] = set()
    attrs: set[str] = set()
    attr_re = re.compile(r"\[\s*(?:[\w*-]*(?:\||\\:))?([\w-]+)")
    tag_re = re.compile(r"(?<![.#:\w-])([A-Za-z_][\w-]*)")
    for sel, _ in _css_raw_selectors(sheets):
        attrs.update(attr_re.findall(sel))
        stripped = re.sub(r"\[[^\]]*\]", " ", sel)
        tags.update(tag_re.findall(stripped))
    return frozenset(tags), frozenset(attrs)


def fix_svg_casing(
    text: str,
    *,
    is_svg_doc: bool = False,
    is_fxl: bool = False,
    css_sheets: tuple[str, ...] = (),
) -> tuple[str, dict[str, int]]:
    """Restore canonical SVG element/attribute casing in SVG namespaces and
    normalize fixed-layout XHTML ``<meta name="viewport">`` name casing
    (issue #296).

    - Works on both standalone SVG documents and inline ``<svg>`` subtrees in
      XHTML. Never alters lookalike names in non-SVG namespaces, refuses
      attribute collisions when the canonical name already exists on the same
      element, refuses scripted documents, and refuses names referenced in
      case-sensitive CSS selectors.
    - When ``is_fxl`` is True on an XHTML document, normalizes a single
      non-lowercase ``<meta name="VIEWPORT" content="width=..., height=...">``
      inside ``<head>`` to ``name="viewport"``. Refuses multiple viewport
      records or missing dimension declarations.
    """
    low = text.lower()
    if "svg" not in low and not (is_fxl and "viewport" in low):
        return text, {}
    try:
        nodes, raw = _parse_xml_nodes(text, allow_svg_root=is_svg_doc)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, {}
    if _has_script_element(nodes):
        return text, {}

    all_sheets = (*css_sheets, *_extract_inline_styles(text))
    css_tags, css_attrs = (
        _css_selector_names(all_sheets) if all_sheets else (frozenset(), frozenset())
    )

    edits: list[tuple[int, int, bytes]] = []
    counts: dict[str, int] = {}

    # 1. Fixed-layout viewport meta name casing (XHTML only)
    if is_fxl and not is_svg_doc:
        vp_metas = [
            n
            for n in nodes
            if n.uri in ("", _XHTML_NS)
            and n.local == "meta"
            and n.parent is not None
            and n.parent.local == "head"
            and n.attrs.get("name", "").strip().lower() == "viewport"
        ]
        if len(vp_metas) == 1:
            meta = vp_metas[0]
            raw_name = meta.attrs.get("name", "")
            content = meta.attrs.get("content", "")
            if (
                raw_name != "viewport"
                and _VIEWPORT_DIMS_RE.search(content)
                and "name" not in css_attrs
            ):
                m = _START_TAG_RE.match(raw, meta.start)
                if m is not None:
                    new_tag = _rewrite_start_tag_attrs(
                        m.group(0).decode("utf-8"),
                        replace_values={"name": "viewport"},
                    )
                    if new_tag is not None:
                        edits.append((meta.start, m.end(), new_tag.encode("utf-8")))
                        counts["viewport_meta_cased"] = 1

    # 2. Namespace-aware SVG element and attribute casing
    for node in nodes:
        in_svg = node.uri == _SVG_NS or (is_svg_doc and node.uri == "")
        if not in_svg:
            continue

        m = _START_TAG_RE.match(raw, node.start)
        if m is None:
            continue
        tag = m.group(0).decode("utf-8")

        elem_canon = _SVG_CAMEL_ELEMENTS.get(node.local.lower())
        rename_elem = (
            elem_canon
            if elem_canon is not None
            and elem_canon != node.local
            and node.local not in css_tags
            else None
        )

        # Unprefixed attributes on SVG elements (never collide with existing canonical)
        existing_local_attrs = {
            k.split("\x1f")[1] if "\x1f" in k else k for k in node.attrs
        }
        attr_renames: dict[str, str] = {}
        for attr_key in node.attrs:
            if "\x1f" in attr_key:
                continue  # namespaced attribute (e.g., xlink:href, xml:lang)
            canon = _SVG_CAMEL_ATTRS.get(attr_key.lower())
            if (
                canon is not None
                and canon != attr_key
                and canon not in existing_local_attrs
                and attr_key not in css_attrs
                and canon not in attr_renames.values()
            ):
                attr_renames[attr_key] = canon

        if rename_elem is None and not attr_renames:
            continue

        new_tag = tag
        changed_here = 0
        if attr_renames:
            rewritten = _rewrite_start_tag_attrs(new_tag, rename_attrs=attr_renames)
            if rewritten is not None:
                new_tag = rewritten
                changed_here += len(attr_renames)

        if rename_elem is not None:
            old_qname = f"{node.prefix}{node.local}"
            new_qname = f"{node.prefix}{rename_elem}"
            if not new_tag.startswith("<" + old_qname):
                continue
            new_tag = "<" + new_qname + new_tag[1 + len(old_qname) :]
            changed_here += 1
            if not m.group(0).endswith(b"/>"):
                close_old = f"</{old_qname}".encode()
                if not raw.startswith(close_old, node.close):
                    continue
                edits.append(
                    (
                        node.close,
                        node.close + len(close_old),
                        f"</{new_qname}".encode(),
                    )
                )

        if changed_here:
            edits.append((node.start, m.end(), new_tag.encode("utf-8")))
            counts["svg_names_restored"] = (
                counts.get("svg_names_restored", 0) + changed_here
            )

    return (_apply_byte_edits(raw, edits), counts) if edits else (text, {})
