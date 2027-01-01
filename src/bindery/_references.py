"""Resolve and rewrite the references between files: href decoding, space
renames, and the encodings for brackets and raw delimiters."""

from __future__ import annotations

import posixpath
import re
from urllib.parse import unquote
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import unescape as _xml_unescape

from ._archive import norm_path as _norm_path
from .transforms import (
    _CSS_COMMENT_OR_STRING_RE,
    _PROTECTED_RE,
    _STYLE_BLOCK_RE,
    _mask_protected,
    rewrite_css_references,
    rewrite_markup_references,
)

# ZIP member names are raw, but container.xml escapes XML attribute text.
_XML_ATTR_ENTITIES = {"&quot;": '"', "&apos;": "'"}


# A URI scheme per RFC 3986: letter, then letter/digit/+/-/. up to a colon.
# Relative paths and fragments never match (no colon before the first /?#).
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")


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
