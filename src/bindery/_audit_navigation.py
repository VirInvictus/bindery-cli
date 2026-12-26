"""The cover-wiring and table-of-contents drift analyzers."""

from __future__ import annotations

import html
import os
import re
from xml.etree import ElementTree as ET

from ._archive import resolve_href
from ._audit_book import OPF_NS, Book, _safe_xml_parse
from .transforms import _scan_doctype_span, fix_named_entities


def analyze_cover(book: Book) -> dict:
    """The cover-wiring audit slice (v0.44.0, the EPUB3 half of the ruled
    hybrid). Reads the package's own cover wiring, never the images:
    EPUB2's <meta name="cover" content=...> (dangling when the content
    names no manifest id -- fix_cover_meta's repair class), EPUB3's
    properties~="cover-image" manifest item (absent on books that never
    got one), and whether the named cover file actually exists in the
    archive. Advisory by contract: every class here is wiring opinion,
    not schema damage; the exit code never moves."""
    out = {
        "epub2_meta": None,
        "epub2_dangling": False,
        "epub3_item": None,
        "epub3_declared": False,
        "cover_file": None,
        "cover_file_absent": False,
    }
    if book.opf is None:
        return out
    manifest: dict[str, tuple[str, bool]] = {}
    cover_prop_id = None
    for it in book.opf.iter(OPF_NS + "item"):
        item_id, href = it.get("id"), it.get("href")
        if not item_id or not href:
            continue
        props = (it.get("properties") or "").split()
        manifest[item_id] = (href, "cover-image" in props)
        if "cover-image" in props:
            cover_prop_id = item_id
    # EPUB2: the legacy <meta name="cover" content="ID"/>.
    for meta in book.opf.iter():
        if meta.tag.split("}")[-1] != "meta":
            continue
        if (meta.get("name") or "").lower() == "cover":
            content_id = meta.get("content") or ""
            out["epub2_meta"] = content_id
            out["epub2_dangling"] = bool(content_id) and content_id not in manifest
            break
    # EPUB3: the properties declaration.
    if cover_prop_id is not None:
        href, _ = manifest[cover_prop_id]
        out["epub3_declared"] = True
        out["epub3_item"] = cover_prop_id
        out["cover_file"] = href
    elif out["epub2_meta"] and not out["epub2_dangling"]:
        out["cover_file"] = manifest[out["epub2_meta"]][0]
    if out["cover_file"]:
        resolved = resolve_href(out["cover_file"], os.path.dirname(book.opf_path))
        out["cover_file_absent"] = resolved not in set(book.names)
    return out


def _parse_navigation_xml(markup: str) -> ET.Element | None:
    # Older NCX and XHTML documents can declare a DTD. Drop that declaration
    # before parsing so audit can read ordinary files without expanding entities.
    span = _scan_doctype_span(markup)
    if span is not None:
        markup = markup[: span[0]] + markup[span[1] :]
    markup, _ = fix_named_entities(markup)
    return _safe_xml_parse(markup.encode("utf-8"))


def _toc_labels_from_nav(nav_html: str) -> list[tuple[str, str]]:
    """(label, target) pairs from EPUB 3 toc navigation only, in order."""
    root = _parse_navigation_xml(nav_html)
    if root is None:
        return []
    xhtml = "{http://www.w3.org/1999/xhtml}" if root.tag.startswith("{") else ""
    epub_type = "{http://www.idpf.org/2007/ops}type"
    return [
        (" ".join(" ".join(anchor.itertext()).split()), href)
        for nav in root.iter(f"{xhtml}nav")
        if "toc" in nav.get(epub_type, "").split()
        for anchor in nav.iter(f"{xhtml}a")
        if (href := anchor.get("href", "").strip())
    ]


def _toc_points_from_ncx(ncx: str) -> list[tuple[str, str]]:
    """(label, target) pairs from an NCX navMap, including nested points."""
    root = _parse_navigation_xml(ncx)
    if root is None:
        return []
    ns = "{http://www.daisy.org/z3986/2005/ncx/}" if root.tag.startswith("{") else ""
    pairs = []
    for navmap in root.findall(f"./{ns}navMap"):
        for point in navmap.iter(f"{ns}navPoint"):
            label = point.findtext(f"./{ns}navLabel/{ns}text", default="")
            content = point.find(f"./{ns}content")
            src = content.get("src", "").strip() if content is not None else ""
            pairs.append((" ".join(label.split()), src))
    return pairs


def analyze_tocdrift(book: Book) -> dict:
    """The NCX<->nav drift detector (v0.44.0): a structural diff of the
    two tables of contents an EPUB 3 book may carry -- the EPUB2 NCX
    navMap and the EPUB3 nav document -- reported as which entries each
    side is missing and which labels disagree. Advisory by contract and
    audit-only: ToC synthesis is out of the repair charter permanently,
    so the detector's product is a decision for a human (or the
    acquisition manifest's decisions_needed), never a rewrite. Books
    without both sides report 'no comparison possible' (clean)."""
    out = {
        "ncx_points": 0,
        "nav_entries": 0,
        "missing_in_nav": [],
        "missing_in_ncx": [],
        "label_mismatches": [],
    }
    if book.opf is None:
        return out
    # the nav document may sit outside the spine; the loader read it for
    # the ToC accounting either way
    nav_html = book.nav_html or (book.docs.get(book.nav, "") if book.nav else "")
    if not (book.ncx and nav_html):
        return out
    ncx_pairs = _toc_points_from_ncx(book.ncx)
    nav_pairs = _toc_labels_from_nav(nav_html)
    out["ncx_points"] = len(ncx_pairs)
    out["nav_entries"] = len(nav_pairs)

    # keyed on the normalized full link target, fragment included (issue #246):
    # NCX and nav may live in different directories (e.g. OEBPS/toc.ncx vs
    # OEBPS/Text/nav.xhtml), so each side resolves against its own parent
    # directory with percent-decoded path segments while keeping #fragment.
    def _norm_toc_target(target: str, base_dir: str) -> str:
        raw = html.unescape(target.strip())
        if not raw or raw.startswith("#") or re.match(r"^[a-zA-Z][\w+.-]*:|//", raw):
            return raw
        path_part, sep, frag = raw.partition("#")
        normed = resolve_href(path_part, base_dir).lstrip("/")
        if normed == ".":
            normed = ""
        return f"{normed}#{frag}" if sep else normed

    ncx_dir = os.path.dirname(book.ncx_path) if book.ncx_path else ""
    nav_dir = os.path.dirname(book.nav) if book.nav else ""
    ncx_by_target: dict[str, str] = {}
    for label, target in ncx_pairs:
        ncx_by_target.setdefault(_norm_toc_target(target, ncx_dir), label)
    nav_by_target: dict[str, str] = {}
    for label, target in nav_pairs:
        nav_by_target.setdefault(_norm_toc_target(target, nav_dir), label)
    for target, label in ncx_by_target.items():
        if target not in nav_by_target:
            out["missing_in_nav"].append((label, target))
        elif nav_by_target[target] != label:
            out["label_mismatches"].append((target, label, nav_by_target[target]))
    for target, label in nav_by_target.items():
        if target not in ncx_by_target:
            out["missing_in_ncx"].append((label, target))
    return out
