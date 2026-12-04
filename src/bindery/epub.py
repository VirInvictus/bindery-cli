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
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from html import unescape as _html_unescape
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import unescape as _xml_unescape

from ._archive import TEXT_CACHE_BYTES, EpubArchive, read_archive_text
from ._archive import norm_path as _norm_path
from .pagination import (
    collect_internal_numbering,
    collect_runheads,
    detect_page_layer,
    strip_pagination_doc,
)
from .reserialize import reserialize_if_broken
from .transforms import (
    _PROTECTED_RE,
    _START_TAG_OR_PI_RE,
    _STYLE_BLOCK_RE,
    HTML_TRANSFORMS,
    XML_TRANSFORMS,
    _is_invalid_ncname,
    _sanitize_ncname,
    add_img_alt,
    apply_transforms,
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
    fix_unterminated_attr,
    outside_protected_map,
    strip_attrs_in_start_tags,
    strip_broken_tags,
    strip_invalid_attributes,
    strip_invalid_value,
    strip_presentational_attrs,
    style_block_tags,
    unwrap_block_in_inline,
    unwrap_illegal_tags,
    walk_attrs,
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
_UID_ATTR_RE = re.compile(r"unique-identifier=([\"'])((?:(?!\1).)+)\1")
# The optional prefix matches fix_manifest_ids up with the id-bearing tag the
# same way _ITEM_TAG_RE matches it for the other readers: a prefixed
# <opf:item id="..."> whose id needs the repair must be seen, or its spine
# idref (which _IDREF_ATTR_RE does read) would be renamed against a
# standing id (issue #20's prefix blindness, in fix_manifest_ids' own lane).
_ITEM_ID_RE = re.compile(
    r"(<(?:[\w.-]+:)?item\b[^>]*?\b(?<![\w:.-])id=)([\"'])((?:(?!\2).)+)(\2)",
    re.IGNORECASE,
)
_ROOTFILE_RE = re.compile(r"full-path=([\"'])((?:(?!\1).)+)\1")

# The inverse pair for the container.xml rootfile attribute: generate_container
# escapes the book-controlled OPF path into its double-quoted attribute, and
# every regex-based reader of that attribute unescapes before comparing against
# zip names (which are raw). Default entities plus the quote forms.
_XML_ATTR_ENTITIES = {"&quot;": '"', "&apos;": "'"}


def _locate_opf(z: zipfile.ZipFile) -> str | None:
    """The package document path, from META-INF/container.xml when possible.

    Falling back to the first .opf in archive order is a last resort: broken EPUBs
    sometimes carry stray duplicate .opf entries, and picking the wrong one would
    sync the wrong uid into the NCX.
    """
    try:
        container = read_archive_text(z, "META-INF/container.xml", errors="replace")
    except KeyError:
        container = ""
    m = _ROOTFILE_RE.search(container)
    if m and _xml_unescape(m.group(2), _XML_ATTR_ENTITIES) in z.namelist():
        return _xml_unescape(m.group(2), _XML_ATTR_ENTITIES)
    return next((n for n in z.namelist() if n.lower().endswith(".opf")), None)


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
    rename = _plan_renames({m.group(3) for m in _ITEM_ID_RE.finditer(opf_text)})
    if not rename:
        return opf_text, 0

    def repl_attr(m: re.Match) -> str:
        # group 1 is the name= prefix (and for items the tag head), group 2 the
        # opening quote, group 3 the value, group 4 the closing quote; the
        # quote characters are carried through untouched.
        return m.group(1) + m.group(2) + rename.get(m.group(3), m.group(3)) + m.group(4)

    out = _ITEM_ID_RE.sub(repl_attr, opf_text)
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
    return out, len(rename)


# Any id attribute, either quote style (the OPF _ITEM_ID_RE is item-specific;
# NCX toolchains emit both styles). The lookbehind is the fix_id_colons guard
# (issue #30): `\b` alone also fires right after a hyphen or colon, so
# `data-id`/`xml:id` values read as ids here.
_XML_ID_RE = re.compile(
    r"""(\b(?<![\w:.-])id=)(["'])((?:(?!\2).)*)(\2)""", re.IGNORECASE
)
# The anchor-index collection set (ids_by_doc): `id` AND `xml:id` -- xml:id is
# a real XML id the oracle resolves fragments against, so dropping it from the
# set (the way the strict _XML_ID_RE does) would read hrefs targeting
# xml:id-declared anchors as broken -- but never `data-id`, arbitrary data
# (issue #30).
_ANCHOR_ID_RE = re.compile(
    r"""(?:^|\s)(?:xml:)?id\s*=\s*(["'])((?:(?!\1).)*)\1""", re.IGNORECASE
)


def fix_ncx_ids(ncx_text: str) -> tuple[str, int]:
    """Rename NCX ids that are not valid XML names (RSC-005), same scheme as
    fix_manifest_ids. Returns (text, count of ids renamed).

    Old conversions stamp navPoint ids from UUIDs (digit-led) or colon-bearing
    strings; epubcheck rejects every one. Unlike manifest ids, NCX ids are internal
    to the NCX (nothing in the OPF or content documents references a navPoint id),
    so the rename needs no cross-file bookkeeping.
    """
    rename = _plan_renames({m.group(3) for m in _XML_ID_RE.finditer(ncx_text)})
    if not rename:
        return ncx_text, 0

    def repl(m: re.Match) -> str:
        return m.group(1) + m.group(2) + rename.get(m.group(3), m.group(3)) + m.group(4)

    return _XML_ID_RE.sub(repl, ncx_text), len(rename)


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
    downgrade_epub3: bool = False
    prune_missing: bool = False
    declare_missing: bool = False
    strip_anchors: bool = False
    prune_ncx_targets: bool = False
    url_spaces: bool = False
    fix_container: bool = False
    fix_media_types: bool = False
    fix_opf_scheme: bool = False
    fix_cover: bool = False
    fix_ncx_ref: bool = False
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
    unbound_prefix: bool = False
    unique_identifier: bool = False
    package_version: bool = False
    doctype: bool = False
    prune_guide_refs: bool = False
    item_properties: bool = False
    double_colon_tags: bool = False
    presentational_attrs: bool = False
    encode_ref_brackets: bool = False
    encode_ref_delims: bool = False
    strip_dead_font_faces: bool = False
    prune_dead_spine: bool = False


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
    r"<(?:[\w.-]+:)?dc:identifier\b[^>]*>", re.IGNORECASE
)


def fix_opf_scheme(opf_text: str) -> tuple[str, int]:
    """Drop `opf:scheme` from every `<dc:identifier>` start tag. The
    identifier keeps its `id`; the scheme value is metadata a converter
    wrote in, not content. Callers gate on the package version: on EPUB 2
    the attribute is legal and nothing is licensed for removal."""
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        tag, n = _OPF_SCHEME_ATTR_RE.subn("", m.group(0))
        count += n
        return tag

    return _DC_IDENTIFIER_TAG_RE.subn(repl, opf_text)[0], count


def strip_page_map(opf_text: str) -> tuple[str, int]:
    """Remove the non-standard ``page-map`` attribute from ``<spine>``.

    Older conversion pipelines (HarperCollins / Anna's Archive output) stamp
    ``<spine ... page-map="page-map">``; the attribute is not part of the OPF
    schema and epubcheck rejects the package over it. The page-map file itself
    (if any) is left alone — this only drops the dangling reference.
    """
    return _SPINE_PAGE_MAP_RE.subn(r"\1", opf_text)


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
    count = 0
    taken: set[str] = {
        m.group(1) for m in re.finditer(r'\bid\s*=\s*["\']([^"\']+)["\']', ncx_text)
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

    return _PAGELIST_OPEN_RE.sub(_add, ncx_text), count


# --fix-package-version: the OPF-001 lane (the 2026-11-03 triage). 25 of 26
# carriers carry literally `version="1.0"` (an EPUB version epubcheck cannot
# parse: "Version not supported"); the 26th is an OEB-1.0-namespace package
# with no version attribute at all (Dying Inside, the designed refusal).
# Only the exact literal qualifies: bumping anything else would be a guess
# about which conformance the producer meant. The value is what the
# EPUB2-targeted fixes' own package_version() reads (major 1 -> 2 keeps
# their licensing identical), and the gate decides whether the profile
# revalidation the bump unmasking-free.
_PACKAGE_VERSION_ONE_RE = re.compile(
    r"""(<(?:[\w.-]+:)?package\b[^>]*?\b(?<![\w:.-])version\s*=\s*)(["'])1\.0\2""",
    re.IGNORECASE,
)


def fix_package_version(opf_text: str) -> tuple[str, int]:
    """Rewrite ``version="1.0"`` on the ``<package>`` element to ``"2.0"``.

    An unparseable EPUB version is OPF-001 and the package falls out of
    every version-aware check. Only the exact literal ``1.0`` (double or
    single quoted) qualifies: a missing attribute, ``1.1``, or any other
    spelling refuses the whole document. Everything else about the OPF is
    untouched; the gate measures whether the 2.0 profile revalidation the
    bump buys is a real decrease.
    """
    out, n = _PACKAGE_VERSION_ONE_RE.subn(r"\g<1>\g<2>2.0\g<2>", opf_text)
    return out, n


# --fix-doctype: the HTM-004 lane (the 2026-11-03 triage, 135 books in two
# shapes: EPUB3 packages carrying XHTML 1.1 doctypes, EPUB2 packages carrying
# XHTML 1.0 or none). The expected form is package-profile-driven, matching
# epubcheck's own expectation strings verbatim.
_XHTML11_DOCTYPE = (
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
    '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
)


def _scan_doctype_span(text: str) -> tuple[int, int] | None:
    """The exact (start, end) span of a DOCTYPE declaration, honouring the
    bracketed internal subset: a naive `[^>]*` stops at the first `>`, which
    a subset's conditional sections can carry. None when unterminated -- and
    a `<` met at bracket depth 0 before the closing `>` IS unterminated (the
    next tag has begun, so the declaration's true end is unknowable and the
    span must not swallow it)."""
    m = re.search(r"<!DOCTYPE", text, re.IGNORECASE)
    if m is None:
        return None
    depth = 0
    i = m.end()
    while i < len(text):
        ch = text[i]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == ">" and depth <= 0:
            return m.start(), i + 1
        elif ch == "<" and depth <= 0:
            return None
        i += 1
    return None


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
    r"""<reference\b[^>]*?/>|<reference\b[^>]*>.*?</reference>""",
    re.IGNORECASE | re.DOTALL,
)


def _manifest_media_type_map(opf_text: str, opf_dir: str) -> dict[str, str]:
    """resolved archive path -> declared media type, for the guide prune."""
    out: dict[str, str] = {}
    for m in _ITEM_TAG_RE.finditer(opf_text):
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
    count = 0

    def drop_item(m: re.Match) -> str:
        nonlocal count
        im = _XML_ID_RE.search(m.group(0))
        if im and im.group(3) in dead_ids:
            count += 1
            return ""
        return m.group(0)

    out = _ITEM_TAG_RE.sub(drop_item, opf_text)

    def drop_ref(m: re.Match) -> str:
        rm = _IDREF_ATTR_RE.search(m.group(0))
        if rm and rm.group(3) in dead_ids:
            return ""
        return m.group(0)

    out = _SPINE_ITEM_RE.sub(drop_ref, out)
    return out, count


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

    return _GUIDE_REF_ELEMENT_RE.sub(repl, opf_text), count


# --fix-item-properties: the OPF-014 lane (the 2026-11-03 triage, 74 books).
# EPUB3 manifest items must declare what their documents contain: `scripted`
# when the document carries scripting (a <script> element or a <form> —
# epubcheck 5.3 demands scripted for form documents, verified on the
# Rustonomicon's scraped GitHub page where tag-off bisection isolated the
# form), `svg` when the document carries an <svg>, and `remote-resources`
# when it loads resources from outside the container (src=/href= attributes
# and CSS url() values with an absolute scheme). Deliberately NOT detected:
# on* handler attributes -- `\son[a-z]+=` lexically cannot tell a handler
# from `only=`/`once=` (the v0.62.1 review's false-positive finding), and
# the handler demand was never verified against the oracle the way the form
# was. Declaring reality changes no content.
_SCRIPT_TAG_RE = re.compile(r"<script\b", re.IGNORECASE)
_FORM_TAG_RE = re.compile(r"<form\b", re.IGNORECASE)
_SVG_TAG_RE = re.compile(r"<svg\b", re.IGNORECASE)
# EPUB 3's mathml and switch property tokens, same demand-side shape as
# scripted/svg: the document's own bytes declare the feature, and a
# manifest item that carries the content without the token is OPF-014
# (the property is required when the feature is present, issue #70's
# Calibre upgrade.py parity item).
_MATHML_TAG_RE = re.compile(r"<math\b", re.IGNORECASE)
_SWITCH_TAG_RE = re.compile(r"<(?:\w+:)?switch\b", re.IGNORECASE)
_REMOTE_SRC_RE = re.compile(r"""\ssrc\s*=\s*(["'])https?://""", re.IGNORECASE)
_REMOTE_LINK_HREF_RE = re.compile(
    r"""<link\b[^>]*?\shref\s*=\s*(["'])https?://""", re.IGNORECASE
)
_REMOTE_CSS_URL_RE = re.compile(r"""url\(\s*["']?https?://""", re.IGNORECASE)
_ITEM_PROPERTIES_RE = re.compile(
    r"""((?:^|\s)properties\s*=\s*)(["'])((?:(?!\2).)*)(\2)""", re.IGNORECASE
)


def collect_item_properties(zin: zipfile.ZipFile) -> dict[str, frozenset[str]]:
    """The item-properties census: resolved content-doc path -> the EPUB3
    property tokens the document's own bytes demand. `scripted` from a
    `<script>` element or a `<form>`; `svg` from an `<svg>` element;
    `mathml` from a `<math>` element; `switch` from an `epub:switch`
    element (any namespace prefix); `remote-resources` from an
    absolute-scheme src attribute, a remote `<link href>`, or a remote
    CSS url(). Non-UTF-8 documents are skipped (their contents are
    nobody's guess)."""
    props: dict[str, set[str]] = {}
    for item in zin.infolist():
        low = item.filename.lower()
        if not low.endswith(CONTENT_SUFFIXES):
            continue
        try:
            text = read_archive_text(zin, item)
        except (UnicodeDecodeError, RuntimeError):
            continue
        found: set[str] = set()
        if _SCRIPT_TAG_RE.search(text) or _FORM_TAG_RE.search(text):
            found.add("scripted")
        if _SVG_TAG_RE.search(text):
            found.add("svg")
        if _MATHML_TAG_RE.search(text):
            found.add("mathml")
        if _SWITCH_TAG_RE.search(text):
            found.add("switch")
        if (
            _REMOTE_SRC_RE.search(text)
            or _REMOTE_LINK_HREF_RE.search(text)
            or _REMOTE_CSS_URL_RE.search(text)
        ):
            found.add("remote-resources")
        if not found:
            continue
        # key in the same spelling _resolve_href produces for a manifest
        # item's href (normpath of the archive path), so the patcher's
        # lookup matches
        props[posixpath.normpath(item.filename)] = frozenset(found)
    return props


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

    return _ITEM_TAG_RE.sub(repl, opf_text), count


# The fixed EPUB3-semantics set (issue #11): `role` and `aria-hidden` join
# the original three. Deliberately NOT here: `hidden` (stripping it would
# REVEAL content the author hid, a rendering change) and `epub:prefix`
# (it binds the prefixes the kept epub:type values use). The 2026-10-25
# population census found every role/aria-hidden carrier on version="2.0"
# packages with DPUB-ARIA doc-* roles and aria-hidden="true" only — no
# visual default either way, the same inert class as aria-label.
_EPUB3_ATTR_RE = re.compile(
    r"\s+(?:page-progression-direction|epub:type|aria-label|role|aria-hidden)"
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
_EDGE_ATTR_RES = (
    re.compile(r"""\s+toc\s*=\s*(?:"[^"]*"|'[^']*')(?=[\s>])""", re.IGNORECASE),
    re.compile(r"""\s+media-overlay\s*=\s*(?:"[^"]*"|'[^']*')""", re.IGNORECASE),
    re.compile(r"""\s+fallback\s*=\s*(?:"[^"]*"|'[^']*')""", re.IGNORECASE),
)
_COVER_META_RE = re.compile(
    r"""<meta\b(?=(?:[^>]*\b(?<![\w:.-])name=)["']cover["'])(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""",
    re.IGNORECASE,
)
_COVER_CONTENT_RE = re.compile(
    r"""\s+content\s*=\s*(["'])((?:(?!\1).)+)\1""", re.IGNORECASE
)
_GUIDE_REF_RE = re.compile(
    r"""<(?:[\w.-]+:)?reference\b(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""", re.IGNORECASE
)


def fix_cover_meta(opf_text: str, opf_dir: str) -> tuple[str, dict[str, int]]:
    """Repair the EPUB2 cover-meta wiring (the cover-wiring ruling's
    deterministic half; hybrid scope, 2026-09-12).

    A ``<meta name="cover" content="X">`` whose ``X`` names no manifest id
    is dangling. When the OPF guide carries ``<reference type="cover"
    href="Y">`` and exactly one manifest item resolves to that same file,
    the meta is re-pointed at that id (the guide is the producer's own
    cover statement, so nothing is guessed). When nothing identifies the
    item, the dead meta is removed: a dangling declaration is worse than
    none, and fabricating an item would be content creation. A meta whose
    id IS in the manifest is never touched here - even when the item's
    file is absent, where the prune + edge-completion pair owns the
    verdict. Returns (text, counts) with cover_meta_repointed and
    cover_meta_removed.
    """
    counts: dict[str, int] = {}

    # The Nook compatibility half (issue #70 item 4, Calibre's NookCover):
    # some readers only recognize the cover meta when `name` precedes
    # `content` in the tag's attribute order. A meta carrying both with
    # content spelled first has its two attributes swapped, byte-otherwise
    # verbatim.
    def reorder_nook(m: re.Match) -> str:
        tag = m.group(0)
        raw = tag.encode("utf-8")
        try:
            n_at = raw.index(b'name="')
            c_at = raw.index(b'content="')
        except ValueError:
            return tag
        if n_at < c_at:
            return tag
        nm = re.search(r"""\s+name\s*=\s*(?:"[^"]*"|'[^']*')""", tag, re.IGNORECASE)
        cm2 = re.search(r"""\s+content\s*=\s*(?:"[^"]*"|'[^']*')""", tag, re.IGNORECASE)
        if not nm or not cm2:
            return tag
        counts["cover_nook_reordered"] = counts.get("cover_nook_reordered", 0) + 1
        close = "/>" if tag.rstrip().endswith("/>") else ">"
        body = tag[: -len(close)].rstrip()
        body = body.replace(nm.group(0), "", 1).replace(cm2.group(0), "", 1).rstrip()
        return f"{body}{nm.group(0)}{cm2.group(0)}{close}"

    opf_text = _COVER_META_RE.sub(reorder_nook, opf_text)

    # the guide's cover statement, resolved to an archive path
    guide_target: str | None = None
    for m in _GUIDE_REF_RE.finditer(opf_text):
        tag = m.group(0)
        if not re.search(
            r"""\b(?<![\w:.-])type\s*=\s*["']cover["']""", tag, re.IGNORECASE
        ):
            continue
        hm = _HREF_ATTR_RE.search(tag)
        if not hm:
            continue
        guide_target = _resolve_href(opf_dir, hm.group(2))
        break

    # the manifest item (if any) that carries the guide's file; ambiguous
    # when two items claim the same file, and ambiguity means no re-point
    guide_item: str | None = None
    if guide_target is not None:
        matches: list[str] = []
        for m in _ITEM_TAG_RE.finditer(opf_text):
            tag = m.group(0)
            im = _XML_ID_RE.search(tag)
            hm = _HREF_ATTR_RE.search(tag)
            if not im or not hm:
                continue
            resolved = _resolve_href(opf_dir, hm.group(2))
            if resolved is not None and resolved == guide_target:
                matches.append(im.group(3))
        if len(matches) == 1:
            guide_item = matches[0]

    def repl(m: re.Match) -> str:
        tag = m.group(0)
        cm = _COVER_CONTENT_RE.search(tag)
        if not cm:
            return tag
        if cm.group(2) in _manifest_ids(opf_text):
            return tag
        if guide_item is not None:
            counts["cover_meta_repointed"] = counts.get("cover_meta_repointed", 0) + 1
            start, end = cm.span(2)
            return tag[:start] + guide_item + tag[end:]
        counts["cover_meta_removed"] = counts.get("cover_meta_removed", 0) + 1
        return ""

    return _COVER_META_RE.sub(repl, opf_text), counts


def _manifest_ids(opf_text: str) -> frozenset[str]:
    return frozenset(m.group(3) for m in _ITEM_ID_RE.finditer(opf_text))


_SPINE_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?spine\b(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""", re.IGNORECASE
)
_NCX_MEDIA_RE = re.compile(
    r"""\bmedia-type\s*=\s*["']application/x-dtbncx\+xml["']""", re.IGNORECASE
)
_SPINE_HAS_TOC_RE = re.compile(r"""\b(?<![\w:.-])toc\s*=\s*["']""", re.IGNORECASE)
_ITEMREF_RE = re.compile(
    r"""<(?:[\w.-]+:)?itemref\b[^>]*?\bidref\s*=\s*["']([^"']+)["'][^>]*?/?>""",
    re.IGNORECASE,
)
# The two empty-shell shapes: an element with a close tag and no text,
# and a self-closing element (which has no close tag to anchor the first)
_EMPTY_IDENTIFIER_RE = re.compile(
    r"""<(dc:identifier\b[^>]*?)\s*>(\s*)</dc:identifier>""", re.IGNORECASE
)
_EMPTY_IDENTIFIER_SELF_CLOSING_RE = re.compile(
    r"""<(dc:identifier\b[^>]*?)/>""", re.IGNORECASE
)
_ITEM_HREF_VAL_RE = re.compile(r"""\bhref\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_ITEM_MIME_VAL_RE = re.compile(
    r"""\bmedia-type\s*=\s*["']([^"']+)["']""", re.IGNORECASE
)
_UNIQUE_IDENTIFIER_RE = re.compile(
    r"""\bunique-identifier\s*=\s*["']([^"']+)["']""", re.IGNORECASE
)
_CONTENT_SUFFIX_RE = re.compile(r"""\.(xhtml|html|htm)$""", re.IGNORECASE)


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
    if _SPINE_HAS_TOC_RE.search(_spine_start_tag(opf_text)):
        return opf_text, 0
    ncx_ids: list[str] = []
    for im in _ITEM_TAG_RE.finditer(opf_text):
        if not _NCX_MEDIA_RE.search(im.group(0)):
            continue
        idm = re.search(r"""\bid\s*=\s*["']([^"']+)["']""", im.group(0))
        if idm:
            ncx_ids.append(idm.group(1))
    if len(ncx_ids) != 1:
        return opf_text, 0
    tag = _spine_start_tag(opf_text)
    if tag is None:
        return opf_text, 0
    new_tag = tag[:-1] + f' toc="{ncx_ids[0]}">'
    return opf_text.replace(tag, new_tag, 1), 1


def _spine_start_tag(opf_text: str) -> str | None:
    m = _SPINE_TAG_RE.search(opf_text)
    return m.group(0) if m else None


def dedupe_opf_entries(opf_text: str) -> tuple[str, dict[str, int]]:
    """Remove the OPF's duplicate declarations, all but the first (issue #70
    item 4, Calibre's DuplicateHref): a manifest ``item`` whose ``href``
    appears twice (or a spine ``itemref`` whose ``idref`` does) is a
    schema violation the second spelling of which no reader needs.

    Only self-closing ``<item .../>`` elements are removed (the spec's
    only legal shape; an item with content is a different defect). The
    kept spelling is the FIRST in document order, so ids, fallbacks, and
    cover metas that name the first copy keep resolving; the gate and the
    spine veto guard the edges (a removed duplicate that was something's
    only declaration reads as a regression, not a repair). Returns (text,
    counts) with manifest_dupes_removed and spine_dupes_removed."""
    counts: dict[str, int] = {}

    def dedupe(pattern: re.Pattern[str], attr_re: re.Pattern[str], key: str):
        nonlocal opf_text
        seen: set[str] = set()
        removed: list[str] = []

        def repl(m: re.Match) -> str:
            tag = m.group(0)
            # only the spec's self-closing shape is removed; a pattern's
            # possessive attribute body would otherwise swallow the slash
            # and make a trailing /?> unreachable, so the shape check
            # lives here
            if not tag.rstrip().endswith("/>"):
                return tag
            value = attr_re.search(tag)
            if not value:
                return tag
            if value.group(1) in seen:
                removed.append(tag)
                return ""
            seen.add(value.group(1))
            return tag

        opf_text = pattern.sub(repl, opf_text)
        if removed:
            counts[key] = len(removed)

    dedupe(_ITEM_TAG_RE, _ITEM_HREF_VAL_RE, "manifest_dupes_removed")
    dedupe(
        re.compile(
            r"""<(?:[\w.-]+:)?itemref\b(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""",
            re.IGNORECASE,
        ),
        re.compile(r"""\bidref\s*=\s*["']([^"']+)["']""", re.IGNORECASE),
        "spine_dupes_removed",
    )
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
    uid_m = _UNIQUE_IDENTIFIER_RE.search(opf_text)
    uid = uid_m.group(1) if uid_m else None
    count = 0

    def is_wired(attrs: str) -> bool:
        return bool(
            uid and re.search(rf"""\bid\s*=\s*["']{re.escape(uid)}["']""", attrs)
        )

    def repl(m: re.Match) -> str:
        nonlocal count
        if is_wired(m.group(1)):
            return m.group(0)
        count += 1
        return ""

    out = _EMPTY_IDENTIFIER_RE.sub(repl, opf_text)
    out = _EMPTY_IDENTIFIER_SELF_CLOSING_RE.sub(repl, out)
    return out, count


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
    manifest: dict[str, tuple[str, str]] = {}
    for im in _ITEM_TAG_RE.finditer(opf_text):
        tag = im.group(0)
        idm = re.search(r"""\bid\s*=\s*["']([^"']+)["']""", tag)
        hm = _ITEM_HREF_VAL_RE.search(tag)
        mm = _ITEM_MIME_VAL_RE.search(tag)
        if idm and hm and mm:
            manifest[idm.group(1)] = (hm.group(1), mm.group(1))
    spine_ids: list[str] = []
    for rm in _ITEMREF_RE.finditer(opf_text):
        spine_ids.append(rm.group(1))
    fixes: dict[str, str] = {}
    for idref in spine_ids:
        href, mime = manifest.get(idref, ("", ""))
        if (
            href
            and mime
            and mime.lower() != "application/xhtml+xml"
            and _CONTENT_SUFFIX_RE.search(href)
        ):
            fixes[idref] = href
    if not fixes:
        return opf_text, 0
    count = 0

    def repl(im: re.Match) -> str:
        nonlocal count
        tag = im.group(0)
        idm = re.search(r"""\bid\s*=\s*["']([^"']+)["']""", tag)
        if not idm or idm.group(1) not in fixes:
            return tag
        mm = _ITEM_MIME_VAL_RE.search(tag)
        if not mm:
            return tag
        count += 1
        start, end = mm.span(1)
        return tag[:start] + "application/xhtml+xml" + tag[end:]

    return _ITEM_TAG_RE.sub(repl, opf_text), count


def prune_dangling_edges(opf_text: str, pruned_ids: set[str]) -> tuple[str, int]:
    """Rewrite the package edges that pointed at items the prune deleted.

    Removing a manifest item whose file is absent must not manufacture the
    regression the gate then rejects: ``spine@toc``, ``item@media-overlay``,
    ``item@fallback`` and the EPUB2 cover meta all reference manifest ids.
    Each edge is optional, so a pruned target means the edge is removed (the
    resource itself is gone; re-pointing at a guess would fabricate a
    reference). Edges to live ids are never touched. Returns (text, count).
    """
    count = 0

    def strip_attrs(m: re.Match) -> str:
        nonlocal count
        tag = m.group(0)
        for attr_re in _EDGE_ATTR_RES:
            am = attr_re.search(tag)
            if not am:
                continue
            vm = re.search(r'=["\']([^"\']*)["\']', am.group(0))
            if vm and vm.group(1) in pruned_ids:
                tag = tag.replace(am.group(0), "")
                count += 1
        return tag

    out = re.sub(
        r"""<(?:[\w.-]+:)?(?:spine|item|itemref)\b(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""",
        strip_attrs,
        opf_text,
        flags=re.IGNORECASE,
    )

    def strip_cover(m: re.Match) -> str:
        nonlocal count
        tag = m.group(0)
        cm = _COVER_CONTENT_RE.search(tag)
        if cm and cm.group(2) in pruned_ids:
            count += 1
            return ""
        return tag

    out = _COVER_META_RE.sub(strip_cover, out)
    return out, count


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

        return _GUIDE_REF_RE.sub(repl, part), count - before

    return outside_protected_map(opf_text, fix)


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
    except (KeyError, OSError, RuntimeError, zipfile.BadZipFile):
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
    ``aria-label``, ``role`` and ``aria-hidden`` — epubcheck answers RSC-005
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


# The optional namespace prefix is the issue #20 matcher lesson: some
# writers declare `<opf:package version="2.0">`, and the bare-`<package`
# spelling silently left every prefixed OPF unversioned -- the EPUB2-targeted
# fixes unlicensed on books whose whole error mass is EPUB3-on-EPUB2
# (2026-11-23, the Morimoto cookbook: 2,600 findings inert behind one prefix).
_PACKAGE_VERSION_RE = re.compile(
    r"""<(?:[\w.-]+:)?package\b[^>]*?\bversion=(?:"([^"]*)"|'([^']*)')""",
    re.IGNORECASE,
)


def package_version(opf_text: str | None) -> int | None:
    """The major version of the OPF ``<package>`` element, or None.

    The EPUB2-targeted structural fixes (the RSC-005 attribute scrub and the
    EPUB3 element downgrade) are licensed by this: their target defects exist
    only in packages declared below EPUB 3, and firing them on an EPUB3 book
    strips legal attributes and downgrades legal elements (reported
    2026-09-08). An absent or unparseable version licenses nothing: the fix
    would be unmoored from its charter. A namespace-prefixed package element
    reads the same as a bare one (see _PACKAGE_VERSION_RE).
    """
    if opf_text is None:
        return None
    m = _PACKAGE_VERSION_RE.search(opf_text)
    if m is None:
        return None
    raw = m.group(1) if m.group(1) is not None else m.group(2)
    try:
        return int(raw.split(".")[0])
    except ValueError:
        return None


# The EPUB3/HTML5 semantic elements an EPUB2 (XHTML 1.1) document cannot
# carry, and the element each downgrades to. figcaption becomes a paragraph
# (its content is phrasing text); figure, section, nav and header become
# divs. nav joined on a named finding (RSC-005 "element nav not allowed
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
    "figcaption": "p",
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
    `<p class="figcaption ...">`, `<section>` a `<div class="section ...">`,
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
    if _URL_SCHEME_RE.match(decoded):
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


# Reference attributes (src/href/poster/data) with a quoted, tempered value
# (apostrophes inside double quotes
# are ordinary filenames; see transforms._SRC_HREF_ATTR_RE), and CSS url()
# in its quoted and bare forms. The bare form can never carry a raw space,
# so only its percent-encoded spelling can resolve.
_RENAME_REF_ATTR_RE = re.compile(
    r"""((?:^|\s)(?:[\w.-]+:)?(?:src|href|poster|data)\s*=\s*)(["'])((?:(?!\2)[\s\S])*+)(\2)""",
    re.IGNORECASE,
)
_RENAME_CSS_URL_QUOTED_RE = re.compile(
    r"""(url\(\s*)(["'])((?:(?!\2)[\s\S])*+)(\2)(\s*\))""", re.IGNORECASE
)
_RENAME_CSS_URL_BARE_RE = re.compile(r"""(url\(\s*)([^()'"]*?)(\s*\))""", re.IGNORECASE)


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
    m: re.Match, lookup_dir: str, out_dir: str, resolved_map: dict[str, str]
) -> str:
    hit = _resolve_rename_target(m.group(3), lookup_dir, resolved_map)
    if hit is None:
        return m.group(0)
    resolved, fragment = hit
    target = resolved_map[resolved]
    # The rebuilt path is the renamed entry's raw archive spelling, and a
    # filename can carry a literal `&` (`Title B&W.png`). The author's
    # original value escaped it (`&amp;`); writing the raw spelling back
    # into an XML attribute manufactured the fatal the source never had:
    # `&W.png` parses as an unterminated entity reference (RSC-016), and
    # the gate rejected every such candidate (issue #74). The writer's
    # side escapes what the attribute context forbids. The fragment is
    # re-emitted as written, so it keeps the source's own escaping.
    new_value = (
        _encode_ref_path(posixpath.relpath(target, out_dir or "."))
        .replace("&", "&amp;")
        .replace("<", "&lt;")
    ) + (f"#{fragment}" if fragment else "")
    return m.group(1) + m.group(2) + new_value + m.group(4)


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

    def ref_sub(m: re.Match) -> str:
        nonlocal count
        out = _rewrite_rename_ref(m, lookup_dir, out_dir, resolved_map)
        if out != m.group(0):
            count += 1
        return out

    def rewrite_tag(m: re.Match) -> str:
        nonlocal count
        tag = _RENAME_REF_ATTR_RE.sub(ref_sub, m.group(0))
        if inline_css:
            for name, quote, value, _, _, start, end in walk_attrs(tag, 1):
                if name.lower() == "style" and quote:
                    decoded = _decode_numeric_refs(
                        _xml_unescape(value, _XML_ATTR_ENTITIES)
                    )
                    css, n = rewrite_space_renames_css(
                        decoded, lookup_dir, out_dir, resolved_map
                    )
                    if n:
                        count += n
                        escaped = _xml_escape(
                            css, {quote: "&quot;" if quote == '"' else "&apos;"}
                        )
                        return tag[:start] + escaped + tag[end:]
        return tag

    def rewrite_style(m: re.Match) -> str:
        nonlocal count
        css, n = rewrite_space_renames_css(
            m[1], lookup_dir, out_dir, resolved_map, xml=True
        )
        count += n
        start, end = m.span(1)
        return m[0][: start - m.start()] + css + m[0][end - m.start() :]

    def run(t: str) -> tuple[str, int]:
        before = count
        if inline_css:
            t = _STYLE_BLOCK_RE.sub(rewrite_style, t)
        # the delta, not the cumulative: outside_protected_map sums every
        # segment's return
        return _START_TAG_OR_PI_RE.sub(rewrite_tag, t), count - before

    return outside_protected_map(text, run)


def rewrite_space_renames_css(
    text: str,
    lookup_dir: str,
    out_dir: str,
    resolved_map: dict[str, str],
    *,
    xml: bool = False,
) -> tuple[str, int]:
    """The same rewrite for stylesheet url() tokens (quoted and bare)."""
    count = 0

    def replacement(hit: tuple[str, str]) -> str:
        resolved, fragment = hit
        path = _encode_ref_path(
            posixpath.relpath(resolved_map[resolved], out_dir or ".")
        )
        if xml:
            path = _xml_escape(path)
        return path + (f"#{fragment}" if fragment else "")

    def sub_quoted(m: re.Match) -> str:
        nonlocal count
        hit = _resolve_rename_target(m.group(3), lookup_dir, resolved_map)
        if hit is None:
            return m.group(0)
        count += 1
        return m.group(1) + m.group(2) + replacement(hit) + m.group(4) + m.group(5)

    def sub_bare(m: re.Match) -> str:
        nonlocal count
        hit = _resolve_rename_target(m.group(2), lookup_dir, resolved_map)
        if hit is None:
            return m.group(0)
        count += 1
        return m.group(1) + replacement(hit) + m.group(3)

    def sub_import(m: re.Match) -> str:
        # the bare-string import rides the same rename map as url(): its
        # target is a stylesheet the renamed layout may have moved
        nonlocal count
        hit = _resolve_rename_target(m.group(3), lookup_dir, resolved_map)
        if hit is None:
            return m.group(0)
        count += 1
        return m.group(1) + m.group(2) + replacement(hit) + m.group(2)

    text = _RENAME_CSS_URL_QUOTED_RE.sub(sub_quoted, text)
    text = _RENAME_CSS_URL_BARE_RE.sub(sub_bare, text)
    text = _CSS_BARE_IMPORT_RE.sub(sub_import, text)
    return text, count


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
_CSS_BARE_IMPORT_RE = re.compile(r"""(@import\s+)(["'])([^"']+?)\2""", re.IGNORECASE)
# Removes the href attribute (with its leading whitespace) from a tag body.
_DROP_HREF_ATTR_RE = re.compile(r"""\s+href\s*=\s*(?:"[^"]*"|'[^']*')""", re.IGNORECASE)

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
    r"""(<content\b[^>]*?(?:^|\s)(?:[\w.-]+:)?src\s*=\s*)(["'])((?:(?!\2).)*)(\2)""",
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
    count = 0
    pruned: set[str] = set()
    spine_ids = {m.group(3) for m in _IDREF_ATTR_RE.finditer(opf_text)}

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

    return _ITEM_TAG_RE.sub(repl, opf_text), count, pruned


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

_CSS_URL_RES = (_RENAME_CSS_URL_QUOTED_RE, _RENAME_CSS_URL_BARE_RE)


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
    for m in _ITEM_TAG_RE.finditer(opf_text):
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
    for m in _GUIDE_REF_RE.finditer(opf_text):
        hm = _HREF_ATTR_RE.search(m.group(0))
        if hm:
            r = resolvable(hm.group(2), opf_dir)
            if r:
                targets.add(r)
    for item in zin.infolist():
        low = item.filename.lower()
        try:
            text = read_archive_text(zin, item)
        except (UnicodeDecodeError, RuntimeError):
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
    m = _MANIFEST_CLOSE_RE.search(opf_text)
    if m is None:
        return opf_text, 0
    existing_ids = {im.group(3) for im in _XML_ID_RE.finditer(opf_text)}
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

        def in_css_comment(pos: int) -> bool:
            return any(a <= pos < b for a, b in css_comments)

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

_STUB_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL
)
_STUB_TAG_RE = re.compile(r"<[^>]+>")
_STUB_WS_RE = re.compile(r"\s+")


def _stub_visible_text(html: str) -> str:
    """Rendered text for stub identity (mirrors audit._visible_text): drop
    script/style, strip tags, unescape entities, collapse whitespace."""
    t = _STUB_SCRIPT_STYLE_RE.sub(" ", html)
    t = _STUB_TAG_RE.sub(" ", t)
    t = _html_unescape(t)
    return _STUB_WS_RE.sub(" ", t).strip()


# Body-scoped stub identity (the image-carrier fix, 2026-10-06): a converter
# stamps the same head <title> on every shell page, so whole-document text
# welded unrelated docs into a fake stub class; the body span is what a stub
# actually repeats. An image-carrier rule mirrors audit._is_image_carrier.
_STUB_BODY_SPAN_RE = re.compile(r"<body\b[^>]*>(.*)</body>", re.IGNORECASE | re.DOTALL)
_STUB_IMAGE_CARRIER_RE = re.compile(r"<(?:img|image)\b", re.IGNORECASE)


def _stub_body_text(html: str) -> str:
    """Visible text of the <body> span (whole document when there is none)."""
    m = _STUB_BODY_SPAN_RE.search(html)
    return _stub_visible_text(m.group(1)) if m else _stub_visible_text(html)


def _stub_is_image_carrier(html: str) -> bool:
    """True for a doc that carries an image element: furniture (a divider,
    a cover), never a stub, whatever short text it carries. The exemption
    launched scoped to docs with EMPTY body text, and placeholder text
    leaked past it: the oceanofpdf shells stamp a one-line ad link on every
    page they gut, so the cover and titlepage -- image carriers the book
    needs -- counted as the stub class and dropped with their guide
    references left dangling (2026-11-23, the Morimoto cookbook)."""
    return bool(_STUB_IMAGE_CARRIER_RE.search(html))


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
            body = _stub_body_text(doc)
            texts.append(body)
            carriers.append(_stub_is_image_carrier(doc))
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
    items = 0
    pruned: set[str] = set()

    def item_repl(m: re.Match) -> str:
        nonlocal items
        tag = m.group(0)
        hm = _HREF_ATTR_RE.search(tag)
        if not hm:
            return tag
        resolved = _resolve_href(opf_dir, hm.group(2))
        if resolved is None or resolved not in stub_hrefs:
            return tag
        items += 1
        idm = _XML_ID_RE.search(tag)
        if idm:
            pruned.add(idm.group(3))
        return ""

    text = _ITEM_TAG_RE.sub(item_repl, opf_text)

    refs = 0

    def itemref_repl(m: re.Match) -> str:
        nonlocal refs
        tag = m.group(0)
        idm = _IDREF_ATTR_RE.search(tag)
        if idm and idm.group(3) in pruned:
            refs += 1
            return ""
        return tag

    text = _SPINE_ITEM_RE.sub(itemref_repl, text)
    return text, items, refs, pruned


def _drop_balanced_elements(
    text: str, tag: str, matches: Callable[[str], bool]
) -> tuple[str, int]:
    """Remove whole balanced `<tag>...</tag>` elements (nesting respected:
    a non-greedy match would end at the first inner end tag) where
    `matches(inner_html)` holds. Used for NCX navPoints and nav `<li>`s."""
    token = re.compile(rf"<{tag}\b[^>]*>|</{tag}\s*>", re.IGNORECASE)
    out: list[tuple[int, int]] = []  # (start, end) spans to drop
    depth = 0
    top_start = -1
    for m in token.finditer(text):
        if m.group(0).startswith("</"):
            depth -= 1
            if depth == 0 and top_start != -1:
                inner = text[text.index(">", top_start) + 1 : m.start()]
                if matches(inner):
                    out.append((top_start, m.end()))
                top_start = -1
        else:
            if depth == 0:
                top_start = m.start()
            depth += 1
    if not out:
        return text, 0
    result = []
    pos = 0
    for start, end in out:
        result.append(text[pos:start])
        pos = end
    result.append(text[pos:])
    return "".join(result), len(out)


def strip_ncx_stub_navpoints(
    text: str, doc_dir: str, stub_hrefs: frozenset[str]
) -> tuple[str, int]:
    """Remove navPoint elements whose <content src> targets a dropped stub
    doc. The chapter is gone from the reading order; a ToC entry that opens
    the placeholder page is exactly the defect this flag removes. Runs
    before the always-on playOrder resequencing, so the sequence heals."""

    def matches(inner: str) -> bool:
        sm = _NCX_CONTENT_SRC_RE.search(inner)
        if not sm:
            return False
        resolved = _resolve_href(doc_dir, sm.group(3))
        return resolved is not None and resolved in stub_hrefs

    return _drop_balanced_elements(text, "navPoint", matches)


def strip_nav_stub_items(
    text: str, doc_dir: str, stub_hrefs: frozenset[str]
) -> tuple[str, int]:
    """The EPUB3 nav half: drop toc `<li>` entries whose first link targets
    a dropped stub doc. Same shape as the NCX half; `<li>` nests, so the
    balanced scanner is required here too."""

    def matches(inner: str) -> bool:
        hm = _HREF_ATTR_RE.search(inner)
        if not hm:
            return False
        resolved = _resolve_href(doc_dir, hm.group(2))
        return resolved is not None and resolved in stub_hrefs

    return _drop_balanced_elements(text, "li", matches)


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
            attrs, slash = m.group(1), m.group(2)
            hm = _HREF_ATTR_RE.search(attrs)
            if not hm:
                return m.group(0)
            resolved = _resolve_href(doc_dir, hm.group(2))
            if resolved is None or resolved in present:
                return m.group(0)
            count += 1
            return "<a" + _DROP_HREF_ATTR_RE.sub("", attrs, count=1) + slash + ">"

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
            tag_name, attrs, slash = m.group(1).lower(), m.group(2), m.group(3)
            new_attrs = attrs
            changed = False
            for attr in _MEDIA_REF_ATTRS[tag_name]:
                am = (
                    _XLINK_HREF_ATTR_RE.search(new_attrs)
                    if attr == "href"
                    else _MEDIA_ATTR_RES[attr].search(new_attrs)
                )
                if not am:
                    continue
                resolved = _resolve_href(doc_dir, am.group(2))
                if resolved is None or resolved in present:
                    continue
                drop = re.compile(
                    rf"\s+(?:[\w.-]+:)?{attr}\s*=\s*(?:\"[^\"]*\"|'[^']*')",
                    re.IGNORECASE,
                )
                candidate = drop.sub("", new_attrs, count=1)
                if candidate != new_attrs:
                    new_attrs = candidate
                    changed = True
            if not changed:
                return m.group(0)
            count += 1
            return f"<{tag_name}{new_attrs}{slash}>"

        return _MEDIA_REF_TAG_RE.sub(repl, part), count

    return outside_protected_map(text, fix)


def prune_missing_images(
    text: str, doc_dir: str, present: frozenset[str]
) -> tuple[str, dict[str, int]]:
    """Remove or unwrap `<img>` elements whose src is absent from the archive.

    An image that is not in the archive never renders; readers show either
    nothing or the alt text. With alt text, the element is replaced by that
    text (it arrives escaped from the attribute, so the words survive);
    without, the dead element goes entirely. External schemes are untouched.
    Returns per-shape counters, so this one does its protected-span split
    manually (outside_protected_map sums one int; here two counters merge).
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

    total: dict[str, int] = {}
    if "<!" in text:
        parts = _PROTECTED_RE.split(text)
        for i in range(0, len(parts), 2):
            parts[i], c = fix_part(parts[i])
            for k, v in c.items():
                total[k] = total.get(k, 0) + v
        return "".join(parts), total
    return fix_part(text)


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

    total: dict[str, int] = {}
    if "<!" in text:
        parts = _PROTECTED_RE.split(text)
        for i in range(0, len(parts), 2):
            parts[i], c = fix_part(parts[i])
            for k, v in c.items():
                total[k] = total.get(k, 0) + v
        return "".join(parts), total
    return fix_part(text)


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
class _NcxTargetNode:
    """One navPoint/navTarget/pageTarget element located in the NCX text.

    Spans index the tags for the edit pass; `header_end` is where the
    node's own header (navLabel, then the `<content>` that `own_src` came
    from) ends and the first navPoint-family child or the node's own end
    tag begins -- the splice edit removes [open_start, header_end) so the
    dead label and dead target go with the tags while the children stay.
    The survival pass fills `action`: "drop" removes the whole span,
    "splice" removes the tags plus that header, None keeps the node."""

    name: str
    open_start: int
    open_end: int
    header_end: int = -1
    close_start: int = -1
    close_end: int = -1
    own_src: str | None = None
    children: list[_NcxTargetNode] = field(default_factory=list)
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

    def prune(text: str) -> tuple[str, int]:
        tokens = list(_NCXP_TOKEN_RE.finditer(text))
        # top-level family nodes bucket per container; `bare` holds nodes
        # outside any navMap/pageList (DTD-invalid but seen in the wild)
        containers: list[tuple[str, list[_NcxTargetNode]]] = []
        bare: list[_NcxTargetNode] = []
        stack: list[_NcxTargetNode] = []
        cur_name: str | None = None
        cur_bucket: list[_NcxTargetNode] = []

        def bucket() -> list[_NcxTargetNode]:
            if stack:
                return stack[-1].children
            return cur_bucket if cur_name else bare

        for i, m in enumerate(tokens):
            if m.group(1) is not None:  # navPoint/navTarget/pageTarget open
                if m.group(0).endswith("/>"):
                    # self-closing: complete leaf, no <content> child
                    bucket().append(
                        _NcxTargetNode(
                            name=m.group(1).lower(),
                            open_start=m.start(),
                            open_end=m.end(),
                        )
                    )
                    continue
                node = _NcxTargetNode(
                    name=m.group(1).lower(), open_start=m.start(), open_end=m.end()
                )
                node.header_end = (
                    tokens[i + 1].start() if i + 1 < len(tokens) else len(text)
                )
                sm = _NCX_CONTENT_SRC_RE.search(text, node.open_end, node.header_end)
                node.own_src = sm.group(3) if sm else None
                stack.append(node)
            elif m.group(2) is not None:  # family close
                if not stack or stack[-1].name != m.group(2).lower():
                    return text, 0  # unbalanced tree: never guess
                node = stack.pop()
                # the parent AFTER the pop: the closed node joins its
                # parent's children, never its own
                bucket().append(node)
                node.close_start, node.close_end = m.start(), m.end()
            elif m.group(3) is not None:  # navMap/pageList open
                if stack or cur_name is not None:
                    return text, 0  # a container inside a node or container
                if not m.group(0).endswith("/>"):
                    cur_name, cur_bucket = m.group(3).lower(), []
            else:  # container close
                if stack or cur_name != m.group(4).lower():
                    return text, 0  # a node still open under the container
                containers.append((cur_name, cur_bucket))
                cur_name, cur_bucket = None, []
        if stack or cur_name is not None:
            return text, 0  # unclosed element at end of part: same refusal

        # Survival, children before parents (every node lands after its
        # parent in the pre-order flat list, so the reversed walk is
        # post-order): a dead node keeps only what survives beneath it.
        flat: list[_NcxTargetNode] = []
        work: list[_NcxTargetNode] = list(bare)
        for _, b in containers:
            work.extend(b)
        while work:
            n = work.pop()
            flat.append(n)
            work.extend(n.children)
        for n in reversed(flat):
            resolved = _resolve_href(ncx_dir, n.own_src) if n.own_src else None
            # None covers a missing <content>, an external scheme, and a
            # bare fragment (it would resolve inside the NCX itself): none
            # of those is the absent-document class
            if resolved is None or resolved in present:
                continue
            child_keeps = any(c.keeps for c in n.children)
            n.action = "splice" if child_keeps else "drop"
            n.keeps = child_keeps
        for _, b in containers:
            if b and not any(n.keeps for n in b):
                return text, 0  # the prune would empty a required container

        tops: list[_NcxTargetNode] = list(bare)
        for _, b in containers:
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
                edits.append((n.close_start, n.close_end))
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

    return outside_protected_map(ncx_text, prune)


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
    """The dc:identifier value referenced by the OPF unique-identifier attribute."""
    attr = _UID_ATTR_RE.search(opf_text)
    if not attr:
        return None
    idpat = rf"id=[\"']{re.escape(attr.group(2))}[\"']"
    m = re.search(rf"{idpat}[^>]*>([^<]+)<", opf_text) or re.search(
        rf"<dc:identifier[^>]*{idpat}[^>]*>([^<]+)", opf_text
    )
    return m.group(1).strip() if m else None


# The OPF-030 wiring repair (v0.56.0; the census lane's recorded recipe). The
# dominant family: the package names an id but NO dc:identifier carries any id
# attribute at all (a converter dropped the ids wholesale).
_DC_IDENTIFIER_TAG_RE = re.compile(
    r"""<dc:identifier\b(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)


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
    attr = _UID_ATTR_RE.search(opf_text)
    if attr is None:
        return opf_text, 0
    uid = attr.group(2)
    if _is_invalid_ncname(uid):
        return opf_text, 0
    if re.search(rf"""id\s*=\s*(["']){re.escape(uid)}\1""", opf_text):
        return opf_text, 0
    m = _DC_IDENTIFIER_TAG_RE.search(opf_text)
    if m is None or re.search(r"""\bid\s*=""", m.group(0)):
        return opf_text, 0
    wired = m.group(0).replace("<dc:identifier", f'<dc:identifier id="{uid}"', 1)
    return opf_text[: m.start()] + wired + opf_text[m.end() :], 1


def sync_ncx_uid(ncx_text: str, uid: str) -> tuple[str, bool]:
    """Set the NCX dtb:uid meta to `uid`. Returns (text, changed)."""
    cur = _DTB_UID_RE.search(ncx_text) or _DTB_UID_RE_REV.search(ncx_text)
    if not cur:
        return ncx_text, False
    if cur.group(3) == uid:
        return ncx_text, False

    # Replace via a function so a uid containing backslashes is inserted literally
    # instead of being parsed as a regex replacement template.
    def repl(m: re.Match) -> str:
        return m.group(1) + uid + m.group(4)

    new = _DTB_UID_RE.sub(repl, ncx_text)
    if new == ncx_text:
        new = _DTB_UID_RE_REV.sub(repl, ncx_text)
    return new, True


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
    except (zipfile.BadZipFile, OSError, RuntimeError):
        # RuntimeError covers zip-encrypted entries, which raise out of
        # z.read: like ncx_uid_mismatch, a DRM'd book is not a crash.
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
            text = z.read(ncx).decode("utf-8", "replace")
            m = _DTB_UID_RE.search(text) or _DTB_UID_RE_REV.search(text)
            return bool(m and m.group(3) != uid)
    except (zipfile.BadZipFile, OSError, RuntimeError):
        # RuntimeError covers zip-encrypted entries, which raise out of
        # z.read: a DRM'd book is not a candidate, not a crash.
        return False


@dataclass
class _ContentFixCtx:
    """The book-level inputs the content-doc fix pipeline reads.

    Everything here is a whole-book property computed once before the
    archive loop (`repair_epub`): the package version the doctype fix
    targets, the stylesheet-derived protected tag sets, the pagination
    census, the stub and rename maps, and the two existence sets the
    reference rewrites and the prune consult. One object, built once, so
    the pipeline and the anchor pre-pass run on provably identical inputs.
    """

    pkg_major: int
    book_css_tags: frozenset[str]
    downgrade_css_tags: frozenset[str]
    runheads: set[str]
    delete_layer: bool
    internal_numbering: list[bool]
    stub_hrefs: frozenset[str]
    space_renames: dict[str, str]
    rename_inline_css: bool
    space_resolved: dict[str, str]
    present: frozenset[str]
    anchor_present: frozenset[str]


def _content_fix_pipeline(
    text: str,
    flags: RepairFlags,
    ctx: _ContentFixCtx,
    doc_index: int,
    src_doc_dir: str,
    out_doc_dir: str,
) -> tuple[str, dict[str, int], int]:
    """Run every opt-in content-doc fix, in the order `repair_epub` applies
    them, and return (text, per-doc fix counts, watermark refusals).

    This function is THE content-doc chain, single-sourced: the archive loop
    and the --strip-anchors id pre-pass both call it, so the pre-pass
    snapshot can never drift from the documents the anchor pass actually
    sees (issue #68: the old pre-pass replicated a seven-transform subset by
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
    counts: dict[str, int] = {}
    refused = 0
    text, counts = apply_transforms(text, HTML_TRANSFORMS)
    if flags.cdata_terminator:
        text, n = fix_cdata_terminator(text)
        if n:
            counts["fix_cdata_terminator"] = n
    if flags.comment_double_hyphens:
        text, n = fix_comment_double_hyphen(text)
        if n:
            counts["fix_comment_double_hyphen"] = n
    if flags.strip_stub_docs and ctx.stub_hrefs:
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
    # The XML-structural pair runs before --reserialize so the
    # html5lib rebuild only sees documents still broken after the
    # narrow repairs had their turn.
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
    if flags.empty_body:
        text, n = fix_empty_body(text)
        if n:
            counts["fix_empty_body"] = n
    if flags.missing_title:
        text, n = fix_missing_title(text)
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
            inline_css=ctx.rename_inline_css,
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


def repair_epub(
    src: Path,
    dst: Path,
    flags: RepairFlags | None = None,
) -> RepairReport:
    """Write a repaired copy of `src` to `dst`. Returns a RepairReport.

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
    With `page_map`, normalize legacy page-map markup: drop the non-standard page-map
    attribute from the OPF spine and add the required class="pages" to classless
    <pageList> elements in the NCX (older HarperCollins / Anna's Archive conversions
    fail epubcheck on both).
    With `strip_epub3_attrs`, scrub the EPUB3-only attributes epubcheck rejects on an
    EPUB2 package (page-progression-direction, epub:type, aria-label, role,
    aria-hidden; fixed set — issue #11 extended it with the last two, the
    dominant EPUB3-semantics-on-legacy-package family; `hidden` stays
    unstripped on purpose because removing it would reveal hidden content).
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
    container is missing or names a file the archive does not contain (the gateway
    defect: epubcheck stays fatal while the OPF is unfindable).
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
        or flags.strip_pagination
        or flags.item_properties
        or flags.declare_missing
        or flags.strip_stub_docs
        or flags.illegal_tags
        or flags.downgrade_epub3
        or flags.fix_media_types
        or flags.url_spaces
    )
    # Open the source first so opening a broken archive never creates a candidate.
    cache_limit = TEXT_CACHE_BYTES if needs_cache else 0
    with (
        EpubArchive(src, cache_bytes=cache_limit) as zin,
        zipfile.ZipFile(dst, "w") as zout,
    ):
        zout.comment = zin.comment
        report.entry_count = len(zin.namelist())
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
        # The EPUB2-targeted structural fixes are licensed by the package
        # version: on an EPUB3 book they strip legal epub:type/aria attributes
        # and downgrade legal semantic elements (under --all, every EPUB3 book
        # in a sweep took that damage; reported 2026-09-08). An unknown
        # version licenses nothing.
        pkg_major = package_version(opf_text)
        if pkg_major is None or pkg_major >= 3:
            flags = replace(flags, strip_epub3_attrs=False, downgrade_epub3=False)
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
        if flags.unique_identifier and uid is None and opf_text is not None:
            wired_uid = opf_unique_id(fix_unique_identifier_wiring(opf_text)[0])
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
        if opf and opf_text:
            xhtml_xml = frozenset(
                _norm_path(resolved)
                for resolved, mt in _manifest_media_type_map(
                    opf_text, posixpath.dirname(opf)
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
            doc_index_by_name.setdefault(fn, len(doc_index_by_name))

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
        if flags.illegal_tags or flags.downgrade_epub3:
            css_texts = [
                zin.read_text(i, errors="replace")
                for i in zin.infolist()
                if i.filename.lower().endswith((".css", ".xpgt"))
            ]
            if flags.illegal_tags:
                book_css_tags = css_protected_tags(*css_texts)
            if flags.downgrade_epub3:
                downgrade_css_tags = css_protected_tags(
                    *css_texts, tags=tuple(EPUB3_DOWNGRADE_TAGS)
                )

        # The broken-reference context (Phase 12 flags) is a whole-book property,
        # computed once: the archive's file set for existence checks, and every
        # content document's id set for fragment checks.
        present: frozenset[str] = frozenset()
        ids_by_doc: dict[str, frozenset[str]] = {}
        opf_dir = posixpath.dirname(opf) if opf else ""

        # --encode-url-spaces's rename half, decided up front: every
        # existence check and fragment snapshot below must describe the
        # archive as the OUTPUT carries it (renamed spellings), while the
        # source probes still need the raw source names. A book with any non-UTF-8 document refuses its renames
        # entirely: those entries pass through byte-for-byte with no
        # chance to rewrite the references pointing at renamed targets.
        space_renames = space_rename_map(zin.namelist()) if flags.url_spaces else {}
        image_media_types: dict[str, str] = {}
        if flags.fix_media_types:
            if opf_text is not None:
                image_renames, image_media_types = _plan_placeholder_images(
                    zin, opf_text, opf_dir, space_renames
                )
                space_renames.update(image_renames)
        if space_renames:
            for i in zin.infolist():
                if i.filename.lower().endswith(
                    (".ncx", ".opf", ".css", ".xpgt", ".svg") + CONTENT_SUFFIXES
                ):
                    try:
                        zin.read_text(i)
                    except UnicodeDecodeError:
                        space_renames.clear()
                        image_media_types.clear()
                        break
        # resolved spelling -> new spelling, the lookup shape the rewrite
        # helpers take
        space_resolved = (
            {_norm_path(k): v for k, v in space_renames.items()}
            if space_renames
            else {}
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
            or flags.prune_dead_spine
        ):
            if space_renames:
                present_src = frozenset(zin.raw_names)
                present = frozenset(
                    _norm_path(space_renames.get(n, n)) for n in zin.namelist()
                )
            else:
                present = frozenset(zin.raw_names)
        # --declare-missing-items: the whole-book reference census (which
        # present files does the book reference without declaring?), computed
        # once like the prune's existence set.
        undeclared: frozenset[str] = frozenset()
        if flags.declare_missing and opf_text is not None:
            # The census reads the archive's raw source references (the
            # declared items it writes are later rewritten by the co-firing
            # rename half), so the existence set is the pre-rename layout
            # (issue #49): a raw-space file read absent against the renamed
            # `present` and its declaration never fired.
            undeclared = collect_undeclared_resources(
                zin, opf_text, opf_dir, present_src if space_renames else present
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
        if flags.prune_dead_spine and opf_text is not None and present:
            total_content = 0
            dead: set[str] = set()
            for m in _ITEM_TAG_RE.finditer(opf_text):
                tag = m.group(0)
                hm = _HREF_ATTR_RE.search(tag)
                im = _XML_ID_RE.search(tag)
                if not hm or not im:
                    continue
                href = hm.group(2)
                if not href.lower().endswith((".xhtml", ".html", ".htm")):
                    continue
                total_content += 1
                resolved = _resolve_href(opf_dir, href)
                if resolved is None or resolved not in present:
                    if present_src and resolved in present_src:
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
                    variant = _delim_variant_target(opf_dir, href)
                    if variant is not None and (
                        variant in present or (present_src and variant in present_src)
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
        if flags.item_properties:
            item_props = collect_item_properties(zin)

        # --strip-stub-docs: the whole-book stub identity decision needs the
        # spine order and every spine doc's visible text, so it runs once up
        # front (like the runhead detection) and every rewrite below targets
        # the resolved paths it returns.
        stub_hrefs: frozenset[str] = frozenset()
        if flags.strip_stub_docs and opf_text is not None:
            stub_hrefs = detect_stub_docs(zin, opf_text, opf_dir)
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
        # space_resolved (normalized source keys) and normalized to match --
        # a dropped stub under a raw-space name otherwise survives the
        # subtraction and its dangling links read live.
        # a renamed stub: normalized ONCE from its raw target; an unrenamed
        # stub stays identity (no re-decode of an already-normalized name)
        stub_renamed = {
            _norm_path(space_resolved[n]) if n in space_resolved else n
            for n in stub_hrefs
        }
        anchor_present = present - stub_renamed
        # One book-level ctx, built once: the anchor pre-pass and the
        # archive loop's content branch run THE SAME pipeline on it, so the
        # id snapshot can never drift from the documents the anchor pass
        # actually sees (issue #68).
        fix_ctx = _ContentFixCtx(
            pkg_major=pkg_major,
            book_css_tags=book_css_tags,
            downgrade_css_tags=downgrade_css_tags,
            runheads=runheads,
            delete_layer=delete_layer,
            internal_numbering=internal_numbering,
            stub_hrefs=stub_hrefs,
            space_renames=space_renames,
            rename_inline_css=bool(image_media_types),
            space_resolved=space_resolved,
            present=present,
            anchor_present=anchor_present,
        )
        if flags.strip_anchors:
            for i in zin.infolist():
                # The suffix gate first: a non-content entry (an image, a
                # font) is skipped without decompressing it, the same
                # discipline the doc_index construction uses for its sniff.
                if not i.filename.lower().endswith(CONTENT_SUFFIXES):
                    continue
                raw = zin.read(i)
                # The same dispatch the copy loop takes: a non-HTML .xml
                # sidecar never receives the HTML transforms (issue #55),
                # in the simulation just as in the loop.
                if not _is_content_doc(i.filename, raw):
                    continue
                out_name = space_renames.get(i.filename, i.filename)
                try:
                    text_i = zin.read_text(i, data=raw)
                except UnicodeDecodeError:
                    # The copy loop passes a non-UTF-8 document through
                    # byte-for-byte: untransformed, never anchor-stripped.
                    # Its as-written ids are what the output carries, so
                    # the snapshot reads them off the same lossy decode the
                    # byte-for-byte copy represents -- simulating the
                    # pipeline over replacement-decoded text would describe
                    # a document the output never becomes.
                    ids_by_doc[_norm_path(out_name)] = frozenset(
                        m.group(2)
                        for m in _ANCHOR_ID_RE.finditer(
                            zin.read_text(i, errors="replace", data=raw)
                        )
                    )
                    continue
                # The pipeline IS the chain the anchor pass will see: the
                # id sets are read off the actual post-transform documents,
                # not a hand-replicated subset of the fixes.
                t, _, _ = _content_fix_pipeline(
                    text_i,
                    flags,
                    fix_ctx,
                    doc_index_by_name[i.filename],
                    posixpath.dirname(i.filename),
                    posixpath.dirname(out_name),
                )
                ids_by_doc[_norm_path(out_name)] = frozenset(
                    m.group(2) for m in _ANCHOR_ID_RE.finditer(t)
                )
            ids_by_doc = {k: v for k, v in ids_by_doc.items() if k not in stub_renamed}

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
        if flags.fix_container and opf:
            cm = None
            if "META-INF/container.xml" in zin.namelist():
                cm = _ROOTFILE_RE.search(
                    zin.read_text("META-INF/container.xml", errors="replace")
                )
            rootfile = _xml_unescape(cm.group(2), _XML_ATTR_ENTITIES) if cm else None
            # A container whose rootfile survives the renames unchanged is
            # valid; one naming a renamed entry (typically the OPF itself)
            # is stale in the OUTPUT archive and is regenerated against
            # the renamed spelling.
            rootfile_stable = (
                bool(rootfile)
                and rootfile in zin.namelist()
                and (rootfile not in space_renames)
            )
            if not rootfile_stable:
                container_bytes = generate_container(
                    space_renames.get(opf, opf)
                ).encode("utf-8")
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
        for item in zin.infolist():
            name = item.filename
            if name == "mimetype":
                continue
            if (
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
                zout.writestr(
                    copy.copy(item), container_bytes, compress_type=item.compress_type
                )
                report.add({"container_generated": 1})
                report.files_changed += 1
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
            if name in space_renames:
                out_item = zipfile.ZipInfo(
                    space_renames[name], date_time=item.date_time
                )
                out_item.external_attr = item.external_attr
                out_item.compress_type = item.compress_type
                report.add({"entries_renamed": 1})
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
            if (
                low.endswith(".ncx")
                or low.endswith(".opf")
                or _is_content_doc(name, data)
            ):
                try:
                    text = zin.read_text(item, data=data)
                except UnicodeDecodeError:
                    report.add({"non_utf8_docs_skipped": 1})
                    zout.writestr(out_item, data, compress_type=item.compress_type)
                    continue

            if low.endswith(".ncx"):
                ncx_changed = False
                if flags.strip_stub_docs and stub_hrefs:
                    text, n = strip_ncx_stub_navpoints(
                        text, posixpath.dirname(name), stub_hrefs
                    )
                    if n:
                        report.add({"stub_navpoints_dropped": n})
                        # the write-back gate below is per-transform counts;
                        # a navPoint-only edit must still be written
                        ncx_changed = True
                text, counts = apply_transforms(text, XML_TRANSFORMS)
                if flags.comment_double_hyphens:
                    text, n = fix_comment_double_hyphen(text)
                    if n:
                        counts["fix_comment_double_hyphen"] = n
                if flags.fix_ids:
                    text, n = fix_ncx_ids(text)
                    if n:
                        counts["fix_ncx_ids"] = n
                if flags.id_colons:
                    text, n = fix_ncx_src_fragments(text)
                    if n:
                        counts["fix_ncx_src_fragments"] = n
                if flags.page_map:
                    text, n = fix_pagelist_class(text)
                    if n:
                        counts["pagelist_class_added"] = n
                if space_renames:
                    text, n = rewrite_space_renames(
                        text,
                        posixpath.dirname(name),
                        posixpath.dirname(out_item.filename),
                        space_resolved,
                    )
                    if n:
                        counts["renamed_refs_rewritten"] = n
                # The encodes run after the rewrite (issue #49): their
                # existence checks read `present` (the renamed layout), so
                # the references they judge must already be written in that
                # layout, and their lookups must resolve against the output
                # directory spelling.
                if flags.encode_ref_brackets:
                    text, n = encode_bracket_refs(
                        text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        counts["bracket_refs_encoded"] = n
                if flags.encode_ref_delims:
                    text, n = encode_delim_refs(
                        text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        counts["refs_delim_encoded"] = n
                if flags.url_spaces:
                    text, n = encode_url_spaces(text)
                    if n:
                        counts["url_spaces_encoded"] = n
                if flags.strip_anchors:
                    text, n = strip_ncx_broken_fragments(
                        text, posixpath.dirname(out_item.filename), ids_by_doc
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
                            counts["fix_ncx_playorder"] = (
                                counts.get("fix_ncx_playorder", 0) + n2
                            )
                if flags.prune_ncx_targets:
                    text, n = strip_ncx_dangling_targets(
                        text, posixpath.dirname(out_item.filename), present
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
                            counts["fix_ncx_playorder"] = (
                                counts.get("fix_ncx_playorder", 0) + n2
                            )
                if shell_ok:
                    # The shell repair's playOrder half, UNCONDITIONAL (not
                    # contract-gated): epubcheck 5.3 flagged "the first
                    # playOrder value is not 1" on the post-prune 448..461
                    # run -- the base-free clause reads that satisfied, but
                    # on the shell shape the oracle demands the 1-base.
                    # Re-sequence to 1..K in document order.
                    text, n2 = fix_ncx_playorder(text, force=True)
                    if n2:
                        counts["fix_ncx_playorder"] = (
                            counts.get("fix_ncx_playorder", 0) + n2
                        )
                synced = False
                sync_uid = uid if uid else wired_uid
                if sync_uid:
                    text, synced = sync_ncx_uid(text, sync_uid)
                    if synced:
                        report.ncx_uid_synced = True
                if counts or synced or ncx_changed:
                    report.add(counts)
                    report.files_changed += 1
                    data = text.encode("utf-8")
            elif low.endswith(".opf") and (
                flags.fix_opf_scheme
                or flags.fix_ids
                or flags.page_map
                or flags.strip_epub3_attrs
                or flags.prune_missing
                or flags.declare_missing
                or flags.url_spaces
                or flags.fix_media_types
                or flags.fix_cover
                or flags.comment_double_hyphens
                or flags.strip_stub_docs
                or flags.strip_anchors
                or flags.unbound_prefix
                or flags.unique_identifier
                or flags.package_version
                or flags.prune_guide_refs
                or flags.item_properties
                or flags.encode_ref_brackets
                or flags.encode_ref_delims
                or flags.prune_dead_spine
                or flags.fix_ncx_ref
                or flags.dedupe_opf_entries
                or flags.strip_empty_identifiers
                or flags.fix_spine_mimes
            ):
                opf_changed = False
                # The OPF-hygiene block runs FIRST: the dedupe drops
                # doomed duplicates before the id renames can spend edits
                # on them, and the toc= wiring reads the deduped
                # manifest's NCX count.
                if flags.dedupe_opf_entries:
                    text, dcounts = dedupe_opf_entries(text)
                    if dcounts:
                        report.add(dcounts)
                        opf_changed = True
                if flags.strip_empty_identifiers:
                    text, n = strip_empty_identifiers(text)
                    if n:
                        report.add({"empty_identifiers_stripped": n})
                        opf_changed = True
                if flags.fix_spine_mimes:
                    text, n = fix_spine_mimes(text)
                    if n:
                        report.add({"spine_mimes_normalized": n})
                        opf_changed = True
                if flags.fix_ncx_ref:
                    text, n = fix_spine_toc_ref(text)
                    if n:
                        report.add({"spine_toc_wired": n})
                        opf_changed = True
                if flags.fix_opf_scheme:
                    # First in the branch, with the version gate: the
                    # attribute is EPUB 2 vocabulary on a 3.x package
                    # (issue #45), and every later reader of this text
                    # should see the repaired spelling.
                    text, n = fix_opf_scheme(text)
                    if n:
                        report.add({"opf_scheme_stripped": n})
                        opf_changed = True
                if flags.package_version:
                    # First in the branch: the version declaration is the
                    # package's self-description, and every later reader of
                    # this text should see the repaired spelling.
                    text, n = fix_package_version(text)
                    if n:
                        report.add({"package_version_fixed": n})
                        opf_changed = True
                if flags.prune_dead_spine and shell_ok and dead_spine_ids:
                    # The shell repair's manifest half (gated on the >= 50%
                    # signature computed above): dead content items and the
                    # spine itemrefs that name them drop together. The NCX
                    # half (navPoint prune + forced playOrder re-sequence)
                    # runs in the NCX branch.
                    href_map = _manifest_href_map(text, opf_dir)
                    text, n = prune_dead_spine_items(text, dead_spine_ids)
                    if n:
                        report.add({"dead_spine_items_pruned": n})
                        opf_changed = True
                    # the guide's href edges: a reference to a confirmed-dead
                    # file drops instead of reading OPF-031 + RSC-007
                    gone = {href_map[i] for i in dead_spine_ids if i in href_map}
                    if gone:
                        text, n = prune_guide_refs_to(text, opf_dir, gone)
                        if n:
                            report.add({"dead_spine_guide_refs_dropped": n})
                            opf_changed = True
                if flags.unbound_prefix:
                    # First in the branch: the unbound prefix makes the whole
                    # package unparseable, so the parseability scar comes off
                    # before the readers that match against the text.
                    text, n = fix_unbound_prefixes(text)
                    if n:
                        report.add({"unbound_prefixes_bound": n})
                        opf_changed = True
                if flags.fix_ids:
                    text, n = fix_manifest_ids(text)
                    if n:
                        report.add({"fix_manifest_ids": n})
                        opf_changed = True
                if flags.unique_identifier:
                    text, n = fix_unique_identifier_wiring(text)
                    if n:
                        report.add({"unique_identifier_wired": n})
                        opf_changed = True
                if flags.page_map:
                    text, n = strip_page_map(text)
                    if n:
                        report.add({"page_map_stripped": n})
                        opf_changed = True
                if flags.strip_epub3_attrs:
                    text, n = strip_epub3_attributes(text)
                    if n:
                        report.add({"epub3_attrs_stripped": n})
                        opf_changed = True
                if flags.prune_missing:
                    # The manifest prune runs before rewrite_space_renames, so
                    # the hrefs it reads are still in the SOURCE spelling: the
                    # existence set must describe the same layout. `present`
                    # carries the renamed spellings, and every raw-space href
                    # resolved against it reads as missing — the issue #10
                    # collapse (present_src mirrors the content-doc prune
                    # above for exactly this reason).
                    href_map = _manifest_href_map(text, opf_dir)
                    text, n, pruned_ids = prune_missing_manifest_items(
                        text, opf_dir, present_src if space_renames else present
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
                        text, n = prune_guide_refs_to(text, opf_dir, gone)
                        if n:
                            report.add({"prune_guide_refs_dropped": n})
                            opf_changed = True
                if flags.declare_missing and undeclared:
                    text, n = declare_missing_manifest_items(text, opf_dir, undeclared)
                    if n:
                        report.add({"manifest_items_declared": n})
                        opf_changed = True
                if flags.prune_guide_refs:
                    text, n = prune_invalid_guide_refs(text, opf_dir)
                    if n:
                        report.add({"invalid_guide_refs_pruned": n})
                        opf_changed = True
                if flags.item_properties:
                    # EPUB3 vocabulary: `properties` on a manifest item is
                    # illegal below EPUB 3 (the same profile line the
                    # strip-epub3-attrs gate draws), so the census result is
                    # consumed only where it can be declared honestly.
                    if pkg_major is not None and pkg_major >= 3:
                        text, n = fix_manifest_item_properties(
                            text, opf_dir, item_props
                        )
                        if n:
                            report.add({"item_properties_added": n})
                            opf_changed = True
                if flags.strip_stub_docs and stub_hrefs:
                    text, n_items, n_refs, stub_ids = strip_stub_manifest(
                        text, opf_dir, stub_hrefs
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
                    text, n = prune_guide_refs_to(text, opf_dir, set(stub_hrefs))
                    if n:
                        report.add({"stub_guide_refs_dropped": n})
                        opf_changed = True
                if flags.fix_media_types:

                    def peek(resolved: str) -> bytes | None:
                        # open the RAW archive name: a resolved (normalized)
                        # path silently missed the entry on wild-style books
                        return _peek_member(zin, zin.raw_names.get(resolved, resolved))

                    text, n = fix_manifest_media_types(
                        text, opf_dir, peek, image_media_types
                    )
                    if n:
                        report.add({"media_types_normalized": n})
                        opf_changed = True
                if flags.fix_cover:
                    text, ccounts = fix_cover_meta(text, opf_dir)
                    if ccounts:
                        report.add(ccounts)
                        opf_changed = True
                if flags.comment_double_hyphens:
                    text, n = fix_comment_double_hyphen(text)
                    if n:
                        report.add({"fix_comment_double_hyphen": n})
                        opf_changed = True
                if space_renames:
                    text, n = rewrite_space_renames(
                        text,
                        posixpath.dirname(name),
                        posixpath.dirname(out_item.filename),
                        space_resolved,
                    )
                    if n:
                        report.add({"renamed_refs_rewritten": n})
                        opf_changed = True
                # The encodes run after the rewrite (issue #49), on the
                # output-layout spellings with the output directory: see the
                # NCX branch note.
                if flags.encode_ref_brackets:
                    text, n = encode_bracket_refs(
                        text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        report.add({"bracket_refs_encoded": n})
                        opf_changed = True
                if flags.encode_ref_delims:
                    # The manifest href is the primary damaged surface for
                    # this class (issue #26: all 36 body-doc items defeat
                    # their own resolution at the OPF), so the encode runs
                    # here on the same terms as the brackets sibling.
                    text, n = encode_delim_refs(
                        text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        report.add({"refs_delim_encoded": n})
                        opf_changed = True
                if flags.url_spaces:
                    text, n = encode_url_spaces(text)
                    if n:
                        report.add({"url_spaces_encoded": n})
                        opf_changed = True
                if flags.strip_anchors:
                    # After the reference rewrite, deliberately: ids_by_doc is
                    # keyed by the RENAMED output spellings, so a guide href in
                    # source spelling would miss its own target's ids and the
                    # strip would silently no-op exactly on the books that
                    # rename. Once the rewrite has run, a guide href resolving
                    # to a renamed doc carries the renamed (ids-keyed)
                    # spelling, like the content and NCX anchor halves (which
                    # run post-rewrite with out_dir).
                    text, n = strip_broken_guide_fragments(text, opf_dir, ids_by_doc)
                    if n:
                        report.add({"guide_fragments_stripped": n})
                        opf_changed = True
                if opf_changed:
                    report.files_changed += 1
                    data = text.encode("utf-8")
            elif _is_content_doc(name, data):
                # the strip's book-level lists are keyed by archive name, so
                # the lookup is exact however many entries the loop skipped
                text, counts, refused = _content_fix_pipeline(
                    text,
                    flags,
                    fix_ctx,
                    doc_index_by_name[name],
                    posixpath.dirname(name),
                    posixpath.dirname(out_item.filename),
                )
                if refused:
                    report.watermark_refusals += refused
                # The anchor pass runs last: its id snapshot describes the
                # document as every earlier fix leaves it, so a fix that
                # deletes an id (the unwraps, the resource prunes) can no
                # longer strand a fragment the snapshot still believed in.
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
            elif low.endswith(".svg") and (
                flags.svg_dup_ids
                or space_renames
                or flags.encode_ref_brackets
                or flags.encode_ref_delims
                or flags.prune_missing
            ):
                # SVG joins the reference passes (issue #70's complete
                # resource graph): an `<image xlink:href>` targets an
                # archive file exactly like an img src, so the rename
                # rewrite, the encodes, and the missing-reference prune
                # run over it. The HTML transforms stay off: svg is XML
                # the content pipeline's doc dispatch never claims. Old
                # calibre SVG page renders also repeat glyph ids within
                # one document (hundreds of RSC-005s); the first
                # occurrence keeps its name, later ones are suffixed, and
                # references still resolve (they always hit the first
                # definition).
                try:
                    svg_text = zin.read_text(item, data=data)
                except UnicodeDecodeError:
                    report.add({"non_utf8_docs_skipped": 1})
                    zout.writestr(out_item, data, compress_type=item.compress_type)
                    continue
                svg_original = svg_text
                if flags.svg_dup_ids:
                    svg_text, n = fix_svg_dup_ids(svg_text)
                    if n:
                        report.add({"fix_svg_dup_ids": n})
                if space_renames:
                    svg_text, n = rewrite_space_renames(
                        svg_text,
                        posixpath.dirname(name),
                        posixpath.dirname(out_item.filename),
                        space_resolved,
                        inline_css=bool(image_media_types),
                    )
                    if n:
                        report.add({"renamed_refs_rewritten": n})
                # the encodes after the rewrite, the content pipeline's
                # order (issue #49): their existence checks read the
                # renamed layout
                if flags.encode_ref_brackets:
                    svg_text, n = encode_bracket_refs(
                        svg_text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        report.add({"bracket_refs_encoded": n})
                if flags.encode_ref_delims:
                    svg_text, n = encode_delim_refs(
                        svg_text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        report.add({"refs_delim_encoded": n})
                if flags.prune_missing:
                    svg_text, n = strip_missing_media_refs(
                        svg_text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        report.add({"missing_media_refs_stripped": n})
                if svg_text != svg_original:
                    report.files_changed += 1
                    data = svg_text.encode("utf-8")
            elif low.endswith((".css", ".xpgt")) and (
                space_renames
                or flags.encode_ref_brackets
                or flags.encode_ref_delims
                or (flags.strip_dead_font_faces and low.endswith(".css"))
            ):
                # Stylesheets pass through the rewrite too: a url() that
                # resolved against a raw-space entry would dangle the
                # moment that entry is written under its new spelling,
                # and the bracket encode covers the path-segment brackets
                # the attribute-level pass covers in markup. UTF-8 was
                # verified for every document when the renames were
                # licensed; the bracket encode decodes no entities, so it
                # runs on the decoded text only. The reference encodes
                # alone select this branch too, so the decode carries the
                # same non-UTF-8 guard as the markup branches: a
                # windows-1252 stylesheet is copied byte-for-byte, never
                # decoded with replacement and re-encoded.
                try:
                    text = zin.read_text(item, data=data)
                except UnicodeDecodeError:
                    report.add({"non_utf8_docs_skipped": 1})
                    zout.writestr(out_item, data, compress_type=item.compress_type)
                    continue
                if flags.strip_dead_font_faces and low.endswith(".css"):
                    # First in the branch: the references it judges are still
                    # in the SOURCE spelling, so the existence set is
                    # present_src when renames are licensed (the OPF prune's
                    # layout rule -- a live font under a raw-space name must
                    # not read as dead before its references are rewritten).
                    text, n = strip_dead_font_faces(
                        text,
                        posixpath.dirname(name),
                        present_src if space_renames else present,
                    )
                    if n:
                        report.add({"dead_font_faces_stripped": n})
                        report.files_changed += 1
                if space_renames:
                    text, n = rewrite_space_renames_css(
                        text,
                        posixpath.dirname(name),
                        posixpath.dirname(out_item.filename),
                        space_resolved,
                    )
                    if n:
                        report.add({"renamed_refs_rewritten": n})
                # The encodes run after the rewrite (issue #49), on the
                # output-layout spellings with the output directory: see the
                # NCX branch note.
                if flags.encode_ref_brackets:
                    text, n = encode_bracket_refs_css(
                        text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        report.add({"bracket_refs_encoded": n})
                        report.files_changed += 1
                if flags.encode_ref_delims:
                    text, n = encode_delim_refs_css(
                        text, posixpath.dirname(out_item.filename), present
                    )
                    if n:
                        report.add({"refs_delim_encoded": n})
                        report.files_changed += 1
                data = text.encode("utf-8")

            zout.writestr(out_item, data, compress_type=item.compress_type)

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
    count = 0

    def ref_sub(m: re.Match) -> str:
        nonlocal count
        value = m.group(3)
        split_at = re.search(r"[?#]", value)
        path = value[: split_at.start()] if split_at else value
        if "[" not in path and "]" not in path:
            return m.group(0)
        resolved = _resolve_href(lookup_dir, value)
        if resolved is None or resolved not in present:
            return m.group(0)
        count += 1
        new_value = path.replace("[", "%5B").replace("]", "%5D") + value[len(path) :]
        return m.group(1) + m.group(2) + new_value + m.group(4)

    def rewrite_tag(m: re.Match) -> str:
        return _RENAME_REF_ATTR_RE.sub(ref_sub, m.group(0))

    def run(t: str) -> tuple[str, int]:
        before = count
        # the delta, not the cumulative: outside_protected_map sums every
        # segment's return
        return _START_TAG_OR_PI_RE.sub(rewrite_tag, t), count - before

    return outside_protected_map(text, run)


def encode_bracket_refs_css(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """The same bracket encode for stylesheet url() tokens (quoted and
    bare): path-segment brackets only, targets must exist, entry names
    stay raw."""
    count = 0

    def sub_quoted(m: re.Match) -> str:
        nonlocal count
        value = m.group(3)
        split_at = re.search(r"[?#]", value)
        path = value[: split_at.start()] if split_at else value
        if "[" not in path and "]" not in path:
            return m.group(0)
        resolved = _resolve_href(lookup_dir, value)
        if resolved is None or resolved not in present:
            return m.group(0)
        count += 1
        new_value = path.replace("[", "%5B").replace("]", "%5D") + value[len(path) :]
        return m.group(1) + m.group(2) + new_value + m.group(4) + m.group(5)

    def sub_bare(m: re.Match) -> str:
        nonlocal count
        value = m.group(2)
        split_at = re.search(r"[?#]", value)
        path = value[: split_at.start()] if split_at else value
        if "[" not in path and "]" not in path:
            return m.group(0)
        resolved = _resolve_href(lookup_dir, value)
        if resolved is None or resolved not in present:
            return m.group(0)
        count += 1
        new_value = path.replace("[", "%5B").replace("]", "%5D") + value[len(path) :]
        return m.group(1) + new_value + m.group(3)

    def sub_import(m: re.Match) -> str:
        nonlocal count
        value = m.group(3)
        split_at = re.search(r"[?#]", value)
        path = value[: split_at.start()] if split_at else value
        if "[" not in path and "]" not in path:
            return m.group(0)
        resolved = _resolve_href(lookup_dir, value)
        if resolved is None or resolved not in present:
            return m.group(0)
        count += 1
        new_value = path.replace("[", "%5B").replace("]", "%5D") + value[len(path) :]
        return m.group(1) + m.group(2) + new_value + m.group(2)

    text = _RENAME_CSS_URL_QUOTED_RE.sub(sub_quoted, text)
    text = _RENAME_CSS_URL_BARE_RE.sub(sub_bare, text)
    text = _CSS_BARE_IMPORT_RE.sub(sub_import, text)
    return text, count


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
    count = 0

    def ref_sub(m: re.Match) -> str:
        nonlocal count
        value = m.group(3)
        # The resolves-as-written gate reads the PATH PORTION the way the
        # oracle and every reader parse the reference: the first # or ?
        # starts fragment/query. (bindery's own _resolve_href keeps a raw
        # ? in the path -- the spine probe and the shell census read a
        # ?-bearing name as present; epubcheck does not. The pass follows
        # the oracle.) Resolving the pre-split path also covers the #
        # case, where _resolve_href splits there itself.
        split_at = re.search(r"[?#]", value)
        path_value = value[: split_at.start()] if split_at else value
        resolved = _resolve_href(lookup_dir, path_value)
        if resolved is not None and resolved in present:
            return m.group(0)
        target = _delim_variant_target(lookup_dir, value)
        if target is None or target not in present:
            return m.group(0)
        count += 1
        new_value = _encode_delim_value(value)
        return m.group(1) + m.group(2) + new_value + m.group(4)

    def rewrite_tag(m: re.Match) -> str:
        return _RENAME_REF_ATTR_RE.sub(ref_sub, m.group(0))

    def run(t: str) -> tuple[str, int]:
        before = count
        # the delta, not the cumulative: outside_protected_map sums every
        # segment's return
        return _START_TAG_OR_PI_RE.sub(rewrite_tag, t), count - before

    return outside_protected_map(text, run)


def encode_delim_refs_css(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """The same delim encode for stylesheet url() tokens (quoted and
    bare): unresolvable-as-written references only, the encoded spelling
    must exist, entry names stay raw."""
    count = 0

    def gate(value: str) -> bool:
        """True when the delim encode may rewrite `value`: the path portion
        the oracle reads misses the archive and the delimiter-encoded
        spelling hits it."""
        split_at = re.search(r"[?#]", value)
        path_value = value[: split_at.start()] if split_at else value
        resolved = _resolve_href(lookup_dir, path_value)
        if resolved is not None and resolved in present:
            return False
        target = _delim_variant_target(lookup_dir, value)
        return target is not None and target in present

    def sub_quoted(m: re.Match) -> str:
        nonlocal count
        if not gate(m.group(3)):
            return m.group(0)
        count += 1
        return (
            m.group(1)
            + m.group(2)
            + _encode_delim_value(m.group(3))
            + m.group(4)
            + m.group(5)
        )

    def sub_bare(m: re.Match) -> str:
        nonlocal count
        if not gate(m.group(2)):
            return m.group(0)
        count += 1
        return m.group(1) + _encode_delim_value(m.group(2)) + m.group(3)

    def sub_import(m: re.Match) -> str:
        nonlocal count
        if not gate(m.group(3)):
            return m.group(0)
        count += 1
        return m.group(1) + m.group(2) + _encode_delim_value(m.group(3)) + m.group(2)

    text = _RENAME_CSS_URL_QUOTED_RE.sub(sub_quoted, text)
    text = _RENAME_CSS_URL_BARE_RE.sub(sub_bare, text)
    text = _CSS_BARE_IMPORT_RE.sub(sub_import, text)
    return text, count
