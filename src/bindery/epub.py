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
from html import unescape
from pathlib import Path
from typing import BinaryIO, NamedTuple
from urllib.parse import quote as url_quote
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from xml.parsers import expat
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
from ._protection import require_repairable
from ._text_uri_repairs import (
    collect_unique_archive_scripts,
    encode_extended_uri_ref,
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
    _CSS_COMMENT_OR_STRING_RE,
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
    _sanitize_ncname,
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
    rewrite_css_references,
    rewrite_markup_references,
    strip_attrs_in_start_tags,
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

CONTENT_SUFFIXES = (".xhtml", ".html", ".htm", ".xml")

# The OCF-mandated content of the mimetype entry: exact bytes, no trailing newline.
MIMETYPE = b"application/epub+zip"
# The timestamp for a mimetype entry we are adding, where there is nothing to inherit.
# A constant, not the wall clock, so repairing the same book twice is byte-identical.
# 1980-01-01 is the earliest a zip can represent.
MIMETYPE_EPOCH = (1980, 1, 1, 0, 0, 0)

# Stray marker entries injected by producers (case-insensitive base name)
MARKER_NAMES = {"oceanofpdf.com"}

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
_ROOTFILE_TAG_RE = re.compile(r"<(?:[\w.-]+:)?rootfile(?=\s|/?>)")
_OPF_MEDIA_TYPE = "application/oebps-package+xml"

# ZIP member names are raw, but container.xml escapes XML attribute text.
_XML_ATTR_ENTITIES = {"&quot;": '"', "&apos;": "'"}


class _ContainerRootfile(NamedTuple):
    path: str
    media_type: str | None
    quote: str
    start: int
    end: int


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


def _plan_renames(existing: set[str]) -> dict[str, str]:
    """Map every invalid id in `existing` to a valid replacement no other id claims.

    Iteration is sorted rather than in set order because two invalid ids can want the
    same replacement (`1:2` and `1_2` both yield `id_1_2`); set order made which one
    got the extra `_` prefix depend on the hash seed, so the same book repaired to
    different bytes from run to run.
    """
    rename: dict[str, str] = {}
    taken = set(existing)
    for old in sorted(existing):
        if not _is_invalid_ncname(old):
            continue
        new = "id_" + _sanitize_ncname(old)
        while new in taken:
            new = "_" + new
        taken.add(new)
        rename[old] = new
    return rename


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


# Any id attribute, either quote style (the OPF _ITEM_ID_RE is item-specific;
# NCX toolchains emit both styles). The lookbehind is the fix_id_colons guard
# (issue #30): `\b` alone also fires right after a hyphen or colon, so
# `data-id`/`xml:id` values read as ids here.
_XML_ID_RE = re.compile(
    r"""(\b(?<![\w:.-])id=)(["'])((?:(?!\2).)*)(\2)""", re.IGNORECASE
)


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


# Both accept single or double quotes; group 3 is the uid value and group(1)+group(4)
# reconstruct everything around it, so the replacement logic is quote-agnostic too.
# The element may carry a namespace prefix: the 2010-era O'Reilly NCX spellings
# every element as <ncx:meta> (v0.57.1, the issue #22 specimen's residual
# NCX-001). The prefix group needs its trailing colon, so it cannot swallow
# into the [^>]* runs, and a failing split re-parts only within the tag name.
_DTB_UID_RE = re.compile(
    r"(<(?:[A-Za-z_][\w.:-]*:)?meta\b[^>]*\b(?<![\w:.-])name=[\"']dtb:uid[\"']"
    r"[^>]*\b(?<![\w:.-])content=([\"']))((?:(?!\2).)*)(\2)",
    re.IGNORECASE,
)
_DTB_UID_RE_REV = re.compile(
    r"(<(?:[A-Za-z_][\w.:-]*:)?meta\b[^>]*\b(?<![\w:.-])content=([\"']))((?:(?!\2).)*)"
    r"(\2[^>]*\b(?<![\w:.-])name=[\"']dtb:uid[\"'][^>]*>)",
    re.IGNORECASE,
)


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


_SPINE_PAGE_MAP_RE = re.compile(r"(<spine\b[^>]*?)\s+page-map=(?:\"[^\"]*\"|'[^']*')")


# --fix-opf-scheme: `opf:scheme` is EPUB 2 vocabulary on the dc:identifier;
# under the EPUB 3 rules epubcheck rejects it (RSC-005, attribute not
# allowed here), typically after `calibredb embed_metadata` rewrote the
# package (issue #45). The attribute is scoped to dc:identifier start tags:
# nothing else may carry it, and display text quoting it is untouched.
_OPF_SCHEME_ATTR_RE = re.compile(
    r"""\s+(?:[\w.-]+:)?opf:scheme\s*=\s*(["'])(?:(?!\1).)*\1"""
)
_DC_IDENTIFIER_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?dc:identifier(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""",
    re.IGNORECASE,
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
_XLINK_NS_URI = "http://www.w3.org/1999/xlink"
_EMBEDDED_ITEM_PROPERTIES = {"svg": "svg", "math": "mathml", "switch": "switch"}
_REMOTE_SCHEMES = ("http://", "https://")
_ARCHIVE_READ_ERRORS = (zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError)
_ARCHIVE_TEXT_ERRORS = (
    UnicodeDecodeError,
    zipfile.BadZipFile,
    OSError,
    RuntimeError,
    zlib.error,
    EOFError,
)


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


def _manifest_ids(opf_text: str) -> frozenset[str]:
    return frozenset(m.group(3) for m in _ITEM_ID_RE.finditer(opf_text))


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
        end_tok = "/>" if tag.endswith("/>") else ">"
        escaped = _attr_escape(target_id, '"')
        new_tag = tag[: -len(end_tok)].rstrip() + f' toc="{escaped}"' + end_tok
        return opf_text[: spine.start()] + new_tag + opf_text[spine.end() :], 1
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

    tag = opf_text[spine.start() : spine.end()]
    end = "/>" if tag.endswith("/>") else ">"
    item_id = ncx_ids[0].replace('"', "&quot;")
    new_tag = tag[: -len(end)].rstrip() + f' toc="{item_id}"' + end
    return opf_text[: spine.start()] + new_tag + opf_text[spine.end() :], 1


def _package_attrs(markup: str) -> dict[str, str]:
    package = _PACKAGE_TAG_RE.search(markup)
    return _quoted_attrs(package[0]) if package else {}


def _quoted_attrs(tag: str) -> dict[str, str]:
    return {
        name.lower(): value for name, quote, value, *_ in walk_attrs(tag, 1) if quote
    }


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

# A URI scheme per RFC 3986: letter, then letter/digit/+/-/. up to a colon.
# Relative paths and fragments never match (no colon before the first /?#).
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")
# Schemes a reader can actually resolve; everything else in an anchor
# (kindle:embed:, file:, scrivcmt:) is a dead reference. Fixed, documented
# set: extend only with a named epubcheck finding, never speculatively.
_RESOLVABLE_SCHEMES = {"http", "https", "mailto"}


# Numeric character references (&#38; / &#x26;): every XML parser decodes them
# in attribute values, and saxutils' unescape covers only the named five. A
# reference outside the decode set reads as absent to the existence checks,
# which is the destructive half of issue #20 one encoding step removed.
_NUMERIC_REF_RE = re.compile(r"&#(\d+|x[0-9a-fA-F]+);")


def _decode_numeric_refs(s: str) -> str:
    if "&#" not in s:
        return s

    def repl(m: re.Match) -> str:
        digits = m.group(1)
        # The hex alternative captures its lowercase x (XML's only spelling):
        # strip it here. Feeding it to int() raised ValueError on the first
        # href carrying &#x2013; and killed the whole-library sweep (2026-11-03).
        cp = int(digits[1:], 16) if digits[0] in "xX" else int(digits, 10)
        return chr(cp) if 0 < cp <= 0x10FFFF else m.group(0)

    return _NUMERIC_REF_RE.sub(repl, s)


def _resolve_href(base_dir: str, href: str) -> str | None:
    """Resolve a package-relative href to an archive path, or None when it
    cannot denote an archive file (external scheme, empty target). The
    fragment is dropped first: it selects a position in the file, not the file.

    The value arrives XML-escaped (attribute text: ``&amp;`` where the file
    name carries ``&``), while archive entry names are raw; the five
    predefined entities and the numeric character references are decoded
    before anything else, so a properly escaped href resolves to its entry
    instead of reading as absent (the prune's false removals and the
    declarer's duplicates on the raw-ampersand books, issue #20). Decoding
    runs before the fragment split deliberately: ``&#38;`` carries its own
    ``#``, and the character the value denotes is what URL semantics apply
    to. A real parser decodes nothing else in an attribute value, so named
    entities like ``&copy;`` deliberately stay spelled out."""
    decoded = _decode_numeric_refs(_xml_unescape(href, _XML_ATTR_ENTITIES))
    stripped = decoded.strip()
    if not stripped or _URL_SCHEME_RE.match(stripped):
        return None
    target = decoded.partition("#")[0]
    if not target:
        return None
    return _norm_path(posixpath.join(base_dir, target))


def _norm_fragment(frag: str) -> str:
    """The document-level identity of a URI fragment (issue #29): the same
    decode chain `_resolve_href` applies to the path portion -- the five
    predefined entities plus numeric character references, then RFC 3986
    percent-decoding -- applied to the `#`-tail. Internal links to non-ASCII
    ids are percent-encoded on the wire (`href="#caf%C3%A9"` names
    `<h2 id="café">`), and the ids sets hold the raw attribute spellings, so
    a fragment compared undecoded read as absent and the anchor cleaners
    stripped valid links, ToC entries, and guide landmarks."""
    return unquote(_decode_numeric_refs(_xml_unescape(frag, _XML_ATTR_ENTITIES)))


def space_rename_map(names) -> dict[str, str]:
    """The --encode-url-spaces rename half: raw entry name -> underscore
    spelling for every entry whose name carries raw spaces (PKG-010).

    Underscore, never percent-encoding: epubcheck DECODES references
    before entry lookup, so encoded entries are unfindable by the encoded
    references pointing at them (both-sides-%20 breaks lookups, verified
    against epubcheck 5.3 on 2026-09-17); the underscore spelling resolves
    under either reading model and contains no space, which is the point.
    Ambiguities are refused per entry: two names mapping to one target,
    or a target that already exists as an entry, leave that entry (and
    its references) untouched.
    """
    existing = set(names)
    renames: dict[str, str] = {}
    taken: set[str] = set()
    seen: set[str] = set()
    for n in names:
        if " " not in n:
            continue
        # A duplicated name (broken archives carry them) refuses: renaming
        # would fold two entries into one.
        if n in seen:
            renames.pop(n, None)
            continue
        seen.add(n)
        target = n.replace(" ", "_")
        if target in existing or target in taken:
            continue
        renames[n] = target
        taken.add(target)
    return renames


# Removes the href attribute (with its leading whitespace) from a tag body.
_DROP_HREF_ATTR_RE = re.compile(r"""\s+href\s*=\s*(?:"[^"]*"|'[^']*')""", re.IGNORECASE)


def _encode_ref_path(path: str) -> str:
    """Percent-encode the characters epubcheck refuses in a URL path
    (RSC-020 'Illegal character in path segment'): the rename half writes
    entry spellings that can carry '[' and ']' alongside the spaces it
    removes, and writing them raw re-flagged every rewritten reference
    (issue #19: five books' error counts multiplied). epubcheck DECODES
    references before entry lookup, so the encoded form still resolves to
    the raw-spelled entry."""
    if "[" not in path and "]" not in path:
        return path
    return path.replace("[", "%5B").replace("]", "%5D")


def _resolve_rename_target(
    value: str, lookup_dir: str, resolved_map: dict[str, str]
) -> tuple[str, str] | None:
    """Resolve one reference against the renamed-entry map, returning
    (resolved source name, fragment). The fragment is split first (URL
    semantics); when the split base misses the map and the value carries a
    `#`, the whole value is retried as a path: a raw `#` can belong to the
    FILENAME (`Ch #01.xhtml` under --encode-url-spaces, issue #49's
    composition), and the split read a phantom fragment that defeated the
    rewrite, leaving the later encodes to encode the space around an
    unrewritten reference."""
    resolved = _resolve_href(lookup_dir, value)
    fragment = value.partition("#")[2]
    if resolved is not None and resolved in resolved_map:
        return resolved, fragment
    if fragment:
        decoded = _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
        if decoded and not _URL_SCHEME_RE.match(decoded):
            whole = _norm_path(posixpath.join(lookup_dir, decoded))
            if whole in resolved_map:
                return whole, ""
    return None


def _rewrite_rename_ref(
    value: str, lookup_dir: str, out_dir: str, resolved_map: dict[str, str], quote: str
) -> str:
    hit = _resolve_rename_target(value, lookup_dir, resolved_map)
    if hit is None:
        return value
    resolved, fragment = hit
    target = resolved_map[resolved]
    path = _encode_ref_path(posixpath.relpath(target, out_dir or "."))
    escaped = _xml_escape(path, {quote: "&quot;" if quote == '"' else "&apos;"})
    return escaped + (f"#{fragment}" if fragment else "")


def rewrite_space_renames(
    text: str,
    lookup_dir: str,
    out_dir: str,
    resolved_map: dict[str, str],
    *,
    inline_css: bool = False,
) -> tuple[str, int]:
    """Rewrite src/href values that resolve to a renamed entry, to the
    entry's new spelling relative to the document. `lookup_dir` is the
    document's directory in the layout the references were written in;
    `out_dir` the same document's directory in the (identically renamed)
    output layout, which the replacement is spelled against. The two
    differ only when a parent directory of the document itself renames.

    The attribute match is anchored inside real start tags and processing
    instructions, outside comments and CDATA (the encode_url_spaces anchor):
    display text can carry href="...", and the bare attribute regex pairs the
    phantom quote with the next real markup quote, rewriting a value that was
    never a reference."""
    count = 0

    def rewrite_style_attr(value: str, quote: str) -> tuple[str, int]:
        decoded = _decode_numeric_refs(_xml_unescape(value, _XML_ATTR_ENTITIES))
        css, edits = rewrite_space_renames_css(
            decoded, lookup_dir, out_dir, resolved_map
        )
        return _xml_escape(css, {quote: "&quot;" if quote == '"' else "&apos;"}), edits

    def rewrite_style_body(css: str) -> str:
        nonlocal count
        parts = _PROTECTED_RE.split(css)
        for i, part in enumerate(parts):
            if i % 2 == 0:
                parts[i], n = rewrite_space_renames_css(
                    part, lookup_dir, out_dir, resolved_map, xml=True
                )
            elif part.startswith("/*<![CDATA[*/"):
                opening, closing = "/*<![CDATA[*/", "/*]]>*/"
                rewritten, n = rewrite_space_renames_css(
                    part[len(opening) : -len(closing)],
                    lookup_dir,
                    out_dir,
                    resolved_map,
                )
                parts[i] = opening + rewritten + closing
            elif part.startswith("<![CDATA["):
                opening, closing = "<![CDATA[", "]]>"
                rewritten, n = rewrite_space_renames_css(
                    part[len(opening) : -len(closing)],
                    lookup_dir,
                    out_dir,
                    resolved_map,
                )
                parts[i] = opening + rewritten + closing
            else:
                continue
            count += n
        return "".join(parts)

    if inline_css:
        parts: list[str] = []
        last = 0
        for style in _STYLE_BLOCK_RE.finditer(_mask_protected(text)):
            start, end = style.span(1)
            parts.extend((text[last:start], rewrite_style_body(text[start:end])))
            last = end
        if parts:
            text = "".join(parts) + text[last:]

    text, attrs_changed = rewrite_markup_references(
        text,
        lambda value, quote: _rewrite_rename_ref(
            value, lookup_dir, out_dir, resolved_map, quote
        ),
        style=rewrite_style_attr if inline_css else None,
    )
    return text, count + attrs_changed


_REMOTE_CSS_TOKEN_RE = re.compile(
    r"""(?P<remote>(?<![\w\\-])url\(\s*(?:"https?://[^"]++"|'https?://[^']++'|"""
    r"""https?://[^\s()'"]++)\s*\))|""" + _CSS_COMMENT_OR_STRING_RE.pattern,
    re.IGNORECASE | re.DOTALL,
)


def _has_remote_css_url(css: str) -> bool:
    if "url(" not in css.lower():
        return False
    css = _PROTECTED_RE.sub(lambda m: " " if m[0].startswith("<!--") else m[0], css)
    return any(token["remote"] for token in _REMOTE_CSS_TOKEN_RE.finditer(css))


def rewrite_space_renames_css(
    text: str,
    lookup_dir: str,
    out_dir: str,
    resolved_map: dict[str, str],
    *,
    xml: bool = False,
) -> tuple[str, int]:
    """The same rewrite for stylesheet url() tokens (quoted and bare)."""

    def replacement(value: str) -> str | None:
        hit = _resolve_rename_target(value, lookup_dir, resolved_map)
        if hit is None:
            return None
        resolved, fragment = hit
        path = _encode_ref_path(
            posixpath.relpath(resolved_map[resolved], out_dir or ".")
        )
        if xml:
            path = _xml_escape(path)
        return path + (f"#{fragment}" if fragment else "")

    return rewrite_css_references(text, replacement)


# Attribute accessors for the reference repairs. Whitespace-anchored (not \b)
# so `data-href`-style names stay out; the optional namespaced prefix must end
# in a colon, so `xlink:href` is covered and `data-src` is not. Group 2 is the
# value in either quote style.
_HREF_ATTR_RE = re.compile(
    r"""(?:^|\s)href\s*=\s*(["'])((?:(?!\1).)*)\1""", re.IGNORECASE
)
_SRC_ATTR_RE = re.compile(
    r"""(?:^|\s)src\s*=\s*(["'])((?:(?!\1).)*)\1""", re.IGNORECASE
)
_ALT_ATTR_RE = re.compile(
    r"""(?:^|\s)alt\s*=\s*(["'])((?:(?!\1).)*)\1""", re.IGNORECASE
)
_IDREF_ATTR_RE = re.compile(
    r"""((?:^|\s)idref\s*=\s*)([\"'])((?:(?!\2).)+)(\2)""", re.IGNORECASE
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
_ITEM_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?item\b(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""", re.IGNORECASE
)
# `<itemref` must not be swallowed by the `<item\b` matcher above (\b has no
# boundary before the 'r'), and its own idref carries the spine order.
# The optional prefix keeps the two apart under prefixed packages too
# (<opf:item> / <opf:itemref>, issue #20): after the prefix's colon the
# same \b logic separates item from itemref.
_SPINE_ITEM_RE = re.compile(
    r"""<(?:[\w.-]+:)?itemref\b(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""", re.IGNORECASE
)
# `\b` is what keeps `<item\b` from matching `<itemref`: "itemref" has a word
# character right after "item", so there is no boundary there.
_NCX_CONTENT_SRC_RE = re.compile(
    r"""(<(?:[\w.-]+:)?content(?=[\s/>])[^>]*?\s(?:[\w.-]+:)?src\s*=\s*)(["'])((?:(?!\2).)*)(\2)""",
    re.IGNORECASE,
)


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


_OPF_XML = "{http://www.idpf.org/2007/opf}"
_DC_XML = "{http://purl.org/dc/elements/1.1/}"
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_XML_ID = "{http://www.w3.org/XML/1998/namespace}id"


def _structural_package(text: str) -> ET.Element | None:
    """Parse a readable OPF for proof before modifying original source spans."""
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        return None
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return None
    return root if root.tag == _OPF_XML + "package" else None


def _package_ids(root: ET.Element) -> Counter[str]:
    return Counter(
        value
        for element in root.iter()
        for key in ("id", _XML_ID)
        if (value := element.get(key))
    )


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


_XHTML_XML = "{http://www.w3.org/1999/xhtml}"
_EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"


@dataclass(frozen=True)
class _SpinePackage:
    ids: Counter[str]
    paths: dict[str, list[ET.Element]]
    items: dict[str, str]
    refs: list[ET.Element]
    manifest_end: re.Match[str]
    spine_end: re.Match[str]
    ref_spans: list[tuple[re.Match[str], int]]


def _local_archive_path(directory: str, href: str) -> str | None:
    """Resolve a parsed XML attribute whose URL must name a local member."""
    path = href.partition("#")[0]
    if (
        not path
        or path.startswith(("/", "\\"))
        or "?" in path
        or _URL_SCHEME_RE.match(path)
    ):
        return None
    resolved = _norm_path(posixpath.join(directory, path))
    return (
        resolved if resolved != ".." and not resolved.startswith(("/", "../")) else None
    )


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


_NCX_XML = "{http://www.daisy.org/z3986/2005/ncx/}"


def _parse_static_xml(text: str) -> ET.Element | None:
    if re.search(
        r"<!ENTITY\b|<!DOCTYPE[^>\[]*\[", _mask_protected(text), re.IGNORECASE
    ):
        return None
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return None
    if any(
        node.tag == _XHTML_XML + "base" or _XML_BASE in node.attrib
        for node in root.iter()
    ):
        return None
    return root


def _read_static_xml(zin: EpubArchive, raw: str | None) -> ET.Element | None:
    if raw is None:
        return None
    try:
        return _parse_static_xml(zin.read_text(raw))
    except _ARCHIVE_TEXT_ERRORS:
        return None


def _read_static_xhtml(zin: EpubArchive, raw: str | None) -> ET.Element | None:
    root = _read_static_xml(zin, raw)
    return root if root is not None and root.tag == _XHTML_XML + "html" else None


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


def _uid_text_eq(left: str, right: str) -> bool:
    """Compare two serialized uid spellings by their decoded value.

    The OPF side is element text (raw quotes legal, `&` escaped); the NCX
    side is attribute text (quotes must be escaped). Both decode through the
    shared attribute chain before comparing, so escaped-but-equal values do
    not fire the sync (issue #222)."""
    decoded_left = _decode_numeric_refs(_xml_unescape(left, _XML_ATTR_ENTITIES))
    decoded_right = _decode_numeric_refs(_xml_unescape(right, _XML_ATTR_ENTITIES))
    return decoded_left == decoded_right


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
        with zipfile.ZipFile(src) as z:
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


def spine_dangles(src: Path) -> int | None:
    """The issue #10 read of the probe: the dangle count alone."""
    resolution = spine_resolution(src)
    return None if resolution is None else resolution.dangles


def ncx_uid_mismatch(src: Path) -> bool:
    """Cheaply detect NCX-001 (toc.ncx dtb:uid != OPF unique-identifier) without epubcheck."""
    try:
        with zipfile.ZipFile(src) as z:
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
                _resolve_href,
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
                _resolve_href,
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
            _resolve_href,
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
            _resolve_href,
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
        if (stub_hrefs or flags.prune_empty_nav) and profile.text is not None:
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


def encode_bracket_refs(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Percent-encode raw ``[``/``]`` in the PATH portion of internal src/href
    references whose archive target exists with the raw brackets (RSC-020
    'Illegal character in path segment'). The issue #19 mechanism: epubcheck
    decodes references before entry lookup, so the encoded spelling resolves
    to the raw-spelled entry; encode_url_spaces performs this encoding only
    while renaming space-bearing entries, and brackets WITHOUT spaces were
    uncovered (the 2026-11-04 census's 59-book lane). The fragment and query
    portions are left untouched (brackets there are not path-segment
    findings), the entry names are never renamed, and references whose
    target cannot be resolved stay as written. The anchor is the same
    start-tag/processing-instruction matcher the space renames use:
    display text carrying href="..." is never rewritten."""
    return rewrite_markup_references(
        text, lambda value, _: _bracket_ref(value, lookup_dir, present) or value
    )


def _bracket_ref(
    value: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> str | None:
    split = re.search(r"[?#]", value)
    path = value[: split.start()] if split else value
    if "[" not in path and "]" not in path:
        return None
    resolved = _resolve_href(lookup_dir, value)
    if resolved is None or resolved not in present:
        return None
    return _encode_ref_path(path) + value[len(path) :]


def encode_bracket_refs_css(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Apply the bracket encode to stylesheet references."""
    return rewrite_css_references(
        text, lambda value: _bracket_ref(value, lookup_dir, present)
    )


def _delim_variant_target(base_dir: str, href: str) -> str | None:
    """The archive path a delim-damaged href names once its raw ``#``/``?``
    are percent-encoded, or None when no such spelling can denote a file.
    The recoverability test the shell census's guard and the delim encode
    share: the href as written resolves with ``#`` meaning fragment and
    ``?`` meaning query (RFC 3986 parsing, what every reader does with it),
    and the only spelling that can find the file reads them as literal
    filename characters. The scheme and empty-target refusals are the
    resolver's; a href with no literal delimiter in the raw attribute text
    is out of scope (an entity-encoded delimiter is not rewritten -- the
    encode edits the attribute text verbatim and cannot re-spell what the
    text does not carry)."""
    if "#" not in href and "?" not in href:
        return None
    if "&#" in href:
        # A numeric character reference anywhere in the attribute text: the
        # entity's own spelling carries a raw `#` (`&#38;`, `&#35;`), so the
        # raw-text delimiter split can land INSIDE the entity and the
        # verbatim rewrite would corrupt it (`&#38;` -> `&%2338;`, a
        # malformed entity on a reference that resolved fine -- the
        # code-review pass on this fix). Refuse the value wholesale; the
        # entity-spelled shape is hand-repair territory.
        return None
    if href[0] in "#?":
        # An empty path portion: a pure in-document fragment/query anchor,
        # never filename damage, even if an archive entry shares the name
        # (rewriting `#intro` -> `%23intro` would retarget the anchor).
        return None
    decoded = _decode_numeric_refs(_xml_unescape(href, _XML_ATTR_ENTITIES))
    if _URL_SCHEME_RE.match(decoded):
        return None
    # Encode every delimiter, not just the first: a filename can carry
    # several, and the existence check below is what keeps a genuine
    # fragment reference (`doc.xhtml#intro` -> `doc.xhtml%23intro`, an
    # entry nobody ships) from ever matching.
    encoded = decoded.replace("#", "%23").replace("?", "%3F")
    if not encoded:
        return None
    # No fragment split: the delimiters are encoded away, the whole value
    # is a path.
    return _norm_path(posixpath.join(base_dir, encoded))


def _encode_delim_value(value: str) -> str:
    return value.replace("#", "%23").replace("?", "%3F")


def encode_delim_refs(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Percent-encode literal ``#``/``?`` in internal src/href references
    whose raw delimiter defeats their own resolution (issue #26: the
    bookmate conversion stamped `#01` into the filenames, `href="Book_#01.htm"`
    parses as file `Book_` plus fragment `01.htm`, the manifest item goes
    missing (RSC-001), and epubcheck never parses the document at all).

    Two gates, both required: the reference must NOT resolve as written
    (a working `doc.xhtml#intro` is never touched -- its `#` means fragment,
    exactly what a reader will do with it, and where both `a` and `a#b`
    exist the RFC spelling wins), and the delimiter-encoded spelling must
    match an archive entry (the issue #19 mechanism: epubcheck decodes
    references before entry lookup, so the encoded form resolves to the
    raw-spelled entry; a genuinely missing file stays as written). Entry
    names are never renamed. The anchor is the same start-tag/PI matcher
    the space renames and the bracket encode use: display text carrying
    href="..." is never rewritten, comments and CDATA are skipped."""
    return rewrite_markup_references(
        text, lambda value, _: _delim_ref(value, lookup_dir, present) or value
    )


def _delim_ref(
    value: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> str | None:
    # Test the RFC path first. _resolve_href itself keeps a raw question
    # mark in a path so other passes can recognize such archive entries.
    split = re.search(r"[?#]", value)
    path = value[: split.start()] if split else value
    resolved = _resolve_href(lookup_dir, path)
    if resolved is not None and resolved in present:
        return None
    target = _delim_variant_target(lookup_dir, value)
    if target is None or target not in present:
        return None
    return _encode_delim_value(value)


def encode_delim_refs_css(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Apply the delimiter encode to stylesheet references."""
    return rewrite_css_references(
        text, lambda value: _delim_ref(value, lookup_dir, present)
    )


def encode_extended_uri_refs(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Percent-encode disallowed literal RFC 3986 path characters (``{``, ``}``,
    ``|``, ``^``, `` ` ``, ``\\``, etc.) in internal markup references whose
    archive target exists (issue #308)."""
    return rewrite_markup_references(
        text,
        lambda value, _: (
            encode_extended_uri_ref(value, lookup_dir, present, _resolve_href) or value
        ),
    )


def encode_extended_uri_refs_css(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Apply extended RFC 3986 path encoding to stylesheet references."""
    return rewrite_css_references(
        text,
        lambda value: encode_extended_uri_ref(
            value, lookup_dir, present, _resolve_href
        ),
    )
