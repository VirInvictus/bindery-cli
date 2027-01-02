"""EPUB-level repair: apply the text transforms across an archive and rewrite it.

As the absorbed oceanstrip tool rewrote, this copies entries one at a time and forces the mimetype
entry first and stored, so the output is never less conformant than the input. Content
documents get the full HTML transform pipeline; the NCX sidecar gets the lighter XML
pipeline plus a dtb:uid sync to the OPF unique identifier (the NCX-001 fix). In the
default pass the OPF is left untouched to keep Calibre's embedded metadata pristine;
the opt-in repairs that must edit it (--fix-ids, --strip-epub3-attrs, --fix-page-map,
--prune-missing-resources, --encode-url-spaces, --fix-media-types, --fix-cover) each
rewrite exactly their own attribute or element, and the human-facing dc: metadata is
never altered by any of them.
"""

from __future__ import annotations

import copy
import posixpath
import re
import tempfile
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import BinaryIO, NamedTuple
from urllib.parse import quote as url_quote
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import unescape as _xml_unescape

from ._archive import TEXT_CACHE_BYTES, EpubArchive, read_archive_text
from ._archive import norm_path as _norm_path
from ._css_repairs import (
    collect_unique_archive_images,
    fix_css_syntax,
    fix_legacy_epub2_css,
    fix_missing_css_images,
)
from ._epub2_markup import (
    convert_legacy_markup,
    dedupe_landmarks,
    fix_body_role,
    fix_nav_aria_name,
    prune_empty_nav,
    repair_markup,
    style_hazards,
)
from ._markup_repairs import (
    fix_lang_dir,
    fix_legacy_attrs,
    fix_nested_lists,
    fix_svg_casing,
)
from ._ncx_repairs import (  # noqa: F401
    _NCXP_TOKEN_RE,
    fix_ncx_ids,
    fix_ncx_structure_doc,
    fix_pagelist_class,
    strip_nav_stub_items,
    strip_ncx_broken_fragments,
    strip_ncx_dangling_targets,
    strip_ncx_stub_navpoints,
    sync_ncx_uid,
)
from ._opf_repairs import (  # noqa: F401
    _CONTENT_MEDIA_TYPES,
    _DECLARE_MEDIA_TYPES,
    _GUIDE_REF_ELEMENT_RE,
    _GUIDE_REF_RE,
    _META_TAG_RE,
    _SVG_NS_URI,
    CONTENT_SUFFIXES,
    _ContainerRootfile,
    _discover_unambiguous_ncx_uid,
    _manifest_href_map,
    _manifest_media_type_map,
    _root_markup,
    collect_item_properties,
    declare_missing_manifest_items,
    dedupe_guides,
    dedupe_opf_entries,
    fix_container_rootfile_leading_slash,
    fix_container_version,
    fix_cover_meta,
    fix_manifest_ids,
    fix_manifest_item_properties,
    fix_manifest_media_types,
    fix_opf_dates,
    fix_opf_metadata,
    fix_opf_scheme,
    fix_package_version,
    fix_spine_mimes,
    fix_spine_toc_ref,
    fix_spine_toc_stale,
    fix_unique_identifier_wiring,
    fix_version_grammar,
    normalize_verified_media_types,
    opf_unique_id,
    package_version,
    prune_dangling_edges,
    prune_dead_spine_items,
    prune_empty_guide,
    prune_guide_refs_to,
    prune_invalid_guide_refs,
    prune_missing_guide_refs,
    prune_missing_manifest_items,
    prune_orphaned_spine,
    prune_package_self_refs,
    prune_reserved_manifest_entries,
    prune_stale_scripted,
    recover_auxiliary_spine,
    recover_uid_from_ncx,
    rewire_package_uid,
    strip_broken_guide_fragments,
    strip_empty_identifiers,
    strip_epub3_attributes,
    strip_page_map,
    strip_stub_manifest,
)
from ._package_xml import (
    _ARCHIVE_READ_ERRORS,
    _ARCHIVE_TEXT_ERRORS,
    _DC_XML,
    _DTB_UID_RE,
    _DTB_UID_RE_REV,
    _EPUB_TYPE,
    _HREF_ATTR_RE,
    _IDREF_ATTR_RE,
    _ITEM_TAG_RE,
    _NCX_XML,
    _OPF_XML,
    _ROOTFILE_TAG_RE,
    _SPINE_ITEM_RE,
    _SRC_ATTR_RE,
    _XHTML_XML,
    _XML_ID,
    _XML_ID_RE,
    _parse_static_xml,
    _quoted_attrs,
    _read_static_xml,
    _structural_package,
    _uid_text_eq,
)
from ._protection import require_repairable
from ._references import (
    _URL_SCHEME_RE,
    _XML_ATTR_ENTITIES,
    _decode_numeric_refs,
    _delim_variant_target,
    _local_archive_path,
    _norm_fragment,
    _resolve_href,
    encode_bracket_refs,
    encode_bracket_refs_css,
    encode_delim_refs,
    encode_delim_refs_css,
    rewrite_space_renames,
    rewrite_space_renames_css,
    space_rename_map,
)
from ._text_uri_repairs import (
    collect_unique_archive_scripts,
    encode_extended_uri_refs,
    encode_extended_uri_refs_css,
    fix_missing_scripts,
    fix_unterminated_entities,
    normalize_epub2_opf_nfc,
    normalize_epub2_text_nfc,
    reconcile_xhtml_charset_meta,
    recover_external_links,
    transcode_css_to_utf8,
)
from .pagination import (
    collect_internal_numbering,
    collect_runheads,
    detect_page_layer,
    strip_pagination_doc,
)
from .reserialize import reserialize_if_broken
from .transforms import (
    _CSS_BARE_IMPORT_RE,
    _PROTECTED_RE,
    _RENAME_CSS_URL_BARE_RE,
    _RENAME_CSS_URL_QUOTED_RE,
    _START_TAG_OR_PI_RE,
    _START_TAG_RE,
    _STYLE_BLOCK_RE,
    HTML_TRANSFORMS,
    XML_TRANSFORMS,
    _attr_escape,
    _is_invalid_ncname,
    _iter_content_markup,
    _mask_protected,
    _scan_doctype_span,
    add_img_alt,
    apply_transforms,
    body_visible_text,
    css_protected_tags,
    encode_url_spaces,
    escape_unknown_entities,
    fix_cdata_terminator,
    fix_comment_double_hyphen,
    fix_double_colon_tags,
    fix_duplicate_ids,
    fix_empty_body,
    fix_id_colons,
    fix_misnested_inline,
    fix_missing_title,
    fix_ncx_playorder,
    fix_ncx_src_fragments,
    fix_stray_close,
    fix_svg_dup_ids,
    fix_unbound_prefixes,
    fix_unclosed_inline,
    fix_unterminated_attr,
    has_image_element,
    is_bare_fragment,
    outside_protected_map,
    outside_raw_text_map,
    raw_text_element,
    strip_broken_tags,
    strip_invalid_attributes,
    strip_invalid_value,
    strip_presentational_attrs,
    style_block_tags,
    unwrap_block_in_inline,
    unwrap_illegal_tags,
    walk_attrs,
    wrap_bare_fragment,
)
from .watermark import strip_watermark_html

# The OCF-mandated content of the mimetype entry: exact bytes, no trailing newline.
MIMETYPE = b"application/epub+zip"
# The timestamp for a mimetype entry we are adding, where there is nothing to inherit.
# A constant, not the wall clock, so repairing the same book twice is byte-identical.
# 1980-01-01 is the earliest a zip can represent.
MIMETYPE_EPOCH = (1980, 1, 1, 0, 0, 0)

# Stray marker entries injected by producers (case-insensitive base name)
MARKER_NAMES = {"oceanofpdf.com"}
_OPF_MEDIA_TYPE = "application/oebps-package+xml"


def _container_rootfiles(
    container: str, names: set[str]
) -> Iterator[_ContainerRootfile]:
    """Yield existing declared renditions and their attribute value offsets."""
    for match in _START_TAG_RE.finditer(_mask_protected(container)):
        tag = match[0]
        marker = _ROOTFILE_TAG_RE.match(tag)
        if marker is None:
            continue
        attrs = {
            name: (quote, value, start, end)
            for name, quote, value, _, _, start, end in walk_attrs(tag, marker.end())
        }
        attr = attrs.get("full-path")
        if attr is None:
            continue
        quote, value, start, end = attr
        path = _xml_unescape(value, _XML_ATTR_ENTITIES)
        if not quote or path not in names:
            continue
        media_type = attrs.get("media-type")
        yield _ContainerRootfile(
            path,
            media_type[1] if media_type is not None else None,
            quote,
            match.start() + start,
            match.start() + end,
        )


def _package_rootfile(
    rootfiles: Iterable[_ContainerRootfile],
) -> _ContainerRootfile | None:
    """Choose an existing typed OPF, then an existing untyped .opf entry."""
    untyped = None
    for rootfile in rootfiles:
        if rootfile.media_type == _OPF_MEDIA_TYPE:
            return rootfile
        if (
            rootfile.media_type is None
            and untyped is None
            and rootfile.path.lower().endswith(".opf")
        ):
            untyped = rootfile
    return untyped


def _rewrite_rootfile_paths(
    container: str, rootfiles: Iterable[_ContainerRootfile], renames: dict[str, str]
) -> bytes | None:
    """Keep every rendition, updating only full-path attributes that changed."""
    parts = []
    previous = 0
    for rootfile in rootfiles:
        renamed = renames.get(rootfile.path)
        if renamed is None:
            continue
        escapes = {rootfile.quote: "&quot;" if rootfile.quote == '"' else "&apos;"}
        parts.append(container[previous : rootfile.start])
        parts.append(_xml_escape(renamed, escapes))
        previous = rootfile.end
    if not parts:
        return None
    parts.append(container[previous:])
    return "".join(parts).encode("utf-8")


def _locate_opf(z: zipfile.ZipFile) -> str | None:
    """Locate the EPUB package, not a non-EPUB alternate rendition."""
    names = z.namelist()
    try:
        container = read_archive_text(z, "META-INF/container.xml", errors="replace")
    except KeyError:
        container = ""
    rootfile = _package_rootfile(_container_rootfiles(container, set(names)))
    if rootfile is not None:
        return rootfile.path
    return next((name for name in names if name.lower().endswith(".opf")), None)


def _obfuscated_fonts(zin: EpubArchive) -> frozenset[str]:
    """Refuse a signed or encrypted book before any candidate exists (#320)."""
    opf = _locate_opf(zin)
    media_types = (
        _manifest_media_type_map(
            zin.read_text(opf, errors="replace"), posixpath.dirname(opf)
        )
        if opf
        else {}
    )
    return require_repairable(zin, media_types)


@dataclass
class RepairFlags:
    """The opt-in repair selection, one object instead of a ~25-kwarg
    signature (the roadmap's RepairFlags box, shipped v0.46.0).

    `repair_epub` and `process_book` both take one of these; the CLI builds
    it once per verb from parsed args (`cli._flags_from_args`), so the flag
    inventory is spelled out exactly twice: here (the fields) and in the
    argparse definitions. Every field is an off-by-default opt-in; the
    all-off instance IS the default pass. The plugin's bare
    `repair_epub(src, dst)` call constructs exactly that.
    """

    fix_ids: bool = False
    reserialize: bool = False
    strip_attrs: bool = False
    strip_pagination: bool = False
    strip_brokentags: bool = False
    strip_watermarks: bool = False
    strip_stub_docs: bool = False
    escape_entities: bool = False
    img_alt: bool = False
    empty_body: bool = False
    missing_title: bool = False
    id_colons: bool = False
    block_in_inline: bool = False
    invalid_value: bool = False
    illegal_tags: bool = False
    page_map: bool = False
    strip_epub3_attrs: bool = False
    wrap_blockquote_inline: bool = False
    relocate_table_filepos: bool = False
    wrap_body_inline: bool = False
    strip_empty_anchors: bool = False
    nested_anchors: bool = False
    legacy_markup: bool = False
    opf_dates: bool = False
    landmark_dupes: bool = False
    body_role: bool = False
    nav_aria_name: bool = False
    downgrade_epub3: bool = False
    prune_missing: bool = False
    declare_missing: bool = False
    strip_anchors: bool = False
    repoint_missing_paths: bool = False
    repoint_moved_fragments: bool = False
    prune_ncx_targets: bool = False
    url_spaces: bool = False
    fix_container: bool = False
    fix_container_version: bool = False
    dedupe_guides: bool = False
    normalize_zip_compression: bool = False
    transcode_xml_utf8: bool = False
    fix_media_types: bool = False
    fix_opf_scheme: bool = False
    fix_cover: bool = False
    fix_ncx_ref: bool = False
    fix_ncx_structure: bool = False
    recover_uid_from_ncx: bool = False
    prune_empty_nav: bool = False
    fix_opf_metadata: bool = False
    normalize_media_types: bool = False
    fix_ocf_hygiene: bool = False
    fix_version_grammar: bool = False
    dedupe_opf_entries: bool = False
    strip_empty_identifiers: bool = False
    fix_spine_mimes: bool = False
    comment_double_hyphens: bool = False
    svg_dup_ids: bool = False
    duplicate_ids: bool = False
    cdata_terminator: bool = False
    misnested_inline: bool = False
    stray_close: bool = False
    unterminated_attr: bool = False
    unclosed_inline: bool = False
    bare_xhtml: bool = False
    unbound_prefix: bool = False
    unique_identifier: bool = False
    rewire_package_uid: bool = False
    prune_package_self_refs: bool = False
    package_version: bool = False
    doctype: bool = False
    prune_guide_refs: bool = False
    item_properties: bool = False
    prune_stale_scripted: bool = False
    fix_svg_xlink: bool = False
    double_colon_tags: bool = False
    presentational_attrs: bool = False
    encode_ref_brackets: bool = False
    encode_ref_delims: bool = False
    strip_dead_font_faces: bool = False
    prune_missing_css_imports: bool = False
    fix_css_syntax: bool = False
    fix_legacy_css: bool = False
    fix_css_images: bool = False
    fix_svg_casing: bool = False
    fix_lang_dir: bool = False
    fix_nested_lists: bool = False
    fix_legacy_attrs: bool = False
    fix_missing_scripts: bool = False
    fix_charset_encoding: bool = False
    fix_unterminated_entities: bool = False
    normalize_epub2_nfc: bool = False
    fix_uri_refs: bool = False
    rename_case_collisions: bool = False
    prune_dead_spine: bool = False
    recover_auxiliary_spine: bool = False
    prune_orphaned_spine: bool = False


@dataclass
class RepairReport:
    """What a repair did, aggregated across the archive."""

    fixes: dict[str, int] = field(default_factory=dict)
    files_changed: int = 0
    ncx_uid_synced: bool = False
    watermark_refusals: int = 0
    # Source and output archive entry totals, captured from the archives the
    # repair itself opened: the gate feeds them to its oracle budgets, which
    # otherwise reopen each file once per side just to count names (#66).
    entry_count: int = 0
    out_entry_count: int = 0
    renamed_entries: dict[str, str] = field(default_factory=dict)

    def add(self, counts: dict[str, int]) -> None:
        for k, v in counts.items():
            self.fixes[k] = self.fixes.get(k, 0) + v

    @property
    def total(self) -> int:
        return sum(self.fixes.values()) + (1 if self.ncx_uid_synced else 0)

    def __bool__(self) -> bool:
        # A refused watermark is not a fix, but it must not vanish: a report
        # carrying only refusals is truthy so the sweep surfaces the manual-
        # repair question instead of reporting nochange.
        return self.total > 0 or self.watermark_refusals > 0


_XML_DECLARATION = re.compile(rb"<\?xml(?=\s)[^?]*\?>")
_LEGACY_XML_ENCODINGS = {"iso-8859-1": "iso-8859-1", "windows-1252": "cp1252"}


def _transcode_declared_xml(data: bytes, root_name: str) -> bytes | None:
    declaration = _XML_DECLARATION.match(data)
    if declaration is None:
        return None
    try:
        ascii_declaration = declaration[0].decode("ascii")
    except UnicodeDecodeError:
        return None
    encodings = [
        (quote, value, start, end)
        for attr, quote, value, _, _, start, end in walk_attrs(ascii_declaration, 2)
        if attr == "encoding"
    ]
    if len(encodings) != 1:
        return None
    quote, value, start, end = encodings[0]
    codec = _LEGACY_XML_ENCODINGS.get(value.lower())
    if not quote or codec is None:
        return None
    if not data.isascii():
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            pass  # The file cannot be UTF-8 with a stale legacy declaration.
        else:
            return None
    try:
        original = data.decode(codec)
    except UnicodeDecodeError:
        return None
    if original.encode(codec) != data or _root_markup(original, root_name) is None:
        return None
    return (original[:start] + "UTF-8" + original[end:]).encode("utf-8")


class _LegacyXmlArchive(EpubArchive):
    """Expose normalized XML to the normal package and content passes."""

    def __init__(self, path: Path, *, cache_bytes: int):
        self.package: str | None = None
        self.transcoded: set[zipfile.ZipInfo] = set()
        super().__init__(path, cache_bytes=cache_bytes)

    def read(self, name: str | zipfile.ZipInfo, pwd: bytes | None = None) -> bytes:
        data = super().read(name, pwd)
        item = self.getinfo(name) if isinstance(name, str) else name
        if item.filename == self.package:
            root = "package"
        elif item.filename.lower().endswith(
            CONTENT_SUFFIXES
        ) and not item.filename.upper().startswith("META-INF/"):
            root = "html"
        else:
            return data
        normalized = _transcode_declared_xml(data, root)
        if normalized is None:
            return data
        self.transcoded.add(item)
        return normalized


def _write_repaired_member(
    archive: zipfile.ZipFile,
    item: zipfile.ZipInfo,
    data: bytes,
    report: RepairReport,
    *,
    normalize_compression: bool,
    transcoded: bool,
    files_before: int,
) -> None:
    recompressed = normalize_compression and item.compress_type not in (
        zipfile.ZIP_STORED,
        zipfile.ZIP_DEFLATED,
    )
    if recompressed:
        item.compress_type = zipfile.ZIP_DEFLATED
        item.extract_version = 20
        report.add({"zip_members_recompressed": 1})
    if transcoded:
        report.add({"xml_documents_transcoded": 1})
    if (transcoded or recompressed) and report.files_changed == files_before:
        report.files_changed += 1
    archive.writestr(item, data)


# --fix-doctype: the HTM-004 lane (the 2026-11-03 triage, 135 books in two
# shapes: EPUB3 packages carrying XHTML 1.1 doctypes, EPUB2 packages carrying
# XHTML 1.0 or none). The expected form is package-profile-driven, matching
# epubcheck's own expectation strings verbatim.
_XHTML11_DOCTYPE = (
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
    '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
)


def fix_doctype(text: str, major: int | None) -> tuple[str, int]:
    """Replace one content document's DOCTYPE when it carries a public
    identifier its package profile forbids (the HTM-004 repair).

    EPUB 3 requires any DOCTYPE to be ``<!DOCTYPE html>`` -- an XHTML 1.x
    public doctype on an EPUB3 document is a spec violation and an oracle
    finding. EPUB 2's OPS content docs are XHTML 1.1; an XHTML 1.0 public
    doctype there is the census's second flagged shape (Hound of the
    Baskervilles: found 1.0 Strict, expected XHTML 1.1). Whitespace-
    normalized equality decides no-op, and an internal subset is left
    alone (the subset declares entities; replacing it changes what the
    parser resolves). An unknown package version licenses nothing.

    An ABSENT doctype is deliberately not filled in (v0.62.0 tightening,
    after the first whole-library firing census): a missing DOCTYPE is
    legal in both profiles and epubcheck tolerates it -- the census's
    found-"" carriers are a minority the oracle flags for its own reasons
    no byte predicate can predict -- so insertion measured flat on ~2,400
    of the 2,545 books the first firing swept, never converged (an equal
    book never applies, so every future sweep refired), and risked
    unmasking by licensing the strict DTD on docs that parsed loosely.
    Fires only where the declaration exists and is wrong.
    """
    if major is None:
        return text, 0
    expected = "<!DOCTYPE html>" if major >= 3 else _XHTML11_DOCTYPE
    span = _scan_doctype_span(text)
    if span is None:
        # absent: legal in both profiles; see the docstring
        return text, 0
    start, end = span
    existing = text[start:end]
    if " ".join(existing.split()) == " ".join(expected.split()):
        return text, 0
    if "[" in existing:
        # an internal subset declares entities: swapping the doctype would
        # silently change what the parser resolves (fix-cdata-terminator's
        # neighbour). Leave measured.
        return text, 0
    return f"{text[:start]}{expected}{text[end:]}", 1


_XLINK_NS_URI = "http://www.w3.org/1999/xlink"


def fix_svg_xlink(text: str) -> tuple[str, int]:
    """Bind XLink at a standalone SVG root when an actual use is unbound."""
    root = _root_markup(text, "svg")
    if root is None:
        return text, 0
    prefix, sep, _ = root["name"].rpartition(":")
    xmlns = f"xmlns:{prefix}" if sep else "xmlns"
    root_attrs = {key: value for key, _, value, *_ in walk_attrs(root[0], 1)}
    if root_attrs.get(xmlns) != _SVG_NS_URI or "xmlns:xlink" in root_attrs:
        return text, 0
    scopes: list[tuple[str, bool]] = []
    unbound = False
    for tag, end, _ in _iter_content_markup(text):
        name = tag["name"]
        if name is None:
            continue
        if tag["close"]:
            if not scopes or scopes.pop()[0] != name:
                return text, 0
            continue
        attrs = {key: value for key, _, value, *_ in walk_attrs(tag[0], 1)}
        bound = scopes[-1][1] if scopes else False
        if "xmlns:xlink" in attrs:
            if attrs["xmlns:xlink"] != _XLINK_NS_URI:
                return text, 0
            bound = True
        if not bound and (
            name.startswith("xlink:") or any(key.startswith("xlink:") for key in attrs)
        ):
            unbound = True
        if not tag[0].endswith("/>") and end == tag.end():
            scopes.append((name, bound))
    if scopes or not unbound:
        return text, 0
    offset = root.end("name")
    candidate = text[:offset] + f' xmlns:xlink="{_XLINK_NS_URI}"' + text[offset:]
    if re.search(
        r"<!\s*(?:DOCTYPE|ENTITY)\b", _mask_protected(candidate), re.IGNORECASE
    ):
        return text, 0
    try:
        parsed = ET.fromstring(candidate)
    except (ET.ParseError, ValueError):
        return text, 0
    if parsed.tag != f"{{{_SVG_NS_URI}}}svg":
        return text, 0
    return candidate, 1


def generate_container(opf_path: str) -> str:
    """The standard META-INF/container.xml pointing at the located OPF.

    Byte-deterministic: the same OPF path always yields the same bytes (the
    model is upstream calibre's initialize_container). The entry itself is
    written with the constant epoch timestamp, so repairing one book twice
    is byte-identical. The path is book-controlled (it is a zip entry name)
    and lands in a double-quoted XML attribute, so it is escaped: without
    this, an OPF named like ``Tom & Jerry.opf`` would install a fresh
    fatal into a book the repair just fixed.
    """
    safe_path = _xml_escape(opf_path, {'"': "&quot;"})
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        f'    <rootfile full-path="{safe_path}" '
        'media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )


_PLACEHOLDER_IMAGES = (
    (b"\xff\xd8\xff", ".jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", ".png", "image/png"),
    (b"GIF87a", ".gif", "image/gif"),
    (b"GIF89a", ".gif", "image/gif"),
)


def _peek_member(archive: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        with archive.open(name) as entry:
            return entry.read(8)
    except (KeyError, zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError):
        return None


def _plan_placeholder_images(
    archive: zipfile.ZipFile, opf_text: str, opf_dir: str, renames: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Plan the image and manifest edits together against the source layout."""
    declarations: Counter[str] = Counter()
    candidates: set[str] = set()
    for tag in _ITEM_TAG_RE.finditer(_PROTECTED_RE.sub(" ", opf_text)):
        attrs = {
            name.lower(): value
            for name, quote, value, *_ in walk_attrs(tag[0], 1)
            if quote
        }
        resolved = _resolve_href(opf_dir, attrs.get("href", ""))
        if resolved is None:
            continue
        declarations[resolved] += 1
        if (
            attrs.get("media-type") == "application/octet-stream"
            and posixpath.splitext(resolved)[1].lower() in ("", ".unknown")
            and not resolved.upper().startswith("META-INF/")
        ):
            candidates.add(resolved)
    if not candidates:
        return {}, {}

    names = archive.namelist()
    raw_by_path = {_norm_path(raw): raw for raw in names}
    entries = Counter(map(_norm_path, names))
    occupied = entries.keys() | {_norm_path(name) for name in renames.values()}
    planned: dict[str, tuple[str, str, str]] = {}
    targets: Counter[str] = Counter()
    for path in sorted(candidates):
        if entries[path] != 1 or declarations[path] != 1:
            continue
        raw = raw_by_path[path]
        head = _peek_member(archive, raw)
        if head is None:
            continue
        for magic, extension, media_type in _PLACEHOLDER_IMAGES:
            if head.startswith(magic):
                stem, suffix = posixpath.splitext(renames.get(raw, raw))
                # A percent-encoded dot is part of the raw spelling; do not
                # infer which bytes of that spelling constitute the suffix.
                if suffix.lower() not in ("", ".unknown") or (
                    not suffix and path.lower().endswith(".unknown")
                ):
                    break
                target = stem + extension
                normalized = _norm_path(target)
                if normalized not in occupied:
                    planned[path] = (raw, target, media_type)
                    targets[normalized] += 1
                break

    image_renames: dict[str, str] = {}
    media_types: dict[str, str] = {}
    for path, (raw, target, media_type) in planned.items():
        if targets[_norm_path(target)] == 1:
            image_renames[raw] = target
            media_types[path] = media_type
    return image_renames, media_types


_EPUB_PREFIX_DECL_RE = re.compile(r"([\w.-]+):\s+\S+")


def strip_orphan_prefixes(
    text: str, hazards: frozenset[str] = frozenset()
) -> tuple[str, int]:
    """Drop an ``epub:prefix`` whose vocabularies nothing uses any more.

    The semantic scrub removes the ``epub:type`` values that a declaration
    served, and EPUB 2 rejects the declaration itself (RSC-005, issue #271).
    It stays when any other attribute still holds a name from one of its
    vocabularies, when a stylesheet tests it, and in a document with a script.
    """
    view = _mask_protected(text)
    if "epub:prefix" not in view or "attr:prefix" in hazards:
        return text, 0
    if re.search(r"<script[\s/>]", view, re.IGNORECASE):
        return text, 0
    if "attr:prefix" in style_hazards(*_STYLE_BLOCK_RE.findall(text)):
        return text, 0
    declared: set[str] = set()
    values: list[str] = []
    cuts: list[tuple[int, int]] = []
    for tag in _START_TAG_RE.finditer(view):
        for name, quote, value, start, end, *_ in walk_attrs(tag[0], 1):
            if name != "epub:prefix":
                values.append(value)
            elif not quote:
                return text, 0
            else:
                declared.update(_EPUB_PREFIX_DECL_RE.findall(value))
                cuts.append((tag.start() + start, tag.start() + end))
    used = {word.partition(":")[0] for value in values for word in value.split()}
    if declared & used:
        return text, 0
    for start, end in reversed(cuts):
        text = text[:start].rstrip() + text[end:]
    return text, len(cuts)


# The EPUB3/HTML5 semantic elements an EPUB2 (XHTML 1.1) document cannot
# carry. Each becomes a div, which also allows a figcaption to retain
# block children such as paragraphs. nav joined on a named finding (RSC-005 "element nav not allowed
# anywhere", the EPUB3-on-EPUB2 conversion class: 2026-11-23, the Morimoto
# cookbook's toc/landmarks/page-list navs) and follows the same rules as
# section: the children are block-level and stay untouched, the semantic
# name lands in class as the styling hook, and a stylesheet that styles the
# name as an element selector protects it book-wide. header joined the same
# day through the unmasking door: epubcheck never reported it while the
# enclosing illegal <section> held the file's parse, so the source census
# showed no header findings -- the section→div repair surfaced 91 of them
# (RSC-005 "element header not allowed anywhere"), and one gate pass must
# converge, not trade one named class for another.
EPUB3_DOWNGRADE_TAGS = {
    "figure": "div",
    "figcaption": "div",
    "section": "div",
    "nav": "div",
    "header": "div",
}


def _append_class(attrs: str, name: str) -> str:
    """Add `name` to the class attribute in `attrs` (existing classes kept)."""
    # Whitespace-anchored (issue #32): a bare `class=` also matched inside
    # `data-class=`, appending the semantic hook to arbitrary data and
    # leaving the element's real class attribute untouched.
    class_re = re.compile(r"""((?:^|\s)class=)(?:\"([^\"]*)\"|'([^']*)')""")
    m = class_re.search(attrs)
    if m:
        existing = m.group(2) if m.group(2) is not None else m.group(3)
        quote = '"' if m.group(2) is not None else "'"
        merged = f"{existing} {name}".strip()
        prefix = m.group(1)
        return class_re.sub(
            lambda _: f"{prefix}{quote}{merged}{quote}",
            attrs,
            count=1,
        )
    return f'{attrs} class="{name}"'


def downgrade_epub3_tags(
    text: str, protected_tags: frozenset[str] = frozenset()
) -> tuple[str, int]:
    """Downgrade EPUB3/HTML5 semantic elements to their EPUB2 equivalents.

    `<figure>` becomes a `<div class="figure ...">`, `<figcaption>` a
    `<div class="figcaption ...">`, `<section>` a `<div class="section ...">`,
    `<nav>` a `<div class="nav ...">`; existing classes are kept so
    class-selector stylesheets keep working, and the semantic name is
    appended as the styling hook. Names in
    `protected_tags` (element-selector references in the book's stylesheets,
    see transforms.css_protected_tags with tags=EPUB3_DOWNGRADE_TAGS) are left
    untouched: if a book styles `figure { ... }`, downgrading it would change
    how the text renders, so preservation wins — and the book keeps its
    RSC-005 findings, which is the honest outcome.

    Comments and CDATA are never rewritten (issue #32: the pass ran unshielded
    `re.sub` over the whole document, downgrading markup inside commented-out
    sections and counting phantom transforms); the whole downgrade runs
    through outside_protected_map like every other markup transform.
    """

    def fix(part: str) -> tuple[str, int]:
        count = 0
        for tag, new in EPUB3_DOWNGRADE_TAGS.items():
            if tag in protected_tags:
                continue

            def repl_open(m: re.Match, tag: str = tag, new: str = new) -> str:
                nonlocal count
                attrs = m.group(1)
                self_close = attrs.rstrip().endswith("/")
                if self_close:
                    attrs = attrs.rstrip()[:-1]
                count += 1
                return f"<{new}{_append_class(attrs, tag)}{'/' if self_close else ''}>"

            def repl_end(m: re.Match, new: str = new) -> str:
                nonlocal count
                count += 1
                return f"</{new}>"

            # quote-aware attrs group (same shape as the manifest matchers): a
            # `>` inside an attribute value must not end the tag early. The
            # branches overlap ([^>] also matches quotes), so the possessive
            # `*+` bounds the re-partitioning that spun CPU on failing
            # candidates in 0.41.0 (see transforms.unwrap_block_in_inline).
            part = re.sub(
                rf"""<{tag}\b((?:"[^"]*"|'[^']*'|[^>])*+)>""",
                repl_open,
                part,
                flags=re.IGNORECASE,
            )
            part = re.sub(rf"</{tag}\s*>", repl_end, part, flags=re.IGNORECASE)
        return part, count

    return outside_protected_map(text, fix)


# ---------------------------------------------------------------------------
# Broken-reference repairs (Phase 12, all opt-in). The well-formedness fixes
# rewrite what is already there; these remove references the archive cannot
# satisfy: manifest items, stylesheets, images and anchors pointing at absent
# files, fragments no target document defines, and URL references a strict
# reader cannot resolve. Every removal is epubcheck-visible, so all three ride
# the normal gate.

# Schemes a reader can actually resolve; everything else in an anchor
# (kindle:embed:, file:, scrivcmt:) is a dead reference. Fixed, documented
# set: extend only with a named epubcheck finding, never speculatively.
_RESOLVABLE_SCHEMES = {"http", "https", "mailto"}


# Removes the href attribute (with its leading whitespace) from a tag body.
_DROP_HREF_ATTR_RE = re.compile(r"""\s+href\s*=\s*(?:"[^"]*"|'[^']*')""", re.IGNORECASE)
_ALT_ATTR_RE = re.compile(
    r"""(?:^|\s)alt\s*=\s*(["'])((?:(?!\1).)*)\1""", re.IGNORECASE
)
# The media/reference elements beyond img and link (issue #70's complete
# resource graph): an `<audio src>`, a `<video src>` and its `poster`, a
# `<source src>`, an `<object data>`, and an SVG `<image>` whose target
# rides `href` (SVG 2) or `xlink:href` (SVG 1.1) reference archive files
# exactly the way an img src does, and every one of them used to miss the
# undeclared census and the prune.
_MEDIA_REF_TAG_RE = re.compile(
    r"""<(audio|video|source|object|image)(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/?)>""",
    re.IGNORECASE | re.DOTALL,
)
_MEDIA_REF_ATTRS = {
    "audio": ("src",),
    "video": ("src", "poster"),
    "source": ("src",),
    "object": ("data",),
    "image": ("href",),
}
# The media elements' own reference attributes, compiled once per name:
# poster and data are their own attributes, a src search does not answer
# for them.
_MEDIA_ATTR_RES = {
    attr: re.compile(
        rf"""(?:^|\s){attr}\s*=\s*(["'])((?:(?!\1).)*)\1""",
        re.IGNORECASE,
    )
    for attr in ("src", "poster", "data")
}
# SVG 1.1 spells the image target `xlink:href`; the plain `href` accessor
# cannot see it (the character before `href` is a colon, not whitespace).
_XLINK_HREF_ATTR_RE = re.compile(
    r"""(?:^|\s)(?:[\w.-]+:)?href\s*=\s*(["'])((?:(?!\1).)*)\1""",
    re.IGNORECASE,
)
# Bare-string `@import "sheet.css";` (no url() wrapper): the quoted form of
# the CSS import, distinct from the url() iterator the dead-font rule reads.
# Quote-aware start-tag matchers for the elements the prune touches — same
# shape as transforms._VOID_RE, so a '>' inside an attribute value cannot end
# the tag early.
_LINK_TAG_RE = re.compile(
    r"""<link(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/?)>""",
    re.IGNORECASE | re.DOTALL,
)
_ANCHOR_TAG_RE = re.compile(
    r"""<a(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/?)>""", re.IGNORECASE | re.DOTALL
)
_PRUNE_IMG_TAG_RE = re.compile(
    r"""<img(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/?)>""",
    re.IGNORECASE | re.DOTALL,
)


def _iter_css_imports(css: str) -> list[str]:
    """The bare-string `@import "sheet.css";` targets of a CSS fragment. The
    url() form is the url iterator's territory; only the quoted-string form
    needs this (issue #70's complete resource graph)."""
    return [m.group(3) for m in _CSS_BARE_IMPORT_RE.finditer(css)]


def _iter_css_urls(css: str):
    """Every url() target in a CSS fragment: group 3 of the quoted form, but
    group 2 of the bare form (whose group 3 is the closing paren)."""
    for um in _RENAME_CSS_URL_QUOTED_RE.finditer(css):
        yield um.group(3)
    for um in _RENAME_CSS_URL_BARE_RE.finditer(css):
        yield um.group(2)


def _collect_undeclared_urls(
    text: str, doc_dir: str, declared: frozenset[str], present: frozenset[str]
) -> set[str]:
    """The src/href/url() targets this document references that exist in the
    archive but not in the manifest. Scheme-carrying references, fragments,
    raw-space names (the --encode-url-spaces shape), and unresolvable
    spellings are skipped: this repair never guesses."""
    found: set[str] = set()
    for m in _PRUNE_IMG_TAG_RE.finditer(text):
        sm = _SRC_ATTR_RE.search(m.group(1))
        if sm:
            found.add(sm.group(2))
    for m in _LINK_TAG_RE.finditer(text):
        hm = _HREF_ATTR_RE.search(m.group(1))
        if hm:
            found.add(hm.group(2))
    for m in _MEDIA_REF_TAG_RE.finditer(text):
        attrs = m.group(2)
        for attr in _MEDIA_REF_ATTRS[m.group(1).lower()]:
            am = (
                _XLINK_HREF_ATTR_RE.search(attrs)
                if attr == "href"
                else _MEDIA_ATTR_RES[attr].search(attrs)
            )
            if am:
                found.add(am.group(2))
    for sm in _STYLE_BLOCK_RE.finditer(text):
        found.update(_iter_css_urls(sm.group(1)))
        found.update(_iter_css_imports(sm.group(1)))
    out: set[str] = set()
    for ref in found:
        if not ref or "#" in ref or " " in ref or _URL_SCHEME_RE.match(ref):
            continue
        resolved = _resolve_href(doc_dir, ref)
        if resolved is None or resolved in declared:
            continue
        if resolved is not None and resolved in present:
            out.add(resolved)
    return out


def collect_undeclared_resources(
    zin: zipfile.ZipFile, opf_text: str, opf_dir: str, present: frozenset[str]
) -> frozenset[str]:
    """Every archive-present, manifest-absent resource the book references:
    content <img src> and <link href>, inline <style> url()s, stylesheet
    url()s, and OPF guide <reference href>s. The caller runs it once per
    book (the prune's whole-book-property pattern) and hands the result to
    declare_missing_manifest_items. Non-UTF-8 documents are skipped (their
    references are nobody's guess)."""
    declared: set[str] = set()
    masked_opf = _mask_protected(opf_text)
    for m in _ITEM_TAG_RE.finditer(masked_opf):
        hm = _HREF_ATTR_RE.search(m.group(0))
        if hm:
            resolved = _resolve_href(opf_dir, hm.group(2))
            if resolved is not None:
                declared.add(resolved)

    def resolvable(ref: str, doc_dir: str) -> str | None:
        if not ref or "#" in ref or " " in ref or _URL_SCHEME_RE.match(ref):
            return None
        resolved = _resolve_href(doc_dir, ref)
        if resolved is not None and resolved in present and resolved not in declared:
            return resolved
        return None

    targets: set[str] = set()
    for m in _GUIDE_REF_RE.finditer(masked_opf):
        hm = _HREF_ATTR_RE.search(m.group(0))
        if hm:
            r = resolvable(hm.group(2), opf_dir)
            if r:
                targets.add(r)
    for item in zin.infolist():
        low = item.filename.lower()
        try:
            text = read_archive_text(zin, item)
        except _ARCHIVE_TEXT_ERRORS:
            continue
        doc_dir = posixpath.dirname(item.filename)
        if low.endswith(CONTENT_SUFFIXES) or low.endswith(".svg"):
            # svg rides the same reference census (an `<image xlink:href>`
            # targets an archive file exactly like an img src; the HTML
            # transforms stay off it, this is the reference scan only)
            targets |= _collect_undeclared_urls(text, doc_dir, declared, present)
        elif low.endswith((".css", ".xpgt")):
            for ref in _iter_css_urls(text):
                r = resolvable(ref, doc_dir)
                if r:
                    targets.add(r)
            for ref in _iter_css_imports(text):
                r = resolvable(ref, doc_dir)
                if r:
                    targets.add(r)
    return frozenset(targets)


# ---- --strip-dead-font-faces: the CSS-side dead @font-face drop (issue #27).
# ebook-convert azw3->epub carries the source's @font-face declarations but
# NOT the font payloads they reference, filling the page_styles sheets with
# url(styles/XXXXXXXXXXXXXXXX) placeholders the archive cannot resolve: one
# RSC-007 per dead reference, 149/316/159/450 errors across the four
# converter outputs that found the class. The manifest prune cannot answer
# (there is no item: the OPF never declared the fonts) and the gate's --all
# never converges, because the references live in CSS url(), not markup. A
# @font-face block whose EVERY url() misses the archive is dead by
# construction -- the font never loaded, so the fallback rendering is what
# the file already does -- and dropping the block is rendering-neutral.
# One live url() keeps the whole block; a block with no url() at all
# (src: local(...) spellings) is not this class.

_FONT_FACE_BLOCK_RE = re.compile(r"@font-face\b[^{}]*\{[^{}]*\}", re.IGNORECASE)
# Plain CSS comments are NOT XML comments: _PROTECTED_RE covers `<!-- -->`
# and CDATA only, so a commented-out @font-face needs its own span check
# (the issue #21 lesson: comment-hidden markup must never count -- dropping
# it is a byte change epubcheck cannot measure and other flags' gains would
# carry into the applied candidate).
_CSS_COMMENT_SPAN_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


# CSS Syntax escapes precede URL parsing. A hex escape includes at most one
# following CSS whitespace character, with CRLF treated as a single newline.
_CSS_ESCAPE = r"\\(?:[0-9a-fA-F]{1,6}(?:\r\n|[ \t\r\n\f])?|\r\n|[\s\S])"
_CSS_ESCAPE_RE = re.compile(_CSS_ESCAPE)
_CSS_STRING = (
    rf"""(?:"(?:{_CSS_ESCAPE}|[^"\\\r\n\f])*+"|'(?:{_CSS_ESCAPE}|[^'\\\r\n\f])*+')"""
)
_CSS_TRIVIA = r"(?:[ \t\r\n\f]++|/\*[^*]*+(?:\*(?!/)[^*]*+)*+\*/)*+"
_CSS_TRIVIA_RE = re.compile(_CSS_TRIVIA)
_CSS_IMPORT_TARGET_RE = re.compile(
    rf"""@import(?![\w\\-]){_CSS_TRIVIA}(?:(?P<string>{_CSS_STRING})|"""
    rf"""url\({_CSS_TRIVIA}(?P<url>{_CSS_STRING}|(?:{_CSS_ESCAPE}|[^ \t\r\n\f()'"\\])*+){_CSS_TRIVIA}\))""",
    re.IGNORECASE,
)
_CSS_PRELUDE_RE = re.compile(
    rf"""@(?:charset{_CSS_TRIVIA}{_CSS_STRING}|layer(?![\w\\-])[-\w., \t\r\n\f]+){_CSS_TRIVIA};""",
    re.IGNORECASE,
)
_CSS_IMPORT_TAIL_RE = re.compile(
    rf"""{_CSS_TRIVIA}(?P<media>[a-zA-Z0-9_():.,/<>= \t\r\n\f-]*?);"""
)


def _unescape_css_url(value: str) -> str:
    def replace(escape: re.Match[str]) -> str:
        token = escape[0][1:]
        hex_digits = token.rstrip(" \t\r\n\f")
        if re.fullmatch(r"[0-9a-fA-F]{1,6}", hex_digits):
            cp = int(hex_digits, 16)
            return (
                chr(cp)
                if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF
                else "\ufffd"
            )
        return "" if token in ("\n", "\r", "\r\n", "\f") else token

    return _CSS_ESCAPE_RE.sub(replace, value)


def prune_missing_css_imports(
    text: str, directory: str, present: frozenset[str]
) -> tuple[str, int]:
    """Remove missing local imports in the active prefix of a stylesheet."""
    pos = 1 if text.startswith("\ufeff") else 0
    kept = []
    cursor = 0
    folded_paths = {path.casefold() for path in present}
    count = 0
    while True:
        # Imports following a rule block or another at-rule are inactive.
        pos = _CSS_TRIVIA_RE.match(text, pos).end()
        prelude = _CSS_PRELUDE_RE.match(text, pos)
        if prelude:
            pos = prelude.end()
            continue
        target = _CSS_IMPORT_TARGET_RE.match(text, pos)
        if target is None:
            break
        tail = _CSS_IMPORT_TAIL_RE.match(text, target.end())
        if tail is None:
            break
        media = tail["media"]
        depth = 0
        for char in media:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth < 0:
                    break
        if depth:
            break
        raw = target["string"] or target["url"]
        value = _unescape_css_url(raw[1:-1] if raw.startswith(("'", '"')) else raw)
        path = re.split(r"[?#]", value, maxsplit=1)[0]
        if (
            path
            and not path.startswith(("/", "\\"))
            and not _URL_SCHEME_RE.match(path)
            and not any(c in path for c in ("\\", "\ufffd", "\x00"))
            and not re.search(r"(^|[^-\w])layer(?:\W|$)", media, re.IGNORECASE)
            and "/*" not in text[pos : tail.end()]
        ):
            location = _norm_path(posixpath.join(directory, path))
            if (
                not location.startswith("../")
                and location.casefold() not in folded_paths
            ):
                kept.append(text[cursor:pos])
                cursor = tail.end()
                count += 1
        pos = tail.end()
    kept.append(text[cursor:])
    return "".join(kept), count


def strip_dead_font_faces(
    css: str, css_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Drop every ``@font-face`` block whose ``url()`` references all miss
    the archive (issue #27). Resolution walks the same helper the reference
    repairs resolve with (``_resolve_href``: XML entities then RFC 3986
    percent, relative to the stylesheet's directory, norm-normalized like
    the existence set). A reference carrying a scheme, a fragment, or a raw
    space is not provably dead and keeps its block: this repair never
    guesses. XML comments/CDATA (outside_protected_map) and plain CSS
    comments (the span check) are never rewritten."""

    def fix(part: str) -> tuple[str, int]:
        n = 0
        css_comments = (
            [(m.start(), m.end()) for m in _CSS_COMMENT_SPAN_RE.finditer(part)]
            if "/*" in part
            else []
        )

        def repl(m: re.Match) -> str:
            nonlocal n
            block = m.group(0)
            # ANY comment span intersecting the match refuses the drop: a
            # `}` inside a comment truncates the flat-brace match short, and
            # dropping a truncated "block" would leave comment garbage in
            # the stylesheet (the #21/#32 comment-blindness class)
            if any(a < m.end() and m.start() < b for a, b in css_comments):
                return block
            urls = list(_iter_css_urls(block))
            if not urls:
                return block
            for ref in urls:
                # first #/? starts fragment/query (the issue #26 oracle
                # model): a query-carrying url whose path portion exists is
                # a LIVE reference, never this class
                if not ref.strip() or "#" in ref or "?" in ref or " " in ref:
                    return block
                if _URL_SCHEME_RE.match(ref):
                    return block
                resolved = _resolve_href(css_dir, ref)
                if resolved is not None and resolved in present:
                    return block
            n += 1
            return ""

        return _FONT_FACE_BLOCK_RE.sub(repl, part), n

    return outside_protected_map(css, fix)


# ---- --strip-stub-docs: the lossy drop of repeated placeholder spine docs.
# The conservative identity rule mirrors the emptytext analyzer's
# placeholder-stub signals (audit.py): a stub is short but not blank, the
# SAME text repeats across several spine docs, and it dominates a real
# fraction of the spine. One shared placeholder class per book, only.

PLACEHOLDER_STUB_MIN = 12
PLACEHOLDER_STUB_MAX = 600
STUB_MIN_REPEAT = 3
STUB_MIN_FRAC = 0.30


def detect_stub_docs(z: zipfile.ZipFile, opf_text: str, opf_dir: str) -> frozenset[str]:
    """The stub docs this repair may drop: spine content documents whose
    entire visible BODY text is one identical short placeholder repeated
    across STUB_MIN_REPEAT docs and at least STUB_MIN_FRAC of the spine.

    Refusals (empty set): no repeated short class, or the class IS the whole
    spine (that book is EMPTY: it needs a re-source, never a repair). A doc
    that cannot be read is never a stub, and an image-carrier page (an
    <img>/<image> present, whatever short text it carries) is furniture,
    never a stub: dropping it would delete real illustrations (the Great
    Change divider-page misfire, 2026-10-05) or the book's own cover (the
    oceanofpdf ad shells stamp placeholder text onto every page they gut,
    2026-11-23). Carriers stay out of the license count and out of the
    returned set even when their text matches the class. Returns resolved
    archive paths so the manifest, NCX, nav, and archive-copy passes agree
    on the targets.
    """
    from collections import Counter

    spine_ids = [m.group(3) for m in _IDREF_ATTR_RE.finditer(opf_text)]
    if not spine_ids:
        return frozenset()
    id_to_href = _manifest_href_map(opf_text, opf_dir)
    nameset = set(z.namelist())
    hrefs = [id_to_href.get(i) for i in spine_ids]
    texts: list[str] = []
    carriers: list[bool] = []
    for h in hrefs:
        doc = ""
        if h and h in nameset:
            try:
                doc = read_archive_text(z, h, errors="replace")
            except Exception:
                doc = ""
        if doc:
            body = body_visible_text(doc)
            texts.append(body)
            carriers.append(has_image_element(doc))
        else:
            texts.append("")
            carriers.append(False)
    counts = Counter(
        t
        for t, carrier in zip(texts, carriers, strict=True)
        if not carrier and PLACEHOLDER_STUB_MIN <= len(t) <= PLACEHOLDER_STUB_MAX
    )
    if not counts:
        return frozenset()
    stub_text, n = counts.most_common(1)[0]
    if n < STUB_MIN_REPEAT or n / len(texts) < STUB_MIN_FRAC:
        return frozenset()
    if n == len(texts):
        return frozenset()  # every doc is the same stub: EMPTY book, re-source
    return frozenset(
        hrefs[i]
        for i, t in enumerate(texts)
        if t == stub_text and not carriers[i] and hrefs[i]
    )


def prune_dead_links(
    text: str, doc_dir: str, present: frozenset[str]
) -> tuple[str, int]:
    """Drop `<link ...>` elements whose href target is absent from the archive.

    The Swann's Way shape: 29 documents link `../page-template.xpgt` (an
    Adobe InDesign page template) that the converter never copied in — 29
    identical RSC-007s. A link element carries no visible content, so removing
    the dead reference changes nothing a reader can see. External schemes are
    never touched.
    """

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            hm = _HREF_ATTR_RE.search(m.group(1))
            if not hm:
                return m.group(0)
            resolved = _resolve_href(doc_dir, hm.group(2))
            if resolved is None or resolved in present:
                return m.group(0)
            count += 1
            return ""

        return _LINK_TAG_RE.sub(repl, part), count

    return outside_protected_map(text, fix)


def strip_missing_file_hrefs(
    text: str, doc_dir: str, present: frozenset[str]
) -> tuple[str, int]:
    """Remove the href attribute from anchors pointing at files the archive
    does not contain; the anchor element and its inner text stay."""

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            tag = m.group(0)
            drops: list[tuple[int, int]] = []
            for name, quote, value, attr_start, attr_end, _, _ in walk_attrs(tag, 2):
                if not quote or name.lower() != "href":
                    continue
                resolved = _resolve_href(doc_dir, value)
                if resolved is None or resolved in present:
                    continue
                ws_start = attr_start
                while ws_start > 2 and tag[ws_start - 1].isspace():
                    ws_start -= 1
                drops.append((ws_start, attr_end))
                break
            if not drops:
                return tag
            count += 1
            a, b = drops[0]
            return tag[:a] + tag[b:]

        return _ANCHOR_TAG_RE.sub(repl, part), count

    return outside_protected_map(text, fix)


def strip_missing_media_refs(
    text: str, doc_dir: str, present: frozenset[str]
) -> tuple[str, int]:
    """Remove the missing-file reference attributes of the media elements
    (audio/video `src`, video `poster`, source `src`, object `data`, svg
    `image` href/xlink:href): a file the archive does not contain never
    plays or renders, and the attribute is what epubcheck's RSC-007 names.
    The element itself stays: video and object carry fallback content the
    reader shows instead, so dropping the element would delete text the
    author wrote (the img prune's unwrap shape does not transfer -- those
    elements' fallback is their content). Scheme-carrying, fragment, and
    raw-space values are skipped, the census's refusal rules."""

    def fix(part: str) -> tuple[str, int]:
        count = 0

        def repl(m: re.Match) -> str:
            nonlocal count
            raw_tag = m.group(1)
            tag_name = raw_tag.lower()
            tag = m.group(0)
            targets = _MEDIA_REF_ATTRS[tag_name]
            start_offset = 1 + len(raw_tag)
            drops: list[tuple[int, int]] = []
            for name, quote, value, attr_start, attr_end, _, _ in walk_attrs(
                tag, start_offset
            ):
                if not quote:
                    continue
                low_name = name.lower()
                if "href" in targets:
                    matched = low_name == "href" or low_name.endswith(":href")
                else:
                    matched = low_name in targets
                if not matched:
                    continue
                resolved = _resolve_href(doc_dir, value)
                if resolved is None or resolved in present:
                    continue
                ws_start = attr_start
                while ws_start > start_offset and tag[ws_start - 1].isspace():
                    ws_start -= 1
                drops.append((ws_start, attr_end))
            if not drops:
                return tag
            count += 1
            out = tag
            for a, b in sorted(drops, reverse=True):
                out = out[:a] + out[b:]
            return out

        return _MEDIA_REF_TAG_RE.sub(repl, part), count

    return outside_protected_map(text, fix)


def _counted_map_outside_protected(
    text: str, fix: Callable[[str], tuple[str, dict[str, int]]]
) -> tuple[str, dict[str, int]]:
    total: Counter[str] = Counter()

    def apply(segment: str) -> tuple[str, int]:
        transformed, counts = fix(segment)
        total.update(counts)
        return transformed, 0

    transformed, _ = outside_protected_map(text, apply)
    return transformed, dict(total)


def prune_missing_images(
    text: str, doc_dir: str, present: frozenset[str]
) -> tuple[str, dict[str, int]]:
    """Remove or unwrap `<img>` elements whose src is absent from the archive.

    An image that is not in the archive never renders; readers show either
    nothing or the alt text. With alt text, the element is replaced by that
    text (it arrives escaped from the attribute, so the words survive);
    without, the dead element goes entirely. External schemes are untouched.
    The counters distinguish empty image drops from alt-text substitutions.
    """

    def fix_part(part: str) -> tuple[str, dict[str, int]]:
        counts: dict[str, int] = {}

        def repl(m: re.Match) -> str:
            attrs = m.group(1)
            sm = _SRC_ATTR_RE.search(attrs)
            if not sm:
                return m.group(0)
            resolved = _resolve_href(doc_dir, sm.group(2))
            if resolved is None or resolved in present:
                return m.group(0)
            am = _ALT_ATTR_RE.search(attrs)
            alt = am.group(2) if am else ""
            if alt.strip():
                key = "missing_imgs_unwrapped"
            else:
                key = "missing_imgs_pruned"
            counts[key] = counts.get(key, 0) + 1
            return alt if key == "missing_imgs_unwrapped" else ""

        return _PRUNE_IMG_TAG_RE.sub(repl, part), counts

    return _counted_map_outside_protected(text, fix_part)


def prune_missing_resources_doc(
    text: str, doc_dir: str, present: frozenset[str]
) -> tuple[str, dict[str, int]]:
    """All content-document shapes of --prune-missing-resources, in sequence."""
    text, n = prune_dead_links(text, doc_dir, present)
    counts: dict[str, int] = {"dead_links_pruned": n} if n else {}
    text, n = strip_missing_file_hrefs(text, doc_dir, present)
    if n:
        counts["missing_file_hrefs_stripped"] = n
    text, img_counts = prune_missing_images(text, doc_dir, present)
    for k, v in img_counts.items():
        counts[k] = counts.get(k, 0) + v
    text, n = strip_missing_media_refs(text, doc_dir, present)
    if n:
        counts["missing_media_refs_stripped"] = n
    return text, counts


def strip_broken_anchors_doc(
    text: str,
    doc_dir: str,
    self_ids: frozenset[str],
    ids_by_doc: dict[str, frozenset[str]],
) -> tuple[str, dict[str, int]]:
    """Strip href attributes that cannot resolve, keeping the anchor text.

    Two shapes, both epubcheck-visible:
    - href="#frag" or href="doc#frag" where the target document exists but
      does not define the fragment (RSC-020 'fragment identifier not defined'
      / RSC-012 'points to the wrong element'). The href goes; the anchor and
      its inner text stay byte-for-byte.
    - href carrying a scheme no reader resolves (kindle:embed:, file:, ...).
    A target document absent from the archive is left for
    --prune-missing-resources (file shape) or the spine-integrity report
    (whole-document shape): this fix never guesses at a repair destination.
    """

    def fix_part(part: str) -> tuple[str, dict[str, int]]:
        counts: dict[str, int] = {}

        def repl(m: re.Match) -> str:
            attrs, slash = m.group(1), m.group(2)
            hm = _HREF_ATTR_RE.search(attrs)
            if not hm:
                return m.group(0)
            href = hm.group(2)
            dead = False
            key = "nonfile_scheme_hrefs_stripped"
            sm = _URL_SCHEME_RE.match(href)
            if sm:
                dead = sm.group(0)[:-1].lower() not in _RESOLVABLE_SCHEMES
            elif "#" in href:
                target, frag = href.partition("#")[::2]
                if target:
                    ids = ids_by_doc.get(_resolve_href(doc_dir, target) or "")
                else:
                    ids = self_ids
                norm_frag = _norm_fragment(frag)
                if ids is not None and frag not in ids and norm_frag not in ids:
                    dead = True
                    key = "broken_fragment_hrefs_stripped"
            if not dead:
                return m.group(0)
            counts[key] = counts.get(key, 0) + 1
            return "<a" + _DROP_HREF_ATTR_RE.sub("", attrs, count=1) + slash + ">"

        return _ANCHOR_TAG_RE.sub(repl, part), counts

    return _counted_map_outside_protected(text, fix_part)


def convert_name_anchors_doc(text: str, epub3: bool) -> tuple[str, int]:
    """Give `<a name="x">` targets a matching `id` so fragment links into
    them resolve (issue #179: Word's HTML export names every note anchor
    `name`-only, and the anchor pass's census counts `id`/`xml:id` alone,
    so `--strip-broken-anchors` used to strip a whole note set's hrefs).
    A name converts only when it is a valid XML name that no existing id
    and no already-converted name claims; anything else keeps the current
    behavior, and its inbound hrefs strip as unresolvable. On EPUB 3 the
    obsolete `name` attribute drops in the same edit; EPUB 2 keeps both
    spellings. Idempotent: a converted anchor carries an `id`, so a
    second pass over the same document converts nothing new.
    """
    claimed = {
        _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
        for tag in _START_TAG_RE.finditer(_mask_protected(text))
        for aname, quote, value, *_ in walk_attrs(tag[0], 1)
        if quote and aname.lower() in {"id", "xml:id"}
    }

    def fix_part(part: str) -> tuple[str, dict[str, int]]:
        counts: dict[str, int] = {}
        pieces: list[str] = []
        pos = 0
        for m in _ANCHOR_TAG_RE.finditer(part):
            seen_name: tuple[str, str] | None = None
            has_id = False
            for aname, quote, value, *_ in walk_attrs(m.group(0), 1):
                low = aname.lower()
                if low in {"id", "xml:id"}:
                    # xml:id counts as identity exactly as the claimed set
                    # above does: an anchor already carrying either spelling
                    # never gains a second, disagreeing id.
                    has_id = True
                elif low == "name" and quote and seen_name is None:
                    seen_name = (value, quote)
            if has_id or seen_name is None:
                continue
            value, quote = seen_name
            if _is_invalid_ncname(value) or value in claimed:
                continue
            claimed.add(value)
            counts["anchor_name_ids_added"] = counts.get("anchor_name_ids_added", 0) + 1
            for aname, a_quote, a_value, a_start, a_end, _vs, _ve in walk_attrs(
                m.group(0), 1
            ):
                if aname.lower() != "name" or a_quote != quote or a_value != value:
                    continue
                tag = m.group(0)
                if epub3:
                    new_tag = tag[:a_start] + f"id={quote}{value}{quote}" + tag[a_end:]
                else:
                    new_tag = tag[:a_end] + f" id={quote}{value}{quote}" + tag[a_end:]
                pieces.append(part[pos : m.start()])
                pieces.append(new_tag)
                pos = m.end()
                break
        pieces.append(part[pos:])
        return "".join(pieces), counts

    return _counted_map_outside_protected(text, fix_part)


def _text_label(element: ET.Element) -> str:
    return " ".join("".join(element.itertext()).split())


def _first_heading_title(text: str) -> str | None:
    root = _parse_static_xml(text)
    if root is None or root.tag not in ("html", _XHTML_XML + "html"):
        return None
    prefix = _XHTML_XML if root.tag.startswith(_XHTML_XML) else ""
    heading_tags = {prefix + name for name in ("h1", "h2", "h3", "h4", "h5", "h6")}
    body = root.find(prefix + "body")
    if body is None:
        return None
    for element in body.iter():
        if element.tag in heading_tags and (title := _text_label(element)):
            return title
    return None


@dataclass
class _PathRecovery:
    zin: EpubArchive
    output: dict[str, str]
    source: dict[str, str]
    types: dict[str, str]
    exact: dict[str, str | None]
    folded: dict[str, str | None]
    dropped: set[str]
    doc_ids: dict[str, Counter[str] | None] = field(default_factory=dict)

    def target(self, path: str, kind: str, fragment: str) -> str | None:
        basename = posixpath.basename(path)
        candidate = (
            self.exact.get(basename)
            if basename in self.exact
            else self.folded.get(basename.casefold())
        )
        if candidate is None:
            return None
        media = self.types[candidate]
        if kind == "document":
            if media not in _CONTENT_MEDIA_TYPES:
                return None
            if candidate not in self.doc_ids:
                root = _read_static_xml(self.zin, self.source[candidate])
                self.doc_ids[candidate] = (
                    Counter(
                        value
                        for element in root.iter()
                        for value in {element.get("id"), element.get(_XML_ID)}
                        if value
                    )
                    if root is not None and root.tag in {_XHTML_XML + "html", "html"}
                    else None
                )
            ids = self.doc_ids[candidate]
            if ids is None or (fragment and ids[fragment] != 1):
                return None
        elif fragment or not (
            media == kind or (kind.endswith("/") and media.startswith(kind))
        ):
            return None
        return self.output[candidate]


def _plan_path_recovery(
    zin: EpubArchive,
    profile: _RepairProfile,
    layout: _ReferenceLayout,
    stub_renamed: set[str],
) -> _PathRecovery:
    declared = _manifest_media_type_map(
        _mask_protected(profile.text or ""), profile.directory
    )
    exact: dict[str, str | None] = {}
    folded: dict[str, str | None] = {}
    output: dict[str, str] = {}
    source: dict[str, str] = {}
    types: dict[str, str] = {}
    for item in zin.infolist():
        if item.is_dir():
            continue
        name = item.filename
        out_name = layout.renames.get(name, name)
        path = _norm_path(out_name)
        if path in stub_renamed or path.startswith(("/", "../")) or path == "..":
            continue
        basename = posixpath.basename(path)
        if not basename or path.startswith("META-INF/"):
            continue
        exact[basename] = path if basename not in exact else None
        key = basename.casefold()
        folded[key] = path if key not in folded else None
        output[path] = out_name
        source[path] = name
        types[path] = (
            declared.get(_norm_path(name))
            or _DECLARE_MEDIA_TYPES.get(posixpath.splitext(path)[1].casefold(), "")
        ).casefold()
    return _PathRecovery(zin, output, source, types, exact, folded, stub_renamed)


def _link_attrs(
    text: str, *, ncx: bool = False
) -> list[tuple[int, int, str, str, str]]:
    """Locate actual local-resource attributes without inferring a base override."""
    links: list[tuple[int, int, str, str, str]] = []
    for tag, _, _ in _iter_content_markup(text):
        if tag["name"] is None or tag["close"]:
            continue
        name = tag["name"].lower().rsplit(":", 1)[-1]
        attrs = {
            key.lower(): (quote, value, begin, end)
            for key, quote, value, _, _, begin, end in walk_attrs(tag[0], 1)
        }
        if "xml:base" in attrs or name == "base":
            return []
        if ncx:
            refs = (("src", "document"),) if name == "content" else ()
        elif name in {"a", "area"}:
            refs = (("href", "document"),)
        elif name in {"img", "image"}:
            refs = (("src", "image/"), ("href", "image/"), ("xlink:href", "image/"))
        elif (
            name == "link"
            and "stylesheet" in attrs.get("rel", ("", "", 0, 0))[1].lower().split()
        ):
            refs = (("href", "text/css"),)
        elif name == "audio":
            refs = (("src", "audio/"),)
        elif name == "video":
            refs = (("src", "video/"), ("poster", "image/"))
        else:
            refs = ()
        for attribute, kind in refs:
            if (found := attrs.get(attribute)) is not None and found[0]:
                quote, value, begin, end = found
                links.append(
                    (tag.start() + begin, tag.start() + end, quote, value, kind)
                )
    return links


def _replace_link_values(
    text: str, edits: list[tuple[int, int, str]]
) -> tuple[str, int]:
    if not edits:
        return text, 0
    pieces = []
    last = 0
    for start, end, replacement in sorted(edits):
        pieces.extend((text[last:start], replacement))
        last = end
    pieces.append(text[last:])
    return "".join(pieces), len(edits)


def _relative_link(target: str, directory: str, fragment: str, quote: str) -> str:
    path = url_quote(posixpath.relpath(target, directory or "."), safe="/")
    if fragment:
        path += "#" + url_quote(fragment, safe="")
    return _xml_escape(path, {quote: "&quot;" if quote == '"' else "&apos;"})


def _repoint_missing_paths(
    text: str, out_name: str, recovery: _PathRecovery, *, ncx: bool = False
) -> tuple[str, int]:
    directory = posixpath.dirname(out_name)
    edits = []
    for start, end, quote, value, kind in _link_attrs(text, ncx=ncx):
        decoded = _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
        path = _local_archive_path(directory, decoded)
        if (
            path is None
            or path == ".."
            or path in recovery.output
            or path in recovery.dropped
        ):
            continue
        fragment = unquote(decoded.partition("#")[2])
        target = recovery.target(path, kind, fragment)
        if target is not None and target != out_name:
            edits.append(
                (start, end, _relative_link(target, directory, fragment, quote))
            )
    return _replace_link_values(text, edits)


def _repoint_moved_fragments(
    text: str,
    out_name: str,
    ids_by_doc: dict[str, frozenset[str]],
    destinations: dict[str, str],
) -> tuple[str, int]:
    directory = posixpath.dirname(out_name)
    source = _norm_path(out_name)
    edits = []
    for start, end, quote, value, kind in _link_attrs(text):
        if kind != "document":
            continue
        decoded = _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
        path, _, raw_fragment = decoded.partition("#")
        fragment = unquote(raw_fragment)
        if not fragment or fragment not in destinations:
            continue
        old = _local_archive_path(directory, decoded) if path else source
        if old not in ids_by_doc or fragment in ids_by_doc[old]:
            continue
        target = destinations[fragment]
        prefix = (
            ""
            if _norm_path(target) == source
            else _relative_link(target, directory, "", quote)
        )
        edits.append((start, end, prefix + "#" + url_quote(fragment, safe="")))
    return _replace_link_values(text, edits)


def _package_title_sources(
    zin: EpubArchive, profile: _RepairProfile
) -> tuple[dict[str, str], str | None]:
    """Index document TOC titles in source layout and read the package fallback."""
    package = _structural_package(profile.text) if profile.text is not None else None
    if package is None:
        return {}, None
    title = next(
        (
            value
            for element in package.findall(f"./{_OPF_XML}metadata/{_DC_XML}title")
            if (value := _text_label(element))
        ),
        None,
    )
    items = package.findall(f"./{_OPF_XML}manifest/{_OPF_XML}item")
    spine = package.find(_OPF_XML + "spine")
    ncx_id = spine.get("toc") if spine is not None else None
    titles: dict[str, str] = {}
    for item in sorted(
        items, key=lambda item: "nav" not in item.get("properties", "").split()
    ):
        is_nav = "nav" in item.get("properties", "").split()
        is_ncx = (
            item.get("id") == ncx_id
            and item.get("media-type") == "application/x-dtbncx+xml"
        )
        if not (is_nav or is_ncx):
            continue
        path = _local_archive_path(profile.directory, item.get("href", ""))
        if path is None:
            continue
        nav = _read_static_xml(zin, zin.raw_names.get(path))
        if nav is None:
            continue
        if is_nav and nav.tag == _XHTML_XML + "html":
            for section in nav.iter(_XHTML_XML + "nav"):
                if "toc" in section.get(_EPUB_TYPE, "").split():
                    for link in section.iter(_XHTML_XML + "a"):
                        target = _local_archive_path(
                            posixpath.dirname(path), link.get("href", "")
                        )
                        if target and (label := _text_label(link)):
                            titles.setdefault(target, label)
        elif is_ncx and nav.tag == _NCX_XML + "ncx":
            for point in nav.findall(f"./{_NCX_XML}navMap//{_NCX_XML}navPoint"):
                content = point.find(_NCX_XML + "content")
                label = point.find(f"./{_NCX_XML}navLabel/{_NCX_XML}text")
                if content is not None and label is not None:
                    target = _local_archive_path(
                        posixpath.dirname(path), content.get("src", "")
                    )
                    if target and (name := _text_label(label)):
                        titles.setdefault(target, name)
    return titles, title


class SpineResolution(NamedTuple):
    """The spine probe's three counts: every itemref tag in the spine, how
    many of them walk itemref -> manifest item -> archive entry, and the
    dangle remainder."""

    total: int
    resolved: int
    dangles: int


def spine_resolution(src: Path) -> SpineResolution | None:
    """Probe a package's spine resolution: the spine-resolution axis the
    epubcheck count cannot see (issue #10). A repair that orphans live
    itemrefs can measure as an error reduction, and a repair that prunes
    them away can measure as an error win on the smaller book (issue #35),
    so process_book vetoes on both shapes from this one probe.

    The last hop resolves through the same helper the repair's own
    existence checks use (_resolve_href + _norm_path: unquoted, normalized),
    so both sides of the comparison read the package the same way. None
    means the package could not be probed (unreadable archive, no locatable
    OPF): the veto needs evidence and never fires on a probe failure.
    """
    try:
        with EpubArchive(src, cache_bytes=0) as z:
            opf = _locate_opf(z)
            if not opf:
                return None
            text = z.read(opf).decode("utf-8", "replace")
            opf_dir = posixpath.dirname(opf)
            present = frozenset(_norm_path(n) for n in z.namelist())
            items: dict[str, str] = {}
            for m in _ITEM_TAG_RE.finditer(text):
                tag = m.group(0)
                im = _XML_ID_RE.search(tag)
                hm = _HREF_ATTR_RE.search(tag)
                if not im or not hm:
                    continue
                resolved = _resolve_href(opf_dir, hm.group(2))
                if resolved is not None:
                    items[im.group(3)] = resolved
            dangles = 0
            total = 0
            for m in _SPINE_ITEM_RE.finditer(text):
                total += 1
                rm = _IDREF_ATTR_RE.search(m.group(0))
                if rm is None or items.get(rm.group(3)) not in present:
                    dangles += 1
            return SpineResolution(total, total - dangles, dangles)
    except _ARCHIVE_READ_ERRORS:
        # RuntimeError covers zip-encrypted entries, and zlib.error / EOFError
        # cover corrupted or truncated DEFLATE streams: a damaged book is not
        # a crash.
        return None


def ncx_uid_mismatch(src: Path) -> bool:
    """Cheaply detect NCX-001 (toc.ncx dtb:uid != OPF unique-identifier) without epubcheck."""
    try:
        with EpubArchive(src, cache_bytes=0) as z:
            opf = _locate_opf(z)
            ncx = next((n for n in z.namelist() if n.lower().endswith(".ncx")), None)
            if not opf or not ncx:
                return False
            uid = opf_unique_id(z.read(opf).decode("utf-8", "replace"))
            if not uid:
                return False
            text = _mask_protected(z.read(ncx).decode("utf-8", "replace"))
            m = _DTB_UID_RE.search(text) or _DTB_UID_RE_REV.search(text)
            # Issue #222: compare decoded values; escaped-but-equal spellings
            # are the same uid, not a mismatch to repair.
            return bool(m and not _uid_text_eq(m.group(3), uid))
    except _ARCHIVE_READ_ERRORS:
        # RuntimeError covers zip-encrypted entries, and zlib.error / EOFError
        # cover corrupted or truncated DEFLATE streams: a damaged book is not
        # a candidate, not a crash.
        return False


@dataclass
class _ContentFixCtx:
    """The book-level inputs the content-doc fix pipeline reads.

    Everything here is a whole-book property computed once before the
    archive loop (`repair_epub`): the package version the doctype fix
    targets, the stylesheet-derived protected tag sets, the pagination
    census, the stub and rename maps, and the two existence sets the
    reference rewrites and the prune consult. The anchor census reads the
    pipeline's actual output before the final anchor pass.
    """

    pkg_major: int
    book_css_tags: frozenset[str]
    downgrade_css_tags: frozenset[str]
    style_hazards: frozenset[str]
    runheads: set[str]
    delete_layer: bool
    internal_numbering: list[bool]
    stub_hrefs: frozenset[str]
    nav_documents: frozenset[str]
    doc_titles: dict[str, str]
    book_title: str | None
    # Manifest XHTML documents in source spelling; read by the fragment wrap.
    xhtml_docs: frozenset[str]
    path_recovery: _PathRecovery | None
    space_renames: dict[str, str]
    space_resolved: dict[str, str]
    present: frozenset[str]
    anchor_present: frozenset[str]
    source_present: frozenset[str] = frozenset()
    unique_images: dict[str, str] = field(default_factory=dict)
    unique_scripts: dict[str, str] = field(default_factory=dict)
    css_sheets: tuple[str, ...] = ()
    is_fxl_package: bool = False
    fxl_overrides: frozenset[str] = frozenset()
    reflowable_overrides: frozenset[str] = frozenset()


_PREPAGINATED_META_RE = re.compile(
    r"(?P<tag><(?:[\w.-]+:)?meta(?=\s)(?:\"[^\"]*\"|'[^']*'|[^>\"'])*+>)"
    r"\s*pre-paginated\s*</(?:[\w.-]+:)?meta\s*>",
    re.IGNORECASE,
)


def _fxl_layout_flags(
    opf_text: str | None, opf_dir: str
) -> tuple[bool, frozenset[str], frozenset[str]]:
    """Detect package-level and per-itemref EPUB 3.3 fixed-layout settings."""
    if not opf_text:
        return False, frozenset(), frozenset()
    masked = _mask_protected(opf_text)
    pkg_fxl = any(
        _quoted_attrs(m["tag"]).get("property", "").strip().lower()
        == "rendition:layout"
        for m in _PREPAGINATED_META_RE.finditer(masked)
    )
    id_to_path: dict[str, str] = {}
    for m in _ITEM_TAG_RE.finditer(masked):
        attrs = _quoted_attrs(m.group(0))
        iid = attrs.get("id")
        href = attrs.get("href")
        if iid and href:
            resolved = _resolve_href(opf_dir, href)
            if resolved is not None:
                id_to_path[iid] = resolved
    fxl_items: set[str] = set()
    reflow_items: set[str] = set()
    for m in _SPINE_ITEM_RE.finditer(masked):
        attrs = _quoted_attrs(m.group(0))
        idref = attrs.get("idref")
        props = attrs.get("properties", "").split()
        if not idref or not props or idref not in id_to_path:
            continue
        if "rendition:layout-pre-paginated" in props:
            fxl_items.add(id_to_path[idref])
        elif "rendition:layout-reflowable" in props:
            reflow_items.add(id_to_path[idref])
    return pkg_fxl, frozenset(fxl_items), frozenset(reflow_items)


# Whichever construct opens first owns its text, so a `<style>` spelled inside a
# comment, a CDATA section, or a script string is never read as an element.
_STYLE_OR_SKIPPED_RE = re.compile(
    r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|" + raw_text_element("script") + r"|"
    r"(?P<open><(?:[\w.-]+:)?style(?=[\s>])(?:\"[^\"]*\"|'[^']*'|[^>\"'])*+(?<!/)>)"
    r"(?P<body>.*?)(?P<close></(?:[\w.-]+:)?style\s*>)",
    re.IGNORECASE | re.DOTALL,
)
_STYLE_CDATA_WRAP_RE = re.compile(
    r"^(\s*(?:/\*\s*<!\[CDATA\[\s*\*/|<!\[CDATA\[))(.*?)((?:/\*\s*\]\]>\s*\*/|\]\]>)\s*)$",
    re.DOTALL,
)


def _rewrite_inline_style_blocks(
    doc_text: str, transform: Callable[[str], tuple[str, dict[str, int]]]
) -> tuple[str, dict[str, int]]:
    """Apply `transform` to each ``<style>`` block body outside comments, CDATA,
    and ``<script>``, preserving any ``/*<![CDATA[*/ ... /*]]>*/`` wrapper."""
    if "<style" not in doc_text.lower():
        return doc_text, {}
    total: dict[str, int] = {}

    def repl(m: re.Match[str]) -> str:
        open_tag, body, close_tag = m.group("open"), m.group("body"), m.group("close")
        if open_tag is None or "<!--" in body:
            return m.group(0)
        cdata = _STYLE_CDATA_WRAP_RE.match(body)
        if cdata is not None:
            lead, inner, tail = cdata.group(1), cdata.group(2), cdata.group(3)
        else:
            lead, inner, tail = "", body, ""
        new_inner, sub = transform(inner)
        if sub:
            for k, v in sub.items():
                total[k] = total.get(k, 0) + v
            return open_tag + lead + new_inner + tail + close_tag
        return m.group(0)

    out = _STYLE_OR_SKIPPED_RE.sub(repl, doc_text)
    return (out, total) if total else (doc_text, {})


def _rewrite_inline_style_attrs(
    doc_text: str, transform: Callable[[str], tuple[str, dict[str, int]]]
) -> tuple[str, dict[str, int]]:
    """Apply `transform` to ``style="..."`` attributes on real start tags."""
    if "style" not in doc_text.lower():
        return doc_text, {}
    total: dict[str, int] = {}

    def rewrite_segment(seg: str) -> tuple[str, int]:
        changed = 0

        def tag_repl(m: re.Match[str]) -> str:
            nonlocal changed
            tag = m.group(0)
            if "style" not in tag.lower():
                return tag
            edits: list[tuple[int, int, str]] = []
            for name, quote, value, _, _, val_start, val_end in walk_attrs(tag, 1):
                if not quote or name.lower() != "style":
                    continue
                decoded = _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
                new_val, sub = transform(decoded)
                if sub and new_val != decoded:
                    for k, v in sub.items():
                        total[k] = total.get(k, 0) + v
                    edits.append((val_start, val_end, _attr_escape(new_val, quote)))
            if not edits:
                return tag
            changed += 1
            out = tag
            for s, e, rep in reversed(edits):
                out = out[:s] + rep + out[e:]
            return out

        return _START_TAG_RE.sub(tag_repl, seg), changed

    out, _ = outside_raw_text_map(doc_text, rewrite_segment)
    return (out, total) if total else (doc_text, {})


def _content_fix_pipeline(
    text: str,
    flags: RepairFlags,
    ctx: _ContentFixCtx,
    doc_index: int,
    src_doc_name: str,
    out_doc_dir: str,
) -> tuple[str, dict[str, int], int]:
    """Run every opt-in content-doc fix, in the order `repair_epub` applies
    them, and return (text, per-doc fix counts, watermark refusals).

    This is the single content-document chain. A repair with anchor cleanup
    prepares the result before the ID census and reuses it at archive write
    time (issue #68: the old pre-pass replicated a seven-transform subset by
    hand, and five later transforms -- the two unwraps' siblings, the
    watermark and pagination strips, the structural repairs -- could move or
    delete an id the snapshot still counted alive). A new content-doc fix
    joins this chain exactly once, and both consumers pick it up.

    Ordering invariants live here and only here: the unterminated-attr fix
    precedes every tag-shape reader, the XML-structural pair precedes
    --reserialize, the rename rewrite precedes the encodes (issue #49, whose
    existence checks read the renamed layout), the prune reads the
    stub-subtracted `anchor_present` on that same layout, and pagination
    reads its per-document verdict through `doc_index`.
    """
    src_doc_dir = posixpath.dirname(src_doc_name)
    counts: dict[str, int] = {}
    refused = 0
    # Before the core pass: its prolog fix reads any text ahead of the first tag
    # as junk, and in a bare fragment that would be content.
    wrapped = (
        flags.bare_xhtml
        and _norm_path(src_doc_name) in ctx.xhtml_docs
        and is_bare_fragment(text)
    )
    if wrapped:
        text = wrap_bare_fragment(
            text,
            _XHTML11_DOCTYPE if (ctx.pkg_major or 2) < 3 else "<!DOCTYPE html>",
            ctx.doc_titles.get(_norm_path(src_doc_name)) or ctx.book_title or "Unknown",
        )
    unterm_n = 0
    if flags.fix_unterminated_entities:
        # Must precede HTML_TRANSFORMS so bare-ampersand escaping does not turn
        # recoverable missing-semicolon entities into literal text (#306).
        text, unterm_n = fix_unterminated_entities(text)
    text, counts = apply_transforms(text, HTML_TRANSFORMS)
    if unterm_n:
        counts["unterminated_entities_recovered"] = unterm_n
    if wrapped:
        counts["bare_xhtml_wrapped"] = 1
    if flags.cdata_terminator:
        text, n = fix_cdata_terminator(text)
        if n:
            counts["fix_cdata_terminator"] = n
    if flags.comment_double_hyphens:
        text, n = fix_comment_double_hyphen(text)
        if n:
            counts["fix_comment_double_hyphen"] = n
    if ctx.stub_hrefs and _norm_path(src_doc_name) in ctx.nav_documents:
        # the EPUB3 nav toc: drop li entries linking a stub doc
        text, n = strip_nav_stub_items(text, src_doc_dir, ctx.stub_hrefs)
        if n:
            counts["stub_nav_items_dropped"] = n
    if flags.escape_entities:
        text, n = escape_unknown_entities(text)
        if n:
            counts["escape_unknown_entities"] = n
    # The unterminated-attr repair runs before every tag-shape
    # reader below it: an attribute value open to the tag's own
    # `>` makes the quote-aware start-tag matchers swallow
    # markup into one pseudo-tag, which would feed the attribute
    # scrub and the stray-close walk a lie.
    if flags.unterminated_attr:
        text, n = fix_unterminated_attr(text)
        if n:
            counts["fix_unterminated_attr"] = n
    if flags.strip_attrs:
        text, n = strip_invalid_attributes(text)
        if n:
            counts["stripped_invalid_attrs"] = n
    if flags.img_alt:
        text, n = add_img_alt(text)
        if n:
            counts["img_alt_added"] = n
    # The XML-structural repairs run before --reserialize so the
    # html5lib rebuild only sees documents still broken after the
    # narrow repairs had their turn. The unclosed inline goes first: a stray
    # end tag may be the one it is missing.
    if flags.unclosed_inline:
        text, n = fix_unclosed_inline(text)
        if n:
            counts["fix_unclosed_inline"] = n
    if flags.stray_close:
        text, n = fix_stray_close(text)
        if n:
            counts["fix_stray_close"] = n
    if flags.misnested_inline:
        text, n = fix_misnested_inline(text)
        if n:
            counts["fix_misnested_inline"] = n
    if flags.reserialize:
        text, n = reserialize_if_broken(text)
        if n:
            counts["reserialized"] = n
    if flags.strip_epub3_attrs:
        text, n = strip_epub3_attributes(text)
        if n:
            counts["epub3_attrs_stripped"] = n
        text, n = strip_orphan_prefixes(text, ctx.style_hazards)
        if n:
            counts["epub_prefixes_stripped"] = n
    if flags.presentational_attrs:
        text, n = strip_presentational_attrs(text)
        if n:
            counts["presentational_attrs_stripped"] = n
    if flags.downgrade_epub3:
        protected = ctx.downgrade_css_tags | style_block_tags(
            text, tags=tuple(EPUB3_DOWNGRADE_TAGS)
        )
        text, n = downgrade_epub3_tags(text, protected_tags=protected)
        if n:
            counts["epub3_tags_downgraded"] = n
    epub2 = ctx.pkg_major == 2
    before_markup = text
    text, markup_counts = repair_markup(
        text,
        wrap_quotes=epub2 and flags.wrap_blockquote_inline,
        move_anchors=epub2 and flags.relocate_table_filepos,
        wrap_body=epub2 and flags.wrap_body_inline,
        drop_anchors=epub2 and flags.strip_empty_anchors,
        nested_anchors=flags.nested_anchors,
        hazards=lambda: (
            ctx.style_hazards | style_hazards(*_STYLE_BLOCK_RE.findall(before_markup))
        ),
    )
    counts.update(markup_counts)
    if flags.empty_body:
        text, n = fix_empty_body(text)
        if n:
            counts["fix_empty_body"] = n
    if flags.missing_title:
        text, n = fix_missing_title(
            text,
            lambda: (
                ctx.doc_titles.get(_norm_path(src_doc_name))
                or _first_heading_title(text)
                or ctx.book_title
            ),
        )
        if n:
            counts["fix_missing_title"] = n
    if flags.double_colon_tags:
        text, n = fix_double_colon_tags(text)
        if n:
            counts["double_colon_tags_escaped"] = n
    if flags.doctype:
        text, n = fix_doctype(text, ctx.pkg_major)
        if n:
            counts["doctype_normalized"] = n
    if flags.id_colons:
        text, n = fix_id_colons(text)
        if n:
            counts["fix_id_colons"] = n
    if flags.duplicate_ids:
        text, n = fix_duplicate_ids(text)
        if n:
            counts["fix_duplicate_ids"] = n
    if flags.strip_anchors:
        # The name-anchor conversion runs after the id repairs so its
        # uniqueness set is judged on final id spellings; the census and
        # the anchor pass both read this output (issue #179). A package
        # with no version attribute takes the EPUB 2 spelling (keep the
        # name alongside the new id), like every other pkg_major read.
        text, acounts = convert_name_anchors_doc(
            text, epub3=ctx.pkg_major is not None and ctx.pkg_major >= 3
        )
        if acounts:
            counts.update(acounts)
    if flags.legacy_markup and epub2:
        # After the name-anchor conversion, so an anchor already carries the id
        # its name becomes.
        source = text
        text, legacy_counts = convert_legacy_markup(
            text,
            lambda: ctx.style_hazards | style_hazards(*_STYLE_BLOCK_RE.findall(source)),
        )
        counts.update(legacy_counts)
    if flags.landmark_dupes and ctx.pkg_major == 3:

        def landmark(href: str) -> str | None:
            href = _xml_escape(href.strip())
            path = _resolve_href(posixpath.dirname(src_doc_name), href)
            fragment = _norm_fragment(href.partition("#")[2])
            return None if path is None else f"{path}#{fragment}"

        text, n = dedupe_landmarks(text, landmark)
        if n:
            counts["duplicate_landmarks_removed"] = n
    if (
        flags.prune_empty_nav
        and ctx.pkg_major == 3
        and _norm_path(src_doc_name) in ctx.nav_documents
    ):
        text, n = prune_empty_nav(text)
        if n:
            counts["empty_navs_pruned"] = n
    if (
        flags.nav_aria_name
        and ctx.pkg_major == 3
        and _norm_path(src_doc_name) in ctx.nav_documents
    ):
        # The navigation document is the one place EPUBCheck 5.4.0 allows no
        # ARIA name on a `nav`; `title` carries the same name there (#409).
        styles = _STYLE_BLOCK_RE.findall(text)
        text, n = fix_nav_aria_name(
            text, lambda: ctx.style_hazards | style_hazards(*styles)
        )
        if n:
            counts["nav_aria_names_moved"] = n
    if flags.body_role and ctx.pkg_major == 3:
        styles = _STYLE_BLOCK_RE.findall(text)
        text, n = fix_body_role(
            text, lambda: ctx.style_hazards | style_hazards(*styles)
        )
        if n:
            counts["body_roles_moved"] = n
    if flags.fix_css_syntax:
        text, css_syn = _rewrite_inline_style_blocks(
            text, lambda body: fix_css_syntax(body, allow_charset=False)
        )
        if css_syn:
            counts.update(css_syn)
    if flags.fix_legacy_css and epub2:
        text, css_leg = _rewrite_inline_style_blocks(
            text,
            lambda body: (
                (res := fix_legacy_epub2_css(body))[0],
                {"legacy_css_normalized": res[1]} if res[1] else {},
            ),
        )
        if css_leg:
            counts.update(css_leg)
        text, css_leg_attr = _rewrite_inline_style_attrs(
            text,
            lambda val: (
                (res := fix_legacy_epub2_css(val, is_inline_attr=True))[0],
                {"legacy_css_normalized": res[1]} if res[1] else {},
            ),
        )
        if css_leg_attr:
            for k, v in css_leg_attr.items():
                counts[k] = counts.get(k, 0) + v
    if flags.fix_css_images:
        text, css_ff = _rewrite_inline_style_blocks(
            text,
            lambda body: (
                (res := strip_dead_font_faces(body, src_doc_dir, ctx.source_present))[
                    0
                ],
                {"inline_dead_font_faces_stripped": res[1]} if res[1] else {},
            ),
        )
        if css_ff:
            counts.update(css_ff)
        text, css_img_blk = _rewrite_inline_style_blocks(
            text,
            lambda body: fix_missing_css_images(
                body,
                src_doc_dir,
                ctx.source_present,
                ctx.unique_images,
            ),
        )
        if css_img_blk:
            for k, v in css_img_blk.items():
                counts[k] = counts.get(k, 0) + v
        text, css_img_attr = _rewrite_inline_style_attrs(
            text,
            lambda val: fix_missing_css_images(
                val,
                src_doc_dir,
                ctx.source_present,
                ctx.unique_images,
                is_inline_attr=True,
            ),
        )
        if css_img_attr:
            for k, v in css_img_attr.items():
                counts[k] = counts.get(k, 0) + v
    if flags.fix_svg_casing:
        norm_src = _norm_path(src_doc_name)
        doc_is_fxl = (norm_src in ctx.fxl_overrides) or (
            ctx.is_fxl_package and norm_src not in ctx.reflowable_overrides
        )
        text, svg_counts = fix_svg_casing(
            text,
            is_svg_doc=False,
            is_fxl=doc_is_fxl,
            css_sheets=ctx.css_sheets,
        )
        if svg_counts:
            for k, v in svg_counts.items():
                counts[k] = counts.get(k, 0) + v
    if flags.fix_lang_dir:
        ld_styles = _STYLE_BLOCK_RE.findall(text)
        text, ld_counts = fix_lang_dir(
            text,
            pkg_major=ctx.pkg_major or 2,
            hazards=lambda: ctx.style_hazards | style_hazards(*ld_styles),
        )
        if ld_counts:
            for k, v in ld_counts.items():
                counts[k] = counts.get(k, 0) + v
    if flags.fix_nested_lists:
        text, n = fix_nested_lists(text, css_sheets=ctx.css_sheets)
        if n:
            counts["nested_lists_attached"] = n
    if flags.fix_legacy_attrs:
        la_styles = _STYLE_BLOCK_RE.findall(text)
        text, la_counts = fix_legacy_attrs(
            text,
            pkg_major=ctx.pkg_major or 2,
            hazards=lambda: ctx.style_hazards | style_hazards(*la_styles),
            css_sheets=ctx.css_sheets,
        )
        if la_counts:
            for k, v in la_counts.items():
                counts[k] = counts.get(k, 0) + v
    if flags.fix_charset_encoding:
        text, n = reconcile_xhtml_charset_meta(text)
        if n:
            counts["xhtml_charset_reconciled"] = n
    if flags.fix_missing_scripts:
        text, sc_counts = fix_missing_scripts(
            text,
            src_doc_dir,
            ctx.source_present,
            ctx.unique_scripts,
        )
        if sc_counts:
            for k, v in sc_counts.items():
                counts[k] = counts.get(k, 0) + v
    if flags.normalize_epub2_nfc and epub2:
        text, n = normalize_epub2_text_nfc(text, is_svg=False)
        if n:
            counts["epub2_text_nfc_normalized"] = n
    if flags.block_in_inline:
        text, n = unwrap_block_in_inline(text)
        if n:
            counts["unwrap_block_in_inline"] = n
    if flags.invalid_value:
        text, n = strip_invalid_value(text)
        if n:
            counts["strip_invalid_value"] = n
    if flags.illegal_tags:
        protected = ctx.book_css_tags | style_block_tags(text)
        text, n = unwrap_illegal_tags(text, protected_tags=protected)
        if n:
            counts["unwrap_illegal_tags"] = n
    if flags.strip_watermarks:
        text, n, refused = strip_watermark_html(text)
        if n:
            counts["stripped_watermarks"] = n
    if flags.strip_brokentags:
        text, n = strip_broken_tags(text)
        if n:
            counts["stripped_broken_tags"] = n
    if flags.strip_pagination:
        text, n = strip_pagination_doc(
            text,
            ctx.runheads,
            ctx.delete_layer,
            internal_numbering=ctx.internal_numbering[doc_index],
        )
        if n:
            counts["stripped_pagination"] = n
    if ctx.space_renames:
        text, n = rewrite_space_renames(
            text,
            src_doc_dir,
            out_doc_dir,
            ctx.space_resolved,
            inline_css=True,
        )
        if n:
            counts["renamed_refs_rewritten"] = n
    # The encodes run after the rewrite (issue #49), on the
    # output-layout spellings with the output directory: see the
    # NCX branch note.
    if flags.encode_ref_brackets:
        text, n = encode_bracket_refs(text, out_doc_dir, ctx.present)
        if n:
            counts["bracket_refs_encoded"] = n
    if flags.encode_ref_delims:
        text, n = encode_delim_refs(text, out_doc_dir, ctx.present)
        if n:
            counts["refs_delim_encoded"] = n
    if flags.fix_uri_refs:
        text, n = encode_extended_uri_refs(text, out_doc_dir, ctx.present)
        if n:
            counts["uri_path_chars_encoded"] = n
        text, n_ext = recover_external_links(text)
        if n_ext:
            counts["external_links_recovered"] = n_ext
    if ctx.path_recovery is not None:
        out_name = ctx.space_renames.get(src_doc_name, src_doc_name)
        text, n = _repoint_missing_paths(text, out_name, ctx.path_recovery)
        if n:
            counts["missing_paths_repointed"] = n
    if flags.prune_missing:
        # the anchor view (stub docs subtracted): a link into a
        # doc this same run is about to drop reads as absent,
        # never as a live reference (the Goldfinger class)
        text, pcounts = prune_missing_resources_doc(
            text, out_doc_dir, ctx.anchor_present
        )
        if pcounts:
            counts.update(pcounts)
    if flags.url_spaces:
        text, n = encode_url_spaces(text)
        if n:
            counts["url_spaces_encoded"] = n
    return text, counts, refused


@dataclass(frozen=True)
class _RepairProfile:
    name: str | None
    text: str | None
    uid: str | None
    major: int | None
    wired_uid: str | None
    flags: RepairFlags
    recovered_ncx_uid: str | None = None

    @property
    def directory(self) -> str:
        return posixpath.dirname(self.name) if self.name else ""


def _read_repair_profile(zin: EpubArchive, flags: RepairFlags) -> _RepairProfile:
    """Read the package and license version-specific repairs before any census."""
    opf = _locate_opf(zin)
    uid = None
    opf_text = None
    if opf:
        opf_bytes = zin.read(opf)
        try:
            opf_text = zin.read_text(opf, data=opf_bytes)
        except UnicodeDecodeError:
            # Read damaged text for the package probes, but skip NCX UID sync.
            opf_text = zin.read_text(opf, errors="replace", data=opf_bytes)
            uid = ""
        else:
            uid = opf_unique_id(opf_text)
    # Apply the same XML-parseability and version-normalization pre-pass
    # that _rewrite_opf runs first (#243), so package_version and wired_uid
    # reflect the post-repair OPF on pass 1 instead of missing until pass 2.
    probe_opf = opf_text
    if probe_opf is not None:
        if flags.comment_double_hyphens:
            probe_opf, _ = fix_comment_double_hyphen(probe_opf)
        if flags.unbound_prefix:
            probe_opf, _ = fix_unbound_prefixes(probe_opf)
        if flags.package_version:
            probe_opf, _ = fix_package_version(probe_opf)
        if flags.fix_version_grammar:
            probe_opf, _ = fix_version_grammar(probe_opf)
    # The EPUB2-targeted structural fixes are licensed by the package
    # version: on an EPUB3 book they strip legal epub:type/aria attributes
    # and downgrade legal semantic elements (under --all, every EPUB3 book
    # in a sweep took that damage; reported 2026-09-08). An unknown
    # version licenses nothing.
    pkg_major = package_version(probe_opf)
    if pkg_major is None or pkg_major >= 3:
        flags = replace(
            flags,
            strip_epub3_attrs=False,
            downgrade_epub3=False,
            fix_legacy_css=False,
            normalize_epub2_nfc=False,
        )
    if pkg_major is None or pkg_major < 3:
        # opf:scheme is EPUB 2 vocabulary: on a 2.x package it is legal,
        # and an unknown version licenses nothing (issue #45).
        flags = replace(flags, fix_opf_scheme=False)
    # The wiring repair creates the id->identifier link the NCX uid sync
    # needs: on a dangling-uid book the source has no resolvable uid, so
    # `uid` above is None and the default-pass sync would skip, leaving
    # the NCX-001 that the broken wiring was masking to a second run.
    # Predict the post-wiring uid by running the SAME pure transformation
    # the OPF branch applies below -- nothing between here and there
    # touches the package attribute or the dc:identifier tags, so the
    # prediction is the branch's result, not a snapshot guess. Skipped
    # when uid is "" (the non-strict-UTF-8 OPF case: never drive a
    # mojibake uid into the NCX).
    wired_uid = None
    recovered_ncx_uid = None
    if any(name.casefold() == "meta-inf/encryption.xml" for name in zin.namelist()):
        # The package UID is the font-obfuscation key: changing which
        # identifier it names would leave every obfuscated font unreadable.
        flags = replace(
            flags,
            rewire_package_uid=False,
            unique_identifier=False,
            recover_uid_from_ncx=False,
        )
    if uid is None and probe_opf is not None:
        if flags.recover_uid_from_ncx and opf is not None:
            cand_uid = _discover_unambiguous_ncx_uid(zin, opf, probe_opf)
            if cand_uid is not None:
                proposed, fixed = recover_uid_from_ncx(probe_opf, cand_uid)
                if fixed:
                    recovered_ncx_uid = cand_uid
                    wired_uid = opf_unique_id(proposed)
        if wired_uid is None and flags.rewire_package_uid:
            proposed, fixed = rewire_package_uid(probe_opf)
            if fixed:
                wired_uid = opf_unique_id(proposed)
        if wired_uid is None and flags.unique_identifier:
            cand_opf = (
                strip_empty_identifiers(probe_opf)[0]
                if flags.strip_empty_identifiers
                else probe_opf
            )
            wired_uid = opf_unique_id(fix_unique_identifier_wiring(cand_opf)[0])
    return _RepairProfile(
        opf, opf_text, uid, pkg_major, wired_uid, flags, recovered_ncx_uid
    )


def _index_content_entries(
    zin: EpubArchive, profile: _RepairProfile
) -> tuple[set[zipfile.ZipInfo], dict[str, int]]:
    """Classify source documents once for both the anchor census and the writer."""
    # Content dispatch gate (issue #55): `.xml` sits in CONTENT_SUFFIXES
    # for the XHTML-with-an-xml-extension shape, but a non-HTML .xml
    # sidecar (page-map.xml, the iBooks display options) must never
    # receive the HTML transforms: the default self_close_void rewrote
    # any sidecar element whose local name matches an HTML void tag
    # (`<link>keep</link>` -> `<link/>keep`) into broken XML. A .xml
    # entry is content only when the manifest declares it XHTML or HTML
    # (either spelling resolves) or -- unmanifested -- its own bytes
    # carry an `<html` root; META-INF/ entries are never content. The
    # strip's collection below and the copy loop's dispatch use this
    # one predicate, so their views can never disagree.
    xhtml_xml: frozenset[str] = frozenset()
    if profile.name and profile.text:
        xhtml_xml = frozenset(
            _norm_path(resolved)
            for resolved, mt in _manifest_media_type_map(
                profile.text, profile.directory
            ).items()
            if mt.lower() in ("application/xhtml+xml", "text/html")
            and resolved.lower().endswith(".xml")
        )

    def _is_content_doc(nm: str, blob: bytes | None = None) -> bool:
        low = nm.lower()
        if low.endswith((".xhtml", ".html", ".htm")):
            return not nm.upper().startswith("META-INF/")
        if not low.endswith(".xml") or nm.upper().startswith("META-INF/"):
            return False
        if _norm_path(nm) in xhtml_xml:
            return True
        return blob is not None and b"<html" in blob[:2048].lower()

    # The content-name map (issue #46): the strip's per-document
    # verdicts are looked up by archive name, not by a positional
    # counter -- three earlier `continue` branches (a dropped stub, a
    # replaced container, a non-UTF-8 skip) never advanced the counter,
    # so every later content document read a SHIFTED document's verdict
    # and lost its own numbering. Duplicate names resolve first-wins (CPython's by-NAME reads resolve
    # the LAST duplicate; first-wins keeps the map deterministic). Only an .xml candidate's head is read
    # here (the `<html` sniff); full text waits for the strip.
    doc_index_by_name: dict[str, int] = {}
    content_entries: set[zipfile.ZipInfo] = set()
    for i in zin.infolist():
        fn = i.filename
        if not fn.lower().endswith(CONTENT_SUFFIXES) or fn.upper().startswith(
            "META-INF/"
        ):
            continue
        blob = None
        if fn.lower().endswith(".xml"):
            with zin.open(i) as f:
                blob = f.read(2048)
        if not _is_content_doc(fn, blob):
            continue
        content_entries.add(i)
        doc_index_by_name.setdefault(fn, len(doc_index_by_name))

    return content_entries, doc_index_by_name


@dataclass(frozen=True)
class _ReferenceLayout:
    renames: dict[str, str]
    resolved: dict[str, str]
    source: frozenset[str]
    output: frozenset[str]
    image_types: dict[str, str]
    case_moves: dict[str, str]


_CASE_PATH_RE = re.compile(r"(?:[a-zA-Z0-9_.-]+/)*[a-zA-Z0-9_-][a-zA-Z0-9_.-]*")
_CASE_MARKUP_SUFFIXES = (".opf", ".ncx", ".svg")
_CASE_PASSIVE_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".avif",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".mp3",
        ".m4a",
        ".ogg",
        ".mp4",
        ".webm",
    }
)
_CASE_CSS_TOKEN_RE = re.compile(
    rf"""(?P<ref>(?<![\w\\-])url\({_CSS_TRIVIA}(?:{_CSS_STRING}|[^)'"\\]*+){_CSS_TRIVIA}\)|"""
    rf"""@import{_CSS_TRIVIA}{_CSS_STRING})|(?P<comment>/\*.*?(?:\*/|\Z))|{_CSS_STRING}""",
    re.IGNORECASE | re.DOTALL,
)


def _case_css_references_supported(
    text: str, directory: str, probe: dict[str, str], names: re.Pattern[str]
) -> bool:
    for token in _CASE_CSS_TOKEN_RE.finditer(text):
        if token["comment"]:
            continue
        if token["ref"]:
            cooked, _ = rewrite_space_renames_css(token[0], directory, directory, probe)
            if names.search(unquote(_unescape_css_url(cooked))):
                return False
        elif names.search(unquote(_unescape_css_url(token[0]))):
            # Quoted display text is not a URL, including apparent url()
            # or import text that a regexp-based rewriter would misread.
            if re.search(r"url\(|@import", token[0], re.IGNORECASE):
                return False
    return not names.search(
        unquote(_unescape_css_url(_CASE_CSS_TOKEN_RE.sub(" ", text)))
    )


def _case_references_supported(
    zin: EpubArchive,
    content: set[zipfile.ZipInfo],
    probe: dict[str, str],
    names: re.Pattern[str],
) -> bool:
    for entry in zin.infolist():
        path = entry.filename
        low = path.lower()
        if (
            entry.is_dir()
            or path in ("mimetype", "META-INF/container.xml")
            or posixpath.splitext(low)[1] in _CASE_PASSIVE_SUFFIXES
        ):
            continue
        inline = entry in content or low.endswith(".svg")
        css = low.endswith((".css", ".xpgt"))
        if not (inline or css or low.endswith(_CASE_MARKUP_SUFFIXES)):
            return False
        try:
            text = zin.read_text(entry)
        except _ARCHIVE_TEXT_ERRORS:
            return False
        directory = posixpath.dirname(path)
        if css:
            if not _case_css_references_supported(text, directory, probe, names):
                return False
            continue
        masked = _mask_protected(text)
        if re.search(r"<!ENTITY\b|<!DOCTYPE[^>\[]*\[", masked, re.IGNORECASE):
            return False
        try:
            ET.fromstring(text)
        except (ET.ParseError, ValueError):
            return False
        for tag, _, body in _iter_content_markup(text):
            local = (tag["name"] or "").lower().rsplit(":", 1)[-1]
            if local in {"base", "script"}:
                return False
            if local == "style" and inline:
                cooked = _decode_numeric_refs(_xml_unescape(body, _XML_ATTR_ENTITIES))
                if not _case_css_references_supported(cooked, directory, probe, names):
                    return False
        for tag in _START_TAG_OR_PI_RE.finditer(masked):
            start = 2 if tag[0].startswith("<?") else 1
            for name, quote, value, *_ in walk_attrs(tag[0], start):
                attr = name.lower().rsplit(":", 1)[-1]
                if name.lower() == "xml:base" or attr.startswith("on"):
                    return False
                if not quote or attr in {"id", "idref", "class", "title", "alt"}:
                    continue
                cooked = _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
                if attr == "style" and inline:
                    if not _case_css_references_supported(
                        cooked, directory, probe, names
                    ):
                        return False
                    continue
                if cooked.startswith(("//", "#")) or _URL_SCHEME_RE.match(cooked):
                    continue
                if names.search(unquote(cooked)) and (
                    attr not in {"href", "src", "poster", "data"}
                    or _resolve_href(directory, value) not in probe
                    or "?" in cooked.partition("#")[0]
                ):
                    return False
    return True


def _plan_case_collisions(
    zin: EpubArchive,
    profile: _RepairProfile,
    content: set[zipfile.ZipInfo],
    planned: dict[str, str],
) -> dict[str, str]:
    if not profile.text:
        return {}
    package = _structural_package(profile.text)
    if package is None or len(package.findall(f"./{_OPF_XML}manifest")) != 1:
        return {}
    counts = Counter(zin.namelist())
    groups: dict[str, list[str]] = {}
    taken = {_norm_path(path).casefold() for path in (*counts, *planned.values())}
    for path in tuple(taken):
        while (path := posixpath.dirname(path)) and path not in taken:
            taken.add(path)
    for path in counts:
        if not path.endswith("/"):
            groups.setdefault(_norm_path(path).casefold(), []).append(path)
    collisions = [sorted(paths) for paths in groups.values() if len(paths) > 1]
    if not collisions:
        return {}
    declared = Counter(
        _resolve_href(profile.directory, item.get("href", "").replace("&", "&amp;"))
        for item in package.findall(f"./{_OPF_XML}manifest/{_OPF_XML}item")
    )
    renames = {}
    probe = {}
    for paths in collisions:
        if (
            any(
                counts[path] != 1
                or declared[path] != 1
                or not _CASE_PATH_RE.fullmatch(path)
                or _norm_path(path) != path
                or path.lower().startswith("meta-inf/")
                or path.lower().endswith(".opf")
                or path in planned
                for path in paths
            )
            or len({posixpath.dirname(path) for path in paths}) != 1
        ):
            return {}
        kept = next(
            (path for path in paths if posixpath.basename(path).islower()), paths[0]
        )
        for path in paths:
            probe[path] = f"bindery-case-probe/{len(probe)}"
            if path == kept:
                continue
            stem, ext = posixpath.splitext(path)
            serial = 2
            while (new := f"{stem}-case-{serial}{ext}").casefold() in taken:
                serial += 1
            renames[path] = new
            taken.add(new.casefold())
    basenames = {re.escape(posixpath.basename(path)) for path in probe}
    names = re.compile(
        r"(?<![\w.-])(?:" + "|".join(sorted(basenames)) + r")(?![\w.-])", re.IGNORECASE
    )
    return renames if _case_references_supported(zin, content, probe, names) else {}


def _plan_reference_layout(
    zin: EpubArchive,
    profile: _RepairProfile,
    content_entries: set[zipfile.ZipInfo],
    fonts: frozenset[str],
) -> _ReferenceLayout:
    """Plan both archive spellings before reference checks or candidate writes."""
    flags = profile.flags
    # The broken-reference context (Phase 12 flags) is a whole-book property,
    # computed once: the archive's file set for existence checks, and every
    # content document's id set for fragment checks.
    present: frozenset[str] = frozenset()

    # --encode-url-spaces's rename half, decided up front: every
    # existence check and fragment snapshot below must describe the
    # archive as the OUTPUT carries it (renamed spellings), while the
    # source probes still need the raw source names. A book with any non-UTF-8 document refuses its renames
    # entirely: those entries pass through byte-for-byte with no
    # chance to rewrite the references pointing at renamed targets.
    space_renames = space_rename_map(zin.namelist()) if flags.url_spaces else {}
    image_media_types: dict[str, str] = {}
    if flags.fix_media_types:
        if profile.text is not None:
            image_renames, image_media_types = _plan_placeholder_images(
                zin, profile.text, profile.directory, space_renames
            )
            space_renames.update(image_renames)
    case_moves = (
        _plan_case_collisions(zin, profile, content_entries, space_renames)
        if flags.rename_case_collisions
        else {}
    )
    space_renames.update(case_moves)
    # encryption.xml names obfuscated fonts by path and is never edited.
    for name in fonts:
        space_renames.pop(name, None)
        case_moves.pop(name, None)
    if space_renames:
        for i in zin.infolist():
            if (
                i in content_entries
                or i.filename == profile.name
                or i.filename == "META-INF/container.xml"
                or i.filename.lower().endswith(
                    (".ncx", ".opf", ".css", ".xpgt", ".svg")
                )
            ):
                try:
                    zin.read_text(i)
                except UnicodeDecodeError:
                    space_renames.clear()
                    image_media_types.clear()
                    case_moves.clear()
                    break
    # resolved spelling -> new spelling, the lookup shape the rewrite
    # helpers take
    space_resolved = (
        {_norm_path(k): v for k, v in space_renames.items()} if space_renames else {}
    )
    # the pre-rename layout, for the passes that read the ORIGINAL
    # references (the content-doc prune in the id snapshot above, and the
    # manifest prune, which runs ahead of rewrite_space_renames)
    present_src: frozenset[str] = frozenset()
    if (
        flags.prune_missing
        or flags.strip_anchors
        or flags.declare_missing
        or flags.prune_ncx_targets
        or flags.encode_ref_brackets
        or flags.encode_ref_delims
        or flags.strip_dead_font_faces
        or flags.prune_missing_css_imports
        or flags.fix_css_images
        or flags.fix_missing_scripts
        or flags.fix_uri_refs
        or flags.prune_dead_spine
    ):
        if space_renames:
            present_src = frozenset(zin.raw_names)
            present = frozenset(
                _norm_path(space_renames.get(n, n)) for n in zin.namelist()
            )
        else:
            present_src = present = frozenset(zin.raw_names)
    return _ReferenceLayout(
        space_renames,
        space_resolved,
        present_src,
        present,
        image_media_types,
        case_moves,
    )


@dataclass(frozen=True)
class _PackageCensus:
    flags: RepairFlags
    undeclared: frozenset[str]
    shell_ok: bool
    dead_spine_ids: frozenset[str]
    item_props: dict[str, frozenset[str]]
    stub_hrefs: frozenset[str]


def _collect_package_census(
    zin: EpubArchive, profile: _RepairProfile, layout: _ReferenceLayout
) -> _PackageCensus:
    """Collect the OPF and navigation inputs in the source layout."""
    flags = profile.flags
    # --declare-missing-items: the whole-book reference census (which
    # present files does the book reference without declaring?), computed
    # once like the prune's existence set.
    undeclared: frozenset[str] = frozenset()
    if flags.declare_missing and profile.text is not None:
        # The census reads the archive's raw source references (the
        # declared items it writes are later rewritten by the co-firing
        # rename half), so the existence set is the pre-rename layout
        # (issue #49): a raw-space file read absent against the renamed
        # `present` and its declaration never fired.
        undeclared = collect_undeclared_resources(
            zin, profile.text, profile.directory, layout.source
        )
    # --prune-dead-spine: the shell signature, computed once like the
    # prune's existence set. Dead = manifest CONTENT items whose href
    # file the archive does not carry; the flag only fires at the
    # audit's shell signature (>= 50% of the content manifest missing),
    # so a lone missing chapter never crosses it and the spine
    # non-goal stays in force for ordinary damage (the 2026-11-04
    # Wandering Inn diagnosis: 738 and 736 of 755/752 items dead).
    shell_ok = False
    dead_spine_ids: frozenset[str] = frozenset()
    if flags.prune_dead_spine and profile.text is not None and layout.output:
        total_content = 0
        dead: set[str] = set()
        for m in _ITEM_TAG_RE.finditer(profile.text):
            tag = m.group(0)
            hm = _HREF_ATTR_RE.search(tag)
            im = _XML_ID_RE.search(tag)
            if not hm or not im:
                continue
            href = hm.group(2)
            if not href.lower().endswith((".xhtml", ".html", ".htm")):
                continue
            total_content += 1
            resolved = _resolve_href(profile.directory, href)
            if resolved is None or resolved not in layout.output:
                if resolved in layout.source:
                    # The href is spelled in the raw source layout and
                    # the archive carries that spelling: the space
                    # rename is this item's repair class, never prune
                    # material (issue #35, the Flux specimen -- 31 of
                    # 32 content items read dead on a book whose files
                    # were all present, renamed). The v0.52.0 lesson,
                    # census edition: an existence check reads the
                    # layout its hrefs are written in; this arm was
                    # reading only the renamed output layout, so a
                    # co-firing --encode-url-spaces manufactured a fake
                    # shell signature out of every raw-space href.
                    continue
                variant = _delim_variant_target(profile.directory, href)
                if variant is not None and (
                    variant in layout.output or variant in layout.source
                ):
                    # Encoding damage, not a shell (issue #26): the file
                    # exists under the spelling its href carries once the
                    # raw #/? delimiters are percent-encoded, so the item
                    # is the delim encode's repair class, never prune
                    # material. Without this exclusion the shell
                    # signature fires on the Elminster shape (36/38
                    # "missing") and the accepted candidate amputates
                    # every live document while the counts read it as an
                    # error win -- the inverse of the #10 collapse, which
                    # the dangle-count veto cannot see because pruning
                    # LOWERS the dangle count. The raw-layout set covers
                    # the co-fired rename case: the href's variant is
                    # spelled in the SOURCE layout (raw spaces and all),
                    # and with --encode-url-spaces active the output
                    # layout renames those entries.
                    continue
                dead.add(im.group(3))
        if total_content and len(dead) / total_content >= 0.5:
            shell_ok = True
            dead_spine_ids = frozenset(dead)
            # the NCX half coordinates: the navPoint prune drops the
            # dead navPoints and the playOrders re-sequence to 1..K
            # (forced -- epubcheck 5.3 demands the 1-base on the
            # post-prune shape even where the minimal matrix said the
            # base was free)
            flags = replace(flags, prune_ncx_targets=True)
    item_props: dict[str, frozenset[str]] = {}
    if flags.item_properties and profile.text is not None:
        types = _manifest_media_type_map(
            _mask_protected(profile.text), profile.directory
        )
        svg_paths = frozenset(
            path for path, kind in types.items() if kind.lower() == "image/svg+xml"
        )
        item_props = collect_item_properties(zin, svg_paths)

    # --strip-stub-docs: the whole-book stub identity decision needs the
    # spine order and every spine doc's visible text, so it runs once up
    # front (like the runhead detection) and every rewrite below targets
    # the resolved paths it returns.
    stub_hrefs: frozenset[str] = frozenset()
    if flags.strip_stub_docs and profile.text is not None:
        stub_hrefs = detect_stub_docs(zin, profile.text, profile.directory)
    return _PackageCensus(
        flags, undeclared, shell_ok, dead_spine_ids, item_props, stub_hrefs
    )


_PREPARED_CONTENT_MEMORY_BYTES = 4 * 1024 * 1024


class _PreparedEntry(NamedTuple):
    offset: int
    length: int
    counts: dict[str, int]
    refused: int


class _PreparedContent:
    """Hold post-transform text until the final anchor pass and archive write."""

    def __init__(self, stream: BinaryIO):
        self._stream = stream
        self._entries: dict[zipfile.ZipInfo, _PreparedEntry] = {}

    def __contains__(self, item: zipfile.ZipInfo) -> bool:
        return item in self._entries

    def put(
        self, item: zipfile.ZipInfo, text: str, counts: dict[str, int], refused: int
    ) -> None:
        data = text.encode("utf-8")
        offset = self._stream.tell()
        self._stream.write(data)
        self._entries[item] = _PreparedEntry(offset, len(data), counts, refused)

    def take(self, item: zipfile.ZipInfo) -> tuple[str, dict[str, int], int]:
        result = self.peek(item)
        del self._entries[item]
        return result

    def peek(self, item: zipfile.ZipInfo) -> tuple[str, dict[str, int], int]:
        offset, length, counts, refused = self._entries[item]
        self._stream.seek(offset)
        return self._stream.read(length).decode("utf-8"), counts, refused


def _prepare_anchor_documents(
    zin: EpubArchive,
    content_entries: set[zipfile.ZipInfo],
    doc_index_by_name: dict[str, int],
    flags: RepairFlags,
    fix_ctx: _ContentFixCtx,
    prepared: _PreparedContent,
    stub_renamed: set[str],
) -> tuple[dict[str, frozenset[str]], dict[str, str]]:
    """Collect final target IDs from the actual transformed content documents."""
    ids: dict[str, frozenset[str]] = {}
    candidates: dict[str, str] = {}
    total: Counter[str] = Counter()
    for item in zin.infolist():
        if item not in content_entries:
            continue
        name = item.filename
        out_name = fix_ctx.space_renames.get(name, name)
        raw = zin.read(item)
        try:
            text = zin.read_text(item, data=raw)
        except UnicodeDecodeError:
            # Output copies these bytes as written; only its ID census is forgiving.
            text = zin.read_text(item, errors="replace", data=raw)
        else:
            text, counts, refused = _content_fix_pipeline(
                text,
                flags,
                fix_ctx,
                doc_index_by_name[name],
                name,
                posixpath.dirname(out_name),
            )
            prepared.put(item, text, counts, refused)
        if _norm_path(out_name) in stub_renamed:
            continue
        values = [
            _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
            for tag in _START_TAG_RE.finditer(_mask_protected(text))
            for name, quote, value, *_ in walk_attrs(tag[0], 1)
            if quote and name.lower() in {"id", "xml:id"}
        ]
        ids[_norm_path(out_name)] = frozenset(values)
        if flags.repoint_moved_fragments:
            total.update(values)
            parsed = _parse_static_xml(text)
            if parsed is not None and parsed.tag in {"html", _XHTML_XML + "html"}:
                for node in parsed.iter():
                    for key in ("id", _XML_ID):
                        if value := node.get(key):
                            candidates[value] = out_name
    return ids, {value: path for value, path in candidates.items() if total[value] == 1}


def _script_removal_documents(
    zin: EpubArchive,
    content_entries: set[zipfile.ZipInfo],
    doc_index_by_name: dict[str, int],
    flags: RepairFlags,
    fix_ctx: _ContentFixCtx,
    prepared: _PreparedContent | None,
) -> dict[str, str]:
    """Finished text of each document that loses a dead script, by archive path.

    The OPF is often written before the documents it lists, and the source text
    may not parse until the other content repairs have run.
    """
    found: dict[str, str] = {}
    for item in zin.infolist():
        if item not in content_entries:
            continue
        name = item.filename
        try:
            source = zin.read_text(item)
        except _ARCHIVE_TEXT_ERRORS:
            continue
        if "<script" not in source.lower():
            continue
        if prepared is not None and item in prepared:
            text, counts, _ = prepared.peek(item)
        else:
            text, counts, _ = _content_fix_pipeline(
                source,
                flags,
                fix_ctx,
                doc_index_by_name[name],
                name,
                posixpath.dirname(fix_ctx.space_renames.get(name, name)),
            )
        if counts.get("missing_scripts_removed"):
            found[_norm_path(name)] = text
    return found


def _rewrite_ncx(
    text: str,
    name: str,
    out_name: str,
    profile: _RepairProfile,
    layout: _ReferenceLayout,
    census: _PackageCensus,
    ids_by_doc: dict[str, frozenset[str]],
    report: RepairReport,
    path_recovery: _PathRecovery | None,
) -> str | None:
    """Rewrite navigation in stage order, with playOrder and UID finalized last."""
    ncx_changed = False
    if census.flags.strip_stub_docs and census.stub_hrefs:
        text, n = strip_ncx_stub_navpoints(
            text, posixpath.dirname(name), census.stub_hrefs
        )
        if n:
            report.add({"stub_navpoints_dropped": n})
            # the write-back gate below is per-transform counts;
            # a navPoint-only edit must still be written
            ncx_changed = True
    text, counts = apply_transforms(text, XML_TRANSFORMS)
    if census.flags.comment_double_hyphens:
        text, n = fix_comment_double_hyphen(text)
        if n:
            counts["fix_comment_double_hyphen"] = n
    if census.flags.fix_ids:
        text, n = fix_ncx_ids(text)
        if n:
            counts["fix_ncx_ids"] = n
    if census.flags.fix_ncx_structure:
        text, ncx_counts = fix_ncx_structure_doc(
            text, sync_uid=profile.uid or profile.wired_uid
        )
        if ncx_counts:
            counts.update(ncx_counts)
    if census.flags.id_colons:
        text, n = fix_ncx_src_fragments(text)
        if n:
            counts["fix_ncx_src_fragments"] = n
    if census.flags.page_map:
        text, n = fix_pagelist_class(text)
        if n:
            counts["pagelist_class_added"] = n
    if layout.renames:
        text, n = rewrite_space_renames(
            text,
            posixpath.dirname(name),
            posixpath.dirname(out_name),
            layout.resolved,
        )
        if n:
            counts["renamed_refs_rewritten"] = n
    # The encodes run after the rewrite (issue #49): their
    # existence checks read `present` (the renamed layout), so
    # the references they judge must already be written in that
    # layout, and their lookups must resolve against the output
    # directory spelling.
    if census.flags.encode_ref_brackets:
        text, n = encode_bracket_refs(text, posixpath.dirname(out_name), layout.output)
        if n:
            counts["bracket_refs_encoded"] = n
    if census.flags.encode_ref_delims:
        text, n = encode_delim_refs(text, posixpath.dirname(out_name), layout.output)
        if n:
            counts["refs_delim_encoded"] = n
    if census.flags.fix_uri_refs:
        text, n = encode_extended_uri_refs(
            text, posixpath.dirname(out_name), layout.output
        )
        if n:
            counts["uri_path_chars_encoded"] = n
    if census.flags.url_spaces:
        text, n = encode_url_spaces(text)
        if n:
            counts["url_spaces_encoded"] = n
    if path_recovery is not None:
        text, n = _repoint_missing_paths(text, out_name, path_recovery, ncx=True)
        if n:
            counts["missing_paths_repointed"] = n
            text, order = fix_ncx_playorder(text)
            if order:
                counts["fix_ncx_playorder"] = counts.get("fix_ncx_playorder", 0) + order
    if census.flags.strip_anchors:
        text, n = strip_ncx_broken_fragments(
            text, posixpath.dirname(out_name), ids_by_doc
        )
        if n:
            counts["ncx_fragments_stripped"] = n
            # The always-on playOrder pass ran above, on the
            # pre-strip navTargets: fragments that collapsed onto
            # their document now make distinct-target values share
            # a target, which is exactly the contract violation.
            # Re-sequence on the final navMap; the fix is
            # contract-gated, so a still-valid NCX re-runs as a
            # no-op (issue #21: Troubled Man, Fools Crow).
            text, n2 = fix_ncx_playorder(text)
            if n2:
                counts["fix_ncx_playorder"] = counts.get("fix_ncx_playorder", 0) + n2
    if census.flags.prune_ncx_targets:
        text, n = strip_ncx_dangling_targets(
            text, posixpath.dirname(out_name), layout.output
        )
        if n:
            counts["ncx_dangling_targets_pruned"] = n
            # The prune leaves the survivors' playOrder values
            # gapped (and pageTargets' shared values without
            # their navPoint anchors): the same contract
            # violation the fragment strip manufactures. The
            # pass is contract-gated, so a still-valid NCX
            # re-runs as a no-op (issue #23's hand-rescue
            # recipe, one gate).
            text, n2 = fix_ncx_playorder(text)
            if n2:
                counts["fix_ncx_playorder"] = counts.get("fix_ncx_playorder", 0) + n2
    if census.shell_ok:
        # The shell repair's playOrder half, UNCONDITIONAL (not
        # contract-gated): epubcheck 5.3 flagged "the first
        # playOrder value is not 1" on the post-prune 448..461
        # run -- the base-free clause reads that satisfied, but
        # on the shell shape the oracle demands the 1-base.
        # Re-sequence to 1..K in document order.
        text, n2 = fix_ncx_playorder(text, force=True)
        if n2:
            counts["fix_ncx_playorder"] = counts.get("fix_ncx_playorder", 0) + n2
    synced = False
    sync_uid = profile.uid or profile.wired_uid
    if sync_uid:
        text, synced = sync_ncx_uid(text, sync_uid)
        if synced:
            report.ncx_uid_synced = True
    if counts or synced or ncx_changed:
        report.add(counts)
        report.files_changed += 1
        return text
    return None


def _rewrite_opf(
    text: str,
    name: str,
    out_name: str,
    zin: EpubArchive,
    profile: _RepairProfile,
    layout: _ReferenceLayout,
    census: _PackageCensus,
    ids_by_doc: dict[str, frozenset[str]],
    report: RepairReport,
    protected_fonts: frozenset[str] = frozenset(),
    script_overrides: dict[str, str] | None = None,
) -> str | None:
    """Repair package structure, reconcile source edges, then encode output edges."""
    opf_changed = False
    # Issue #243: repair XML parseability and package version FIRST, before
    # any ET.fromstring-based or version-gated pass reads the OPF text.
    if census.flags.comment_double_hyphens:
        text, n = fix_comment_double_hyphen(text)
        if n:
            report.add({"fix_comment_double_hyphen": n})
            opf_changed = True
    if census.flags.unbound_prefix:
        # First in the branch: the unbound prefix makes the whole
        # package unparseable, so the parseability scar comes off
        # before the readers that match against the text.
        text, n = fix_unbound_prefixes(text)
        if n:
            report.add({"unbound_prefixes_bound": n})
            opf_changed = True
    if census.flags.package_version:
        # First in the branch: the version declaration is the
        # package's self-description, and every later reader of
        # this text should see the repaired spelling.
        text, n = fix_package_version(text)
        if n:
            report.add({"package_version_fixed": n})
            opf_changed = True
    if census.flags.fix_version_grammar:
        text, vcounts = fix_version_grammar(text)
        if vcounts:
            report.add(vcounts)
            opf_changed = True
    if census.flags.recover_uid_from_ncx and profile.recovered_ncx_uid is not None:
        text, n = recover_uid_from_ncx(text, profile.recovered_ncx_uid)
        if n:
            report.add({"package_uid_recovered_from_ncx": n})
            opf_changed = True
    if census.flags.rewire_package_uid and profile.wired_uid is not None:
        text, n = rewire_package_uid(text)
        if n:
            report.add({"package_uid_rewired": n})
            opf_changed = True
    if name == profile.name and census.flags.prune_orphaned_spine:
        text, n = prune_orphaned_spine(text, profile.directory, zin)
        if n:
            report.add({"orphaned_spine_items_pruned": n})
            opf_changed = True
    if name == profile.name and census.flags.recover_auxiliary_spine:
        text, n = recover_auxiliary_spine(text, profile.directory, zin)
        if n:
            report.add({"auxiliary_spine_items_recovered": n})
            opf_changed = True
    if census.flags.prune_package_self_refs:
        text, n = prune_package_self_refs(text, name)
        if n:
            report.add({"package_self_refs_pruned": n})
            opf_changed = True
    if census.flags.fix_ocf_hygiene:
        text, n = prune_reserved_manifest_entries(text, name)
        if n:
            report.add({"reserved_manifest_items_pruned": n})
            opf_changed = True
    # The OPF-hygiene block runs next: the dedupe drops
    # doomed duplicates before the id renames can spend edits
    # on them, and the toc= wiring reads the deduped
    # manifest's NCX count.
    if census.flags.dedupe_opf_entries:
        text, dcounts = dedupe_opf_entries(text)
        if dcounts:
            report.add(dcounts)
            opf_changed = True
    if census.flags.strip_empty_identifiers:
        text, n = strip_empty_identifiers(text)
        if n:
            report.add({"empty_identifiers_stripped": n})
            opf_changed = True
    if census.flags.opf_dates:
        text, n = fix_opf_dates(text)
        if n:
            report.add({"opf_dates_joined": n})
            opf_changed = True
    if census.flags.fix_opf_metadata:
        text, mcounts = fix_opf_metadata(text)
        if mcounts:
            report.add(mcounts)
            opf_changed = True
    if census.flags.fix_spine_mimes:
        text, n = fix_spine_mimes(text)
        if n:
            report.add({"spine_mimes_normalized": n})
            opf_changed = True
    if census.flags.fix_ncx_ref:
        text, n = fix_spine_toc_ref(text)
        if n:
            report.add({"spine_toc_wired": n})
            opf_changed = True
    if census.flags.fix_ncx_structure:
        text, n = fix_spine_toc_stale(text)
        if n:
            report.add({"spine_toc_repaired": n})
            opf_changed = True
    if census.flags.fix_opf_scheme:
        # With the version gate: the attribute is EPUB 2 vocabulary on a
        # 3.x package (issue #45), and every later reader of this text
        # should see the repaired spelling.
        text, n = fix_opf_scheme(text)
        if n:
            report.add({"opf_scheme_stripped": n})
            opf_changed = True
    if census.flags.prune_dead_spine and census.shell_ok and census.dead_spine_ids:
        # The shell repair's manifest half (gated on the >= 50%
        # signature computed above): dead content items and the
        # spine itemrefs that name them drop together. The NCX
        # half (navPoint prune + forced playOrder re-sequence)
        # runs in the NCX branch.
        href_map = _manifest_href_map(text, profile.directory)
        text, n = prune_dead_spine_items(text, census.dead_spine_ids)
        if n:
            report.add({"dead_spine_items_pruned": n})
            opf_changed = True
        # the guide's href edges: a reference to a confirmed-dead
        # file drops instead of reading OPF-031 + RSC-007
        gone = {href_map[i] for i in census.dead_spine_ids if i in href_map}
        if gone:
            text, n = prune_guide_refs_to(text, profile.directory, gone)
            if n:
                report.add({"dead_spine_guide_refs_dropped": n})
                opf_changed = True
    if census.flags.fix_ids:
        text, n = fix_manifest_ids(text)
        if n:
            report.add({"fix_manifest_ids": n})
            opf_changed = True
    if census.flags.unique_identifier:
        text, n = fix_unique_identifier_wiring(text)
        if n:
            report.add({"unique_identifier_wired": n})
            opf_changed = True
    if census.flags.page_map:
        text, n = strip_page_map(text)
        if n:
            report.add({"page_map_stripped": n})
            opf_changed = True
    if census.flags.strip_epub3_attrs:
        text, n = strip_epub3_attributes(text)
        if n:
            report.add({"epub3_attrs_stripped": n})
            opf_changed = True
    if census.flags.prune_missing:
        # The manifest prune runs before rewrite_space_renames, so
        # the hrefs it reads are still in the SOURCE spelling: the
        # existence set must describe the same layout. `present`
        # carries the renamed spellings, and every raw-space href
        # resolved against it reads as missing — the issue #10
        # collapse (present_src mirrors the content-doc prune
        # above for exactly this reason).
        href_map = _manifest_href_map(text, profile.directory)
        text, n, pruned_ids = prune_missing_manifest_items(
            text, profile.directory, layout.source
        )
        if n:
            report.add({"manifest_items_pruned": n})
            opf_changed = True
        text, n = prune_dangling_edges(text, pruned_ids)
        if n:
            report.add({"prune_edges_rewritten": n})
            opf_changed = True
        # the guide's href edges (built before the prune erased
        # the items): a pruned item's reference drops instead of
        # reading OPF-031 + RSC-007
        gone = {href_map[i] for i in pruned_ids if i in href_map}
        if gone:
            text, n = prune_guide_refs_to(text, profile.directory, gone)
            if n:
                report.add({"prune_guide_refs_dropped": n})
                opf_changed = True
    if census.flags.declare_missing and census.undeclared:
        text, n = declare_missing_manifest_items(
            text, profile.directory, census.undeclared
        )
        if n:
            report.add({"manifest_items_declared": n})
            opf_changed = True
    if census.flags.dedupe_guides:
        text, n = dedupe_guides(text)
        if n:
            report.add({"duplicate_guides_removed": n})
            opf_changed = True
    if census.flags.prune_guide_refs:
        text, n = prune_invalid_guide_refs(text, profile.directory)
        if n:
            report.add({"invalid_guide_refs_pruned": n})
            opf_changed = True
        text, n = prune_missing_guide_refs(text, profile.directory, layout.source)
        if n:
            report.add({"missing_guide_refs_pruned": n})
            opf_changed = True
    if (census.flags.prune_stale_scripted or script_overrides) and profile.major == 3:
        text, n = prune_stale_scripted(
            text,
            profile.directory,
            zin,
            overrides=script_overrides,
            overrides_only=not census.flags.prune_stale_scripted,
        )
        if n:
            report.add({"stale_scripted_pruned": n})
            opf_changed = True
    if census.flags.item_properties:
        # EPUB3 vocabulary: `properties` on a manifest item is
        # illegal below EPUB 3 (the same profile line the
        # strip-epub3-attrs gate draws), so the census result is
        # consumed only where it can be declared honestly.
        if profile.major is not None and profile.major >= 3:
            text, n = fix_manifest_item_properties(
                text, profile.directory, census.item_props
            )
            if n:
                report.add({"item_properties_added": n})
                opf_changed = True
    if census.flags.strip_stub_docs and census.stub_hrefs:
        text, n_items, n_refs, stub_ids = strip_stub_manifest(
            text, profile.directory, census.stub_hrefs
        )
        if n_items:
            report.add(
                {
                    "stub_manifest_items_dropped": n_items,
                    "stub_itemrefs_dropped": n_refs,
                }
            )
            opf_changed = True
        text, n = prune_dangling_edges(text, stub_ids)
        if n:
            report.add({"stub_edges_rewritten": n})
            opf_changed = True
        # the guide's href edges: a dropped stub's guide reference
        # would read OPF-031 + RSC-007 on the pruned book
        text, n = prune_guide_refs_to(text, profile.directory, set(census.stub_hrefs))
        if n:
            report.add({"stub_guide_refs_dropped": n})
            opf_changed = True
    if census.flags.prune_empty_nav:
        text, n = prune_empty_guide(text)
        if n:
            report.add({"empty_guides_pruned": n})
            opf_changed = True
    if census.flags.fix_media_types:

        def peek(resolved: str) -> bytes | None:
            # open the RAW archive name: a resolved (normalized)
            # path silently missed the entry on wild-style books
            return _peek_member(zin, zin.raw_names.get(resolved, resolved))

        text, n = fix_manifest_media_types(
            text, profile.directory, peek, layout.image_types
        )
        if n:
            report.add({"media_types_normalized": n})
            opf_changed = True
    if census.flags.normalize_media_types:
        text, n = normalize_verified_media_types(
            text, profile.directory, zin, profile.major, protected_fonts
        )
        if n:
            report.add({"verified_media_types_normalized": n})
            opf_changed = True
    if census.flags.fix_cover:

        def read_page(page: str) -> str | None:
            try:
                return zin.read_text(zin.raw_names.get(page, page), errors="replace")
            except (KeyError, *_ARCHIVE_READ_ERRORS):
                return None

        text, ccounts = fix_cover_meta(text, profile.directory, read_page)
        if ccounts:
            report.add(ccounts)
            opf_changed = True
    if layout.renames:
        text, n = rewrite_space_renames(
            text,
            posixpath.dirname(name),
            posixpath.dirname(out_name),
            layout.resolved,
        )
        if n:
            report.add({"renamed_refs_rewritten": n})
            opf_changed = True
    # The encodes run after the rewrite (issue #49), on the
    # output-layout spellings with the output directory: see the
    # NCX branch note.
    if census.flags.encode_ref_brackets:
        text, n = encode_bracket_refs(text, posixpath.dirname(out_name), layout.output)
        if n:
            report.add({"bracket_refs_encoded": n})
            opf_changed = True
    if census.flags.normalize_epub2_nfc and profile.major == 2:
        text, n = normalize_epub2_opf_nfc(text)
        if n:
            report.add({"epub2_meta_nfc_normalized": n})
            opf_changed = True
    if census.flags.encode_ref_delims:
        # The manifest href is the primary damaged surface for
        # this class (issue #26: all 36 body-doc items defeat
        # their own resolution at the OPF), so the encode runs
        # here on the same terms as the brackets sibling.
        text, n = encode_delim_refs(text, posixpath.dirname(out_name), layout.output)
        if n:
            report.add({"refs_delim_encoded": n})
            opf_changed = True
    if census.flags.fix_uri_refs:
        text, n = encode_extended_uri_refs(
            text, posixpath.dirname(out_name), layout.output
        )
        if n:
            report.add({"uri_path_chars_encoded": n})
            opf_changed = True
    if census.flags.url_spaces:
        text, n = encode_url_spaces(text)
        if n:
            report.add({"url_spaces_encoded": n})
            opf_changed = True
    if census.flags.strip_anchors:
        # After the reference rewrite, deliberately: ids_by_doc is
        # keyed by the RENAMED output spellings, so a guide href in
        # source spelling would miss its own target's ids and the
        # strip would silently no-op exactly on the books that
        # rename. Once the rewrite has run, a guide href resolving
        # to a renamed doc carries the renamed (ids-keyed)
        # spelling, like the content and NCX anchor halves (which
        # run post-rewrite with out_dir).
        text, n = strip_broken_guide_fragments(
            text, posixpath.dirname(out_name), ids_by_doc
        )
        if n:
            report.add({"guide_fragments_stripped": n})
            opf_changed = True
    if opf_changed:
        report.files_changed += 1
        return text
    return None


def _rewrite_svg(
    text: str,
    src_dir: str,
    out_dir: str,
    flags: RepairFlags,
    layout: _ReferenceLayout,
    report: RepairReport,
    css_sheets: tuple[str, ...] = (),
    pkg_major: int | None = None,
) -> str:
    """Repair SVG markup and rewrite references in output-layout order."""
    if flags.fix_svg_xlink:
        text, n = fix_svg_xlink(text)
        if n:
            report.add({"svg_xlink_bound": n})
    if flags.fix_svg_casing:
        text, svg_counts = fix_svg_casing(
            text, is_svg_doc=True, is_fxl=False, css_sheets=css_sheets
        )
        if svg_counts:
            report.add(svg_counts)
    if flags.normalize_epub2_nfc and pkg_major == 2:
        text, n = normalize_epub2_text_nfc(text, is_svg=True)
        if n:
            report.add({"epub2_text_nfc_normalized": n})
    if flags.svg_dup_ids:
        text, n = fix_svg_dup_ids(text)
        if n:
            report.add({"fix_svg_dup_ids": n})
    if layout.renames:
        text, n = rewrite_space_renames(
            text,
            src_dir,
            out_dir,
            layout.resolved,
            inline_css=True,
        )
        if n:
            report.add({"renamed_refs_rewritten": n})
    # the encodes after the rewrite, the content pipeline's
    # order (issue #49): their existence checks read the
    # renamed layout
    if flags.encode_ref_brackets:
        text, n = encode_bracket_refs(text, out_dir, layout.output)
        if n:
            report.add({"bracket_refs_encoded": n})
    if flags.encode_ref_delims:
        text, n = encode_delim_refs(text, out_dir, layout.output)
        if n:
            report.add({"refs_delim_encoded": n})
    if flags.fix_uri_refs:
        text, n = encode_extended_uri_refs(text, out_dir, layout.output)
        if n:
            report.add({"uri_path_chars_encoded": n})
    if flags.prune_missing:
        text, n = strip_missing_media_refs(text, out_dir, layout.output)
        if n:
            report.add({"missing_media_refs_stripped": n})
    return text


def _rewrite_css(
    text: str,
    src_dir: str,
    out_dir: str,
    is_css: bool,
    flags: RepairFlags,
    layout: _ReferenceLayout,
    report: RepairReport,
    pkg_major: int | None = None,
    unique_images: dict[str, str] | None = None,
) -> str:
    """Repair CSS syntax/legacy/resources against source layout, then rewrite paths."""
    if flags.fix_css_syntax and is_css:
        text, scounts = fix_css_syntax(text, allow_charset=True)
        if scounts:
            report.add(scounts)
    if flags.fix_legacy_css and is_css and pkg_major == 2:
        text, n = fix_legacy_epub2_css(text)
        if n:
            report.add({"legacy_css_normalized": n})
    if flags.prune_missing_css_imports and is_css:
        text, n = prune_missing_css_imports(text, src_dir, layout.source)
        if n:
            report.add({"missing_css_imports_pruned": n})
    if flags.strip_dead_font_faces and is_css:
        # First in the branch: the references it judges are still
        # in the SOURCE spelling, so the existence set is
        # present_src when renames are licensed (the OPF prune's
        # layout rule -- a live font under a raw-space name must
        # not read as dead before its references are rewritten).
        text, n = strip_dead_font_faces(
            text,
            src_dir,
            layout.source,
        )
        if n:
            report.add({"dead_font_faces_stripped": n})
    if flags.fix_css_images and is_css:
        text, icounts = fix_missing_css_images(
            text,
            src_dir,
            layout.source,
            unique_images or {},
        )
        if icounts:
            report.add(icounts)
    if layout.renames:
        text, n = rewrite_space_renames_css(
            text,
            src_dir,
            out_dir,
            layout.resolved,
        )
        if n:
            report.add({"renamed_refs_rewritten": n})
    # The encodes run after the rewrite (issue #49), on the
    # output-layout spellings with the output directory: see the
    # NCX branch note.
    if flags.encode_ref_brackets:
        text, n = encode_bracket_refs_css(text, out_dir, layout.output)
        if n:
            report.add({"bracket_refs_encoded": n})
    if flags.encode_ref_delims:
        text, n = encode_delim_refs_css(text, out_dir, layout.output)
        if n:
            report.add({"refs_delim_encoded": n})
    if flags.fix_uri_refs:
        text, n = encode_extended_uri_refs_css(text, out_dir, layout.output)
        if n:
            report.add({"uri_path_chars_encoded": n})
    return text


def repair_epub(
    src: Path,
    dst: Path,
    flags: RepairFlags | None = None,
) -> RepairReport:
    """Write a repaired copy of `src` to `dst`. Returns a RepairReport.

    Raises ProtectedBook, before `dst` is created, when the book is signed or
    its encryption descriptor covers anything but obfuscated fonts.

    With `fix_ids`, also rewrite invalid manifest ids in the OPF (off by default, since
    it touches the OPF; the dc: metadata is never altered, only item ids and their refs)
    and invalid ids in the NCX.
    With `img_alt`, add `alt=""` to <img> elements missing the required attribute.
    With `strip_attrs`, drop attributes that are invalid XML (digit-led names, unbound
    namespace prefixes like Office VML `v:shapes`).
    With `reserialize`, rebuild any content document that is still not well-formed via
    html5lib (closes unclosed non-void elements); good documents are left untouched.
    With `escape_entities`, escape entity names outside the HTML5 table
    (`&foo;` -> `&amp;foo;`); documents with a DOCTYPE internal subset are skipped.
    With `strip_brokentags`, strip leaked HTML closing tags (e.g. </P>) that render as text.
    With `strip_watermarks`, remove known producer watermarks (e.g. OceanofPDF).

    The structural repairs are all opt-in, never part of the core pass:
    with `empty_body`, inject the exact literal `<p>&#160;</p>` into a strictly
    empty <body> (the numeric reference needs no DTD and the wrapping p is
    the block epubcheck's XHTML 1.1 body content model demands — issue #25);
    with `missing_title`,
    inject a <title>Unknown</title> fallback; with `id_colons`, translate illegal
    colons in id attributes and their #fragment references; with `block_in_inline`,
    unwrap a <span> that illegally wraps a block element; with `invalid_value`, strip
    misplaced value="..." attributes; with `illegal_tags`, delete illegal/deprecated
    tags (<st>, <sentence>, <o>, <w>, <pagebreak>) keeping their inner text — any tag
    name an EPUB stylesheet styles as an element selector is protected for the whole
    book, so styled formatting can never be silently destroyed.
    With `page_map`, drop the nonstandard page-map attribute from the OPF spine.
    Separately, add class="pages" to classless NCX <pageList> elements for EPUBCheck
    compatibility, adding a plain id if needed. NCX declares both attributes optional;
    the validator still decides whether to accept the candidate.
    With `strip_epub3_attrs`, scrub the EPUB3-only attributes epubcheck rejects on an
    EPUB2 package (page-progression-direction, epub:type, aria-label, role,
    aria-hidden, aria-labelledby, aria-describedby). Keep `hidden` so
    hidden content stays hidden.
    With `downgrade_epub3`, downgrade EPUB3/HTML5 semantic elements (figure, figcaption,
    section) to their EPUB2 equivalents with the semantic name kept as a class; names a
    stylesheet styles as an element selector are protected for the whole book.
    With `prune_missing`, remove references to files the archive does not contain
    (RSC-007/PKG-010): dead <link> elements, anchors' href to absent files, absent
    <img> sources (replaced by their alt text when they carry one), and orphaned
    non-spine OPF manifest items. Spine documents are never pruned.
    With `declare_missing`, the RSC-008 inverse: add manifest `<item>` declarations
    for files the archive carries and the book references (content <img src>,
    <link href>, CSS url(), OPF guide references) but the manifest never declared.
    Deterministic ids and blessed media types only; no itemref is written, so the
    spine is untouched. An itemref with no manifest item stays unrepaired (which
    file it meant is underdetermined).
    With `strip_anchors`, strip href attributes that cannot resolve: a #fragment the
    target document does not define (RSC-020/RSC-012; NCX navTargets keep the document
    target) and non-resolvable URI schemes (kindle:, file:). Anchor text is always
    preserved byte-for-byte.
    With `prune_ncx_targets`, remove NCX navPoint/pageTarget elements whose
    <content src> names a document the archive does not contain (RSC-007; issue #23),
    re-homing the surviving children of a dead navPoint one level up, and re-run the
    contract-gated playOrder pass so the survivors' values stay contiguous in the
    same run.
    With `url_spaces`, repair raw-space URLs two ways: percent-encode raw spaces
    in src/href attribute values across the package (OPF href, NCX src, content
    src/href; a literal space is not a valid URL, RSC-020), and RENAME the
    archive entries whose names carry raw spaces to their underscore spellings,
    rewriting every reference to them (OPF href, NCX src, content src/href,
    stylesheet url()) so PKG-010's space-in-filename advisories clear. Underscore,
    never percent-encoding: epubcheck decodes references before entry lookup, so
    encoded entries are unfindable (verified against epubcheck 5.3); ambiguous
    renames (a target that exists, two names converging) are refused per entry,
    and a book with any non-UTF-8 document refuses all of its renames.
    With `fix_container`, generate META-INF/container.xml at the located OPF when the
    container is missing or does not name an existing EPUB package (the gateway
    defect: epubcheck stays fatal while the OPF is unfindable). Otherwise keep the
    container and update the full-path attributes of any renamed renditions.
    With `fix_media_types`, normalize wrong manifest media-type declarations
    (OPF-029) when the file's magic bytes confirm the extension (jpg/png/gif only).
    With `fix_cover`, repair dangling EPUB2 cover wiring: re-point the <meta
    name="cover"> whose content names no manifest id when the OPF guide's cover
    reference resolves to exactly one item, remove it otherwise.
    With `comment_double_hyphens`, replace `--` inside XML comments with an
    en-dash (RSC-016: `--` is not permitted within comments); comment bodies
    only, text nodes and CDATA sections never touched, in content documents,
    the NCX, and the OPF alike.
    With `svg_dup_ids`, rename duplicate `id` values inside standalone `.svg`
    entries (old calibre SVG page renders; RSC-005 'Duplicate "glNNNN"'):
    first occurrence keeps its name, later ones gain `_2`/`_3`..., and
    internal references need no rewrite because they resolve to the first
    definition under every reader's first-match lookup.
    With `duplicate_ids`, the same first-keeps-name rename for duplicate
    `id` values in the content documents themselves (RSC-005 'Duplicate id'
    on .xhtml/.html carriers): every reference to the name still resolves
    to the first definition, exactly as readers resolved it before.
    With `cdata_terminator`, complete a truncated CDATA-terminator comment in
    an inline <style> block (`/*]]>` -> `/*]]>*/`; the CSS-008 'Premature end
    of file' class, one error per affected document).
    With `misnested_inline`, rewrite the Mobipocket drop-cap mis-nest
    (`<i><b>X</i></b>` -> `<i><b>X</b></i>`, em/strong variants and either
    tag order included): the unique well-formed form of the same two spans.
    With `stray_close`, remove an end tag whose element has no open start tag
    (the stray extra `</div>` on a shell page that cascades into 'body must
    be terminated by the matching end-tag'); mis-nested-but-open pairs are
    never touched.
    With `unterminated_attr`, close an attribute value left open to the tag's
    own `>` (`<p class="footnote>` -> `<p class="footnote">`; the RSC-016
    'must not contain the < character' fatal). It runs before the tag-shape
    readers, which an open value otherwise lies to.
    With `unclosed_inline`, end a formatting element where its block ends
    (`<p><b>Text</p>`), and move one that crosses its only block inside it.
    With `bare_xhtml`, put a document shell around a manifest XHTML file that
    holds body markup alone.
    With `unbound_prefix`, bind a prefix the OPF never declares in scope
    inline on the element that uses it (the Calibre embed scar: one dc:
    element carries `ns0:scheme` while the xmlns declaration sits on a
    sibling, out of scope; and, issue #22, the writer's own element half —
    every dc: element self-declares `xmlns:dc` but one, and that
    `<dc:date>`'s ELEMENT prefix is unbound; two RSC-016 fatals plus OPF-030
    on the unique-identifier between them). The URI is evidence-based: the
    same prefix declared elsewhere in the document, or the use site's own
    namespace under an OPF-namespaced package (the OPF namespace for a
    Dublin Core element's attributes, the DC namespace for a `dc:` element
    name); anything else refuses the whole document. Content documents are
    not touched (their unbound prefixes have the --strip-bad-attrs drop).
    With `unique_identifier`, wire the OPF-030 dangling unique-identifier: add
    the id the package names to the first dc:identifier start tag when no
    element carries it. Refuses to guess (absent/empty attribute, non-NCName
    id, already-wired, no dc:identifier, a first identifier that has an id);
    dc: values are never touched.
    With `strip_stub_docs` (lossy, the no_worse bar), drop spine documents whose
    entire visible text is one identical short placeholder repeated across the
    spine (the Bookmate/DRM-sample export whose chapters are all the same
    "content unavailable" notice): the placeholder files, their manifest items,
    spine itemrefs, NCX navPoints, and nav toc entries all go together. Refuses
    when no repeated stub class exists or when the class IS the whole spine (an
    EMPTY book needs a re-source, never a repair).
    """
    report = RepairReport()
    flags = flags or RepairFlags()

    # Only passes that revisit source text benefit from retaining decoded entries.
    needs_cache = (
        flags.strip_anchors
        or flags.repoint_moved_fragments
        or flags.repoint_missing_paths
        or flags.missing_title
        or flags.bare_xhtml
        or flags.strip_pagination
        or flags.item_properties
        or flags.declare_missing
        or flags.strip_stub_docs
        or flags.illegal_tags
        or flags.downgrade_epub3
        or flags.wrap_body_inline
        or flags.strip_empty_anchors
        or flags.nested_anchors
        or flags.legacy_markup
        or flags.strip_epub3_attrs
        or flags.landmark_dupes
        or flags.prune_empty_nav
        or flags.recover_uid_from_ncx
        or flags.body_role
        or flags.nav_aria_name
        or flags.fix_svg_casing
        or flags.fix_lang_dir
        or flags.fix_nested_lists
        or flags.fix_legacy_attrs
        or flags.fix_missing_scripts
        or flags.fix_charset_encoding
        or flags.fix_uri_refs
        or flags.fix_media_types
        or flags.url_spaces
    )
    # Open the source first so opening a broken archive never creates a candidate.
    cache_limit = TEXT_CACHE_BYTES if needs_cache else 0
    reader = _LegacyXmlArchive if flags.transcode_xml_utf8 else EpubArchive
    with (
        reader(src, cache_bytes=cache_limit) as zin,
        nullcontext(_obfuscated_fonts(zin)) as fonts,
        zipfile.ZipFile(dst, "w") as zout,
        ExitStack() as resources,
    ):
        zout.comment = zin.comment
        report.entry_count = len(zin.namelist())
        if isinstance(zin, _LegacyXmlArchive):
            zin.package = _locate_opf(zin)
        profile = _read_repair_profile(zin, flags)
        flags = profile.flags
        content_entries, doc_index_by_name = _index_content_entries(zin, profile)

        # Running-header detection and the page-layer decision need the whole book, so
        # collect content text once up front. Only when the lossy strip is requested.
        runheads: set[str] = set()
        delete_layer = False
        internal_numbering: list[bool] = []
        if flags.strip_pagination:
            info_by_name: dict = {}
            for i in zin.infolist():
                info_by_name.setdefault(i.filename, i)
            htmls = [
                zin.read_text(info_by_name[fn], errors="replace")
                for fn in doc_index_by_name
            ]
            runheads = collect_runheads(htmls)
            # Documents whose standalone numbers are verse/stanza/section numbering
            # (values shared across documents) never contribute page numbers
            # (v1.2.6, issue #38: Don Juan lost 62 stanza numbers to the baked
            # signals before this existed).
            internal_numbering = collect_internal_numbering(htmls)
            delete_layer = detect_page_layer(
                htmls, runheads, internal_flags=internal_numbering
            )

        # The CSS precondition for --unwrap-illegal-tags is a whole-book property:
        # a stylesheet anywhere can style a content document, so scan every stylesheet
        # once up front and protect those tag names everywhere (inline <style> blocks
        # are added per document below).
        book_css_tags: frozenset[str] = frozenset()
        downgrade_css_tags: frozenset[str] = frozenset()
        book_hazards: frozenset[str] = frozenset()
        book_css_sheets: tuple[str, ...] = ()
        reads_hazards = (
            flags.wrap_body_inline
            or flags.strip_empty_anchors
            or flags.nested_anchors
            or flags.legacy_markup
            or flags.strip_epub3_attrs
            or flags.body_role
            or flags.nav_aria_name
            or flags.fix_lang_dir
            or flags.fix_legacy_attrs
        )
        reads_raw_css = (
            flags.fix_svg_casing or flags.fix_nested_lists or flags.fix_legacy_attrs
        )
        if (
            flags.illegal_tags
            or flags.downgrade_epub3
            or reads_hazards
            or reads_raw_css
        ):
            css_texts = [
                zin.read_text(i, errors="replace")
                for i in zin.infolist()
                if i.filename.lower().endswith((".css", ".xpgt"))
            ]
            if reads_raw_css:
                book_css_sheets = tuple(css_texts)
            if flags.illegal_tags:
                book_css_tags = css_protected_tags(*css_texts)
            if reads_hazards:
                book_hazards = style_hazards(*css_texts)
            if flags.downgrade_epub3:
                downgrade_css_tags = css_protected_tags(
                    *css_texts, tags=tuple(EPUB3_DOWNGRADE_TAGS)
                )

        layout = _plan_reference_layout(zin, profile, content_entries, fonts)

        census = _collect_package_census(zin, profile, layout)
        flags = census.flags
        stub_hrefs = census.stub_hrefs
        # The stub drop's view of the broken-reference existence sets: links
        # into a dropped stub doc must read as ABSENT to the prune and the
        # anchor pass, or the drop manufactures the dangling links the gate
        # then rejects (the Goldfinger class, 2026-11-23: 27 stub docs gone
        # while surviving docs' links into them sailed through the prune
        # whose existence set still described the source archive). The
        # rename/encode passes keep the full sets deliberately: they read
        # the SOURCE layout by design (the #10/v1.2.2 layout rule), and a
        # stub doc's file exists there.
        # The subtraction reads the layout each set is written in (issue
        # #49): `present` and the ids_by_doc keys carry the normalized
        # RENAMED spellings, so the stub set is renamed through
        # layout.resolved (normalized source keys) and normalized to match --
        # a dropped stub under a raw-space name otherwise survives the
        # subtraction and its dangling links read live.
        # a renamed stub: normalized ONCE from its raw target; an unrenamed
        # stub stays identity (no re-decode of an already-normalized name)
        stub_renamed = {
            _norm_path(layout.resolved[n]) if n in layout.resolved else n
            for n in stub_hrefs
        }
        anchor_present = layout.output - stub_renamed
        # Build the content inputs after the source and output layouts settle.
        # With anchor cleanup, the prepared text supplies both the census and the writer.
        nav_documents: set[str] = set()
        if (
            stub_hrefs or flags.prune_empty_nav or flags.nav_aria_name
        ) and profile.text is not None:
            for item in _ITEM_TAG_RE.finditer(_mask_protected(profile.text)):
                attrs = _quoted_attrs(item[0])
                if "nav" in attrs.get("properties", "").split():
                    path = _resolve_href(profile.directory, attrs.get("href", ""))
                    if path is not None:
                        nav_documents.add(path)
        doc_titles, book_title = (
            _package_title_sources(zin, profile)
            if flags.missing_title or flags.bare_xhtml
            else ({}, None)
        )
        path_recovery = (
            _plan_path_recovery(zin, profile, layout, stub_renamed)
            if flags.repoint_missing_paths
            else None
        )
        unique_images = (
            collect_unique_archive_images(zin.namelist())
            if flags.fix_css_images
            else {}
        )
        unique_scripts = (
            collect_unique_archive_scripts(zin.namelist())
            if flags.fix_missing_scripts
            else {}
        )
        pkg_fxl, fxl_overrides, reflow_overrides = (
            _fxl_layout_flags(profile.text, profile.directory)
            if flags.fix_svg_casing
            else (False, frozenset(), frozenset())
        )
        fix_ctx = _ContentFixCtx(
            pkg_major=profile.major,
            book_css_tags=book_css_tags,
            downgrade_css_tags=downgrade_css_tags,
            style_hazards=book_hazards,
            runheads=runheads,
            delete_layer=delete_layer,
            internal_numbering=internal_numbering,
            stub_hrefs=stub_hrefs,
            nav_documents=frozenset(nav_documents),
            doc_titles=doc_titles,
            book_title=book_title,
            xhtml_docs=frozenset(
                path
                for path, media in _manifest_media_type_map(
                    profile.text or "", profile.directory
                ).items()
                if media == "application/xhtml+xml"
            )
            if flags.bare_xhtml
            else frozenset(),
            path_recovery=path_recovery,
            space_renames=layout.renames,
            space_resolved=layout.resolved,
            present=layout.output,
            anchor_present=anchor_present,
            source_present=layout.source,
            unique_images=unique_images,
            unique_scripts=unique_scripts,
            css_sheets=book_css_sheets,
            is_fxl_package=pkg_fxl,
            fxl_overrides=fxl_overrides,
            reflowable_overrides=reflow_overrides,
        )
        prepared = None
        ids_by_doc: dict[str, frozenset[str]] = {}
        moved_destinations: dict[str, str] = {}
        if flags.strip_anchors or flags.repoint_moved_fragments:
            prepared = _PreparedContent(
                resources.enter_context(
                    tempfile.SpooledTemporaryFile(
                        max_size=_PREPARED_CONTENT_MEMORY_BYTES
                    )
                )
            )
            ids_by_doc, moved_destinations = _prepare_anchor_documents(
                zin,
                content_entries,
                doc_index_by_name,
                flags,
                fix_ctx,
                prepared,
                stub_renamed,
            )
        script_overrides = (
            _script_removal_documents(
                zin, content_entries, doc_index_by_name, flags, fix_ctx, prepared
            )
            if flags.fix_missing_scripts and profile.major == 3
            else {}
        )

        # The mimetype content is an OCF constant, so adding a missing entry and
        # normalizing wrong or whitespace-padded content is deterministic and
        # semantics-preserving; the gate checks it like any other fix.
        src_mime = zin.getinfo("mimetype") if "mimetype" in zin.namelist() else None
        if src_mime is None:
            report.add({"mimetype_added": 1})
            report.files_changed += 1
        elif zin.read(src_mime) != MIMETYPE:
            report.add({"mimetype_normalized": 1})
            report.files_changed += 1
        elif (
            src_mime.compress_type != zipfile.ZIP_STORED
            or zin.infolist()[0].filename != "mimetype"
            or src_mime.extra
        ):
            # Issue #220: a layout violation (deflated instead of stored, not
            # the first entry, an extra field) is repaired by the unconditional
            # rebuild below, but was silent: the archive changed with an empty
            # report, the gate had nothing to evaluate, and the callers read
            # "no fixes". Record the difference like the content repairs.
            report.add({"mimetype_layout": 1})
            report.files_changed += 1
        # A bare string arcname would make zipfile stamp this entry with the current
        # clock, and it was the only such entry in the archive (every other one is
        # written from its source ZipInfo), so two repairs of one book differed in
        # exactly those bytes. Carry the source timestamp over instead.
        #
        # A fresh ZipInfo rather than the source one: OCF requires the mimetype entry
        # to carry no extra field, so reusing the source entry wholesale would
        # propagate a violation from an already-broken book. external_attr matches
        # what writestr sets for a string arcname, leaving the timestamp as the only
        # change to the output.
        mime_info = zipfile.ZipInfo(
            "mimetype", date_time=src_mime.date_time if src_mime else MIMETYPE_EPOCH
        )
        mime_info.external_attr = 0o600 << 16
        zout.writestr(mime_info, MIMETYPE, compress_type=zipfile.ZIP_STORED)

        # --fix-container: when no container entry resolves to the located
        # OPF (missing, unparseable, or pointing at an absent file), generate
        # the standard container at the OPF the locator found. This is the
        # gateway repair: epubcheck stays fatal while the OPF is unfindable,
        # so no other shipped repair can ever be gate-accepted on the book.
        container_bytes: bytes | None = None
        rootfile_renames = 0
        normalized_version = 0
        rootfile_paths_fixed = 0
        rebuilt_container = False
        names = set(zin.namelist())
        if flags.fix_ocf_hygiene and "META-INF/container.xml" in names:
            try:
                orig_container = zin.read_text("META-INF/container.xml")
            except UnicodeDecodeError:
                pass
            else:
                fixed_container, rootfile_paths_fixed = (
                    fix_container_rootfile_leading_slash(orig_container, names)
                )
                if rootfile_paths_fixed:
                    container_bytes = fixed_container.encode("utf-8")
        if profile.name and (
            flags.fix_container or flags.fix_container_version or layout.renames
        ):
            container = (
                container_bytes.decode("utf-8")
                if container_bytes is not None
                else (
                    zin.read_text("META-INF/container.xml", errors="replace")
                    if "META-INF/container.xml" in names
                    else ""
                )
            )
            rootfiles = list(_container_rootfiles(container, names))
            package_rootfile = _package_rootfile(rootfiles)
            if package_rootfile is None and flags.fix_container:
                container_bytes = generate_container(
                    layout.renames.get(profile.name, profile.name)
                ).encode("utf-8")
                rebuilt_container = True
                rootfile_paths_fixed = 0
            else:
                rewritten = _rewrite_rootfile_paths(
                    container, rootfiles, layout.renames
                )
                if rewritten is not None:
                    container_bytes = rewritten
                rootfile_renames = sum(
                    rootfile.path in layout.renames for rootfile in rootfiles
                )
                rebuilt_container = (
                    flags.fix_container
                    and rewritten is not None
                    and not rootfile_paths_fixed
                )
                if flags.fix_container_version and package_rootfile is not None:
                    try:
                        original = zin.read_text("META-INF/container.xml")
                    except UnicodeDecodeError:
                        pass
                    else:
                        current = (
                            container_bytes.decode("utf-8")
                            if container_bytes
                            else original
                        )
                        new_version, normalized_version = fix_container_version(current)
                        if normalized_version:
                            container_bytes = new_version.encode("utf-8")
        if container_bytes is not None and "META-INF/container.xml" not in (
            zin.namelist()
        ):
            info = zipfile.ZipInfo("META-INF/container.xml", date_time=MIMETYPE_EPOCH)
            info.external_attr = 0o600 << 16
            zout.writestr(info, container_bytes, compress_type=zipfile.ZIP_DEFLATED)
            report.add({"container_generated": 1})
            report.files_changed += 1

        # An entry is re-encoded only when a fix actually fired; an untouched entry is
        # copied byte-for-byte. Re-encoding the decode("utf-8", "replace") round-trip
        # of an unchanged file would silently swap any non-UTF-8 bytes for U+FFFD.
        def write_member(source, output, data, files_before):
            _write_repaired_member(
                zout,
                output,
                data,
                report,
                normalize_compression=flags.normalize_zip_compression,
                transcoded=isinstance(zin, _LegacyXmlArchive)
                and source in zin.transcoded,
                files_before=files_before,
            )

        non_empty_dirs: set[str] = set()
        if flags.fix_ocf_hygiene:
            for member_name in zin.namelist():
                if member_name.endswith("/"):
                    continue
                parent = posixpath.dirname(member_name)
                while parent:
                    non_empty_dirs.add(parent + "/")
                    parent = posixpath.dirname(parent)

        for item in zin.infolist():
            name = item.filename
            files_before = report.files_changed
            if name == "mimetype":
                continue
            if (
                flags.fix_ocf_hygiene
                and item.is_dir()
                and item.file_size == 0
                and name not in non_empty_dirs
            ):
                report.files_changed += 1
                report.add({"empty_zip_dirs_removed": 1})
                continue
            has_prepared_text = prepared is not None and item in prepared
            if not has_prepared_text and (
                flags.strip_watermarks
                and name.rsplit("/", 1)[-1].lower() in MARKER_NAMES
            ):
                report.files_changed += 1
                report.add({"dropped_marker": 1})
                continue
            # A dropped stub doc stays in the archive only as an unreferenced
            # file: the copy skips it, so the reading order no longer opens it.
            if flags.strip_stub_docs and _norm_path(name) in stub_hrefs:
                report.files_changed += 1
                report.add({"stub_docs_dropped": 1})
                continue
            # A stale container entry is replaced wholesale (it names an OPF
            # that is not in the archive); written before the generated
            # insertion could not fire, since the entry exists here.
            if container_bytes is not None and name == "META-INF/container.xml":
                if rebuilt_container:
                    report.add({"container_generated": 1})
                elif rootfile_renames:
                    report.add({"renamed_refs_rewritten": rootfile_renames})
                if rootfile_paths_fixed:
                    report.add({"container_rootfile_paths_fixed": rootfile_paths_fixed})
                if normalized_version:
                    report.add({"container_version_fixed": normalized_version})
                report.files_changed += 1
                write_member(item, copy.copy(item), container_bytes, files_before)
                continue
            # The rename half: a space-bearing entry is written under its
            # underscore spelling. A fresh ZipInfo, not a bare-string
            # arcname (that would stamp the current clock into the output;
            # see the mimetype note above).
            #
            # Either way the write gets a PRIVATE ZipInfo (the fresh one on a
            # rename, a shallow copy otherwise): writestr stamps the info it
            # is handed with the DESTINATION offsets (header_offset, sizes
            # go onto it for the central directory), and sharing the
            # source's info repointed zin's own name lookups into the
            # output file mid-loop. The media-type peek's by-name opens then
            # read whatever bytes sit at the drifted offset, and one bad
            # local-header check killed the whole book as unreadable
            # (issue #18, 56 books in the 2026-10-25 structural run).
            out_item = item
            if name in layout.renames:
                out_item = zipfile.ZipInfo(
                    layout.renames[name], date_time=item.date_time
                )
                out_item.external_attr = item.external_attr
                out_item.compress_type = item.compress_type
                report.add({"entries_renamed": 1})
                if name in layout.case_moves:
                    report.add({"case_collisions_renamed": 1})
                report.renamed_entries[name] = out_item.filename
                report.files_changed += 1
            else:
                out_item = copy.copy(item)
            # read(item), not read(name): with duplicate entry names (seen in broken
            # EPUBs), read(name) resolves to one copy of the name for every duplicate.
            data = zin.read(item)
            low = name.lower()

            # The fix branches below need UTF-8 text. A document in any other
            # encoding (windows-1252, UTF-16) must never be decoded with
            # replacement and re-encoded: that materializes U+FFFD mojibake
            # under an XML declaration that still names the old encoding, and
            # the result is usually well-formed, so the gate cannot see the
            # damage. The entry is copied byte-for-byte and reported for
            # manual repair instead.
            reference_edits = (
                layout.renames
                or flags.encode_ref_brackets
                or flags.encode_ref_delims
                or flags.fix_uri_refs
            )
            rewrite_svg = low.endswith(".svg") and (
                reference_edits
                or flags.svg_dup_ids
                or flags.fix_svg_xlink
                or flags.fix_svg_casing
                or (flags.normalize_epub2_nfc and profile.major == 2)
                or flags.prune_missing
            )
            rewrite_css = low.endswith((".css", ".xpgt")) and (
                reference_edits
                or (
                    low.endswith(".css")
                    and (
                        flags.strip_dead_font_faces
                        or flags.prune_missing_css_imports
                        or flags.fix_css_syntax
                        or flags.fix_legacy_css
                        or flags.fix_css_images
                        or flags.fix_charset_encoding
                    )
                )
            )
            if flags.fix_charset_encoding and low.endswith(".css"):
                transcoded_css = transcode_css_to_utf8(data)
                if transcoded_css is not None:
                    data = transcoded_css
                    report.add({"css_transcoded_utf8": 1})
                    report.files_changed += 1
            if (
                low.endswith((".ncx", ".opf"))
                or item in content_entries
                or rewrite_svg
                or rewrite_css
            ):
                try:
                    text = zin.read_text(item, data=data)
                except UnicodeDecodeError:
                    report.add({"non_utf8_docs_skipped": 1})
                    write_member(item, out_item, data, files_before)
                    continue

            if low.endswith(".ncx"):
                changed = _rewrite_ncx(
                    text,
                    name,
                    out_item.filename,
                    profile,
                    layout,
                    census,
                    ids_by_doc,
                    report,
                    path_recovery,
                )
                if changed is not None:
                    data = changed.encode("utf-8")
            elif low.endswith(".opf"):
                changed = _rewrite_opf(
                    text,
                    name,
                    out_item.filename,
                    zin,
                    profile,
                    layout,
                    census,
                    ids_by_doc,
                    report,
                    protected_fonts=fonts,
                    script_overrides=script_overrides or None,
                )
                if changed is not None:
                    data = changed.encode("utf-8")
            elif item in content_entries:
                # the strip's book-level lists are keyed by archive name, so
                # the lookup is exact however many entries the loop skipped
                if prepared is not None:
                    text, counts, refused = prepared.take(item)
                else:
                    text, counts, refused = _content_fix_pipeline(
                        text,
                        flags,
                        fix_ctx,
                        doc_index_by_name[name],
                        name,
                        posixpath.dirname(out_item.filename),
                    )
                if refused:
                    report.watermark_refusals += refused
                # The anchor pass runs last: its id snapshot describes the
                # document as every earlier fix leaves it, so a fix that
                # deletes an id (the unwraps, the resource prunes) can no
                # longer strand a fragment the snapshot still believed in.
                if moved_destinations:
                    text, n = _repoint_moved_fragments(
                        text, out_item.filename, ids_by_doc, moved_destinations
                    )
                    if n:
                        counts["moved_fragments_repointed"] = n
                if flags.strip_anchors:
                    text, acounts = strip_broken_anchors_doc(
                        text,
                        posixpath.dirname(out_item.filename),
                        ids_by_doc.get(_norm_path(out_item.filename), frozenset()),
                        ids_by_doc,
                    )
                    if acounts:
                        counts.update(acounts)
                if counts:
                    report.add(counts)
                    report.files_changed += 1
                    data = text.encode("utf-8")
            elif rewrite_svg or rewrite_css:
                original = text
                src_dir = posixpath.dirname(name)
                out_dir = posixpath.dirname(out_item.filename)
                if rewrite_svg:
                    text = _rewrite_svg(
                        text,
                        src_dir,
                        out_dir,
                        flags,
                        layout,
                        report,
                        css_sheets=book_css_sheets,
                        pkg_major=profile.major,
                    )
                else:
                    text = _rewrite_css(
                        text,
                        src_dir,
                        out_dir,
                        low.endswith(".css"),
                        flags,
                        layout,
                        report,
                        pkg_major=profile.major,
                        unique_images=unique_images,
                    )
                if text != original:
                    report.files_changed += 1
                    data = text.encode("utf-8")

            write_member(item, out_item, data, files_before)

        report.out_entry_count = len(zout.namelist())
    return report
