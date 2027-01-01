"""Read package, navigation, and container XML without editing it: the tag and
attribute matchers, the namespaces, and the strict parses that repairs share."""

from __future__ import annotations

import re
import zipfile
import zlib
from collections import Counter
from xml.etree import ElementTree as ET
from xml.sax.saxutils import unescape as _xml_unescape

from ._archive import EpubArchive
from ._references import _XML_ATTR_ENTITIES, _decode_numeric_refs
from .transforms import (
    _is_invalid_ncname,
    _mask_protected,
    _sanitize_ncname,
    walk_attrs,
)

_ROOTFILE_TAG_RE = re.compile(r"<(?:[\w.-]+:)?rootfile(?=\s|/?>)")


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


# Any id attribute, either quote style (the OPF _ITEM_ID_RE is item-specific;
# NCX toolchains emit both styles). The lookbehind is the fix_id_colons guard
# (issue #30): `\b` alone also fires right after a hyphen or colon, so
# `data-id`/`xml:id` values read as ids here.
_XML_ID_RE = re.compile(
    r"""(\b(?<![\w:.-])id=)(["'])((?:(?!\2).)*)(\2)""", re.IGNORECASE
)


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


_DC_IDENTIFIER_TAG_RE = re.compile(
    r"""<(?:[\w.-]+:)?dc:identifier(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""",
    re.IGNORECASE,
)


_ARCHIVE_READ_ERRORS = (zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError)


_ARCHIVE_TEXT_ERRORS = (
    UnicodeDecodeError,
    zipfile.BadZipFile,
    OSError,
    RuntimeError,
    zlib.error,
    EOFError,
)


def _quoted_attrs(tag: str) -> dict[str, str]:
    return {
        name.lower(): value for name, quote, value, *_ in walk_attrs(tag, 1) if quote
    }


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


_IDREF_ATTR_RE = re.compile(
    r"""((?:^|\s)idref\s*=\s*)([\"'])((?:(?!\2).)+)(\2)""", re.IGNORECASE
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


_XHTML_XML = "{http://www.w3.org/1999/xhtml}"


_EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"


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


def _uid_text_eq(left: str, right: str) -> bool:
    """Compare two serialized uid spellings by their decoded value.

    The OPF side is element text (raw quotes legal, `&` escaped); the NCX
    side is attribute text (quotes must be escaped). Both decode through the
    shared attribute chain before comparing, so escaped-but-equal values do
    not fire the sync (issue #222)."""
    decoded_left = _decode_numeric_refs(_xml_unescape(left, _XML_ATTR_ENTITIES))
    decoded_right = _decode_numeric_refs(_xml_unescape(right, _XML_ATTR_ENTITIES))
    return decoded_left == decoded_right
