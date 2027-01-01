"""Repairs to the table of contents: the NCX, and the stub entries of an EPUB 3
navigation document."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from xml.parsers import expat
from xml.sax.saxutils import unescape as _xml_unescape

from ._package_xml import (
    _DTB_UID_RE,
    _DTB_UID_RE_REV,
    _XML_ID_RE,
    _plan_renames,
    _quoted_attrs,
    _uid_text_eq,
)
from ._references import (
    _URL_SCHEME_RE,
    _XML_ATTR_ENTITIES,
    _decode_numeric_refs,
    _norm_fragment,
    _resolve_href,
)
from .transforms import _attr_escape, _mask_protected, outside_protected_map, walk_attrs


def fix_ncx_ids(ncx_text: str) -> tuple[str, int]:
    """Rename NCX ids that are not valid XML names (RSC-005), same scheme as
    fix_manifest_ids. Returns (text, count of ids renamed).

    Old conversions stamp navPoint ids from UUIDs (digit-led) or colon-bearing
    strings; epubcheck rejects every one. Unlike manifest ids, NCX ids are internal
    to the NCX (nothing in the OPF or content documents references a navPoint id),
    so the rename needs no cross-file bookkeeping.
    """
    masked = _mask_protected(ncx_text)
    rename = _plan_renames({m.group(3) for m in _XML_ID_RE.finditer(masked)})
    if not rename:
        return ncx_text, 0

    def repl(m: re.Match) -> str:
        return m.group(1) + m.group(2) + rename.get(m.group(3), m.group(3)) + m.group(4)

    out, _ = outside_protected_map(
        ncx_text, lambda part: (_XML_ID_RE.sub(repl, part), 0)
    )
    return out, len(rename)


_PAGELIST_OPEN_RE = re.compile(r"<pageList(?=[\s/>])([^>]*)")


def fix_pagelist_class(ncx_text: str) -> tuple[str, int]:
    """Add ``id`` and ``class="pages"`` to ``<pageList>`` elements missing
    the class attribute.

    NCX 2.x requires ``class`` on ``<pageList>``; older conversions leave it
    out and epubcheck answers RSC-005 'missing required attribute "class"'.
    ``class="pages"`` is the value upstream's own tooling emits, and a
    pageList that already carries a class is left untouched.

    The ``id`` rides along (v0.62.0): the 2026-11-03 whole-library dry run
    measured class-only insertion flipping epubcheck into demanding ``id``
    on the very element that just gained the class (Feel Free: bare
    pageList validates clean, ``class="pages"`` alone draws RSC-005
    'missing required attribute "id"', ``id`` + ``class`` validates fully
    clean). Adding both is clean in both contexts, so the books that used
    to regress now measure flat and the ones that used to accept still do.

    The id is ``bindery-pagelist``, suffixed -2/-3/... if taken anywhere in
    the document (the declare-missing id discipline): NCX ids must be
    unique, and a collision would be a new finding of our own making.
    """
    masked = _mask_protected(ncx_text)
    taken: set[str] = {
        m.group(1) for m in re.finditer(r'\bid\s*=\s*["\']([^"\']+)["\']', masked)
    }

    def _pick_id() -> str:
        base = "bindery-pagelist"
        candidate = base
        n = 2
        while candidate in taken:
            candidate = f"{base}-{n}"
            n += 1
        taken.add(candidate)
        return candidate

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def _add(m: re.Match) -> str:
            nonlocal count
            attrs = m.group(1)
            # the #34 anchors (v1.2.1): epubcheck demands the PLAIN `id`/`class`
            # on pageList, so a `data-class`/`xml:id` must not read as satisfied
            if re.search(r"(?:^|\s)class\s*=", attrs, re.IGNORECASE):
                return m.group(0)
            count += 1
            if re.search(r"(?:^|\s)id\s*=", attrs, re.IGNORECASE):
                return f'<pageList class="pages"{attrs}'
            return f'<pageList id="{_pick_id()}" class="pages"{attrs}'

        return _PAGELIST_OPEN_RE.sub(_add, part), count

    return outside_protected_map(ncx_text, fix)


def fix_ncx_structure_doc(
    ncx_text: str, sync_uid: str | None = None
) -> tuple[str, dict[str, int]]:
    """Repair deterministic NCX structural omissions and duplicates (issue #297).

    Handles:
    - missing or empty ``version`` on ``<ncx>`` (adds ``version="2005-1"``),
    - missing or empty ``id`` on ``<navPoint>``, ``<pageTarget>``, ``<navTarget>``,
    - duplicate ``id`` values across NCX elements when no ``idref`` or fragment
      reference targets that id (first occurrence keeps the name),
    - missing ``<meta name="dtb:uid" content="..."/>`` inside ``<head>`` when a
      unique OPF identifier is supplied (refuses conflicting multiple UID metas).
    """
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", ncx_text, re.IGNORECASE):
        return ncx_text, {}
    raw = ncx_text.encode("utf-8")
    parser = expat.ParserCreate(namespace_separator="\x1f")
    parser.namespace_prefixes = True
    elements: list[dict] = []
    stack: list[dict] = []

    def start(name: str, attrs: dict[str, str]) -> None:
        parts = name.split("\x1f")
        uri, local = parts[:2] if len(parts) > 1 else ("", name)
        prefix = f"{parts[2]}:" if len(parts) == 3 else ""
        node = {
            "local": local,
            "uri": uri,
            "prefix": prefix,
            "attrs": attrs,
            "start": parser.CurrentByteIndex,
            "close": -1,
            "parent": stack[-1] if stack else None,
        }
        stack.append(node)
        elements.append(node)

    def end(_name: str) -> None:
        stack.pop()["close"] = parser.CurrentByteIndex

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(raw, True)
    except (expat.ExpatError, ValueError):
        return ncx_text, {}

    if not elements or elements[0]["local"] != "ncx":
        return ncx_text, {}

    xml_id_key = "http://www.w3.org/XML/1998/namespace\x1fid"
    start_tag_re = re.compile(rb"""<[\w.:-]+(?:"[^"]*"|'[^']*'|[^>"'])*+>""")

    used_ids: set[str] = set()
    referenced_ids: set[str] = set()
    id_occurrences: dict[str, int] = Counter()
    for node in elements:
        for k, v in node["attrs"].items():
            local_attr = k.split("\x1f")[1] if "\x1f" in k else k
            if k in ("id", xml_id_key):
                if v:
                    used_ids.add(v)
                    if k == "id":
                        id_occurrences[v] += 1
            else:
                if local_attr.lower() == "idref" and v:
                    referenced_ids.add(v)
                elif "#" in v:
                    frag = v.partition("#")[2]
                    if frag:
                        referenced_ids.add(frag)

    edits: list[tuple[int, int, bytes]] = []
    counts: dict[str, int] = {}

    def _next_id(prefix_name: str, start_num: int = 1) -> str:
        n = start_num
        while (cand := f"{prefix_name}{n}") in used_ids:
            n += 1
        used_ids.add(cand)
        return cand

    # 1. Missing or empty version on root <ncx>
    root = elements[0]
    root_ver = root["attrs"].get("version")
    if root_ver is None or not root_ver.strip():
        m = start_tag_re.match(raw, root["start"])
        if m is not None:
            tag = m[0].decode("utf-8")
            if root_ver is None:
                name_end = re.match(r"<[\w.:-]+", tag).end()
                new_tag = tag[:name_end] + ' version="2005-1"' + tag[name_end:]
            else:
                ver_attr = next(
                    (
                        (s, e)
                        for k, q, _, _, _, s, e in walk_attrs(tag, 1)
                        if k == "version" and q
                    ),
                    None,
                )
                new_tag = (
                    tag[: ver_attr[0]] + "2005-1" + tag[ver_attr[1] :]
                    if ver_attr is not None
                    else tag
                )
            if new_tag != tag:
                edits.append((m.start(), m.end(), new_tag.encode("utf-8")))
                counts["ncx_version_added"] = 1

    # 2 & 3. Missing navPoint/pageTarget/navTarget IDs and duplicate IDs
    seen_ids: set[str] = set()
    id_required_prefix = {
        "navPoint": "navpoint-",
        "pageTarget": "pagetarget-",
        "navTarget": "navtarget-",
    }
    for node in elements:
        if node is root:
            continue
        m = start_tag_re.match(raw, node["start"])
        if m is None:
            continue
        tag = m[0].decode("utf-8")
        cur_id = node["attrs"].get("id")
        if node["local"] in id_required_prefix and (
            cur_id is None or not cur_id.strip()
        ):
            fresh = _next_id(id_required_prefix[node["local"]])
            if cur_id is None:
                name_end = re.match(r"<[\w.:-]+", tag).end()
                new_tag = tag[:name_end] + f' id="{fresh}"' + tag[name_end:]
            else:
                id_span = next(
                    (
                        (s, e)
                        for k, q, _, _, _, s, e in walk_attrs(tag, 1)
                        if k == "id" and q
                    ),
                    None,
                )
                new_tag = (
                    tag[: id_span[0]] + fresh + tag[id_span[1] :]
                    if id_span is not None
                    else tag
                )
            if new_tag != tag:
                edits.append((m.start(), m.end(), new_tag.encode("utf-8")))
                counts["ncx_missing_ids_added"] = (
                    counts.get("ncx_missing_ids_added", 0) + 1
                )
        elif cur_id and id_occurrences[cur_id] > 1:
            if cur_id not in seen_ids:
                seen_ids.add(cur_id)
            elif cur_id not in referenced_ids:
                fresh = _next_id(f"{cur_id}_", 2)
                id_span = next(
                    (
                        (s, e)
                        for k, q, _, _, _, s, e in walk_attrs(tag, 1)
                        if k == "id" and q
                    ),
                    None,
                )
                if id_span is not None:
                    new_tag = tag[: id_span[0]] + fresh + tag[id_span[1] :]
                    edits.append((m.start(), m.end(), new_tag.encode("utf-8")))
                    counts["ncx_dup_ids_renamed"] = (
                        counts.get("ncx_dup_ids_renamed", 0) + 1
                    )

    # 4. Missing dtb:uid meta inside <head> when a unique OPF UID is known
    decoded_uid = (
        _decode_numeric_refs(_xml_unescape(sync_uid, _XML_ATTR_ENTITIES)).strip()
        if sync_uid
        else ""
    )
    if decoded_uid:
        heads = [
            node
            for node in elements
            if node["local"] == "head" and node["parent"] is root
        ]
        if len(heads) == 1:
            head = heads[0]
            uid_metas = [
                node
                for node in elements
                if node["local"] == "meta"
                and node["parent"] is head
                and node["attrs"].get("name") == "dtb:uid"
            ]
            if not uid_metas:
                m = start_tag_re.match(raw, head["start"])
                if m is not None:
                    escaped = _attr_escape(decoded_uid, '"')
                    pfx = head["prefix"]
                    meta_xml = f'<{pfx}meta name="dtb:uid" content="{escaped}"/>'
                    if m[0].endswith(b"/>"):
                        open_tag = m[0][:-2].rstrip() + b">"
                        close_tag = f"</{pfx}head>".encode()
                        replacement = open_tag + meta_xml.encode("utf-8") + close_tag
                        edits.append((m.start(), m.end(), replacement))
                    else:
                        edits.append((m.end(), m.end(), meta_xml.encode("utf-8")))
                    counts["ncx_uid_inserted"] = 1

    if not edits:
        return ncx_text, {}
    out = raw
    for s, e, rep in sorted(edits, key=lambda item: (item[0], item[1]), reverse=True):
        out = out[:s] + rep + out[e:]
    return out.decode("utf-8"), counts


# `\b` is what keeps `<item\b` from matching `<itemref`: "itemref" has a word
# character right after "item", so there is no boundary there.
_NCX_CONTENT_SRC_RE = re.compile(
    r"""(<(?:[\w.-]+:)?content(?=[\s/>])[^>]*?\s(?:[\w.-]+:)?src\s*=\s*)(["'])((?:(?!\2).)*)(\2)""",
    re.IGNORECASE,
)


_NAV_TAG_RE = re.compile(
    r"""<(/?)(?:[\w.-]+:)?nav(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""",
    re.IGNORECASE,
)


_NAV_LIST_ITEM_RE = re.compile(
    r"""<(/?)(?:[\w.-]+:)?li(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)


_NAV_LINK_RE = re.compile(
    r"""<(?:[\w.-]+:)?a(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)


def strip_ncx_stub_navpoints(
    text: str, doc_dir: str, stub_hrefs: frozenset[str]
) -> tuple[str, int]:
    """Drop only the NCX nodes that target a stub, promoting live children."""
    return _prune_ncx_targets(
        text, doc_dir, lambda node, path: node.name == "navpoint" and path in stub_hrefs
    )


def strip_nav_stub_items(
    text: str, doc_dir: str, stub_hrefs: frozenset[str]
) -> tuple[str, int]:
    """Prune stub entries from the EPUB 3 nav TOC, preserving live children."""
    markup = _mask_protected(text)
    toc_lists: list[list[_NavigationNode]] = []
    opening = None
    for nav in _NAV_TAG_RE.finditer(markup):
        if not nav[1]:
            if nav[0].endswith("/>"):
                continue
            if opening is not None:
                return text, 0
            opening = nav
            continue
        if opening is None:
            return text, 0
        start = opening.end()
        attrs = _quoted_attrs(opening[0])
        opening = None
        if "toc" not in attrs.get("epub:type", "").split():
            continue
        roots: list[_NavigationNode] = []
        stack: list[_NavigationNode] = []
        for tag in _NAV_LIST_ITEM_RE.finditer(markup, start, nav.start()):
            if tag[1]:
                if not stack:
                    return text, 0
                node = stack.pop()
                node.close_start, node.close_end = tag.span()
                if node.children:
                    node.header_end = node.children[0].open_start
                    node.splice_tail = node.children[-1].close_end
                    # Distinct nested lists cannot be promoted as one
                    # run of items without also editing those list tags.
                    if any(
                        markup[a.close_end : b.open_start].strip()
                        for a, b in zip(node.children, node.children[1:], strict=False)
                    ):
                        return text, 0
                else:
                    node.header_end = node.close_start
                link = _NAV_LINK_RE.search(markup, node.open_end, node.header_end)
                node.own_src = _quoted_attrs(link[0]).get("href") if link else None
            else:
                node = _NavigationNode("li", tag.start(), tag.end())
                (stack[-1].children if stack else roots).append(node)
                if tag[0].endswith("/>"):
                    node.close_end = tag.end()
                else:
                    stack.append(node)
        if stack:
            return text, 0
        toc_lists.append(roots)
    if opening is not None:
        return text, 0

    def dead(node: _NavigationNode) -> bool:
        return (
            node.own_src is not None
            and _resolve_href(doc_dir, node.own_src) in stub_hrefs
        )

    return _prune_navigation(text, [], toc_lists, dead)


def strip_ncx_broken_fragments(
    ncx_text: str, ncx_dir: str, ids_by_doc: dict[str, frozenset[str]]
) -> tuple[str, int]:
    """Point `<content src="doc#frag"/>` at `doc` when `doc` exists but does
    not define `frag` (RSC-012).

    Chapter navigation survives at document precision; the fragment is
    dropped, never re-pointed at a guessed sibling document — Mobipocket
    filepos anchors drift when a converter re-splits the flow, and the id may
    exist nowhere at all. A target absent from the archive entirely is left
    alone: that is the spine-integrity report's finding, not a repair.
    """

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            prefix, quote, src = m.group(1), m.group(2), m.group(3)
            if _URL_SCHEME_RE.match(src) or "#" not in src:
                return m.group(0)
            target, frag = src.partition("#")[::2]
            resolved = _resolve_href(ncx_dir, target) if target else None
            ids = ids_by_doc.get(resolved or "") if resolved else None
            norm_frag = _norm_fragment(frag)
            if ids is None or frag in ids or norm_frag in ids:
                return m.group(0)
            count += 1
            return f"{prefix}{quote}{target}{quote}"

        return _NCX_CONTENT_SRC_RE.sub(repl, part), count

    return outside_protected_map(ncx_text, fix)


# --prune-dangling-ncx-targets (issue #23) token set: navPoint, its legacy
# navTarget spelling, and pageTarget share one element family, so the
# scanner tracks them together. Quote-aware possessive start tags (the
# house matcher: the overlapping [^>] branch makes a plain greedy loop
# re-partition exponentially on failing candidates) and the optional
# namespace prefix, matching the OPF matchers' issue #20 tolerance.
_NCXP_TOKEN_RE = re.compile(
    r"""<(?:[\w.-]+:)?(navPoint|navTarget|pageTarget)\b(?:"[^"]*"|'[^']*'|[^>])*+>"""
    r"""|</(?:[\w.-]+:)?(navPoint|navTarget|pageTarget)\s*>"""
    r"""|<(?:[\w.-]+:)?(navMap|pageList)\b(?:"[^"]*"|'[^']*'|[^>])*+>"""
    r"""|</(?:[\w.-]+:)?(navMap|pageList)\s*>""",
    re.IGNORECASE,
)


@dataclass
class _NavigationNode:
    """One target in an NCX or list item in the EPUB 3 TOC.

    Spans index the tags for the edit pass; `header_end` is where the
    node's own header (navLabel, then the `<content>` that `own_src` came
    from) ends and the first navPoint-family child or the node's own end
    tag begins. The splice drops the dead node's own label and target.
    For XHTML, `splice_tail` also removes the surrounding nested list tags.
    The survival pass fills `action`: "drop" removes the whole span,
    "splice" removes the tags plus that header, None keeps the node."""

    name: str
    open_start: int
    open_end: int
    header_end: int = -1
    close_start: int = -1
    close_end: int = -1
    splice_tail: int | None = None
    own_src: str | None = None
    children: list[_NavigationNode] = field(default_factory=list)
    keeps: bool = True
    action: str | None = None


def strip_ncx_dangling_targets(
    ncx_text: str, ncx_dir: str, present: frozenset[str]
) -> tuple[str, int]:
    """Remove navPoint/pageTarget elements whose `<content src>` names a
    document the archive does not contain (RSC-007 at toc.ncx, issue #23).

    `--prune-missing-resources` cannot reach this class: the OPF never
    declared the dropped file, so there is no manifest item to prune and
    the navPoint survived `--all` ("no applicable fixes"), while hand
    removal breaks the playOrder contract (every survivor's value reads as
    starting at 2). The wiring therefore re-runs the contract-gated
    playOrder pass the moment this fires.

    The rule is node-exact: a navPoint dies when ITS OWN target document is
    absent. A dead node whose whole subtree dies with it is removed as one
    span; a dead node above surviving descendants is spliced (its tags,
    label, and dead `<content>` go, the children are re-homed one level up),
    because dropping live navigation to repair a dead label is no repair.
    Scheme URLs (kindle:, https:) and bare-fragment targets are never this
    class, a node with no `<content>` of its own is left alone. The walk
    tracks the navMap/pageList containers as tokens too: an unbalanced walk
    (a stray close, a wrapper crossing a node's span) aborts the pass
    unchanged, and so does a prune that would EMPTY a container -- the NCX
    requires navPoint+/pageTarget+ and trading a wholly dead TOC for no TOC
    is the manual list's call (verified against epubcheck 5.3: an empty
    navMap is itself one RSC-005, so the gate would happily apply the
    amputation). This is text surgery over a possibly-broken book; the gate
    is the safety net behind it."""

    return _prune_ncx_targets(ncx_text, ncx_dir, lambda node, path: path not in present)


def _prune_ncx_targets(
    ncx_text: str, ncx_dir: str, drop_target: Callable[[_NavigationNode, str], bool]
) -> tuple[str, int]:
    markup = _mask_protected(ncx_text)
    tokens = list(_NCXP_TOKEN_RE.finditer(markup))
    # top-level family nodes bucket per container; `bare` holds nodes
    # outside any navMap/pageList (DTD-invalid but seen in the wild)
    containers: list[tuple[str, list[_NavigationNode]]] = []
    bare: list[_NavigationNode] = []
    stack: list[_NavigationNode] = []
    cur_name: str | None = None
    cur_bucket: list[_NavigationNode] = []

    def bucket() -> list[_NavigationNode]:
        if stack:
            return stack[-1].children
        return cur_bucket if cur_name else bare

    for i, m in enumerate(tokens):
        if m.group(1) is not None:  # navPoint/navTarget/pageTarget open
            if m.group(0).endswith("/>"):
                # self-closing: complete leaf, no <content> child
                bucket().append(
                    _NavigationNode(
                        name=m.group(1).lower(),
                        open_start=m.start(),
                        open_end=m.end(),
                    )
                )
                continue
            node = _NavigationNode(
                name=m.group(1).lower(), open_start=m.start(), open_end=m.end()
            )
            node.header_end = (
                tokens[i + 1].start() if i + 1 < len(tokens) else len(ncx_text)
            )
            sm = _NCX_CONTENT_SRC_RE.search(markup, node.open_end, node.header_end)
            node.own_src = sm.group(3) if sm else None
            stack.append(node)
        elif m.group(2) is not None:  # family close
            if not stack or stack[-1].name != m.group(2).lower():
                return ncx_text, 0  # unbalanced tree: never guess
            node = stack.pop()
            # the parent AFTER the pop: the closed node joins its
            # parent's children, never its own
            bucket().append(node)
            node.close_start, node.close_end = m.start(), m.end()
        elif m.group(3) is not None:  # navMap/pageList open
            if stack or cur_name is not None:
                return ncx_text, 0  # a container inside a node or container
            if not m.group(0).endswith("/>"):
                cur_name, cur_bucket = m.group(3).lower(), []
        else:  # container close
            if stack or cur_name != m.group(4).lower():
                return ncx_text, 0  # a node still open under the container
            containers.append((cur_name, cur_bucket))
            cur_name, cur_bucket = None, []
    if stack or cur_name is not None:
        return ncx_text, 0  # unclosed element at end of part: same refusal

    def dead(node: _NavigationNode) -> bool:
        resolved = _resolve_href(ncx_dir, node.own_src) if node.own_src else None
        return resolved is not None and drop_target(node, resolved)

    return _prune_navigation(ncx_text, bare, [nodes for _, nodes in containers], dead)


def _prune_navigation(
    text: str,
    bare: list[_NavigationNode],
    containers: list[list[_NavigationNode]],
    dead: Callable[[_NavigationNode], bool],
) -> tuple[str, int]:
    """Remove dead labels and targets and retain surviving descendants."""
    # Survival, children before parents (every node lands after its
    # parent in the pre-order flat list, so the reversed walk is
    # post-order): a dead node keeps only what survives beneath it.
    flat: list[_NavigationNode] = []
    work: list[_NavigationNode] = list(bare)
    for b in containers:
        work.extend(b)
    while work:
        n = work.pop()
        flat.append(n)
        work.extend(n.children)
    for n in reversed(flat):
        if not dead(n):
            continue
        child_keeps = any(c.keeps for c in n.children)
        n.action = "splice" if child_keeps else "drop"
        n.keeps = child_keeps
    for b in containers:
        if b and not any(n.keeps for n in b):
            return text, 0  # the prune would empty a required container

    tops: list[_NavigationNode] = list(bare)
    for b in containers:
        tops.extend(b)
    edits: list[tuple[int, int]] = []
    count = 0
    work = [(n, False) for n in tops]  # (node, inside a dropped span)
    while work:
        n, buried = work.pop()
        if buried or n.action is None:
            work.extend((c, buried or n.action == "drop") for c in n.children)
            continue
        if n.action == "drop":
            edits.append((n.open_start, n.close_end))
            count += 1
            work.extend((c, True) for c in n.children)
        else:
            # splice: the tags AND the dead node's own header (its
            # navLabel and its dead <content>) go; only the children
            # survive, re-homed one level up
            edits.append((n.open_start, n.header_end))
            tail = n.splice_tail if n.splice_tail is not None else n.close_start
            edits.append((tail, n.close_end))
            count += 1
            work.extend((c, False) for c in n.children)
    if not edits:
        return text, 0
    out: list[str] = []
    pos = 0
    for start, end in sorted(edits):
        out.append(text[pos:start])
        pos = end
    out.append(text[pos:])
    return "".join(out), count


def sync_ncx_uid(ncx_text: str, uid: str) -> tuple[str, bool]:
    """Set the NCX dtb:uid meta to `uid`. Returns (text, changed).

    The comparison decodes both sides (issue #222: escaped-but-equal values
    must not fire the sync). The insertion decodes the uid's SERIALIZED
    spelling first (`opf_unique_id` returns the OPF element text with its
    entities still escaped) and encodes the decoded value once for the
    destination quote, so an identifier carrying a raw quote, a bare
    ampersand, or an escaped spelling lands as valid attribute text whose
    value equals the OPF identifier's value; a second pass compares equal
    and writes nothing (issue #222: the raw insertion produced
    `content="ID "edition A""`, invalid XML that every further pass
    re-wrote, and the serialized insertion would have double-encoded).
    """
    masked = _mask_protected(ncx_text)
    all_matches = list(_DTB_UID_RE.finditer(masked)) + list(
        _DTB_UID_RE_REV.finditer(masked)
    )
    if not all_matches:
        return ncx_text, False
    distinct_nonempty = {
        _decode_numeric_refs(_xml_unescape(m.group(3), _XML_ATTR_ENTITIES)).strip()
        for m in all_matches
    } - {""}
    if len(distinct_nonempty) > 1:
        # Conflicting dtb:uid declarations: refuse to overwrite.
        return ncx_text, False
    cur = min(all_matches, key=lambda m: m.start())
    if _uid_text_eq(cur.group(3), uid):
        return ncx_text, False

    # Replace via a function so a uid containing backslashes is inserted literally
    # instead of being parsed as a regex replacement template.
    decoded_uid = _decode_numeric_refs(_xml_unescape(uid, _XML_ATTR_ENTITIES))

    def repl(m: re.Match) -> str:
        return m.group(1) + _attr_escape(decoded_uid, m.group(2)) + m.group(4)

    def fix(part: str) -> tuple[str, int]:
        updated = _DTB_UID_RE.sub(repl, part)
        if updated == part:
            updated = _DTB_UID_RE_REV.sub(repl, part)
        return updated, int(updated != part)

    new, changed = outside_protected_map(ncx_text, fix)
    return new, bool(changed)
