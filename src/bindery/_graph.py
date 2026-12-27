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

from ._archive import resolve_href
from ._audit_book import OPF_NS, Book
from ._audit_navigation import _parse_navigation_xml

# Output bounds: every list in the graph is capped, and each capped
# section carries an explicit truncation flag so a consumer can tell a
# bounded report from a complete one. Counts stay truthful past the caps.
_MAX_MANIFEST_ROWS = 1000
_MAX_SPINE_ROWS = 2000
_MAX_HEADINGS_PER_DOC = 5000
_MAX_REFERENCES = 2000
_MAX_LISTED = 1000
_MAX_TOC_NODES = 5000

# A reference whose target opens with a URL scheme, or is
# protocol-relative, points outside the archive; the loader's ToC
# accounting and the tocdrift normalizer agree on this class.
_EXTERNAL_RE = re.compile(r"^[a-zA-Z][\w+.-]*:|//")


class DocScan(HTMLParser):
    """One pass over a content document: ids, the heading outline, and
    outbound references. Tolerant of tag soup (HTMLParser never raises on
    ordinary markup); a scan that still fails keeps what it collected and
    is flagged partial."""

    _HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: Counter[str] = Counter()
        self.headings: list[dict] = []
        self.refs: list[dict] = []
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
            href = attr.get("href")
            if href is not None:
                self.refs.append({"kind": "a", "target": href})
        elif low == "img":
            src = attr.get("src")
            if src is not None:
                self.refs.append({"kind": "img", "target": src})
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


def _scan_doc(text: str) -> DocScan:
    scan = DocScan()
    try:
        scan.feed(text)
        scan.close()
    except Exception:
        scan.partial = True
    return scan


class _MaxNodes:
    """Shared depth/size budget for the navigation trees."""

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
            return _li_children(_first_list(nav), budget), budget.truncated
    return [], False


def _first_list(node):
    """The first ol/ul under a nav element (the list wrapper the spec puts
    between nav and its entries)."""
    for child in node:
        if _local(child.tag) in ("ol", "ul"):
            return child
    return None


def _li_children(node, budget: _MaxNodes) -> list:
    out = []
    if node is None:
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
                children = _li_children(child, budget)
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
    return _navpoint_tree(navmap, ns, budget), budget.truncated


def _navpoint_tree(node, ns: str, budget: _MaxNodes) -> list:
    out = []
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
                "children": _navpoint_tree(point, ns, budget),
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
        "manifest": [],
        "manifest_truncated": False,
        "spine": [],
        "spine_truncated": False,
        "documents": [],
        "nav": {"path": book.nav, "parsed": None, "toc": [], "truncated": False},
        "ncx": {"path": book.ncx_path, "parsed": None, "toc": [], "truncated": False},
        "references": {
            "records": [],
            "count": 0,
            "unresolved": 0,
            "external": 0,
            "by_target": {},
            "truncated": False,
        },
        "orphans": {"records": [], "count": 0, "truncated": False},
        "unlisted": {"records": [], "count": 0, "truncated": False},
        "duplicates": {"archive_names": [], "manifest_ids": [], "html_ids": []},
        "coverage": {},
    }
    if book.opf is None:
        graph["coverage"]["opf_parse_failed"] = True
        _coverage_common(book, graph)
        return graph

    # --- manifest --------------------------------------------------------
    declared: dict[str, dict] = {}
    manifest_paths: set[str] = set()
    for it in book.opf.iter(OPF_NS + "item"):
        item_id, href = it.get("id"), it.get("href")
        if not item_id or not href:
            continue
        resolved = resolve_href(href, base)
        manifest_paths.add(resolved)
        row = {
            "id": item_id,
            "href": href,
            "path": resolved,
            "media_type": it.get("media-type") or "",
            "properties": it.get("properties") or "",
            "in_archive": resolved in nameset,
        }
        if item_id in declared:
            # first declaration wins the row (the loader's basis); the
            # duplicate is reported, not silently shadowed
            graph["duplicates"]["manifest_ids"].append(item_id)
        else:
            declared[item_id] = row
        if len(graph["manifest"]) < _MAX_MANIFEST_ROWS:
            graph["manifest"].append(row)
        else:
            graph["manifest_truncated"] = True

    # --- spine -----------------------------------------------------------
    for index, itemref in enumerate(book.opf.iter(OPF_NS + "itemref")):
        idref = itemref.get("idref")
        href = declared.get(idref or "", {}).get("href")
        resolved = resolve_href(href, base) if href else None
        row = {
            "index": index,
            "idref": idref,
            "path": resolved,
            "linear": (itemref.get("linear") or "yes") != "no",
            "resolved": bool(resolved) and resolved in nameset,
        }
        if index < _MAX_SPINE_ROWS:
            graph["spine"].append(row)
        else:
            graph["spine_truncated"] = True

    # --- document outlines ------------------------------------------------
    # One shared visible-text render: visible_texts() primes the loader's
    # cache on first call and returns it afterward, so standalone inspect
    # pays exactly one render and the audit `all` batch pays none extra.
    visible = book.visible_texts() if book.spine else []
    scans: dict[str, DocScan] = {}
    for index, doc in enumerate(book.spine):
        text = book.docs.get(doc) or ""
        scan = _scan_doc(text) if text else None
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
        scan = _scan_doc(text)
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
        scan = _scan_doc(text) if text else None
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
    for doc in sorted(book.extra_docs):
        orphans["count"] += 1
        if len(orphans["records"]) < _MAX_LISTED:
            orphans["records"].append(doc)
        else:
            orphans["truncated"] = True
    infra = manifest_paths | {book.opf_path, "mimetype"}
    unlisted = graph["unlisted"]
    for name in names:
        if name.endswith("/") or name in infra or name.startswith("META-INF/"):
            continue
        unlisted["count"] += 1
        if len(unlisted["records"]) < _MAX_LISTED:
            unlisted["records"].append(name)
        else:
            unlisted["truncated"] = True
    graph["duplicates"]["archive_names"] = [
        name for name, n in Counter(names).items() if n > 1
    ][:_MAX_LISTED]
    html_dups: list[dict] = []
    for doc, scan in scans.items():
        for entry_id, count in scan.ids.items():
            if count > 1:
                html_dups.append({"doc": doc, "id": entry_id, "count": count})
                if len(html_dups) >= _MAX_LISTED:
                    break
        if len(html_dups) >= _MAX_LISTED:
            break
    graph["duplicates"]["html_ids"] = html_dups

    _coverage_common(book, graph)
    return graph


def _collect_references(
    graph: dict,
    scans: dict[str, DocScan],
    nameset: set[str],
    base: str,
    opf,
) -> None:
    """Resolve every outbound reference the document scans collected:
    content-doc a/img/link, the nav and NCX toc targets, and the OPF
    guide. Evidence only -- external, unresolved, and fragment states are
    reported, never judged."""
    refs = graph["references"]
    bases = {row["path"]: os.path.dirname(row["path"]) for row in graph["documents"]}

    def _add(from_doc: str, kind: str, target: str, rel_base: str) -> None:
        refs["count"] += 1
        row: dict = {"from": from_doc, "kind": kind, "target": target}
        external = bool(_EXTERNAL_RE.match(target.strip()))
        row["external"] = external
        if not external:
            path, frag = _norm_toc_target(target, rel_base)
            row["path"] = path
            row["resolves"] = path in nameset
            refs["by_target"][path] = refs["by_target"].get(path, 0) + 1
            row["fragment"] = frag
            if frag:
                ids = scans.get(path).ids if scans.get(path) else None
                row["fragment_found"] = (frag in ids) if ids is not None else None
            else:
                row["fragment_found"] = None
            if not row["resolves"]:
                refs["unresolved"] += 1
        else:
            refs["external"] += 1
        if len(refs["records"]) < _MAX_REFERENCES:
            refs["records"].append(row)
        else:
            refs["truncated"] = True

    for doc, scan in scans.items():
        if scan is None:
            continue
        for ref in scan.refs:
            _add(doc, ref["kind"], ref["target"], bases.get(doc, base))

    # nav / NCX toc targets and the OPF guide, resolved against their own
    # directories exactly like the tocdrift normalizer resolves them
    nav_doc = graph["nav"]["path"]
    nav_dir = os.path.dirname(nav_doc) if nav_doc else base

    def _walk(toc: list, from_doc: str, kind: str, rel_base: str) -> None:
        for node in toc:
            href = node.get("href")
            if href:
                _add(from_doc, kind, href, rel_base)
            _walk(node.get("children") or [], from_doc, kind, rel_base)

    _walk(graph["nav"]["toc"], nav_doc or "nav", "nav", nav_dir)
    ncx_doc = graph["ncx"]["path"]
    ncx_dir = os.path.dirname(ncx_doc) if ncx_doc else base
    _walk(graph["ncx"]["toc"], ncx_doc or "ncx", "ncx", ncx_dir)
    if opf is not None:
        guide_from = graph["opf_path"] or "opf"
        for guide_ref in opf.iter(OPF_NS + "reference"):
            href = guide_ref.get("href")
            if href:
                _add(guide_from, "guide", href, base)


def _coverage_common(book: Book, graph: dict) -> None:
    coverage = graph["coverage"]
    coverage["entry_count"] = len(book.names)
    coverage["corrupt_entries"] = list(book.corrupt)[:_MAX_LISTED]
    coverage["encrypted_entries"] = list(book.encrypted)[:_MAX_LISTED]
    coverage["unresolved_itemrefs"] = book.spine_missing
    coverage["unresolved_itemrefs_delim_recoverable"] = book.spine_missing_delim
    coverage["duplicate_archive_entries"] = book.dup_entries
