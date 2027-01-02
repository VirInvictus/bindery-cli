"""The authoritative EPUB inspection graph (#312): container, manifest,
spine, navigation, document outlines, and references as typed evidence
over one loaded Book.

Read-only by construction and pure evidence: everything here reports what
the package literally declares and what the archive literally contains,
with unresolved/unparseable states named rather than guessed around.
Judgment (boundary candidates, plan extraction) starts in the layers on
top of this module, never inside it (#289 builds here; #313 and the
reviewed-split family consume it). One parser rule: nav/NCX/XHTML
structure is read through the shared loader and this module, so
downstream issues never grow a second spine/nav parser.

Floor-clean: stdlib only, importable on the 3.12/3.13 core install.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from html.parser import HTMLParser
from typing import Any, NamedTuple
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from ._archive import resolve_href
from ._audit_book import OPF_NS, Book
from ._audit_navigation import _parse_navigation_xml

# Output bounds: the per-book structural rows (spine itemrefs, one row per
# readable document) stay complete; every other list section is capped,
# and each capped section is {"records", "count", "truncated"} with a
# truthful count, so a bounded report is distinguishable from a complete
# one. The navigation trees carry the same budget twice: a node total and
# a nesting depth, because a chain nested past CPython's recursion limit
# must stop at the builder, not die in a walker.
_MAX_MANIFEST_ROWS = 1000
_MAX_HEADINGS_PER_DOC = 5000
_MAX_REFERENCES = 2000
_MAX_LISTED = 1000
_MAX_TOC_NODES = 5000
_MAX_TOC_DEPTH = 100

# A reference whose target opens with a URL scheme, or is
# protocol-relative, points outside the archive; the loader's ToC
# accounting and the tocdrift normalizer agree on this class.
_EXTERNAL_RE = re.compile(r"^[a-zA-Z][\w+.-]*:|//")


class DocScan(HTMLParser):
    """One pass over a content document: ids, the heading outline, and
    outbound references. Tolerant of tag soup (HTMLParser never raises on
    ordinary markup); a scan that still fails keeps what it collected and
    is flagged partial. SVG references ride the same collection: image
    and use elements carry xlink:href, and an SVG anchor is still an
    anchor (fixed-layout books reference their pages through these)."""

    _HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: Counter[str] = Counter()
        self.headings: list[dict] = []
        self.refs: list[dict] = []
        # plain `href` anchors only, the links `verify` compares
        self.links: list[str] = []
        self.outline_truncated = False
        self.partial = False
        self._open_heading: dict | None = None

    def handle_starttag(self, tag, attrs):
        low = tag.lower()
        attr = {}
        for name, value in attrs:
            attr.setdefault(name, value)
        if low in self._HEADINGS:
            if len(self.headings) < _MAX_HEADINGS_PER_DOC:
                # nested same-level headings are malformed; the innermost
                # one wins its text and the outer reports what remains
                if self._open_heading is not None:
                    self._close_heading()
                self._open_heading = {
                    "level": int(low[1]),
                    "text": [],
                    "id": attr.get("id"),
                }
            else:
                self.outline_truncated = True
        elif low == "a":
            href = attr.get("href") or attr.get("xlink:href")
            if href is not None:
                self.refs.append({"kind": "a", "target": href})
            if attr.get("href"):
                self.links.append(attr["href"])
        elif low == "img":
            src = attr.get("src")
            if src is not None:
                self.refs.append({"kind": "img", "target": src})
        elif low == "image":
            src = attr.get("xlink:href") or attr.get("href")
            if src is not None:
                self.refs.append({"kind": "svg_image", "target": src})
        elif low == "use":
            src = attr.get("xlink:href") or attr.get("href")
            if src is not None:
                self.refs.append({"kind": "svg_use", "target": src})
        elif low == "link":
            href = attr.get("href")
            if href is not None:
                self.refs.append(
                    {"kind": "link", "rel": attr.get("rel") or "", "target": href}
                )
        if attr.get("id"):
            self.ids[attr["id"]] += 1

    def handle_endtag(self, tag):
        if tag.lower() in self._HEADINGS and self._open_heading is not None:
            self._close_heading()

    def handle_data(self, data):
        if self._open_heading is not None:
            self._open_heading["text"].append(data)

    def _close_heading(self):
        h = self._open_heading
        self._open_heading = None
        text = " ".join("".join(h["text"]).split())
        if text or h["id"]:
            self.headings.append({"level": h["level"], "text": text, "id": h["id"]})


def scan_content(text: str) -> DocScan:
    """The ids, heading outline, and references of one content document."""
    scan = DocScan()
    try:
        scan.feed(text)
        scan.close()
    except Exception:
        scan.partial = True
    return scan


class ManifestItem(NamedTuple):
    """One manifest declaration that names a file."""

    id: str
    href: str
    path: str  # the archive member the href names
    media_type: str
    properties: str


def manifest_items(opf: ET.Element | None, opf_path: str) -> list[ManifestItem]:
    """Every manifest item with an href, in declaration order."""
    if opf is None:
        return []
    base = os.path.dirname(opf_path)
    return [
        ManifestItem(
            item.get("id") or "",
            href,
            resolve_href(href, base),
            item.get("media-type") or "",
            item.get("properties") or "",
        )
        for item in opf.iter(OPF_NS + "item")
        if (href := item.get("href"))
    ]


def cover_paths(book: Book) -> set[str]:
    """Archive paths the package marks as the cover: the EPUB 2
    ``meta[name=cover]`` pointer and any EPUB 3 ``cover-image`` property,
    both resolved to archive members. Nothing here guesses from
    filenames."""
    if book.opf is None:
        return set()
    ids = {
        meta.get("content") or ""
        for meta in book.opf.iter(OPF_NS + "meta")
        if (meta.get("name") or "").lower() == "cover"
    }
    return {
        item.path
        for item in manifest_items(book.opf, book.opf_path)
        if item.id in ids or "cover-image" in item.properties.split()
    }


def table_entries(
    book: Book, kind: str, *, pages: bool = False
) -> tuple[str, list[tuple[str, str, int]]] | None:
    """(archive path, (label, raw target, level) rows) of the nav document or
    the NCX, or of its page list. None when the book has no such file.

    A damaged document still yields the entries it has, where the trees in
    `build_graph` report it unparsed: a repair's source is often damaged, and
    comparing it with the repaired copy needs one reading of both."""
    if kind == "nav":
        text, member = book.nav_html, book.nav
        scan: _NavScan | _NcxScan = _NavScan("page-list" if pages else "toc")
    else:
        text, member = book.ncx, book.ncx_path
        scan = _NcxScan("pagetarget" if pages else "navpoint")
    if not text or not member:
        return None
    try:
        scan.feed(text)
        scan.close()
    except Exception:
        return None
    return member, scan.entries


class _NavScan(HTMLParser):
    """The EPUB 3 nav harvest: anchors inside ``<nav epub:type="toc">``
    (or any <nav> when none declares a type -- single-nav books are the
    norm). One (label, href, list depth) per anchor, depth-first."""

    def __init__(self, wanted: str = "toc") -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[tuple[str, str, int]] = []
        self._wanted = wanted
        self._lists = 0
        self._nav_depth = 0
        self._any_nav_open = False
        self._anchor_href: str | None = None
        self._anchor_label: list[str] = []

    def handle_starttag(self, tag, attrs):
        low = tag.lower()
        if low == "nav":
            self._nav_depth += 1
            self._any_nav_open = self._wanted == "toc"
            self._lists = 0
            for name, value in attrs:
                if (name or "").lower() == "epub:type" and value:
                    tokens = value.lower().split()
                    self._any_nav_open = any(t.endswith(self._wanted) for t in tokens)
                    break
        elif low in ("ol", "ul"):
            self._lists += 1
        elif low == "a" and self._any_nav_open and self._anchor_href is None:
            for name, value in attrs:
                if (name or "").lower() == "href":
                    self._anchor_href = value or ""
                    self._anchor_label = []
                    break

    def handle_endtag(self, tag):
        low = tag.lower()
        if low == "nav":
            self._nav_depth = max(0, self._nav_depth - 1)
            if self._nav_depth == 0:
                self._any_nav_open = False
        elif low in ("ol", "ul"):
            self._lists -= 1
        elif low == "a" and self._anchor_href is not None:
            label = " ".join("".join(self._anchor_label).split())
            if label:
                self.entries.append((label, self._anchor_href, max(1, self._lists)))
            self._anchor_href = None
            self._anchor_label = []

    def handle_data(self, data):
        if self._anchor_href is not None:
            self._anchor_label.append(data)


class _NcxScan(HTMLParser):
    """The EPUB 2 toc.ncx harvest: each navPoint's own label and content
    src, in document order, whichever of the two comes first. Element
    names match with or without a namespace prefix."""

    def __init__(self, wanted: str = "navpoint") -> None:
        super().__init__(convert_charrefs=True)
        self._wanted = wanted
        # [label, src, level] per navPoint, and the ones still open
        self._points: list[list[Any]] = []
        self._open: list[list[Any]] = []
        self._label: list[str] | None = None

    @property
    def entries(self) -> list[tuple[str, str, int]]:
        return [(label, src, at) for label, src, at in self._points if label and src]

    def handle_starttag(self, tag, attrs):
        low = tag.rpartition(":")[2]
        if low == self._wanted:
            point: list[Any] = [None, None, len(self._open) + 1]
            self._points.append(point)
            self._open.append(point)
        elif not self._open:
            return  # a target of another list
        elif low == "navlabel":
            self._label = []
        elif low == "content" and self._open[-1][1] is None:
            self._open[-1][1] = (dict(attrs).get("src") or "").strip()

    def handle_endtag(self, tag):
        low = tag.rpartition(":")[2]
        if low == self._wanted and self._open:
            self._open.pop()
        elif low == "navlabel" and self._label is not None:
            if self._open and self._open[-1][0] is None:
                self._open[-1][0] = " ".join("".join(self._label).split())
            self._label = None

    def handle_data(self, data):
        if self._label is not None:
            self._label.append(data)


class _MaxNodes:
    """Shared size budget for the navigation trees: a node total whose
    exhaustion flags the section truncated."""

    def __init__(self) -> None:
        self.left = _MAX_TOC_NODES
        self.truncated = False

    def take(self) -> bool:
        if self.left <= 0:
            self.truncated = True
            return False
        self.left -= 1
        return True


def _local(tag) -> str:
    return tag.split("}")[-1] if isinstance(tag, str) else ""


def _nav_tree(nav_html: str) -> tuple[list | None, bool]:
    """The EPUB 3 toc nav as a nested (label, href, children) tree.
    (None, False) marks an unparseable nav document."""
    root = _parse_navigation_xml(nav_html)
    if root is None:
        return None, False
    xhtml = "{http://www.w3.org/1999/xhtml}" if root.tag.startswith("{") else ""
    epub_type = "{http://www.idpf.org/2007/ops}type"
    budget = _MaxNodes()
    for nav in root.iter(f"{xhtml}nav"):
        if "toc" in nav.get(epub_type, "").split():
            return _li_children(_first_list(nav), budget, 0), budget.truncated
    return [], False


def _first_list(node):
    """The first ol/ul under a nav element (the list wrapper the spec puts
    between nav and its entries)."""
    for child in node:
        if _local(child.tag) in ("ol", "ul"):
            return child
    return None


def _li_children(node, budget: _MaxNodes, depth: int) -> list:
    out = []
    if node is None or depth > _MAX_TOC_DEPTH:
        # a nesting chain past the depth bound stops here: the walker
        # recursion stays inside CPython's frame limit by construction,
        # and the budget flags the truncation
        if depth > _MAX_TOC_DEPTH:
            budget.truncated = True
        return out
    for li in node:
        if _local(li.tag) != "li":
            continue
        if not budget.take():
            return out
        label, href, children = "", None, []
        for child in li:
            tag = _local(child.tag)
            if tag == "a" and href is None:
                href = child.get("href") or None
                label = " ".join(" ".join(child.itertext()).split())
            elif tag == "span" and href is None and not label:
                label = " ".join(" ".join(child.itertext()).split())
            elif tag in ("ol", "ul"):
                children = _li_children(child, budget, depth + 1)
        out.append({"label": label, "href": href, "children": children})
    return out


def _ncx_tree(ncx: str) -> tuple[list | None, bool]:
    """The NCX navMap as a nested (label, src, children) tree.
    (None, False) marks an unparseable NCX document."""
    root = _parse_navigation_xml(ncx)
    if root is None:
        return None, False
    ns = "{http://www.daisy.org/z3986/2005/ncx/}" if root.tag.startswith("{") else ""
    navmap = root.find(f"./{ns}navMap")
    if navmap is None:
        return [], False
    budget = _MaxNodes()
    return _navpoint_tree(navmap, ns, budget, 0), budget.truncated


def _navpoint_tree(node, ns: str, budget: _MaxNodes, depth: int) -> list:
    out = []
    if depth > _MAX_TOC_DEPTH:
        budget.truncated = True
        return out
    for point in node:
        if _local(point.tag) != "navPoint":
            continue
        if not budget.take():
            return out
        label = point.findtext(f"./{ns}navLabel/{ns}text", default="")
        content = point.find(f"./{ns}content")
        src = content.get("src", "").strip() if content is not None else None
        out.append(
            {
                "label": " ".join(label.split()),
                "href": src,
                "children": _navpoint_tree(point, ns, budget, depth + 1),
            }
        )
    return out


def _norm_toc_target(target: str, base_dir: str) -> tuple[str, str | None]:
    """(archive path, fragment) for a nav/NCX target, percent-decoding the
    path segments while keeping the fragment (the tocdrift basis)."""
    raw = target.strip()
    if raw.startswith("#"):
        return "", (raw[1:] or None)
    path_part, _, frag = raw.partition("#")
    path = resolve_href(path_part, base_dir).lstrip("/")
    if path == ".":
        path = ""
    return path, (frag or None)


def _fragment_found(frag: str | None, ids: Counter[str] | None) -> bool | None:
    """Keep literal percent signs in ids valid and decode URI escapes once."""
    if not frag or ids is None:
        return None
    return frag in ids or unquote(frag) in ids


def _bounded(records: list, count: int) -> dict:
    return {
        "records": records[:_MAX_LISTED],
        "count": count,
        "truncated": count > _MAX_LISTED,
    }


def build_graph(book: Book) -> dict:
    """Assemble the evidence graph from one loaded Book. No archive is
    reopened: the loader already decompressed and classified every entry
    once, and this module reads only what the Book retained."""
    names = book.names
    nameset = set(names)
    base = os.path.dirname(book.opf_path) if book.opf_path else ""
    unreadable = set(book.corrupt) | set(book.encrypted)

    graph: dict = {
        "rootfiles": list(book.rootfiles),
        "opf_path": book.opf_path,
        "opf_parsed": book.opf is not None,
        # The sidecar's declared Calibre book id (issue #211), computed at
        # load time through cquarry's OPF grammar; None when undeclared or
        # when the cquarry stack is absent (the core-compat legs).
        "calibre_book_id": getattr(book, "calibre_book_id", None),
        "manifest": {"records": [], "count": 0, "truncated": False},
        "spine": [],
        "documents": [],
        "nav": {"path": book.nav, "parsed": None, "toc": [], "truncated": False},
        "ncx": {"path": book.ncx_path, "parsed": None, "toc": [], "truncated": False},
        "references": {
            "records": [],
            "count": 0,
            "unresolved": 0,
            "external": 0,
            "in_page": 0,
            "by_target": {},
            "truncated": False,
        },
        "orphans": {"records": [], "count": 0, "truncated": book.extra_docs_truncated},
        "unlisted": {"records": [], "count": 0, "truncated": False},
        "duplicates": {
            "archive_names": {"records": [], "count": 0, "truncated": False},
            "manifest_ids": {"records": [], "count": 0, "truncated": False},
            "html_ids": {"records": [], "count": 0, "truncated": False},
        },
        "coverage": {},
    }
    if book.opf is None:
        graph["coverage"]["opf_parse_failed"] = True
        _coverage_common(book, graph)
        return graph

    # --- manifest --------------------------------------------------------
    # The declared map is LAST-wins: the loader's spine resolution
    # overwrites duplicate ids the same way (manifest[item_id] = href), so
    # the graph's spine rows must resolve through the same map or a
    # duplicate-id book would report a different spine than the loader
    # read. Every declaration still lands in the records; the duplicate
    # ids are named.
    declared: dict[str, dict] = {}
    manifest_paths: set[str] = set()
    manifest = graph["manifest"]
    for item in manifest_items(book.opf, book.opf_path):
        item_id = item.id
        if not item_id:
            continue
        manifest_paths.add(item.path)
        manifest["count"] += 1
        row = {**item._asdict(), "in_archive": item.path in nameset}
        if item_id in declared:
            manifest_ids = graph["duplicates"]["manifest_ids"]
            manifest_ids["count"] += 1
            if len(manifest_ids["records"]) < _MAX_LISTED:
                manifest_ids["records"].append(item_id)
            else:
                manifest_ids["truncated"] = True
        declared[item_id] = row
        if len(manifest["records"]) < _MAX_MANIFEST_ROWS:
            manifest["records"].append(row)
        else:
            manifest["truncated"] = True

    # --- spine (complete: one small row per itemref) ----------------------
    for index, itemref in enumerate(book.opf.iter(OPF_NS + "itemref")):
        idref = itemref.get("idref")
        href = declared.get(idref or "", {}).get("href")
        resolved = resolve_href(href, base) if href else None
        graph["spine"].append(
            {
                "index": index,
                "idref": idref,
                "path": resolved,
                "linear": (itemref.get("linear") or "yes") != "no",
                "resolved": bool(resolved) and resolved in nameset,
            }
        )

    # --- document outlines (complete: one row per readable document) ------
    # One shared visible-text render: visible_texts() primes the loader's
    # cache on first call and returns it afterward, so standalone inspect
    # pays exactly one render and the audit `all` batch pays none extra.
    visible = book.visible_texts() if book.spine else []
    scans: dict[str, DocScan | None] = {}
    for index, doc in enumerate(book.spine):
        text = book.docs.get(doc) or ""
        scan = scan_content(text) if text else None
        scans[doc] = scan
        graph["documents"].append(
            {
                "path": doc,
                "source": "spine",
                "readable": doc not in unreadable,
                "decoded_chars": len(text),
                "visible_chars": len(visible[index]) if index < len(visible) else None,
                "outline": scan.headings if scan else [],
                "outline_truncated": bool(scan and scan.outline_truncated),
                "parse_partial": bool(scan and scan.partial),
            }
        )
    for doc, text in book.extra_docs.items():
        scan = scan_content(text)
        scans[doc] = scan
        graph["documents"].append(
            {
                "path": doc,
                "source": "extra",
                "readable": True,
                "decoded_chars": len(text),
                "visible_chars": None,
                "outline": scan.headings,
                "outline_truncated": scan.outline_truncated,
                "parse_partial": scan.partial,
            }
        )
    if book.nav and book.nav not in set(book.spine) and book.nav not in scans:
        text = book.nav_html or ""
        scan = scan_content(text) if text else None
        if scan is not None:
            scans[book.nav] = scan
            graph["documents"].append(
                {
                    "path": book.nav,
                    "source": "nav_only",
                    "readable": book.nav not in unreadable,
                    "decoded_chars": len(text),
                    "visible_chars": None,
                    "outline": scan.headings,
                    "outline_truncated": scan.outline_truncated,
                    "parse_partial": scan.partial,
                }
            )

    # --- navigation trees --------------------------------------------------
    nav_html = book.nav_html or (book.docs.get(book.nav, "") if book.nav else "")
    if nav_html:
        tree, truncated = _nav_tree(nav_html)
        graph["nav"]["parsed"] = tree is not None
        graph["nav"]["toc"] = tree or []
        graph["nav"]["truncated"] = truncated
    if book.ncx:
        tree, truncated = _ncx_tree(book.ncx)
        graph["ncx"]["parsed"] = tree is not None
        graph["ncx"]["toc"] = tree or []
        graph["ncx"]["truncated"] = truncated

    # --- references ---------------------------------------------------------
    _collect_references(graph, scans, nameset=nameset, base=base, opf=book.opf)

    # --- orphans, unlisted, duplicates ---------------------------------------
    orphans = graph["orphans"]
    orphan_names = sorted(book.extra_docs)
    orphans["count"] = len(orphan_names)
    orphans["records"] = orphan_names[:_MAX_LISTED]
    orphans["truncated"] = orphans["truncated"] or len(orphan_names) > _MAX_LISTED
    infra = manifest_paths | {book.opf_path, "mimetype"}
    unlisted_names = [
        name
        for name in names
        if not (name.endswith("/") or name in infra or name.startswith("META-INF/"))
    ]
    graph["unlisted"] = _bounded(unlisted_names, len(unlisted_names))
    dup_archive = [name for name, n in Counter(names).items() if n > 1]
    graph["duplicates"]["archive_names"] = _bounded(dup_archive, len(dup_archive))
    html_dups: list[dict] = []
    for doc, scan in scans.items():
        if scan is None:
            continue  # the document could not be read
        for entry_id, count in scan.ids.items():
            if count > 1:
                html_dups.append({"doc": doc, "id": entry_id, "count": count})
    graph["duplicates"]["html_ids"] = _bounded(html_dups, len(html_dups))

    _coverage_common(book, graph)
    return graph


def _collect_references(
    graph: dict,
    scans: dict[str, DocScan | None],
    nameset: set[str],
    base: str,
    opf,
) -> None:
    """Resolve every outbound reference the document scans collected:
    content-doc a/img/link and SVG image/use, the nav and NCX toc
    targets, and the OPF guide. Evidence only: external, in-page,
    unresolved, and fragment states are reported, never judged."""
    refs = graph["references"]
    bases = {row["path"]: os.path.dirname(row["path"]) for row in graph["documents"]}

    def _add(
        from_doc: str, kind: str, target: str, rel_base: str, from_ids=None
    ) -> None:
        refs["count"] += 1
        row: dict = {"from": from_doc, "kind": kind, "target": target}
        target = target.strip()
        if target.startswith("#"):
            # an in-page anchor: the loader's ToC accounting rules these
            # "not an archive target", so they are neither unresolved nor
            # an archive path; the fragment is checked against the
            # referencing document's own ids
            frag = target[1:] or None
            row["in_page"] = True
            row["fragment"] = frag
            row["fragment_found"] = _fragment_found(frag, from_ids)
            refs["in_page"] += 1
        elif _EXTERNAL_RE.match(target):
            row["external"] = True
            refs["external"] += 1
        else:
            path, frag = _norm_toc_target(target, rel_base)
            row["path"] = path
            row["resolves"] = path in nameset
            refs["by_target"][path] = refs["by_target"].get(path, 0) + 1
            row["fragment"] = frag
            scan = scans.get(path)
            row["fragment_found"] = _fragment_found(frag, scan.ids if scan else None)
            if not row["resolves"]:
                refs["unresolved"] += 1
        if len(refs["records"]) < _MAX_REFERENCES:
            refs["records"].append(row)
        else:
            refs["truncated"] = True

    for doc, scan in scans.items():
        if scan is None:
            continue
        for ref in scan.refs:
            _add(doc, ref["kind"], ref["target"], bases.get(doc, base), scan.ids)

    # nav / NCX toc targets and the OPF guide, resolved against their own
    # directories exactly like the tocdrift normalizer resolves them
    nav_doc = graph["nav"]["path"]
    nav_dir = os.path.dirname(nav_doc) if nav_doc else base

    def _walk(toc: list, from_doc: str, kind: str, rel_base: str, depth: int) -> None:
        if depth > _MAX_TOC_DEPTH:
            return
        for node in toc:
            href = node.get("href")
            if href:
                _add(from_doc, kind, href, rel_base)
            _walk(node.get("children") or [], from_doc, kind, rel_base, depth + 1)

    _walk(graph["nav"]["toc"], nav_doc or "nav", "nav", nav_dir, 0)
    ncx_doc = graph["ncx"]["path"]
    ncx_dir = os.path.dirname(ncx_doc) if ncx_doc else base
    _walk(graph["ncx"]["toc"], ncx_doc or "ncx", "ncx", ncx_dir, 0)
    if opf is not None:
        guide_from = graph["opf_path"] or "opf"
        for guide_ref in opf.iter(OPF_NS + "reference"):
            href = guide_ref.get("href")
            if href:
                _add(guide_from, "guide", href, base)


def _coverage_common(book: Book, graph: dict) -> None:
    coverage = graph["coverage"]
    coverage["entry_count"] = len(book.names)
    coverage["corrupt_entries"] = _bounded(list(book.corrupt), len(book.corrupt))
    coverage["encrypted_entries"] = _bounded(list(book.encrypted), len(book.encrypted))
    coverage["unresolved_itemrefs"] = book.spine_missing
    coverage["unresolved_itemrefs_delim_recoverable"] = book.spine_missing_delim
    coverage["duplicate_archive_entries"] = book.dup_entries
