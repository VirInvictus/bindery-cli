"""Repairs to the package document and container.xml: metadata, manifest,
spine, and guide."""

from __future__ import annotations

import posixpath
import re
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from html import unescape
from typing import NamedTuple
from urllib.parse import quote as url_quote
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from xml.parsers import expat
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import unescape as _xml_unescape

from ._archive import EpubArchive, read_archive_text
from ._archive import norm_path as _norm_path
from ._package_xml import (
    _ARCHIVE_TEXT_ERRORS,
    _DC_IDENTIFIER_TAG_RE,
    _DC_XML,
    _EPUB_TYPE,
    _HREF_ATTR_RE,
    _IDREF_ATTR_RE,
    _ITEM_TAG_RE,
    _OPF_XML,
    _ROOTFILE_TAG_RE,
    _SPINE_ITEM_RE,
    _XHTML_XML,
    _XML_BASE,
    _XML_ID,
    _XML_ID_RE,
    _package_ids,
    _parse_static_xml,
    _plan_renames,
    _quoted_attrs,
    _read_static_xhtml,
    _structural_package,
    _uid_text_eq,
)
from ._references import (
    _URL_SCHEME_RE,
    _XML_ATTR_ENTITIES,
    _decode_numeric_refs,
    _has_remote_css_url,
    _local_archive_path,
    _norm_fragment,
    _resolve_href,
)
from .transforms import (
    _START_TAG_OR_PI_RE,
    _START_TAG_RE,
    _attr_escape,
    _is_invalid_ncname,
    _iter_content_markup,
    _mask_protected,
    outside_protected_map,
    strip_attrs_in_start_tags,
    walk_attrs,
)

CONTENT_SUFFIXES = (".xhtml", ".html", ".htm", ".xml")


# Attribute regexes accept either quote style: a single-quoting toolchain would
# otherwise make the NCX-001 sync and OPF location silently no-op. The ([\"']) group
# plus the tempered (?:(?!\1).)* body match a value up to its own quote character.
# The optional prefix matches fix_manifest_ids up with the id-bearing tag the
# same way _ITEM_TAG_RE matches it for the other readers: a prefixed
# <opf:item id="..."> whose id needs the repair must be seen, or its spine
# idref (which _IDREF_ATTR_RE does read) would be renamed against a
# standing id (issue #20's prefix blindness, in fix_manifest_ids' own lane).
_ITEM_ID_RE = re.compile(
    r"(<(?:[\w.-]+:)?item\b[^>]*?\b(?<![\w:.-])id=)([\"'])((?:(?!\2).)+)(\2)",
    re.IGNORECASE,
)


class _ContainerRootfile(NamedTuple):
    path: str
    media_type: str | None
    quote: str
    start: int
    end: int


def fix_manifest_ids(opf_text: str) -> tuple[str, int]:
    """Rename manifest item ids that are not valid XML names (e.g. start with a digit)
    and update every reference to them: spine idref, spine toc, item fallback and
    media-overlay, and the EPUB 2 cover meta. Returns (text, count).

    Calibre-converted books often carry manifest ids copied from random filenames that
    start with a digit; epubcheck rejects them. The href/filenames are untouched.
    """
    rename = _plan_renames(
        {m.group(3) for m in _ITEM_ID_RE.finditer(_mask_protected(opf_text))}
    )
    if not rename:
        return opf_text, 0

    def repl_attr(m: re.Match) -> str:
        # group 1 is the name= prefix (and for items the tag head), group 2 the
        # opening quote, group 3 the value, group 4 the closing quote; the
        # quote characters are carried through untouched.
        return m.group(1) + m.group(2) + rename.get(m.group(3), m.group(3)) + m.group(4)

    def rewrite(segment: str) -> tuple[str, int]:
        out = _ITEM_ID_RE.sub(repl_attr, segment)
        out = _IDREF_ATTR_RE.sub(repl_attr, out)
        # Every attribute matcher below carries the #30 lookbehind (v1.2.1,
        # issue #34): `\b` fires right after a hyphen, so `data-fallback=` /
        # `data-media-overlay=` / `data-toc=` / `data-name=` / `data-content=`
        # read as the manifest edge attribute and a rename plan collision would
        # rewrite arbitrary data. Unprefixed-only is the `_IDREF_ATTR_RE`
        # precedent: OPF edge attributes are never namespaced.
        out = re.sub(
            r"(\b(?<![\w:.-])fallback=)([\"'])((?:(?!\2).)+)(\2)",
            repl_attr,
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            r"(\b(?<![\w:.-])media-overlay=)([\"'])((?:(?!\2).)+)(\2)",
            repl_attr,
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            r"(<spine\b[^>]*?\b(?<![\w:.-])toc=)([\"'])((?:(?!\2).)+)(\2)",
            repl_attr,
            out,
            flags=re.IGNORECASE,
        )
        # The EPUB 2 cover convention points at a manifest id; Calibre and most readers
        # find the cover through it, so a renamed cover item must be re-pointed.
        out = re.sub(
            r"(<meta\b[^>]*\b(?<![\w:.-])name=[\"']cover[\"'][^>]*\b(?<![\w:.-])content=)"
            r"([\"'])((?:(?!\2).)+)(\2)",
            repl_attr,
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            r"(<meta\b[^>]*\b(?<![\w:.-])content=)([\"'])((?:(?!\2).)+)"
            r"(\2[^>]*\b(?<![\w:.-])name=[\"']cover[\"'])",
            repl_attr,
            out,
            flags=re.IGNORECASE,
        )
        return out, 0

    out, _ = outside_protected_map(opf_text, rewrite)
    return out, len(rename)


_SPINE_PAGE_MAP_RE = re.compile(r"(<spine\b[^>]*?)\s+page-map=(?:\"[^\"]*\"|'[^']*')")


# --fix-opf-scheme: `opf:scheme` is EPUB 2 vocabulary on the dc:identifier;
# under the EPUB 3 rules epubcheck rejects it (RSC-005, attribute not
# allowed here), typically after `calibredb embed_metadata` rewrote the
# package (issue #45). The attribute is scoped to dc:identifier start tags:
# nothing else may carry it, and display text quoting it is untouched.
_OPF_SCHEME_ATTR_RE = re.compile(
    r"""\s+(?:[\w.-]+:)?opf:scheme\s*=\s*(["'])(?:(?!\1).)*\1"""
)


def fix_opf_scheme(opf_text: str) -> tuple[str, int]:
    """Drop `opf:scheme` from every `<dc:identifier>` start tag. The
    identifier keeps its `id`; the scheme value is metadata a converter
    wrote in, not content. Callers gate on the package version: on EPUB 2
    the attribute is legal and nothing is licensed for removal."""

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            tag, n = _OPF_SCHEME_ATTR_RE.subn("", m.group(0))
            count += n
            return tag

        return _DC_IDENTIFIER_TAG_RE.sub(repl, part), count

    return outside_protected_map(opf_text, fix)


def strip_page_map(opf_text: str) -> tuple[str, int]:
    """Remove the non-standard ``page-map`` attribute from ``<spine>``.

    Older conversion pipelines (HarperCollins / Anna's Archive output) stamp
    ``<spine ... page-map="page-map">``; the attribute is not part of the OPF
    schema and epubcheck rejects the package over it. The page-map file itself
    (if any) is left alone — this only drops the dangling reference.
    """
    return outside_protected_map(
        opf_text, lambda part: _SPINE_PAGE_MAP_RE.subn(r"\1", part)
    )


def _root_markup(text: str, name: str) -> re.Match[str] | None:
    for tag, _, _ in _iter_content_markup(text):
        if tag["name"] is not None:
            local = tag["name"].rsplit(":", 1)[-1].lower()
            return tag if not tag["close"] and local == name else None
    return None


def _root_version_attrs(root: re.Match[str]):
    return [
        (quote, value, start, end)
        for name, quote, value, _, _, start, end in walk_attrs(
            root[0], root.end("name") - root.start()
        )
        if name.lower() == "version"
    ]


def fix_package_version(opf_text: str) -> tuple[str, int]:
    """Normalize known OPF version aliases without guessing a missing version."""
    root = _root_markup(opf_text, "package")
    if root is None:
        return opf_text, 0
    versions = _root_version_attrs(root)
    if len(versions) != 1:
        return opf_text, 0
    quote, value, start, end = versions[0]
    version = {"1.0": "2.0", "2.0.1": "2.0", "3.1": "3.0"}.get(value)
    if not quote or version is None:
        return opf_text, 0
    return opf_text[: root.start() + start] + version + opf_text[
        root.start() + end :
    ], 1


def fix_container_version(text: str) -> tuple[str, int]:
    """Update only the OCF container's missing or mistaken version."""
    root = _root_markup(text, "container")
    if root is None:
        return text, 0
    versions = _root_version_attrs(root)
    if not versions:
        offset = root.end("name")
        return text[:offset] + ' version="1.0"' + text[offset:], 1
    if len(versions) == 1:
        quote, value, start, end = versions[0]
        if quote and value == "2.0":
            return text[: root.start() + start] + "1.0" + text[root.start() + end :], 1
    return text, 0


def dedupe_guides(opf_text: str) -> tuple[str, int]:
    """Keep the original guide when all direct EPUB 2 guide blocks match."""
    if package_version(opf_text) != 2:
        return opf_text, 0
    root = _root_markup(opf_text, "package")
    if root is None:
        return opf_text, 0
    guide = root["name"][: -len("package")] + "guide"
    stack: list[re.Match[str]] = []
    spans: list[tuple[int, int]] = []
    for tag, end, _ in _iter_content_markup(opf_text):
        name = tag["name"]
        if name is None:
            continue
        if not stack and tag.start() != root.start():
            return opf_text, 0
        if tag["close"]:
            if not stack or stack[-1]["name"] != name:
                return opf_text, 0
            if len(stack) == 2 and name == guide:
                spans.append((stack[-1].start(), end))
            stack.pop()
        elif tag[0].endswith("/>") or end > tag.end():
            if len(stack) == 1 and name == guide:
                spans.append((tag.start(), end))
        else:
            stack.append(tag)
    if stack or len(spans) < 2:
        return opf_text, 0
    start, end = spans[0]
    first = opf_text[start:end]
    if any(opf_text[start:end] != first for start, end in spans[1:]):
        return opf_text, 0
    pieces = []
    cursor = 0
    for start, end in spans[1:]:
        pieces.append(opf_text[cursor:start])
        cursor = end
    pieces.append(opf_text[cursor:])
    return "".join(pieces), len(spans) - 1


# --prune-invalid-guide-refs: the OPF-032 lane (the 2026-11-03 triage, 125
# books; one producer fingerprint dominates: the Random House `msr` guide
# block pointing cover/thumbimage references at JPEGs). A guide reference
# is valid only when its target resolves to a manifest item of OPS content
# doc type; anything else epubcheck answers OPF-032. The guide is furniture
# (never rendered content), so removal is content-neutral.
_CONTENT_MEDIA_TYPES = frozenset(
    {
        "application/xhtml+xml",
        "text/html",
        "application/x-dtbook+xml",
    }
)


_GUIDE_REF_ELEMENT_RE = re.compile(
    r"<reference(?=[\s/>])(?:\"[^\"]*\"|'[^']*'|[^>\"'])*+>"
    r"(?:(?<=/>)|(?:(?!<reference[\s/>]).)*?</reference>)",
    re.IGNORECASE | re.DOTALL,
)


def _manifest_media_type_map(opf_text: str, opf_dir: str) -> dict[str, str]:
    """resolved archive path -> declared media type, for the guide prune."""
    out: dict[str, str] = {}
    for m in _ITEM_TAG_RE.finditer(_mask_protected(opf_text)):
        tag = m.group(0)
        hm = _HREF_ATTR_RE.search(tag)
        if not hm:
            continue
        resolved = _resolve_href(opf_dir, hm.group(2))
        if resolved is None:
            continue
        tm = re.search(
            r"""\bmedia-type\s*=\s*(["'])((?:(?!\1).)*)\1""", tag, re.IGNORECASE
        )
        if tm is not None:
            out[resolved] = tm.group(2)
    return out


def prune_dead_spine_items(
    opf_text: str, dead_ids: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Drop manifest items whose ids are in `dead_ids` (content items whose
    files the archive never carried) and the spine itemrefs that name them
    -- the shell repair's manifest half, gated upstream on the >= 50%
    signature. Document order survives: everything not dropped passes
    through byte-identical, and the `spine toc` attribute is untouched.
    Returns the number of ITEMS dropped (the itemrefs follow silently)."""

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def drop_item(m: re.Match) -> str:
            nonlocal count
            im = _XML_ID_RE.search(m.group(0))
            if im and im.group(3) in dead_ids:
                count += 1
                return ""
            return m.group(0)

        out = _ITEM_TAG_RE.sub(drop_item, part)

        def drop_ref(m: re.Match) -> str:
            rm = _IDREF_ATTR_RE.search(m.group(0))
            if rm and rm.group(3) in dead_ids:
                return ""
            return m.group(0)

        out = _SPINE_ITEM_RE.sub(drop_ref, out)
        return out, count

    return outside_protected_map(opf_text, fix)


def prune_invalid_guide_refs(opf_text: str, opf_dir: str) -> tuple[str, int]:
    """Remove guide ``<reference>`` elements whose target is declared but is
    not an OPS content document (OPF-032).

    The predicate is deliberate: a reference to an UNDECLARED file is
    OPF-031, declare-missing's lane; an external scheme is nobody's guide.
    Both element shapes are removed -- self-closed and the paired
    `<reference>...</reference>` (the census never saw a paired one, but
    the guide is furniture either way; the lazy paired span's
    bridge-into-the-next-reference risk is bounded by references being
    siblings in one small block). Nothing else about the guide is
    rewritten.
    """
    media_types = _manifest_media_type_map(opf_text, opf_dir)

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            tag = m.group(0)
            hm = _HREF_ATTR_RE.search(tag)
            if hm is None:
                return tag
            resolved = _resolve_href(opf_dir, hm.group(2))
            if resolved is None:
                return tag
            declared_type = media_types.get(resolved)
            if declared_type is None or declared_type in _CONTENT_MEDIA_TYPES:
                return tag
            count += 1
            return ""

        return _GUIDE_REF_ELEMENT_RE.sub(repl, part), count

    out, count = outside_protected_map(opf_text, fix)
    return (_drop_empty_guide(out) if count else out), count


_GUIDE_ELEMENT_RE = re.compile(
    r"<((?:[\w.-]+:)?guide)(?:\s(?:\"[^\"]*\"|'[^']*'|[^>\"'/])*+)?>(\s*)</\1\s*>"
)


# One whole reference, self-closed or paired; a guide reference holds no markup.
_GUIDE_REF_WHOLE_RE = re.compile(
    r"\s*<((?:[\w.-]+:)?reference)(?=[\s/>])(?:\"[^\"]*\"|'[^']*'|[^>\"'])*+>"
    r"(?:(?<=/>)|\s*</\1\s*>)"
)


def _drop_empty_guide(opf_text: str) -> str:
    """Remove a guide that lost its last reference; an empty one is RSC-005.
    A comment inside it is kept."""
    view = _mask_protected(opf_text)
    for m in reversed(list(_GUIDE_ELEMENT_RE.finditer(view))):
        inner = opf_text[m.start(2) : m.end(2)].strip()
        opf_text = opf_text[: m.start()] + inner + opf_text[m.end() :]
    return opf_text


def prune_missing_guide_refs(
    opf_text: str, opf_dir: str, present: frozenset[str]
) -> tuple[str, int]:
    """Remove guide references to a file the book does not have (OPF-031 with
    RSC-007, issue #269).

    The target must be absent from both the manifest and the archive. A file
    that is present but undeclared belongs to declare-missing. A reference
    stays when a file with the same name sits elsewhere in the book, because
    a person can point it there.
    """
    declared = _manifest_media_type_map(opf_text, opf_dir)
    names = {posixpath.basename(path).casefold() for path in present}

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            hm = _HREF_ATTR_RE.search(m[0])
            path = _resolve_href(opf_dir, hm[2]) if hm else None
            if (
                path is None
                or path in declared
                or path in present
                or posixpath.basename(path).casefold() in names
            ):
                return m[0]
            count += 1
            return ""

        return _GUIDE_REF_WHOLE_RE.sub(repl, part), count

    out, count = outside_protected_map(opf_text, fix)
    return (_drop_empty_guide(out) if count else out), count


# --fix-item-properties: the OPF-014 lane (the 2026-11-03 triage, 74 books).
# https://mimesniff.spec.whatwg.org/#javascript-mime-type
_SCRIPT_TYPES = frozenset(
    {
        "",
        "module",
        "importmap",
        "speculationrules",
        "application/ecmascript",
        "application/javascript",
        "application/x-ecmascript",
        "application/x-javascript",
        "text/ecmascript",
        "text/javascript",
        "text/javascript1.0",
        "text/javascript1.1",
        "text/javascript1.2",
        "text/javascript1.3",
        "text/javascript1.4",
        "text/javascript1.5",
        "text/jscript",
        "text/livescript",
        "text/x-ecmascript",
        "text/x-javascript",
    }
)


# HTML GlobalEventHandlers and WindowEventHandlers, plus SVG animation
# event attributes. Match actual attribute names, never arbitrary on* text.
# https://html.spec.whatwg.org/multipage/webappapis.html#globaleventhandlers
# https://www.w3.org/TR/SVG2/interact.html#SVGEvents
_SCRIPT_EVENT_ATTRIBUTES = frozenset(
    "onabort onafterprint onanimationcancel onanimationend onanimationiteration onanimationstart "
    "onauxclick onbeforeinput onbeforematch onbeforeprint onbeforetoggle onbeforeunload "
    "onbegin onblur oncancel oncanplay oncanplaythrough onchange onclick onclose oncommand "
    "oncontextlost oncontextmenu oncontextrestored oncopy oncuechange oncut ondblclick "
    "ondrag ondragend ondragenter ondragexit ondragleave ondragover ondragstart ondrop "
    "ondurationchange onemptied onend onended onerror onfocus onformdata ongotpointercapture "
    "onhashchange oninput oninvalid onkeydown onkeypress onkeyup onlanguagechange onload "
    "onloadeddata onloadedmetadata onloadstart onlostpointercapture onmessage onmessageerror "
    "onmousedown onmouseenter onmouseleave onmousemove onmouseout onmouseover onmouseup "
    "onoffline ononline onpagehide onpagereveal onpageshow onpageswap onpaste onpause onplay "
    "onplaying onpointercancel onpointerdown onpointerenter onpointerleave onpointermove "
    "onpointerout onpointerover onpointerrawupdate onpointerup onpopstate onprogress "
    "onratechange onrejectionhandled onrepeat onreset onresize onscroll onscrollend "
    "onsecuritypolicyviolation onseeked onseeking onselect onselectionchange onselectstart "
    "onshow onslotchange onstalled onstorage onsubmit onsuspend ontimeupdate ontoggle "
    "ontouchcancel ontouchend ontouchmove ontouchstart ontransitioncancel ontransitionend "
    "ontransitionrun ontransitionstart onunhandledrejection onunload onvolumechange onwaiting "
    "onwheel".split()
)


_SVG_NS_URI = "http://www.w3.org/2000/svg"


_EMBEDDED_ITEM_PROPERTIES = {"svg": "svg", "math": "mathml", "switch": "switch"}


_REMOTE_SCHEMES = ("http://", "https://")


_ITEM_PROPERTIES_RE = re.compile(
    r"""((?:^|\s)properties\s*=\s*)(["'])((?:(?!\2).)*)(\2)""", re.IGNORECASE
)


def _content_item_properties(text: str) -> frozenset[str]:
    found: set[str] = set()
    for tag, _, body in _iter_content_markup(text):
        if not tag["name"] or tag["close"]:
            continue
        name = tag["name"].lower().rsplit(":", 1)[-1]
        if name in _EMBEDDED_ITEM_PROPERTIES:
            found.add(_EMBEDDED_ITEM_PROPERTIES[name])
        attrs = {
            key.lower(): unescape(value)
            for key, quote, value, *_ in walk_attrs(tag[0], 1)
            if quote
        }
        script = name == "script"
        scripted = script and attrs.get("type", "").strip().lower() in _SCRIPT_TYPES
        if name == "form" or scripted or _SCRIPT_EVENT_ATTRIBUTES & attrs.keys():
            found.add("scripted")
        if "remote-resources" in found:
            continue
        if (
            (
                (not script or scripted)
                and attrs.get("src", "").strip().lower().startswith(_REMOTE_SCHEMES)
            )
            or (
                name == "link"
                and attrs.get("href", "").strip().lower().startswith(_REMOTE_SCHEMES)
            )
            or _has_remote_css_url(attrs.get("style", ""))
            or (name == "style" and _has_remote_css_url(body))
        ):
            found.add("remote-resources")
    return frozenset(found)


def collect_item_properties(
    zin: zipfile.ZipFile, svg_paths: frozenset[str] = frozenset()
) -> dict[str, frozenset[str]]:
    """Collect UTF-8 XHTML properties and scripting in declared standalone SVG."""
    props: dict[str, frozenset[str]] = {}
    for item in zin.infolist():
        standalone = _norm_path(item.filename) in svg_paths
        if not standalone and not item.filename.lower().endswith(CONTENT_SUFFIXES):
            continue
        try:
            text = read_archive_text(zin, item)
        except _ARCHIVE_TEXT_ERRORS:
            continue
        found = _content_item_properties(text)
        if standalone:
            root = _root_markup(text, "svg")
            if root is None:
                continue
            prefix, sep, _ = root["name"].rpartition(":")
            if (
                _quoted_attrs(root[0]).get(f"xmlns:{prefix}" if sep else "xmlns")
                != _SVG_NS_URI
            ):
                continue
            found &= {"scripted"}
        if found:
            props[_norm_path(item.filename)] = found
    return props


def _provably_inert_document(text: str, root_name: str) -> bool:
    # The standard HTML doctype is inert; never expand a custom internal subset.
    markup = re.sub(r"<!DOCTYPE\s+html\s*>", "", text, count=1, flags=re.IGNORECASE)
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", markup, re.IGNORECASE):
        return False
    try:
        root = ET.fromstring(markup)
    except (ET.ParseError, ValueError):
        return False
    namespace = _SVG_NS_URI if root_name == "svg" else "http://www.w3.org/1999/xhtml"
    if root.tag != f"{{{namespace}}}{root_name}":
        return False
    for node in root.iter():
        local = node.tag.rsplit("}", 1)[-1].lower()
        attrs = {name.lower(): value for name, value in node.attrib.items()}
        if (
            local in {"form", "iframe", "frame", "object", "embed"}
            or _SCRIPT_EVENT_ATTRIBUTES & attrs.keys()
        ):
            return False
        if any(
            re.sub(r"[\x00-\x20]", "", value).lower().startswith("javascript:")
            for key, value in attrs.items()
            if key.rsplit("}", 1)[-1] in {"href", "src", "action"}
        ):
            return False
        if local == "script" and (
            attrs.get("type", "").strip().lower()
            not in {"application/json", "application/ld+json"}
            or any(key.rsplit("}", 1)[-1] in {"href", "src"} for key in attrs)
        ):
            return False
    return True


def prune_stale_scripted(
    text: str,
    directory: str,
    zin: EpubArchive,
    overrides: dict[str, str] | None = None,
    *,
    overrides_only: bool = False,
) -> tuple[str, int]:
    """Remove only a stale scripted token backed by a readable, inert document.

    `overrides` holds documents this run has already changed. With
    `overrides_only`, no other document's token is considered.
    """
    root = _structural_package(text)
    if root is None or any(_XML_BASE in node.attrib for node in root.iter()):
        return text, 0
    manifests = root.findall(f"./{_OPF_XML}manifest")
    if len(manifests) != 1:
        return text, 0
    ids = _package_ids(root)
    types = {"application/xhtml+xml": "html", "image/svg+xml": "svg"}
    stale = set()
    paths = Counter(_norm_path(name) for name in zin.namelist())
    for item in manifests[0].findall(f"./{_OPF_XML}item"):
        key = item.get("id", "")
        properties = item.get("properties", "").split()
        root_name = types.get(item.get("media-type", "").lower())
        if ids[key] != 1 or "scripted" not in properties or root_name is None:
            continue
        # The parser has already decoded the XML attribute. Convert it back
        # before passing it through the shared lexical href resolver.
        target = _resolve_href(directory, item.get("href", "").replace("&", "&amp;"))
        if overrides is not None and target in overrides:
            resource = overrides[target]
        elif overrides_only:
            continue
        else:
            member = zin.raw_names.get(target or "")
            if member is None or paths[target] != 1:
                continue
            try:
                resource = zin.read_text(member)
            except _ARCHIVE_TEXT_ERRORS:
                continue
        if _provably_inert_document(resource, root_name):
            stale.add(key)

    count = 0

    def rewrite(tag: re.Match[str]) -> str:
        nonlocal count
        if _quoted_attrs(tag[0]).get("id") not in stale:
            return tag[0]
        for attr in walk_attrs(tag[0], 1):
            name, _, value, start, end, value_start, value_end = attr
            if name != "properties":
                continue
            tokens = value.split()
            if "scripted" not in tokens:
                return tag[0]
            kept = " ".join(token for token in tokens if token != "scripted")
            count += 1
            if kept:
                return tag[0][:value_start] + kept + tag[0][value_end:]
            return tag[0][:start] + tag[0][end:]
        return tag[0]

    out, _ = outside_protected_map(
        text, lambda part: (_ITEM_TAG_RE.sub(rewrite, part), 0)
    )
    return out, count


def fix_manifest_item_properties(
    opf_text: str, opf_dir: str, props_map: dict[str, frozenset[str]]
) -> tuple[str, int]:
    """Merge the census tokens into the owning manifest items' `properties`
    attributes (EPUB3 packages only; the caller gates). Tokens merge sorted
    and deduplicated, so `nav` + `scripted` reads `nav scripted`; an item
    already carrying every token is untouched, and a doc with no manifest
    item stays untouched (declaring an undeclared file is declare-missing's
    lane). Returns (text, items-changed)."""
    if not props_map:
        return opf_text, 0

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            tag = m.group(0)
            hm = _HREF_ATTR_RE.search(tag)
            if hm is None:
                return tag
            resolved = _resolve_href(opf_dir, hm.group(2))
            if resolved is None:
                return tag
            needed = props_map.get(resolved)
            if not needed:
                return tag
            pm = _ITEM_PROPERTIES_RE.search(tag)
            if pm is None:
                merged = " ".join(sorted(needed))
                count += 1
                head = tag[: tag.rindex(">")]
                if head.endswith("/"):
                    # self-closed: the solidus must sit immediately before `>`
                    # (an attribute after it violates EmptyElemTag and the
                    # candidate dies as a fatal of our own making)
                    return head[:-1] + f' properties="{merged}"' + "/>"
                return head + f' properties="{merged}"' + ">"
            existing = set(pm.group(3).split())
            if existing >= needed:
                return tag
            merged = " ".join(sorted(existing | needed))
            count += 1
            return tag[: pm.start(3)] + merged + tag[pm.end(3) :]

        return _ITEM_TAG_RE.sub(repl, part), count

    return outside_protected_map(opf_text, fix)


# The fixed EPUB3-semantics set (issue #11): `role` and `aria-hidden` join
# the original three. Deliberately NOT here: `hidden` (stripping it would
# REVEAL content the author hid, a rendering change) and `epub:prefix`
# (it binds the prefixes the kept epub:type values use). The 2026-10-25
# population census found every role/aria-hidden carrier on version="2.0"
# packages with DPUB-ARIA doc-* roles and aria-hidden="true" only — no
# visual default either way, the same inert class as aria-label.
_EPUB3_ATTR_RE = re.compile(
    r"\s+(?:page-progression-direction|epub:type|aria-label|role|aria-hidden|"
    r"aria-labelledby|aria-describedby)"
    r'=(?:"[^"]*"|\'[^\']*\')'
)


# Attribute-scoped removers for the reference edges that point at manifest
# ids (quote-aware, whitespace-anchored so data-* names stay out). The EPUB2
# cover meta is removed whole: its only payload IS the id reference.
_EDGE_ATTRS = frozenset({"toc", "media-overlay", "fallback"})


_OPF_EDGE_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?(?:spine|item|itemref)(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""",
    re.IGNORECASE,
)


_META_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?meta(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)


_GUIDE_REF_RE = re.compile(
    r"""<(?:[\w.-]+:)?reference\b(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""", re.IGNORECASE
)


_COVER_IMAGE_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?(?:img|image)(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""",
    re.IGNORECASE,
)


def _page_images(markup: str, page: str) -> set[str]:
    """The archive members that one page shows as images."""
    images = set()
    for tag in _COVER_IMAGE_TAG_RE.finditer(_mask_protected(markup)):
        for name, value in _quoted_attrs(tag[0]).items():
            if name.lower() in {"src", "href", "xlink:href"} and (
                target := _resolve_href(posixpath.dirname(page), value)
            ):
                images.add(target)
    return images


def fix_cover_meta(
    opf_text: str,
    opf_dir: str,
    read_page: Callable[[str], str | None] = lambda _page: None,
) -> tuple[str, dict[str, int]]:
    """Repair the EPUB2 cover-meta wiring (the cover-wiring ruling's
    deterministic half; hybrid scope, 2026-09-12).

    A ``<meta name="cover" content="X">`` whose ``X`` names no manifest id
    is dangling. It is re-pointed at the one image item that the producer's
    own statements name: ``X`` read as an href, then the guide's ``<reference
    type="cover" href="Y">``. When either names a page instead, the single
    image that page shows is used (``read_page`` returns its markup); the page
    itself is never the cover image (issue #331). A statement that names a
    declared file without settling on one image leaves the meta alone. When
    nothing names a declared file, the dead meta is removed: a dangling
    declaration is worse than none, and fabricating an item would be content
    creation.

    A meta whose id names a page in the manifest moves to the single image that
    page shows, and otherwise stays. Any other id in the manifest is never
    touched here - even when the item's file is absent, where the prune +
    edge-completion pair owns the verdict. Returns (text, counts) with cover_meta_repointed and
    cover_meta_removed.
    """
    counts: Counter[str] = Counter()
    markup = _mask_protected(opf_text)
    guide_target = None
    for guide in _GUIDE_REF_RE.finditer(markup):
        attrs = _quoted_attrs(guide[0])
        if attrs.get("type", "").lower() == "cover" and attrs.get("href"):
            guide_target = _resolve_href(opf_dir, attrs["href"])
            break
    # The page each id names, or None for an image, another type, or a shared id.
    pages: dict[str, str | None] = {}
    images: dict[str, list[str]] = {}
    declared: set[str] = set()
    for item in _ITEM_TAG_RE.finditer(markup):
        attrs = _quoted_attrs(item[0])
        if item_id := _decode_numeric_refs(
            _xml_unescape(attrs.get("id", ""), _XML_ATTR_ENTITIES)
        ):
            media_type = attrs.get("media-type", "").strip().lower()
            target = _resolve_href(opf_dir, attrs.get("href", ""))
            is_page = media_type in {"application/xhtml+xml", "text/html"}
            pages[item_id] = target if is_page and item_id not in pages else None
            if target:
                declared.add(target)
                if media_type.startswith("image/"):
                    images.setdefault(target, []).append(item_id)

    def image_at(target: str) -> str | None:
        """The one image item that a file is, or that a page shows."""
        shown = {target}
        if target not in images:
            shown = _page_images(read_page(target) or "", target)
        ids = images.get(shown.pop(), []) if len(shown) == 1 else []
        return ids[0] if len(ids) == 1 else None

    def cover_item(content: str) -> tuple[str | None, bool]:
        """The image item id, and whether any statement names a declared file."""
        targets = [
            target
            for target in (_resolve_href(opf_dir, content), guide_target)
            if target in declared
        ]
        found = next(filter(None, map(image_at, targets)), None)
        return found, bool(targets)

    def repl(m: re.Match) -> str:
        tag = m[0]
        pairs = [
            attr
            for attr in walk_attrs(tag, 1)
            if attr[0].lower() in {"name", "content"}
        ]
        if len(pairs) != 2:
            return tag
        attrs = {attr[0].lower(): attr for attr in pairs}
        if "name" not in attrs or "content" not in attrs:
            return tag
        _, name_quote, name, name_start, name_end, _, _ = attrs["name"]
        _, quote, content, start, end, value_start, value_end = attrs["content"]
        if not name_quote or not quote or name.lower() != "cover":
            return tag
        content_attr = tag[start:end]
        declared_id = _decode_numeric_refs(_xml_unescape(content, _XML_ATTR_ENTITIES))
        if declared_id in pages:
            page = pages[declared_id]
            item_id, named = image_at(page) if page else None, True
        else:
            item_id, named = cover_item(content)
        if item_id is not None:
            counts["cover_meta_repointed"] += 1
            escaped_id = _xml_escape(
                item_id, {quote: "&quot;" if quote == '"' else "&apos;"}
            )
            content_attr = tag[start:value_start] + escaped_id + tag[value_end:end]
        elif not named:
            counts["cover_meta_removed"] += 1
            return ""
        if name_start < start:
            return tag[:start] + content_attr + tag[end:]

        # Nook expects name before content. Swap the real attributes in
        # place so whitespace and unrelated attributes survive byte for byte.
        counts["cover_nook_reordered"] += 1
        return (
            tag[:start]
            + tag[name_start:name_end]
            + tag[end:name_start]
            + content_attr
            + tag[name_end:]
        )

    out, _ = outside_protected_map(
        opf_text, lambda text: (_META_TAG_RE.sub(repl, text), 0)
    )
    return out, dict(counts)


_SPINE_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?spine(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)


_SPINE_BOUNDARY_RE = re.compile(
    rf"{_SPINE_TAG_RE.pattern}|</(?:[\w.-]+:)?spine\s*>", re.IGNORECASE
)


_ITEMREF_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?itemref(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)


_PACKAGE_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?package(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)


_EMPTY_IDENTIFIER_CLOSE_RE = re.compile(r"\s*</dc:identifier\s*>", re.IGNORECASE)


_CONTENT_SUFFIX_RE = re.compile(r"""\.(xhtml|html|htm)$""", re.IGNORECASE)


def _add_spine_toc(opf_text: str, spine: re.Match[str], value: str) -> tuple[str, int]:
    """Give the matched spine tag a ``toc`` attribute holding an escaped value."""
    tag = opf_text[spine.start() : spine.end()]
    end = "/>" if tag.endswith("/>") else ">"
    new_tag = tag[: -len(end)].rstrip() + f' toc="{value}"' + end
    return opf_text[: spine.start()] + new_tag + opf_text[spine.end() :], 1


def fix_spine_toc_stale(opf_text: str) -> tuple[str, int]:
    """Repair a missing, empty, dangling, or wrong-type ``<spine toc=...>``
    attribute when the manifest declares exactly one NCX item (issue #297).

    A valid ``toc`` attribute that already references the single
    ``application/x-dtbncx+xml`` manifest item is untouched. Zero or multiple
    NCX items, malformed XML, or multiple spines/manifests refuse cleanly.
    """
    root = _structural_package(opf_text)
    if root is None:
        return opf_text, 0
    manifests = root.findall(f"./{_OPF_XML}manifest")
    spines = root.findall(f"./{_OPF_XML}spine")
    if len(manifests) != 1 or len(spines) != 1:
        return opf_text, 0
    manifest_types: dict[str, str] = {}
    ncx_ids: list[str] = []
    for item in manifests[0].findall(f"./{_OPF_XML}item"):
        item_id = (item.get("id") or "").strip()
        media = (item.get("media-type") or "").strip().lower()
        if item_id:
            manifest_types[item_id] = media
            if media == "application/x-dtbncx+xml":
                ncx_ids.append(item_id)
    if len(ncx_ids) != 1:
        return opf_text, 0
    target_id = ncx_ids[0]
    markup = _mask_protected(opf_text)
    spine = _SPINE_TAG_RE.search(markup)
    if spine is None:
        return opf_text, 0
    tag = opf_text[spine.start() : spine.end()]
    toc_attr = next(
        (
            (quote, value, start, end)
            for name, quote, value, _, _, start, end in walk_attrs(tag, 1)
            if name.lower() == "toc"
        ),
        None,
    )
    if toc_attr is None:
        return _add_spine_toc(opf_text, spine, _attr_escape(target_id, '"'))
    quote, value, val_start, val_end = toc_attr
    if not quote:
        return opf_text, 0
    decoded = _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
    if manifest_types.get(decoded) == "application/x-dtbncx+xml":
        return opf_text, 0
    escaped = _attr_escape(target_id, quote)
    new_tag = tag[:val_start] + escaped + tag[val_end:]
    return opf_text[: spine.start()] + new_tag + opf_text[spine.end() :], 1


def prune_empty_guide(opf_text: str) -> tuple[str, int]:
    """Remove strictly empty ``<guide>`` containers from an OPF package (issue #303).

    Refuses any ``<guide>`` that carries child elements, visible text, an
    ``id``/``xml:id`` attribute, or XML comments/CDATA.
    """
    if "guide" not in opf_text.lower():
        return opf_text, 0
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", opf_text, re.IGNORECASE):
        return opf_text, 0
    raw = opf_text.encode("utf-8")
    parser = expat.ParserCreate(namespace_separator="\x1f")
    parser.namespace_prefixes = True
    stack: list[dict] = []
    guides: list[dict] = []

    def start(name: str, attrs: dict[str, str]) -> None:
        parts = name.split("\x1f")
        uri, local = parts[:2] if len(parts) > 1 else ("", name)
        node = {
            "local": local,
            "uri": uri,
            "attrs": attrs,
            "start": parser.CurrentByteIndex,
            "close": -1,
            "has_child": False,
            "has_text": False,
        }
        if stack:
            stack[-1]["has_child"] = True
        stack.append(node)
        if local == "guide" and uri in ("", "http://www.idpf.org/2007/opf"):
            guides.append(node)

    def end(_name: str) -> None:
        stack.pop()["close"] = parser.CurrentByteIndex

    def data(value: str) -> None:
        if stack and value.strip():
            stack[-1]["has_text"] = True

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    try:
        parser.Parse(raw, True)
    except (expat.ExpatError, ValueError):
        return opf_text, 0

    xml_id_key = "http://www.w3.org/XML/1998/namespace\x1fid"
    edits: list[tuple[int, int]] = []
    for node in guides:
        if node["has_child"] or node["has_text"]:
            continue
        if node["attrs"].get("id") or node["attrs"].get(xml_id_key):
            continue
        open_end = raw.index(b">", node["start"]) + 1
        end_pos = (
            open_end
            if raw[open_end - 2 : open_end] == b"/>"
            else raw.index(b">", node["close"]) + 1
        )
        span = raw[node["start"] : end_pos]
        if b"<!--" in span or b"<![CDATA[" in span:
            continue
        s = node["start"]
        while s > 0 and raw[s - 1 : s] in (b" ", b"\t"):
            s -= 1
        if s > 0 and raw[s - 1 : s] == b"\n":
            s -= 1
            if s > 0 and raw[s - 1 : s] == b"\r":
                s -= 1
        edits.append((s, end_pos))
    if not edits:
        return opf_text, 0
    out = raw
    for s, e in reversed(edits):
        out = out[:s] + out[e:]
    return out.decode("utf-8"), len(edits)


def _discover_unambiguous_ncx_uid(
    zin: EpubArchive, opf_name: str, opf_text: str
) -> str | None:
    """Return the single unambiguous NCX ``dtb:uid`` value for OPF recovery
    (issue #298), or None on any ambiguity, protection descriptor, multiple
    rootfiles, or contradictory metadata."""
    names = zin.namelist()
    if any(
        n.casefold() in ("meta-inf/encryption.xml", "meta-inf/signatures.xml")
        for n in names
    ):
        return None
    if "META-INF/container.xml" in zin.namelist():
        try:
            container = zin.read_text("META-INF/container.xml")
        except _ARCHIVE_TEXT_ERRORS:
            return None
        rootfile_tags = [
            tag[0]
            for tag in _START_TAG_RE.finditer(_mask_protected(container))
            if _ROOTFILE_TAG_RE.match(tag[0]) is not None
        ]
        if len(rootfile_tags) != 1:
            return None
    root = _structural_package(opf_text)
    if root is None:
        return None
    if (
        len(root.findall(f"./{_OPF_XML}metadata")) != 1
        or len(root.findall(f"./{_OPF_XML}manifest")) != 1
        or len(root.findall(f"./{_OPF_XML}spine")) > 1
    ):
        return None
    ncx_items = [
        item
        for item in root.findall(f"./{_OPF_XML}manifest/{_OPF_XML}item")
        if (item.get("media-type") or "").strip().lower() == "application/x-dtbncx+xml"
    ]
    if len(ncx_items) != 1:
        return None
    archive_ncxs = [n for n in names if n.lower().endswith(".ncx")]
    if len(archive_ncxs) > 1:
        return None
    ncx_item = ncx_items[0]
    ncx_id = (ncx_item.get("id") or "").strip()
    ncx_href = (ncx_item.get("href") or "").strip()
    if not ncx_href:
        return None
    spine = root.find(f"./{_OPF_XML}spine")
    if spine is not None:
        spine_toc = (spine.get("toc") or "").strip()
        if spine_toc and ncx_id and spine_toc != ncx_id:
            manifest_ids = {
                item.get("id")
                for item in root.findall(f"./{_OPF_XML}manifest/{_OPF_XML}item")
                if item.get("id")
            }
            if spine_toc in manifest_ids:
                return None
    resolved = _resolve_href(
        posixpath.dirname(opf_name), ncx_href.replace("&", "&amp;")
    )
    if resolved is None:
        return None
    raw_name = zin.raw_names.get(resolved)
    if raw_name is None:
        return None
    try:
        ncx_text = zin.read_text(raw_name)
    except _ARCHIVE_TEXT_ERRORS:
        return None
    ncx_root = _parse_static_xml(ncx_text)
    if ncx_root is None or ncx_root.tag.rpartition("}")[2] != "ncx":
        return None
    heads = [c for c in ncx_root if c.tag.rpartition("}")[2] == "head"]
    if len(heads) != 1:
        return None
    uid_metas = [
        m
        for m in heads[0]
        if m.tag.rpartition("}")[2] == "meta" and m.get("name") == "dtb:uid"
    ]
    if len(uid_metas) != 1:
        return None
    uid = (uid_metas[0].get("content") or "").strip()
    if not uid or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in uid):
        return None
    return uid


def recover_uid_from_ncx(opf_text: str, ncx_uid: str | None) -> tuple[str, int]:
    """Restore a missing or empty package ``dc:identifier`` from an unambiguous
    NCX ``dtb:uid`` value (issue #298).

    Never invents an identifier, never replaces a nonempty ``dc:identifier``,
    and never selects among multiple candidates.
    """
    if not ncx_uid or not ncx_uid.strip():
        return opf_text, 0
    uid_val = ncx_uid.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in uid_val):
        return opf_text, 0
    root = _structural_package(opf_text)
    if root is None:
        return opf_text, 0
    metadatas = root.findall(f"./{_OPF_XML}metadata")
    if len(metadatas) != 1:
        return opf_text, 0
    counts = _package_ids(root)
    if any(c > 1 for c in counts.values()):
        return opf_text, 0
    identifiers = list(metadatas[0].findall(f"./{_DC_XML}identifier"))
    if any(len(el) or "".join(el.itertext()).strip() for el in identifiers):
        return opf_text, 0
    escaped_text = _xml_escape(uid_val)
    declared_uid_id = (root.get("unique-identifier") or "").strip()

    if identifiers:
        # Case B: empty declared target only when unambiguous
        if not declared_uid_id or _is_invalid_ncname(declared_uid_id):
            return opf_text, 0
        matching = [el for el in identifiers if el.get("id") == declared_uid_id]
        if len(matching) != 1 or len(identifiers) != 1:
            return opf_text, 0
        raw = opf_text.encode("utf-8")
        parser = expat.ParserCreate(namespace_separator="\x1f")
        target_span: list[tuple[int, int]] = []
        stack: list[tuple[str, str, int]] = []

        def start(name: str, attrs: dict[str, str]) -> None:
            parts = name.split("\x1f")
            uri, local = parts[:2] if len(parts) > 1 else ("", name)
            stack.append((uri, local, parser.CurrentByteIndex))
            if (
                uri == "http://purl.org/dc/elements/1.1/"
                and local == "identifier"
                and attrs.get("id") == declared_uid_id
            ):
                target_span.append((parser.CurrentByteIndex, -1))

        def end(_name: str) -> None:
            uri, local, s = stack.pop()
            if (
                target_span
                and target_span[-1][0] == s
                and target_span[-1][1] == -1
                and uri == "http://purl.org/dc/elements/1.1/"
                and local == "identifier"
            ):
                target_span[-1] = (s, parser.CurrentByteIndex)

        parser.StartElementHandler = start
        parser.EndElementHandler = end
        try:
            parser.Parse(raw, True)
        except (expat.ExpatError, ValueError):
            return opf_text, 0
        if len(target_span) != 1:
            return opf_text, 0
        s, close_pos = target_span[0]
        open_end = raw.index(b">", s) + 1
        if raw[open_end - 2 : open_end] == b"/>":
            tag_name = re.match(rb"<([\w.:-]+)", raw[s:open_end])[1]
            rebuilt = (
                raw[s : open_end - 2].rstrip()
                + b">"
                + escaped_text.encode("utf-8")
                + b"</"
                + tag_name
                + b">"
            )
            candidate = (raw[:s] + rebuilt + raw[open_end:]).decode("utf-8")
        else:
            candidate = (
                raw[:open_end] + escaped_text.encode("utf-8") + raw[close_pos:]
            ).decode("utf-8")
    else:
        # Case A: zero dc:identifier elements
        if (
            declared_uid_id
            and not _is_invalid_ncname(declared_uid_id)
            and declared_uid_id not in counts
        ):
            target_id = declared_uid_id
            need_pkg_edit = False
        else:
            target_id = "bookid"
            n = 2
            while target_id in counts:
                target_id = f"bookid_{n}"
                n += 1
            need_pkg_edit = True

        opening = _root_markup(opf_text, "package")
        if opening is None:
            return opf_text, 0
        raw = opf_text.encode("utf-8")
        parser = expat.ParserCreate(namespace_separator="\x1f")
        meta_span: list[tuple[int, int]] = []
        stack_m: list[tuple[str, str, int]] = []

        def m_start(name: str, _attrs: dict[str, str]) -> None:
            parts = name.split("\x1f")
            uri, local = parts[:2] if len(parts) > 1 else ("", name)
            stack_m.append((uri, local, parser.CurrentByteIndex))
            if uri == "http://www.idpf.org/2007/opf" and local == "metadata":
                meta_span.append((parser.CurrentByteIndex, -1))

        def m_end(_name: str) -> None:
            uri, local, s = stack_m.pop()
            if (
                meta_span
                and meta_span[-1][0] == s
                and meta_span[-1][1] == -1
                and uri == "http://www.idpf.org/2007/opf"
                and local == "metadata"
            ):
                meta_span[-1] = (s, parser.CurrentByteIndex)

        parser.StartElementHandler = m_start
        parser.EndElementHandler = m_end
        try:
            parser.Parse(raw, True)
        except (expat.ExpatError, ValueError):
            return opf_text, 0
        if len(meta_span) != 1:
            return opf_text, 0
        ms, mclose = meta_span[0]
        mopen_end = raw.index(b">", ms) + 1
        pkg_tag = opening[0]
        meta_tag = raw[ms:mopen_end].decode("utf-8")
        dc_bound = any(
            k == "xmlns:dc" and v == "http://purl.org/dc/elements/1.1/"
            for source in (pkg_tag, meta_tag)
            for k, q, v, *_ in walk_attrs(source, 1)
            if q
        )
        ns_attr = "" if dc_bound else ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
        elem = (
            f'<dc:identifier{ns_attr} id="{target_id}">{escaped_text}</dc:identifier>'
        )
        if raw[mopen_end - 2 : mopen_end] == b"/>":
            tag_name = re.match(rb"<([\w.:-]+)", raw[ms:mopen_end])[1]
            rebuilt_meta = (
                raw[ms : mopen_end - 2].rstrip()
                + b">"
                + elem.encode("utf-8")
                + b"</"
                + tag_name
                + b">"
            )
            candidate_raw = raw[:ms] + rebuilt_meta + raw[mopen_end:]
        else:
            candidate_raw = raw[:mclose] + elem.encode("utf-8") + raw[mclose:]
        candidate = candidate_raw.decode("utf-8")
        if need_pkg_edit:
            pkg_open = _root_markup(candidate, "package")
            if pkg_open is None:
                return opf_text, 0
            token = next(
                (
                    (s, e)
                    for key, q, _, _, _, s, e in walk_attrs(
                        pkg_open[0], pkg_open.end("name") - pkg_open.start()
                    )
                    if key == "unique-identifier" and q
                ),
                None,
            )
            if token is None:
                pos = pkg_open.end("name")
                candidate = (
                    candidate[:pos]
                    + f' unique-identifier="{target_id}"'
                    + candidate[pos:]
                )
            else:
                s, e = (pkg_open.start() + offset for offset in token)
                candidate = candidate[:s] + target_id + candidate[e:]

    if _structural_package(candidate) is None:
        return opf_text, 0
    read_back = opf_unique_id(candidate)
    if read_back is None or not _uid_text_eq(read_back, uid_val):
        return opf_text, 0
    return candidate, 1


_UTC_MODIFIED_RE = re.compile(
    r"^(\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    r"T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)(?:\+00:00|-00:00|\+0000|-0000|z)$"
)


_BCP47_STRICT_RE = re.compile(
    r"^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|\d{3}))?"
    r"(?:-(?:[A-Za-z0-9]{5,8}|\d[A-Za-z0-9]{3}))*$"
)


_REQUIRED_DC_ELEMENTS = frozenset({"title", "language", "identifier"})


_LEGACY_FONT_MIMES = frozenset(
    {
        "application/octet-stream",
        "text/plain",
        "application/x-font-ttf",
        "application/x-font-truetype",
        "application/font-sfnt",
        "application/vnd.ms-opentype",
        "application/x-font-opentype",
        "application/font-woff",
        "application/x-font-woff",
        "application/font-woff2",
        "application/x-font-woff2",
    }
)


_XHTML_MISMATCH_MIMES = frozenset(
    {
        "text/html",
        "application/xml",
        "text/xml",
        "application/octet-stream",
        "text/plain",
    }
)


def fix_opf_metadata(opf_text: str) -> tuple[str, dict[str, int]]:
    """Normalize unambiguous OPF metadata lexemes and remove truly empty
    optional Dublin Core elements (issue #299).

    - Removes empty optional ``dc:*`` elements (never ``dc:title``,
      ``dc:language``, or ``dc:identifier``; never Unicode whitespace such as
      NBSP; never elements carrying an ``id``/``xml:id``, semantic ``opf:*``
      attributes, children, or comments/CDATA).
    - Normalizes equivalent UTC suffixes (``+00:00``, ``-00:00``, ``+0000``,
      ``-0000``, ``z``) to ``Z`` on EPUB 3 ``dcterms:modified`` without
      changing the instant or touching non-zero offsets.
    - Normalizes ``_`` locale separators to ``-`` in ``dc:language`` only when
      the normalized tag matches strict BCP 47 syntax.
    """
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", opf_text, re.IGNORECASE):
        return opf_text, {}
    root = _structural_package(opf_text)
    if root is None:
        return opf_text, {}
    metadatas = root.findall(f"./{_OPF_XML}metadata")
    if len(metadatas) != 1:
        return opf_text, {}
    pkg_major = package_version(opf_text)

    raw = opf_text.encode("utf-8")
    parser = expat.ParserCreate(namespace_separator="\x1f")
    parser.namespace_prefixes = True
    elements: list[dict] = []
    stack: list[dict] = []

    def start(name: str, attrs: dict[str, str]) -> None:
        parts = name.split("\x1f")
        uri, local = parts[:2] if len(parts) > 1 else ("", name)
        node = {
            "uri": uri,
            "local": local,
            "attrs": attrs,
            "start": parser.CurrentByteIndex,
            "close": -1,
            "parent": stack[-1] if stack else None,
            "has_child": False,
            "chunks": [],
        }
        if stack:
            stack[-1]["has_child"] = True
        stack.append(node)
        elements.append(node)

    def end(_name: str) -> None:
        stack.pop()["close"] = parser.CurrentByteIndex

    def data(value: str) -> None:
        if stack:
            stack[-1]["chunks"].append(value)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    try:
        parser.Parse(raw, True)
    except (expat.ExpatError, ValueError):
        return opf_text, {}

    meta_el = next(
        (
            n
            for n in elements
            if n["local"] == "metadata"
            and n["uri"] == "http://www.idpf.org/2007/opf"
            and n["parent"] is elements[0]
        ),
        None,
    )
    if meta_el is None:
        return opf_text, {}

    xml_id_key = "http://www.w3.org/XML/1998/namespace\x1fid"
    edits: list[tuple[int, int, bytes]] = []
    counts: dict[str, int] = {}

    for node in elements:
        if node["parent"] is not meta_el or node["has_child"]:
            continue
        open_end = raw.index(b">", node["start"]) + 1
        self_closed = raw[open_end - 2 : open_end] == b"/>"
        end_pos = open_end if self_closed else raw.index(b">", node["close"]) + 1
        span = raw[node["start"] : end_pos]
        if b"<!--" in span or b"<![CDATA[" in span:
            continue
        text_val = "".join(node["chunks"])

        if (
            node["uri"] == "http://purl.org/dc/elements/1.1/"
            and node["local"] not in _REQUIRED_DC_ELEMENTS
        ):
            # Only ASCII XML whitespace counts as empty; Unicode NBSP stays.
            if text_val.strip(" \t\r\n") != "":
                continue
            has_id = bool(node["attrs"].get("id") or node["attrs"].get(xml_id_key))
            has_opf_attr = any(
                k.startswith("http://www.idpf.org/2007/opf\x1f") for k in node["attrs"]
            )
            if has_id or has_opf_attr:
                continue
            s = node["start"]
            while s > 0 and raw[s - 1 : s] in (b" ", b"\t"):
                s -= 1
            if s > 0 and raw[s - 1 : s] == b"\n":
                s -= 1
                if s > 0 and raw[s - 1 : s] == b"\r":
                    s -= 1
            edits.append((s, end_pos, b""))
            counts["empty_dc_elements_removed"] = (
                counts.get("empty_dc_elements_removed", 0) + 1
            )
        elif (
            pkg_major == 3
            and node["uri"] == "http://www.idpf.org/2007/opf"
            and node["local"] == "meta"
            and node["attrs"].get("property") == "dcterms:modified"
            and not self_closed
        ):
            stripped = text_val.strip(" \t\r\n")
            m = _UTC_MODIFIED_RE.match(stripped)
            if m is not None:
                fixed = m.group(1) + "Z"
                edits.append((open_end, node["close"], fixed.encode("utf-8")))
                counts["opf_modified_utc_normalized"] = (
                    counts.get("opf_modified_utc_normalized", 0) + 1
                )
        elif (
            node["uri"] == "http://purl.org/dc/elements/1.1/"
            and node["local"] == "language"
            and not self_closed
        ):
            stripped = text_val.strip(" \t\r\n")
            if "_" in stripped:
                cand = stripped.replace("_", "-")
                if _BCP47_STRICT_RE.fullmatch(cand):
                    edits.append((open_end, node["close"], cand.encode("utf-8")))
                    counts["opf_language_separators_fixed"] = (
                        counts.get("opf_language_separators_fixed", 0) + 1
                    )

    if not edits:
        return opf_text, {}
    out = raw
    for s, e, rep in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
        out = out[:s] + rep + out[e:]
    candidate = out.decode("utf-8")
    if _structural_package(candidate) is None:
        return opf_text, {}
    return candidate, counts


def _peek_member_n(
    archive: zipfile.ZipFile, name: str, limit: int = 16
) -> bytes | None:
    try:
        with archive.open(name) as entry:
            return entry.read(limit)
    except (KeyError, zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError):
        return None


def normalize_verified_media_types(
    opf_text: str,
    opf_dir: str,
    zin: EpubArchive,
    pkg_major: int | None,
    protected_fonts: frozenset[str],
) -> tuple[str, int]:
    """Normalize OPF manifest ``media-type`` attributes from verified member
    bytes (issue #309).

    Covers:
    - content-proven well-formed XHTML (including extensionless and non-spine
      resources) declared as ``text/html`` or another wrong generic type,
    - conclusive core raster image bytes (PNG, JPEG, GIF) even when the file
      extension is stale, without renaming files,
    - legacy/nonpreferred font media types when magic bytes are conclusive
      and the font is not encrypted/obfuscated.
    Items with a ``fallback`` attribute, external URLs, encrypted/obfuscated
    entries, and malformed HTML are left untouched.
    """
    root = _structural_package(opf_text)
    if root is None or any(_XML_BASE in el.attrib for el in root.iter()):
        return opf_text, 0
    changed = 0

    def _detect_verified(raw_name: str, current_low: str) -> str | None:
        head = _peek_member_n(zin, raw_name, 16)
        if head is None:
            return None
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png" if current_low != "image/png" else None
        if head.startswith(b"\xff\xd8\xff"):
            return "image/jpeg" if current_low != "image/jpeg" else None
        if head.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif" if current_low != "image/gif" else None
        if current_low in _LEGACY_FONT_MIMES:
            if pkg_major == 2 and current_low == "application/vnd.ms-opentype":
                return None
            if head.startswith((b"\x00\x01\x00\x00", b"true")):
                return "font/ttf"
            if head.startswith(b"OTTO"):
                return "font/otf"
            if head.startswith(b"wOFF"):
                return "font/woff"
            if head.startswith(b"wOF2"):
                return "font/woff2"
            return None
        if current_low in _XHTML_MISMATCH_MIMES:
            try:
                info = zin.getinfo(raw_name)
            except KeyError:
                return None
            if info.file_size > 8 * 1024 * 1024:
                return None
            try:
                doc_text = zin.read_text(raw_name)
            except _ARCHIVE_TEXT_ERRORS:
                return None
            parsed = _parse_static_xml(doc_text)
            if parsed is not None and parsed.tag == _XHTML_XML + "html":
                return "application/xhtml+xml"
        return None

    def repl(m: re.Match) -> str:
        nonlocal changed
        tag = m.group(0)
        attrs = {
            name.lower(): (value, start, end)
            for name, quote, value, _, _, start, end in walk_attrs(tag, 1)
            if quote
        }
        if "href" not in attrs or "media-type" not in attrs or "fallback" in attrs:
            return tag
        href = attrs["href"][0]
        decoded_href = _decode_numeric_refs(_xml_unescape(href, _XML_ATTR_ENTITIES))
        if _URL_SCHEME_RE.match(decoded_href):
            return tag
        resolved = _resolve_href(opf_dir, href)
        if resolved is None:
            return tag
        raw_name = zin.raw_names.get(resolved)
        if raw_name is None or raw_name in protected_fonts:
            return tag
        current, start, end = attrs["media-type"]
        verified = _detect_verified(raw_name, current.strip().lower())
        if verified is None or verified == current:
            return tag
        changed += 1
        return tag[:start] + verified + tag[end:]

    def rewrite(segment: str) -> tuple[str, int]:
        before = changed
        return _ITEM_TAG_RE.sub(repl, segment), changed - before

    return outside_protected_map(opf_text, rewrite)


def prune_reserved_manifest_entries(opf_text: str, opf_name: str) -> tuple[str, int]:
    """Remove unreferenced manifest rows pointing to ``mimetype`` or
    ``META-INF/*`` (issue #310). The archive members themselves stay intact."""
    root = _structural_package(opf_text)
    if root is None or any(_XML_BASE in el.attrib for el in root.iter()):
        return opf_text, 0
    manifests = root.findall(f"./{_OPF_XML}manifest")
    if len(manifests) != 1:
        return opf_text, 0
    counts = _package_ids(root)
    if any(c > 1 for c in counts.values()):
        return opf_text, 0

    opf_dir = posixpath.dirname(opf_name)
    referenced_ids: set[str] = set()
    for ref in root.findall(f"./{_OPF_XML}spine/{_OPF_XML}itemref"):
        if val := ref.get("idref"):
            referenced_ids.add(val)
    for spine in root.findall(f"./{_OPF_XML}spine"):
        if val := spine.get("toc"):
            referenced_ids.add(val)
    for item in manifests[0].findall(f"./{_OPF_XML}item"):
        for attr in ("fallback", "media-overlay"):
            if val := item.get(attr):
                referenced_ids.add(val)
    for meta in root.findall(f"./{_OPF_XML}metadata/{_OPF_XML}meta"):
        if (meta.get("name") or "").lower() == "cover" and meta.get("content"):
            referenced_ids.add(meta.get("content", ""))
        refines = (meta.get("refines") or "").strip()
        if refines.startswith("#"):
            referenced_ids.add(refines[1:])
    guide_paths: set[str] = set()
    for ref in root.findall(f"./{_OPF_XML}guide/{_OPF_XML}reference"):
        href = ref.get("href", "")
        if href:
            res = _resolve_href(opf_dir, href.replace("&", "&amp;"))
            if res is not None:
                guide_paths.add(res)

    drop_ids: set[str] = set()
    for item in manifests[0].findall(f"./{_OPF_XML}item"):
        item_id = item.get("id", "")
        href = item.get("href", "")
        if (
            not item_id
            or not href
            or item_id in referenced_ids
            or len(item)
            or item.get("properties")
            or item.get("fallback")
            or item.get("media-overlay")
        ):
            continue
        decoded = _decode_numeric_refs(_xml_unescape(href, _XML_ATTR_ENTITIES))
        if _URL_SCHEME_RE.match(decoded):
            continue
        path_part = decoded.partition("#")[0].partition("?")[0]
        if not path_part:
            continue
        resolved = _norm_path(posixpath.join(opf_dir, path_part))
        low = resolved.casefold()
        if (low == "mimetype" or low.startswith("meta-inf/")) and (
            resolved not in guide_paths
        ):
            drop_ids.add(item_id)

    if not drop_ids:
        return opf_text, 0
    patches: list[tuple[int, int]] = []
    masked = _mask_protected(opf_text)
    for item in _ITEM_TAG_RE.finditer(masked):
        if _quoted_attrs(item[0]).get("id") not in drop_ids:
            continue
        end = item.end()
        if not item[0].endswith("/>"):
            name = re.match(r"<([\w:.-]+)", item[0])[1]
            closing = re.compile(rf"\s*</{re.escape(name)}\s*>").match(masked, end)
            if closing is None:
                continue
            end = closing.end()
        if re.search(r"<!--|<!\[CDATA\[", opf_text[item.start() : end]):
            continue
        patches.append((item.start(), end))
    if not patches:
        return opf_text, 0
    pieces: list[str] = []
    cursor = 0
    for start, end in patches:
        pieces.append(opf_text[cursor:start])
        cursor = end
    pieces.append(opf_text[cursor:])
    return "".join(pieces), len(patches)


def fix_container_rootfile_leading_slash(
    container_text: str, archive_names: set[str]
) -> tuple[str, int]:
    """Strip an erroneous leading ``/`` from a ``<rootfile full-path>`` when
    the relative path uniquely names an existing archive member (issue #310)."""
    if _parse_static_xml(container_text) is None:
        return container_text, 0
    case_counts = Counter(n.casefold() for n in archive_names)
    edits: list[tuple[int, int, str]] = []
    for match in _START_TAG_RE.finditer(_mask_protected(container_text)):
        tag = match[0]
        marker = _ROOTFILE_TAG_RE.match(tag)
        if marker is None:
            continue
        for name, quote, value, _, _, start, end in walk_attrs(tag, marker.end()):
            if name != "full-path" or not quote:
                continue
            decoded = _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
            if not decoded.startswith("/") or decoded in archive_names:
                continue
            stripped = decoded.lstrip("/")
            if not stripped or ".." in stripped.split("/") or "//" in stripped:
                continue
            if stripped in archive_names and case_counts[stripped.casefold()] == 1:
                edits.append(
                    (
                        match.start() + start,
                        match.start() + end,
                        _attr_escape(stripped, quote),
                    )
                )
    if not edits:
        return container_text, 0
    out = container_text
    for s, e, rep in reversed(edits):
        out = out[:s] + rep + out[e:]
    return out, len(edits)


def fix_version_grammar(opf_text: str) -> tuple[str, dict[str, int]]:
    """Repair redundant cross-version OPF attributes on EPUB 2 packages and
    recover missing or unrecognized package versions only when structural
    evidence unanimously proves a single version (issue #311)."""
    root = _structural_package(opf_text)
    if root is None:
        return opf_text, {}
    counts: dict[str, int] = {}
    text = opf_text

    # 1. Evidence-backed version recovery for missing or unrecognized version
    ver = (root.get("version") or "").strip()
    if ver not in ("2.0", "3.0") and not ver.startswith("1."):
        manifests = root.findall(f"./{_OPF_XML}manifest")
        metadatas = root.findall(f"./{_OPF_XML}metadata")
        spines = root.findall(f"./{_OPF_XML}spine")
        if len(manifests) == 1 and len(metadatas) == 1 and len(spines) == 1:
            items = manifests[0].findall(f"./{_OPF_XML}item")
            metas = metadatas[0].findall(f"./{_OPF_XML}meta")
            spine = spines[0]
            has_nav = any("nav" in (it.get("properties") or "").split() for it in items)
            has_any_props = any(it.get("properties") for it in items)
            has_modified = any(m.get("property") == "dcterms:modified" for m in metas)
            has_any_meta_prop = any(m.get("property") for m in metas)
            has_prefix = bool(root.get("prefix"))
            has_ncx = any(
                (it.get("media-type") or "").strip().lower()
                == "application/x-dtbncx+xml"
                for it in items
            )
            spine_toc = (spine.get("toc") or "").strip()
            has_epub3 = (
                has_nav
                or has_any_props
                or has_modified
                or has_any_meta_prop
                or has_prefix
            )
            inferred: str | None = None
            if has_nav and has_modified:
                inferred = "3.0"
            elif not has_epub3 and has_ncx and spine_toc:
                inferred = "2.0"
            if inferred is not None:
                opening = _root_markup(text, "package")
                if opening is not None:
                    versions = _root_version_attrs(opening)
                    if not versions:
                        pos = opening.end("name")
                        text = text[:pos] + f' version="{inferred}"' + text[pos:]
                        counts["package_version_inferred"] = 1
                    elif len(versions) == 1 and versions[0][0]:
                        _, _, s, e = versions[0]
                        text = (
                            text[: opening.start() + s]
                            + inferred
                            + text[opening.start() + e :]
                        )
                        counts["package_version_inferred"] = 1

    # 2. Redundant EPUB 3 attributes on an EPUB 2 package
    root = _structural_package(text)
    if root is not None and (root.get("version") or "").strip() == "2.0":
        cover_meta_ids = {
            (m.get("content") or "").strip()
            for m in root.findall(f"./{_OPF_XML}metadata/{_OPF_XML}meta")
            if (m.get("name") or "").strip().lower() == "cover"
            and (m.get("content") or "").strip()
        }
        removed = 0

        def _strip_attr(tag: str, target_attr: str) -> str | None:
            for name, quote, _, a_start, a_end, _, _ in walk_attrs(tag, 1):
                if quote and name.lower() == target_attr:
                    ws = a_start
                    while ws > 1 and tag[ws - 1].isspace():
                        ws -= 1
                    return tag[:ws] + tag[a_end:]
            return None

        def item_repl(m: re.Match) -> str:
            nonlocal removed
            tag = m[0]
            attrs = _quoted_attrs(tag)
            props = attrs.get("properties", "").split()
            item_id = attrs.get("id", "")
            if props == ["cover-image"] and item_id in cover_meta_ids:
                updated = _strip_attr(tag, "properties")
                if updated is not None:
                    removed += 1
                    return updated
            return tag

        def spine_repl(m: re.Match) -> str:
            nonlocal removed
            tag = m[0]
            attrs = _quoted_attrs(tag)
            ppd = attrs.get("page-progression-direction", "").strip().lower()
            if ppd == "default":
                updated = _strip_attr(tag, "page-progression-direction")
                if updated is not None:
                    removed += 1
                    return updated
            return tag

        text, _ = outside_protected_map(
            text, lambda seg: (_ITEM_TAG_RE.sub(item_repl, seg), 0)
        )
        text, _ = outside_protected_map(
            text, lambda seg: (_SPINE_TAG_RE.sub(spine_repl, seg), 0)
        )
        if removed:
            counts["redundant_opf_attrs_stripped"] = removed

    return text, counts


def fix_spine_toc_ref(opf_text: str) -> tuple[str, int]:
    """Wire a spine that carries no ``toc`` attribute onto the manifest's
    single NCX item (issue #70 item 4, Calibre's MissingNCXRef): the
    ``<spine toc="id">`` reference is what tells readers which NCX renders
    as the table of contents, and a book with the NCX declared but unwired
    shows no ToC in most of them.

    Exactly one NCX manifest item with an id is required: two NCX items
    make the wiring ambiguous, and zero make it impossible. A spine that
    already carries ``toc`` (even one pointing nowhere -- that class is
    the prune/dangling-edge machinery's) is never touched. The NCX
    itself, its navPoints, and the reading order are untouched."""
    markup = _mask_protected(opf_text)
    spine = _SPINE_TAG_RE.search(markup)
    if spine is None or any(
        name.lower() == "toc" for name, *_ in walk_attrs(spine[0], 1)
    ):
        return opf_text, 0

    ncx_ids: list[str] = []
    for item in _ITEM_TAG_RE.finditer(markup):
        attrs = _quoted_attrs(item[0])
        if attrs.get(
            "media-type", ""
        ).lower() == "application/x-dtbncx+xml" and attrs.get("id"):
            ncx_ids.append(attrs["id"])
    if len(ncx_ids) != 1:
        return opf_text, 0

    # A raw attribute value: its entities are already escaped.
    return _add_spine_toc(opf_text, spine, ncx_ids[0].replace('"', "&quot;"))


def _package_attrs(markup: str) -> dict[str, str]:
    package = _PACKAGE_TAG_RE.search(markup)
    return _quoted_attrs(package[0]) if package else {}


def dedupe_opf_entries(opf_text: str) -> tuple[str, dict[str, int]]:
    """Remove the OPF's duplicate declarations, all but the first (issue #70
    item 4, Calibre's DuplicateHref): a manifest ``item`` whose ``href``
    appears twice (or an ``itemref`` whose ``idref`` repeats in one spine) is a
    schema violation the second spelling of which no reader needs.

    Only self-closing ``<item .../>`` elements are removed (the spec's
    only legal shape; an item with content is a different defect). The
    kept spelling is the FIRST in document order, so ids, fallbacks, and
    cover metas that name the first copy keep resolving; the gate and the
    spine veto guard the edges (a removed duplicate that was something's
    only declaration reads as a regression, not a repair). Returns (text,
    counts) with manifest_dupes_removed and spine_dupes_removed."""
    counts: dict[str, int] = {}

    def dedupe(text: str, pattern: re.Pattern[str], attribute: str, key: str) -> str:
        seen: set[str] = set()
        removed = 0

        def repl(m: re.Match) -> str:
            nonlocal removed
            tag = m[0]
            if not tag.endswith("/>"):
                return tag
            value = _quoted_attrs(tag).get(attribute)
            if not value:
                return tag
            if value in seen:
                removed += 1
                return ""
            seen.add(value)
            return tag

        out, _ = outside_protected_map(
            text, lambda chunk: (pattern.sub(repl, chunk), 0)
        )
        if removed:
            counts[key] = counts.get(key, 0) + removed
        return out

    opf_text = dedupe(opf_text, _ITEM_TAG_RE, "href", "manifest_dupes_removed")
    edits: list[tuple[int, int, str]] = []
    opens: list[re.Match[str]] = []
    nested = False
    for boundary in _SPINE_BOUNDARY_RE.finditer(_mask_protected(opf_text)):
        tag = boundary[0]
        if not tag.startswith("</"):
            if not tag.endswith("/>"):
                nested = bool(opens)
                opens.append(boundary)
            continue
        if not opens:
            continue
        opening = opens.pop()
        if opens or nested:
            continue
        name = re.match(r"<([^\s/>]+)", opening[0])
        if name is None or name[1].lower() != tag[2:-1].strip().lower():
            continue
        start, end = opening.end(), boundary.start()
        body = opf_text[start:end]
        out = dedupe(body, _ITEMREF_TAG_RE, "idref", "spine_dupes_removed")
        if body != out:
            edits.append((start, end, out))
    for start, end, out in reversed(edits):
        opf_text = opf_text[:start] + out + opf_text[end:]
    return opf_text, counts


def strip_empty_identifiers(opf_text: str) -> tuple[str, int]:
    """Remove empty ``<dc:identifier>`` elements (issue #70 item 4,
    Calibre's EmptyIdentifier, with the wiring guard Calibre's fix lacks):
    an identifier with no text is schema junk. The element named by the
    package's ``unique-identifier`` is never removed -- stripping it would
    break the wiring, and a book whose only identifier is empty is a
    metadata-validity case, not this one. Element VALUES are never
    edited: the dc: metadata carve-out stands, this removes only the
    empty shells."""
    markup = _mask_protected(opf_text)
    uid = _package_attrs(markup).get("unique-identifier")
    edits: list[tuple[int, int]] = []
    for opening in re.finditer(
        r"""<dc:identifier(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""",
        markup,
        re.IGNORECASE,
    ):
        tag = opening[0]
        if uid and _quoted_attrs(tag).get("id") == uid:
            continue
        end = opening.end()
        if not tag.endswith("/>"):
            close = _EMPTY_IDENTIFIER_CLOSE_RE.match(opf_text, end)
            if close is None:
                continue
            end = close.end()
        edits.append((opening.start(), end))
    for start, end in reversed(edits):
        opf_text = opf_text[:start] + opf_text[end:]
    return opf_text, len(edits)


def fix_spine_mimes(opf_text: str) -> tuple[str, int]:
    """Normalize the media-type of spine-carried HTML documents to
    ``application/xhtml+xml`` (issue #70 item 4, Calibre's BadSpineMime,
    narrowed to the safe slice): an item the spine carries whose href
    names an .xhtml/.html/.htm file but whose declared media-type says
    something else reads as non-HTML to most readers, which refuse to
    render it. Calibre's fix would re-type ANY spine target (an SVG, a
    PDF); this one only fires when the file is HTML-shaped by suffix, so
    a genuinely non-HTML spine item is never mislabeled. The spine order,
    the ids, and the files are untouched."""
    markup = _mask_protected(opf_text)
    spine_ids = {
        _quoted_attrs(ref[0]).get("idref") for ref in _ITEMREF_TAG_RE.finditer(markup)
    }
    count = 0

    def repl(item: re.Match) -> str:
        nonlocal count
        tag = item[0]
        attrs = _quoted_attrs(tag)
        mime = attrs.get("media-type")
        item_id = attrs.get("id")
        if not (
            item_id
            and item_id in spine_ids
            and mime
            and mime.lower() != "application/xhtml+xml"
            and _CONTENT_SUFFIX_RE.search(attrs.get("href", ""))
        ):
            return tag
        for name, quote, _, _, _, start, end in walk_attrs(tag, 1):
            if quote and name.lower() == "media-type":
                count += 1
                return tag[:start] + "application/xhtml+xml" + tag[end:]
        return tag

    patched, _ = outside_protected_map(
        opf_text, lambda text: (_ITEM_TAG_RE.sub(repl, text), 0)
    )
    return patched, count


def prune_dangling_edges(opf_text: str, pruned_ids: set[str]) -> tuple[str, int]:
    """Rewrite the package edges that pointed at items the prune deleted.

    Removing a manifest item whose file is absent must not manufacture the
    regression the gate then rejects: ``spine@toc``, ``item@media-overlay``,
    ``item@fallback`` and the EPUB2 cover meta all reference manifest ids.
    Each edge is optional, so a pruned target means the edge is removed (the
    resource itself is gone; re-pointing at a guess would fabricate a
    reference). Edges to live ids are never touched. Returns (text, count).
    """

    def strip_segment(text: str) -> tuple[str, int]:
        count = 0

        def strip_attrs(m: re.Match) -> str:
            nonlocal count
            tag = m[0]
            edits = [
                (start, end)
                for name, quote, value, start, end, _, _ in walk_attrs(tag, 1)
                if quote and name.lower() in _EDGE_ATTRS and value in pruned_ids
            ]
            for start, end in reversed(edits):
                tag = tag[:start].rstrip() + tag[end:]
            count += len(edits)
            return tag

        def strip_cover(m: re.Match) -> str:
            nonlocal count
            attrs = _quoted_attrs(m[0])
            if (
                attrs.get("name", "").lower() == "cover"
                and attrs.get("content") in pruned_ids
            ):
                count += 1
                return ""
            return m[0]

        out = _OPF_EDGE_TAG_RE.sub(strip_attrs, text)
        return _META_TAG_RE.sub(strip_cover, out), count

    return outside_protected_map(opf_text, strip_segment)


def prune_guide_refs_to(
    opf_text: str, opf_dir: str, gone_paths: set[str]
) -> tuple[str, int]:
    """Drop the guide `<reference>` elements whose target path is in
    `gone_paths` (resolved archive paths, fragment-dropped).

    The prune cascade's href edge. `prune_dangling_edges` rewrites the edges
    that name pruned IDS (spine@toc, media-overlay, fallback, cover meta);
    the guide references files by HREF, and a reference whose file a prune
    dropped (the stub cascade) or whose absence a prune confirmed (the
    manifest and shell prunes) reads OPF-031 + RSC-007 after the prune --
    errors the prune manufactured, exactly what the gate then rejects the
    book for (2026-11-23, the Morimoto cookbook: the stub drop amputated the
    guide's cover/start references). The resource is gone; re-pointing at a
    guess would fabricate a reference, so the element drops whole. The
    comparison reuses `_resolve_href`'s decode chain (attribute entities,
    then the fragment split) against the OPF's own directory, so an escaped
    href matches its raw entry spelling. Comments and CDATA are never
    rewritten (the strip_broken_guide_fragments shape: a commented-out
    reference is not a live one). Returns (text, count).
    """
    count = 0

    def fix(part: str) -> tuple[str, int]:
        nonlocal count
        before = count

        def repl(m: re.Match) -> str:
            nonlocal count
            hm = _HREF_ATTR_RE.search(m.group(0))
            if not hm:
                return m.group(0)
            resolved = _resolve_href(opf_dir, hm.group(2))
            if resolved is None or resolved not in gone_paths:
                return m.group(0)
            count += 1
            return ""

        return _GUIDE_REF_WHOLE_RE.sub(repl, part), count - before

    out, n = outside_protected_map(opf_text, fix)
    return (_drop_empty_guide(out) if n else out), n


# The media-type map: image types with an unambiguous magic at offset 0
# (the aggregator prevalence class: a jpg stamped image/png), plus the v0.56.0
# font half (issue #17's CSS-007 lane: @font-face srcs whose OPF declaration
# sits outside epubcheck's blessed font set -- text/plain fonts,
# application/xfont+otf, octet-stream woff2). The font/* spellings are blessed
# on BOTH package versions (EPUB2 blesses the font/ prefix; EPUB3's exact list
# carries them), so the map needs no version gate. Deliberately absent:
# application/vnd.ms-fontobject (.eot) -- epubcheck rejects EOT as a font src
# whatever it is declared, so "correcting" it can only churn; .ttc/.dat fonts
# (no blessed single spelling); extend only with a named epubcheck finding.
_MEDIA_TYPES: dict[str, tuple[str, tuple[bytes, ...]]] = {
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".png": ("image/png", (b"\x89PNG",)),
    ".gif": ("image/gif", (b"GIF8",)),
    ".ttf": ("font/ttf", (b"\x00\x01\x00\x00", b"true", b"OTTO")),
    ".otf": ("font/otf", (b"OTTO", b"\x00\x01\x00\x00")),
    ".woff": ("font/woff", (b"wOFF",)),
    ".woff2": ("font/woff2", (b"wOF2",)),
}


def fix_manifest_media_types(
    opf_text: str, opf_dir: str, peek, image_media_types: dict[str, str] | None = None
) -> tuple[str, int]:
    """Normalize wrong manifest ``media-type`` declarations (OPF-029, and
    since v0.56.0 the CSS-007 font slice).

    An item's expected type comes from its extension; the rewrite only fires
    when the actual bytes at offset 0 confirm the extension (a PNG renamed
    .jpg keeps its - wrong but honest - declaration rather than gaining a
    worse one; a font is rewritten only when its magic names the same format
    the extension does). Files absent from the archive are the prune's
    business, not this pass. Quote styles are preserved. Returns (text,
    count). The font half's gain sits on epubcheck's INFO axis (CSS-007),
    which the error counts do not measure, so process_book accepts this
    flag's repairs under the no_worse bar (the cover-wiring ruling's
    shape)."""
    changed = 0

    def repl(m: re.Match) -> str:
        nonlocal changed
        tag = m.group(0)
        attrs = {
            name.lower(): (value, start, end)
            for name, quote, value, _, _, start, end in walk_attrs(tag, 1)
            if quote
        }
        if "href" not in attrs or "media-type" not in attrs:
            return tag
        resolved = _resolve_href(opf_dir, attrs["href"][0])
        if resolved is None:
            return tag
        current, start, end = attrs["media-type"]
        media_type = (image_media_types or {}).get(resolved)
        if media_type is None:
            expected = _MEDIA_TYPES.get(posixpath.splitext(resolved)[1].lower())
            if expected is None or current == expected[0]:
                return tag
            head = peek(resolved)
            if head is None or not any(head.startswith(magic) for magic in expected[1]):
                return tag
            media_type = expected[0]
        elif current != "application/octet-stream":
            return tag
        changed += 1
        return tag[:start] + media_type + tag[end:]

    def rewrite(segment: str) -> tuple[str, int]:
        before = changed
        return _ITEM_TAG_RE.sub(repl, segment), changed - before

    return outside_protected_map(opf_text, rewrite)


def strip_epub3_attributes(text: str) -> tuple[str, int]:
    """Scrub the EPUB3-only attributes older conversions sprinkle onto EPUB2
    documents: ``page-progression-direction``, ``epub:type``,
    ``aria-label``, ``role``, ``aria-hidden``, ``aria-labelledby``, and
    ``aria-describedby``. epubcheck answers RSC-005
    for each on an EPUB2 package (the 2026-09-02 verdict: scrub, not
    tolerate; the set extension and its census are issue #11). Rendering is
    unchanged; none of them carries visible content. The set is fixed and
    documented: extend it only with a named epubcheck finding, never
    speculatively, so a reader-legitimate attribute can never be swept up
    by accident.

    The edit is anchored to real start tags and never touches CDATA sections
    or comments, so prose that merely mentions ``epub:type="chapter"`` and
    protected-span content are left exactly as written.
    """
    return strip_attrs_in_start_tags(text, _EPUB3_ATTR_RE)


# --fix-opf-dates (issue #287): a W3CDTF date and time joined by spaces where the
# format has a `T`. The time needs its offset: without one the value is not a
# valid instant in any spelling, and choosing an offset would be a guess.
_OPF_DATE_RE = re.compile(
    r"(<(dc:date)(?=[\s>])(?:\"[^\"]*\"|'[^']*'|[^>\"'])*+(?<!/)>\s*"
    r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])) +"
    r"((?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?"
    r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)\s*</\2\s*>)"
)


def fix_opf_dates(opf_text: str) -> tuple[str, int]:
    """Join a ``dc:date``'s date and time with ``T`` (OPF-053/OPF-054).

    Only the separator changes; the date, the time and the offset stay as
    written."""
    return outside_protected_map(
        opf_text, lambda part: _OPF_DATE_RE.subn(r"\1T\3", part)
    )


def package_version(opf_text: str | None) -> int | None:
    """The major version of the OPF ``<package>`` element, or None.

    The EPUB2-targeted structural fixes (the RSC-005 attribute scrub and the
    EPUB3 element downgrade) are licensed by this: their target defects exist
    only in packages declared below EPUB 3, and firing them on an EPUB3 book
    strips legal attributes and downgrades legal elements (reported
    2026-09-08). An absent or unparseable version licenses nothing: the fix
    would be unmoored from its charter. A namespace-prefixed package element
    reads the same as a bare one.
    """
    if opf_text is None:
        return None
    attrs = _package_attrs(_mask_protected(opf_text))
    raw = attrs.get("version", "")
    try:
        return int(raw.split(".")[0])
    except ValueError:
        return None


def prune_missing_manifest_items(
    opf_text: str, opf_dir: str, present: frozenset[str]
) -> tuple[str, int, set[str]]:
    """Drop `<item>` manifest declarations whose file is absent from the
    archive — unless the item is a spine document.

    A missing spine document is a damaged fragment (the audit's
    spine-integrity check reports it); it is never silently pruned. Fonts,
    stylesheets and media the converter never copied in answer PKG-010 with a
    dead-declaration removal instead of a stub file. The pruned ids come back
    so the caller can rewrite the edges that pointed at them
    (prune_dangling_edges) instead of leaving dangling idrefs.

    The spine guard is derived from the very text this pass reads, never
    passed in: the OPF pipeline may have renamed ids (fix_manifest_ids rewrites
    item ids and spine idrefs together) before the prune runs, and a snapshot
    taken from an earlier spelling misses every renamed idref — which is how
    spine documents came to be pruned on the raw-space books (issue #10).
    """
    pruned: set[str] = set()
    spine_ids = {m.group(3) for m in _IDREF_ATTR_RE.finditer(_mask_protected(opf_text))}

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            tag = m.group(0)
            hm = _HREF_ATTR_RE.search(tag)
            if not hm:
                return tag
            resolved = _resolve_href(opf_dir, hm.group(2))
            if resolved is None or resolved in present:
                return tag
            idm = _XML_ID_RE.search(tag)
            if idm and idm.group(3) in spine_ids:
                return tag
            count += 1
            if idm:
                pruned.add(idm.group(3))
            return ""

        return _ITEM_TAG_RE.sub(repl, part), count

    out, total = outside_protected_map(opf_text, fix)
    return out, total, pruned


# ---- --declare-missing-items: the RSC-008 repair (issue #16). The prune's
# predicate is target-absent, but an undeclared resource is by definition
# PRESENT, so the RSC-008 family (the 2026-10-25 census: 441/452 sampled
# findings are content <img src> to present-but-undeclared files) needs the
# inverse move: add the manifest declaration the package never wrote. The
# element carrying the reference is untouched; only the OPF grows.

# Extension -> media type for the declarations this repair writes. The font
# and image names are from epubcheck's blessed sets (font/* prefixes are
# blessed on both EPUB2 and EPUB3 packages); anything outside the map is
# skipped rather than guessed: a wrong media type would trade RSC-008 for a
# fresh OPF-029.
_DECLARE_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".css": "text/css",
    ".xhtml": "application/xhtml+xml",
    ".html": "application/xhtml+xml",
    ".htm": "application/xhtml+xml",
    ".ncx": "application/x-dtbncx+xml",
    ".otf": "font/otf",
    ".ttf": "font/ttf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".xpgt": "application/vnd.adobe-page-template+xml",
}


# The manifest close tag, prefixed packages (<opf:manifest>, the issue #20
# tolerance every other OPF matcher carries) and whitespace before `>`
# included. The literal `"</manifest>"` check/replace silently no-opped on
# both spellings (issue #33).
_MANIFEST_CLOSE_RE = re.compile(r"</(?:[\w.-]+:)?manifest\s*>", re.IGNORECASE)


def declare_missing_manifest_items(
    opf_text: str, opf_dir: str, targets: frozenset[str]
) -> tuple[str, int]:
    """Write one `<item>` per undeclared target, inserted before the manifest
    close tag. Deterministic: targets in sorted order, ids `bindery-dN`
    (prefixed with `_` until free), href the relative spelling from the OPF,
    media type from _DECLARE_MEDIA_TYPES. Nothing on the spine changes (no
    itemref is written), so reading order and rendering are untouched — the
    package simply tells the truth about the files it carries. An itemref
    with no matching manifest item is deliberately NOT repaired here: which
    file that idref meant is underdetermined, and guessing could weld a
    foreign document into the spine."""
    if not targets:
        return opf_text, 0
    masked = _mask_protected(opf_text)
    m = _MANIFEST_CLOSE_RE.search(masked)
    if m is None:
        return opf_text, 0
    existing_ids = {im.group(3) for im in _XML_ID_RE.finditer(masked)}
    lines: list[str] = []
    count = 0
    for i, target in enumerate(sorted(targets), 1):
        media_type = _DECLARE_MEDIA_TYPES.get(posixpath.splitext(target)[1].lower())
        if media_type is None:
            continue
        item_id = f"bindery-d{i}"
        while item_id in existing_ids:
            item_id = "_" + item_id
        existing_ids.add(item_id)
        href = _xml_escape(posixpath.relpath(target, opf_dir or "."), {'"': "&quot;"})
        lines.append(f'<item id="{item_id}" href="{href}" media-type="{media_type}"/>')
        count += 1
    if not count:
        return opf_text, 0
    idx = m.start()
    return opf_text[:idx] + "\n".join(lines) + "\n" + opf_text[idx:], count


def _manifest_href_map(opf_text: str, opf_dir: str) -> dict[str, str]:
    """Manifest item id -> resolved archive path, resolved the way the text
    writes its hrefs (pre-rename callers get pre-rename paths). Shared by
    the stub detector and the prune branches' guide-reference sweeps."""
    out: dict[str, str] = {}
    for m in _ITEM_TAG_RE.finditer(opf_text):
        tag = m.group(0)
        idm = _XML_ID_RE.search(tag)
        hm = _HREF_ATTR_RE.search(tag)
        if idm and hm:
            resolved = _resolve_href(opf_dir, hm.group(2))
            if resolved is not None:
                out[idm.group(3)] = resolved
    return out


def strip_stub_manifest(
    opf_text: str, opf_dir: str, stub_hrefs: frozenset[str]
) -> tuple[str, int, int, set[str]]:
    """Drop the manifest `<item>` of each dropped stub doc and its spine
    `<itemref>`; the pruned ids go to prune_dangling_edges by the caller so
    the media-overlay/fallback/toc/cover-meta edges are rewritten, never left
    dangling. Required together with the archive-copy skip: a manifest item
    whose file the copy no longer carries would be a fresh RSC-007. Returns
    (text, items dropped, itemrefs dropped, pruned ids).
    """
    pruned: set[str] = set()

    def fix_items(part: str) -> tuple[str, int]:
        count = 0

        def item_repl(m: re.Match) -> str:
            nonlocal count
            tag = m.group(0)
            hm = _HREF_ATTR_RE.search(tag)
            if not hm:
                return tag
            resolved = _resolve_href(opf_dir, hm.group(2))
            if resolved is None or resolved not in stub_hrefs:
                return tag
            count += 1
            idm = _XML_ID_RE.search(tag)
            if idm:
                pruned.add(idm.group(3))
            return ""

        return _ITEM_TAG_RE.sub(item_repl, part), count

    text, items = outside_protected_map(opf_text, fix_items)

    def fix_refs(part: str) -> tuple[str, int]:
        count = 0

        def itemref_repl(m: re.Match) -> str:
            nonlocal count
            tag = m.group(0)
            idm = _IDREF_ATTR_RE.search(tag)
            if idm and idm.group(3) in pruned:
                count += 1
                return ""
            return tag

        return _SPINE_ITEM_RE.sub(itemref_repl, part), count

    text, refs = outside_protected_map(text, fix_refs)
    return text, items, refs, pruned


def strip_broken_guide_fragments(
    opf_text: str, opf_dir: str, ids_by_doc: dict[str, frozenset[str]]
) -> tuple[str, int]:
    """Point the guide's `<reference href="doc#frag">` at `doc` when `doc`
    exists but does not define `frag` (RSC-012 at content.opf).

    The content-doc and NCX halves of --strip-broken-anchors leave this edge
    behind: the guide is not a content document, so its broken fragment hid
    until the pass fixed the target's own links and epubcheck got far enough
    to flag the package (issue #21, Fools Crow: the type="toc" reference's
    filepos anchor never existed anywhere in the book). Same precision as the
    NCX half — the document-level reference survives, the fragment is dropped,
    nothing is re-pointed at a guess; an unresolvable or unknown target is
    left for the prune. The escaped spelling of the target part is preserved
    (only the ``#frag`` tail goes)."""

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            tag = m.group(0)
            hm = _HREF_ATTR_RE.search(tag)
            if not hm:
                return tag
            href = hm.group(2)
            if _URL_SCHEME_RE.match(href) or "#" not in href:
                return tag
            target, frag = href.partition("#")[::2]
            resolved = _resolve_href(opf_dir, target) if target else None
            ids = ids_by_doc.get(resolved or "") if resolved else None
            norm_frag = _norm_fragment(frag)
            if ids is None or frag in ids or norm_frag in ids:
                return tag
            count += 1
            value_start = hm.start(2)
            return tag[:value_start] + target + tag[hm.end(2) :]

        return _GUIDE_REF_RE.sub(repl, part), count

    return outside_protected_map(opf_text, fix)


def opf_unique_id(opf_text: str) -> str | None:
    """Read the referenced Dublin Core identifier for the NCX UID sync."""
    markup = _mask_protected(opf_text)
    uid = _package_attrs(markup).get("unique-identifier")
    if not uid:
        return None
    for identifier in _DC_IDENTIFIER_TAG_RE.finditer(markup):
        if (
            identifier[0].endswith("/>")
            or _quoted_attrs(identifier[0]).get("id") != uid
        ):
            continue
        start = identifier.end()
        end = opf_text.find("<", start)
        if end != -1:
            value = opf_text[start:end].strip()
            return value or None
    return None


def fix_unique_identifier_wiring(opf_text: str) -> tuple[str, int]:
    """Add the package's ``unique-identifier`` id to the first ``dc:identifier``.

    epubcheck's OPF-030 fires when the ``<package unique-identifier="X">``
    attribute names an id no element carries; the census's dominant family is
    identifiers that carry no id attribute at all. The wiring writes only the
    id the package itself names onto the first identifier start tag: the dc:
    values are never touched, and reading/rendering cannot change. Refusals,
    each a shape this repair refuses to guess at: an absent or empty
    ``unique-identifier`` (nothing to wire; fabricating both halves of the
    contract is metadata surgery), a named id that is not a valid XML NCName
    (the wiring would create a new invalid id), an id="X" anywhere in the OPF
    (already wired -- the rare multi-OPF leftovers whose failing OPF is a
    stale non-rootfile are unreachable here anyway, since only the located
    rootfile is repaired), no ``dc:identifier`` element, or a first identifier
    that already carries an id (wiring X onto a different identifier than the
    first is a choice, not a determination). Returns (text, count).
    """
    markup = _mask_protected(opf_text)
    uid = _package_attrs(markup).get("unique-identifier")
    if not uid or _is_invalid_ncname(uid):
        return opf_text, 0
    for tag in _START_TAG_OR_PI_RE.finditer(markup):
        if not tag[0].startswith("<?") and _quoted_attrs(tag[0]).get("id") == uid:
            return opf_text, 0
    identifier = _DC_IDENTIFIER_TAG_RE.search(markup)
    if identifier is None or any(
        name.lower() == "id" for name, *_ in walk_attrs(identifier[0], 1)
    ):
        return opf_text, 0
    pos = re.match(r"<[\w:.-]+", identifier[0]).end() + identifier.start()
    return opf_text[:pos] + f' id="{uid}"' + opf_text[pos:], 1


def rewire_package_uid(text: str) -> tuple[str, int]:
    """Point a missing or dangling UID at a single existing DC identifier."""
    root = _structural_package(text)
    if root is None:
        return text, 0
    counts = _package_ids(root)
    current = root.get("unique-identifier", "")
    if current in counts or any(count > 1 for count in counts.values()):
        return text, 0
    identifiers = [
        element
        for element in root.findall(f"./{_OPF_XML}metadata/{_DC_XML}identifier")
        if "".join(element.itertext()).strip()
    ]
    if len(identifiers) != 1:
        return text, 0
    identifier = identifiers[0]
    target = identifier.get("id", "")
    if len(identifier) or _is_invalid_ncname(target):
        return text, 0
    opening = _root_markup(text, "package")
    if opening is None:
        return text, 0
    token = next(
        (
            (start, end)
            for key, _, _, _, _, start, end in walk_attrs(
                opening[0], opening.end("name") - opening.start()
            )
            if key == "unique-identifier"
        ),
        None,
    )
    if token is None:
        start = opening.end("name")
        candidate = text[:start] + f' unique-identifier="{target}"' + text[start:]
    else:
        start, end = (opening.start() + offset for offset in token)
        candidate = text[:start] + target + text[end:]
    value = opf_unique_id(candidate)
    # Preserve the comparison spelling later read by the default NCX sync.
    # A literal quote cannot safely be inserted into both NCX quote styles.
    if value is None or any(char in value for char in ('"', "'")):
        return text, 0
    return candidate, 1


def prune_package_self_refs(text: str, package: str) -> tuple[str, int]:
    """Remove unreferenced manifest rows that point back to their own OPF."""
    root = _structural_package(text)
    if root is None or any(_XML_BASE in element.attrib for element in root.iter()):
        return text, 0
    manifests = root.findall(f"./{_OPF_XML}manifest")
    if len(manifests) != 1:
        return text, 0
    directory = posixpath.dirname(package)
    path = _norm_path(package)
    references = {
        token
        for element in root.iter()
        for key, value in element.attrib.items()
        if key not in ("id", _XML_ID)
        for token in re.findall(r"[\w.:-]+", unquote(value))
    }
    counts = _package_ids(root)
    ids = set()
    for item in manifests[0].findall(f"./{_OPF_XML}item"):
        id_ = item.get("id", "")
        href = item.get("href")
        if (
            not id_
            or counts[id_] != 1
            or id_ in references
            or href is None
            or len(item)
            or (item.text or "").strip()
            or item.attrib.keys() - {"id", "href", "media-type"}
        ):
            continue
        target = href.partition("#")[0]
        # ElementTree already decoded XML entities. Do not decode them again.
        if not target or (
            not _URL_SCHEME_RE.match(target)
            and _norm_path(posixpath.join(directory, target)) == path
        ):
            ids.add(id_)
    if not ids:
        return text, 0
    patches = []
    masked = _mask_protected(text)
    for item in _ITEM_TAG_RE.finditer(masked):
        if _quoted_attrs(item[0]).get("id") not in ids:
            continue
        end = item.end()
        if not item[0].endswith("/>"):
            name = re.match(r"<([\w:.-]+)", item[0])[1]
            closing = re.compile(rf"\s*</{re.escape(name)}\s*>").match(masked, end)
            if closing is None:
                continue
            end = closing.end()
        if re.search(r"<!--|<!\[CDATA\[", text[item.start() : end]):
            continue
        patches.append((item.start(), end))
    pieces = []
    cursor = 0
    for start, end in patches:
        pieces.append(text[cursor:start])
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces), len(patches)


@dataclass(frozen=True)
class _SpinePackage:
    ids: Counter[str]
    paths: dict[str, list[ET.Element]]
    items: dict[str, str]
    refs: list[ET.Element]
    manifest_end: re.Match[str]
    spine_end: re.Match[str]
    ref_spans: list[tuple[re.Match[str], int]]


def _spine_package(text: str, directory: str) -> _SpinePackage | None:
    root = _structural_package(text)
    if (
        root is None
        or root.get("version") not in {"2.0", "3.0"}
        or any(_XML_BASE in node.attrib for node in root.iter())
    ):
        return None
    manifests = root.findall(f"./{_OPF_XML}manifest")
    spines = root.findall(f"./{_OPF_XML}spine")
    if len(manifests) != 1 or len(spines) != 1:
        return None
    refs = list(spines[0])
    if any(ref.tag != _OPF_XML + "itemref" or not ref.get("idref") for ref in refs):
        return None
    ids = _package_ids(root)
    if any(count != 1 for count in ids.values()):
        return None
    paths: dict[str, list[ET.Element]] = {}
    items = {}
    for item in manifests[0].findall(f"./{_OPF_XML}item"):
        key = item.get("id", "")
        path = _local_archive_path(directory, item.get("href", ""))
        if not key or path is None:
            continue
        paths.setdefault(path, []).append(item)
        items[key] = path

    # Match original spans of the direct manifest, spine and spine rows.
    # The parsed structure above determines what the repair may touch.
    opening = _root_markup(text, "package")
    if opening is None:
        return None
    prefix = opening["name"][: -len("package")]
    stack: list[re.Match[str]] = []
    ends = {}
    ref_spans = []
    for token, end, _ in _iter_content_markup(text):
        name = token["name"]
        if name is None:
            continue
        spine_row = len(stack) == 2 and stack[-1]["name"] == prefix + "spine"
        if token["close"]:
            if not stack or stack[-1]["name"] != name:
                return None
            start = stack.pop()
            if len(stack) == 1 and name in {prefix + "manifest", prefix + "spine"}:
                ends[name] = token
            elif (
                len(stack) == 2
                and stack[-1]["name"] == prefix + "spine"
                and name == prefix + "itemref"
            ):
                ref_spans.append((start, end))
        elif token[0].endswith("/>") or end > token.end():
            if spine_row and name == prefix + "itemref":
                ref_spans.append((token, end))
        else:
            stack.append(token)
    manifest_end = ends.get(prefix + "manifest")
    spine_end = ends.get(prefix + "spine")
    raw_refs = [
        _decode_numeric_refs(
            _xml_unescape(_quoted_attrs(tag[0]).get("idref", ""), _XML_ATTR_ENTITIES)
        )
        for tag, _ in ref_spans
    ]
    if (
        stack
        or manifest_end is None
        or spine_end is None
        or raw_refs != [ref.get("idref") for ref in refs]
    ):
        return None
    return _SpinePackage(ids, paths, items, refs, manifest_end, spine_end, ref_spans)


def recover_auxiliary_spine(
    text: str, directory: str, zin: EpubArchive
) -> tuple[str, int]:
    """Append targets of proved XHTML links as non-linear spine items."""
    package = _spine_package(text, directory)
    if package is None:
        return text, 0
    listed = {ref.get("idref") for ref in package.refs}
    linear = {ref.get("idref") for ref in package.refs if ref.get("linear") != "no"}
    members = Counter(_norm_path(name) for name in zin.namelist())
    readable: dict[str, ET.Element | None] = {}

    def document(path: str) -> ET.Element | None:
        if path not in readable:
            raw = zin.raw_names.get(path) if members[path] == 1 else None
            readable[path] = _read_static_xhtml(zin, raw)
        return readable[path]

    if not any(
        len(package.paths[path]) == 1 and document(path) is not None
        for key in linear
        if (path := package.items.get(key)) is not None
    ):
        return text, 0

    targets = set()
    for path, owners in package.paths.items():
        if len(owners) != 1 or owners[0].get("media-type") != "application/xhtml+xml":
            continue
        owner = owners[0]
        nav = "nav" in owner.get("properties", "").split()
        if owner.get("id") not in linear and not nav:
            continue
        source = document(path)
        if source is None:
            continue
        toc = {
            link
            for nav_el in source.iter(_XHTML_XML + "nav")
            if nav and "toc" in nav_el.get(_EPUB_TYPE, "").split()
            for link in nav_el.iter(_XHTML_XML + "a")
        }
        for link in source.iter(_XHTML_XML + "a"):
            href = link.get("href", "")
            target = _local_archive_path(posixpath.dirname(path), href)
            if target is None or target == path or target in targets:
                continue
            owners = package.paths.get(target, [])
            fragment = unquote(href.partition("#")[2])
            if owners:
                if (
                    len(owners) != 1
                    or owners[0].get("media-type") != "application/xhtml+xml"
                    or owners[0].get("id") in listed
                    or "nav" in owners[0].get("properties", "").split()
                    or (not fragment and link not in toc)
                ):
                    continue
            elif not fragment or not target.lower().endswith(
                (".xhtml", ".html", ".htm")
            ):
                continue
            target_doc = document(target)
            if target_doc is None or (
                fragment
                and sum(
                    fragment in (node.get("id"), node.get(_XML_ID))
                    for node in target_doc.iter()
                )
                != 1
            ):
                continue
            targets.add(target)

    if not targets:
        return text, 0
    prefix = package.manifest_end["name"][: -len("manifest")]
    used = set(package.ids) | listed
    new_items = []
    new_refs = []
    serial = 1
    for path in sorted(targets):
        owners = package.paths.get(path)
        if owners:
            key = owners[0].get("id", "")
            if _is_invalid_ncname(key):
                continue
        else:
            while (key := f"bindery-aux-{serial}") in used:
                serial += 1
            serial += 1
            href = url_quote(posixpath.relpath(path, directory or "."), safe="/")
            new_items.append(
                f'<{prefix}item id="{key}" href="{href}" media-type="application/xhtml+xml"/>\n'
            )
        new_refs.append(f'<{prefix}itemref idref="{key}" linear="no"/>\n')
    for end, lines in sorted(
        ((package.manifest_end, new_items), (package.spine_end, new_refs)),
        key=lambda edit: edit[0].start(),
        reverse=True,
    ):
        at = end.start()
        text = text[:at] + "".join(lines) + text[at:]
    return text, len(new_refs)


def prune_orphaned_spine(
    text: str, directory: str, zin: EpubArchive
) -> tuple[str, int]:
    """Remove extra itemrefs only when no archive document could belong to them."""
    package = _spine_package(text, directory)
    if package is None:
        return text, 0
    removals = [
        (tag.start(), end)
        for ref, (tag, end) in zip(package.refs, package.ref_spans, strict=True)
        if (
            ref.get("idref") not in package.ids
            and ref.attrib.keys() <= {"idref", "linear"}
            and not len(ref)
            and not (ref.text or "").strip()
            and (
                tag[0].endswith("/>")
                or re.fullmatch(r"\s*</[\w:.-]+\s*>", text[tag.end() : end])
            )
        )
    ]
    if not removals:
        return text, 0
    # A document outside the manifest could be the intended spine entry.
    for name in zin.namelist():
        path = _norm_path(name)
        if (
            not name.upper().startswith("META-INF/")
            and name != "mimetype"
            and not name.endswith("/")
            and path not in package.paths
            and (
                name.lower().endswith((*CONTENT_SUFFIXES, ".svg"))
                or not posixpath.splitext(name)[1]
            )
        ):
            return text, 0
    member_counts = Counter(_norm_path(name) for name in zin.namelist())
    for ref in package.refs:
        path = package.items.get(ref.get("idref", ""))
        if (
            path is not None
            and ref.get("linear") != "no"
            and member_counts[path] == 1
            and len(package.paths[path]) == 1
            and _read_static_xhtml(zin, zin.raw_names.get(path)) is not None
        ):
            for start, end in reversed(removals):
                text = text[:start] + text[end:]
            return text, len(removals)
    return text, 0
