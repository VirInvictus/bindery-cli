"""Opt-in encoding, entity, Unicode NFC, URI, and missing-script repairs
(issues #304, #305, #306, #307, #308).

Stdlib-only and Python 3.11+ compatible so the Bindery Repair Calibre plugin
can vendor this module directly.
"""

from __future__ import annotations

import html.entities
import posixpath
import re
import unicodedata
from urllib.parse import unquote
from xml.parsers import expat

from ._markup_repairs import (
    _SVG_NS,
    _XHTML_NS,
    _XML_NS,
    _apply_byte_edits,
    _has_script_element,
    _Node,
    _node_end_byte,
    _parse_xml_nodes,
    _rewrite_start_tag_attrs,
    _UnsupportedMarkup,
)
from ._references import _resolve_href
from .transforms import (
    _has_internal_subset,
    outside_raw_text_map,
    rewrite_css_references,
    rewrite_markup_references,
    walk_attrs,
)

_START_TAG_RE = re.compile(rb"""<[\w.:-]+(?:"[^"]*"|'[^']*'|[^>"'])*+>""")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

# ---------------------------------------------------------------------------
# Issue #304: Recover or remove provably unavailable local <script src="...">
# ---------------------------------------------------------------------------

_JS_SCRIPT_TYPES = frozenset(
    {
        "",
        "module",
        "application/ecmascript",
        "application/javascript",
        "application/x-ecmascript",
        "application/x-javascript",
        "text/ecmascript",
        "text/javascript",
        "text/x-ecmascript",
        "text/x-javascript",
    }
)
_SCRIPT_PROTECTED_ATTRS = frozenset({"id", "role", "integrity", "nonce"})


def collect_unique_archive_scripts(names: list[str]) -> dict[str, str]:
    """Map case-folded basenames to archive paths for unique ``.js``/``.mjs``
    members (ambiguous basenames are omitted)."""
    by_base: dict[str, list[str]] = {}
    for raw in names:
        norm = posixpath.normpath(raw.replace("\\", "/")).lstrip("/")
        if norm.lower().endswith((".js", ".mjs")):
            by_base.setdefault(posixpath.basename(norm).casefold(), []).append(norm)
    return {b: paths[0] for b, paths in by_base.items() if len(paths) == 1}


def fix_missing_scripts(
    text: str,
    doc_dir: str,
    source_present: frozenset[str],
    unique_scripts: dict[str, str],
) -> tuple[str, dict[str, int]]:
    """Recover or remove provably unavailable local ``<script src="...">``
    elements (issue #304).

    - Attempts unambiguous unique-basename archive path recovery first.
    - Otherwise removes only strictly empty executable local ``<script src>``
      elements carrying no ``id``/``xml:id``/``role``/``integrity``/``nonce``,
      no fallback code, no comments, and no remote/ambiguous URL.
    """
    if "<script" not in text.lower():
        return text, {}
    try:
        nodes, raw = _parse_xml_nodes(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, {}

    xml_id_key = f"{_XML_NS}\x1fid"
    ambiguous_bases: set[str] = set()
    seen_bases: set[str] = set()
    for p in source_present:
        base = posixpath.basename(p).casefold()
        if base in seen_bases:
            ambiguous_bases.add(base)
        seen_bases.add(base)

    edits: list[tuple[int, int, bytes]] = []
    counts: dict[str, int] = {}

    for node in nodes:
        if node.uri not in ("", _XHTML_NS, _SVG_NS) or node.local != "script":
            continue
        raw_src = node.attrs.get("src")
        if raw_src is None:
            continue
        src = raw_src.strip()
        if not src or src.startswith("//") or _URL_SCHEME_RE.match(src):
            continue
        resolved = _resolve_href(doc_dir, src)
        if resolved is None or resolved in source_present:
            continue

        base = posixpath.basename(resolved).casefold()
        # 1. Prefer unambiguous archive recovery over deletion
        unique_target = unique_scripts.get(base)
        if unique_target is not None:
            rel = posixpath.relpath(unique_target, doc_dir or ".")
            m = _START_TAG_RE.match(raw, node.start)
            if m is not None:
                new_tag = _rewrite_start_tag_attrs(
                    m.group(0).decode("utf-8"), replace_values={"src": rel}
                )
                if new_tag is not None:
                    edits.append((node.start, m.end(), new_tag.encode("utf-8")))
                    counts["missing_scripts_repointed"] = (
                        counts.get("missing_scripts_repointed", 0) + 1
                    )
            continue

        # Refuse deletion if multiple archive files share that basename
        if base in ambiguous_bases:
            continue

        # 2. Safe removal of strictly empty unavailable executable script
        script_type = node.attrs.get("type", "").strip().lower().partition(";")[0]
        if script_type not in _JS_SCRIPT_TYPES:
            continue
        if any(k in _SCRIPT_PROTECTED_ATTRS for k in node.attrs):
            continue
        if any(k.split("\x1f")[:2] == [_XML_NS, "id"] for k in node.attrs) or (
            xml_id_key in node.attrs
        ):
            continue
        if node.children:
            continue

        node_end = _node_end_byte(raw, node)
        span = raw[node.start : node_end]
        if b"<!--" in span or b"<![CDATA[" in span:
            continue
        # Verify nothing inside the element body besides whitespace
        open_end = raw.index(b">", node.start) + 1
        if raw[open_end - 2 : open_end] != b"/>":
            inner = raw[open_end : node.close]
            if inner.strip():
                continue

        edits.append((node.start, node_end, b""))
        counts["missing_scripts_removed"] = counts.get("missing_scripts_removed", 0) + 1

    return (_apply_byte_edits(raw, edits), counts) if edits else (text, {})


# ---------------------------------------------------------------------------
# Issue #305: CSS encoding transcoding & XHTML charset metadata reconciliation
# ---------------------------------------------------------------------------

_LEGACY_CSS_CODECS: dict[str, str] = {
    "iso-8859-1": "iso-8859-1",
    "iso_8859-1": "iso-8859-1",
    "latin1": "iso-8859-1",
    "latin-1": "iso-8859-1",
    "windows-1252": "cp1252",
    "cp1252": "cp1252",
    "us-ascii": "ascii",
    "ascii": "ascii",
}

_CSS_CHARSET_BYTES_RE = re.compile(
    rb"""^[ \t\r\n]*@charset[ \t]+(?:"([^"]+)"|'([^']+)')([ \t]*;?)""",
    re.IGNORECASE,
)


def transcode_css_to_utf8(data: bytes) -> bytes | None:
    """Transcode a byte-verified non-UTF-8 CSS file or reconcile a stale
    legacy ``@charset`` label to UTF-8 (issue #305).

    Returns normalized UTF-8 bytes when a deterministic conversion applies, or
    ``None`` when the CSS is already clean UTF-8 or the encoding is ambiguous
    or conflicting. Never introduces U+FFFD replacement characters.
    """
    if not data:
        return None

    # 1. UTF-16 BOM -> decode strictly, verify round-trip, emit UTF-8
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = data.decode("utf-16")
        except UnicodeDecodeError:
            return None
        # Verify exact round-trip under the BOM's byte order
        codec = "utf-16-le" if data.startswith(b"\xff\xfe") else "utf-16-be"
        if data[2:] != text.encode(codec):
            return None
        # Update any initial @charset to utf-8
        m_txt = re.match(
            r"""^([ \t\r\n]*@charset[ \t]+)(?:"[^"]+"|'[^']+')([ \t]*;?)""",
            text,
            re.IGNORECASE,
        )
        if m_txt is not None:
            text = '@charset "utf-8";' + text[m_txt.end() :]
        return text.encode("utf-8")

    has_utf8_bom = data.startswith(b"\xef\xbb\xbf")
    body = data[3:] if has_utf8_bom else data
    m = _CSS_CHARSET_BYTES_RE.match(body)
    if m is None:
        return None
    raw_label = (m.group(1) or m.group(2) or b"").decode("ascii", "ignore").strip()
    low_label = raw_label.lower()
    if low_label == "utf-8":
        return None

    codec = _LEGACY_CSS_CODECS.get(low_label)
    if codec is None:
        return None

    rest = body[m.end() :]

    # Case A: UTF-8 BOM proves the payload is UTF-8; label is stale
    if has_utf8_bom:
        try:
            rest_text = rest.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return ('@charset "utf-8";' + rest_text).encode("utf-8")

    # Case B: Pure ASCII payload under a legacy label -> unambiguous
    if body.isascii():
        return b'@charset "utf-8";' + rest

    # Case C: Non-ASCII bytes. If already valid UTF-8, a legacy single-byte
    # label is contradictory/ambiguous (could be UTF-8 or Latin-1 mojibake):
    # refuse!
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        return None

    # Decode strictly under the declared legacy codec and verify round-trip
    if codec == "ascii":
        return None
    try:
        decoded_rest = rest.decode(codec)
    except UnicodeDecodeError:
        return None
    if decoded_rest.encode(codec) != rest:
        return None
    return ('@charset "utf-8";' + decoded_rest).encode("utf-8")


_XML_DECL_ENCODING_RE = re.compile(
    r"""^\s*<\?xml\b[^>]*\bencoding\s*=\s*(?:"([^"]+)"|'([^']+)')""",
    re.IGNORECASE,
)
_HTTP_EQUIV_CHARSET_RE = re.compile(
    r"""(charset\s*=\s*)([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)
_RECONCILABLE_META_CHARSETS = frozenset(
    {
        "iso-8859-1",
        "iso_8859-1",
        "latin1",
        "latin-1",
        "windows-1252",
        "cp1252",
        "us-ascii",
        "ascii",
        "utf8",
    }
)


def reconcile_xhtml_charset_meta(text: str) -> tuple[str, int]:
    """Reconcile stale legacy ``<meta charset=...>`` and
    ``<meta http-equiv="Content-Type" content="...; charset=...">`` labels in
    an already-verified UTF-8 XHTML document (issue #305).

    Refuses documents whose XML declaration names a non-UTF-8 encoding,
    refuses contradictory multiple charset meta declarations, and leaves valid
    ``utf-8`` declarations untouched.
    """
    low = text.lower()
    if "charset" not in low:
        return text, 0
    xm = _XML_DECL_ENCODING_RE.match(text)
    if xm is not None:
        xml_enc = (xm.group(1) or xm.group(2) or "").strip().lower()
        if xml_enc and xml_enc != "utf-8":
            return text, 0
    try:
        nodes, raw = _parse_xml_nodes(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, 0

    declared_labels: set[str] = set()
    targets: list[tuple[_Node, str, str]] = []  # (node, kind, label)

    for node in nodes:
        if (
            node.uri not in ("", _XHTML_NS)
            or node.local != "meta"
            or node.parent is None
            or node.parent.local != "head"
        ):
            continue
        if "charset" in node.attrs:
            lbl = node.attrs["charset"].strip().lower()
            if lbl:
                declared_labels.add(lbl)
                targets.append((node, "charset", lbl))
        elif node.attrs.get("http-equiv", "").strip().lower() == "content-type":
            content = node.attrs.get("content", "")
            cm = _HTTP_EQUIV_CHARSET_RE.search(content)
            if cm is not None:
                lbl = cm.group(2).strip().lower()
                if lbl:
                    declared_labels.add(lbl)
                    targets.append((node, "http-equiv", lbl))

    # Refuse contradictory multiple charset declarations (e.g. utf-8 + latin-1
    # or iso-8859-1 + windows-1252 in the same head).
    if len(declared_labels) > 1:
        return text, 0

    edits: list[tuple[int, int, bytes]] = []
    for node, kind, lbl in targets:
        if lbl == "utf-8" or lbl not in _RECONCILABLE_META_CHARSETS:
            continue
        m = _START_TAG_RE.match(raw, node.start)
        if m is None:
            continue
        tag = m.group(0).decode("utf-8")
        if kind == "charset":
            new_tag = _rewrite_start_tag_attrs(tag, replace_values={"charset": "utf-8"})
        else:
            old_content = node.attrs.get("content", "")
            new_content = _HTTP_EQUIV_CHARSET_RE.sub(r"\1utf-8", old_content, count=1)
            new_tag = _rewrite_start_tag_attrs(
                tag, replace_values={"content": new_content}
            )
        if new_tag is not None:
            edits.append((node.start, m.end(), new_tag.encode("utf-8")))

    return (_apply_byte_edits(raw, edits), len(edits)) if edits else (text, 0)


# ---------------------------------------------------------------------------
# Issue #306: Unambiguous missing-semicolon named entity recovery
# ---------------------------------------------------------------------------

_XML_PREDEFINED = frozenset({"amp", "lt", "gt", "quot", "apos"})

# Unambiguous legacy HTML named entities that cannot collide with common
# English words or URL query keys.
_RECOVERABLE_ENTITY_NAMES: frozenset[str] = frozenset(
    {
        "nbsp",
        "amp",
        "lt",
        "gt",
        "quot",
        "apos",
        "copy",
        "reg",
        "trade",
        "mdash",
        "ndash",
        "hellip",
        "lsquo",
        "rsquo",
        "ldquo",
        "rdquo",
        "deg",
        "middot",
        "bull",
        "times",
        "divide",
        "plusmn",
        "laquo",
        "raquo",
        "sect",
        "para",
        "frac12",
        "frac14",
        "frac34",
        "euro",
        "pound",
        "yen",
        "cent",
    }
)

_URL_ATTR_NAMES = frozenset(
    {"href", "src", "action", "xlink:href", "data", "poster", "cite"}
)

# Match `&name` NOT followed by `;` or `[A-Za-z0-9]`.
_UNTERM_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]{1,8})(?![A-Za-z0-9;])")

# Split an unprotected chunk into start-tags vs text segments so attribute
# values obey HTML5's strict `=` and URL-query guards.
_TAG_SPLIT_RE = re.compile(r"""(<[\w.:-]+(?:"[^"]*"|'[^']*'|[^>"'])*+>)""")


def _entity_replacement(name: str) -> str | None:
    if name not in _RECOVERABLE_ENTITY_NAMES:
        return None
    if name in _XML_PREDEFINED:
        return f"&{name};"
    chars = html.entities.html5.get(f"{name};")
    if not chars:
        return None
    return "".join(f"&#{ord(ch)};" for ch in chars)


def _recover_entities_in_text(text: str) -> tuple[str, int]:
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        # Refuse already-escaped literal like `&amp;nbsp` (not possible to match
        # the leading `&` here, and `&` before `m.start()` is handled cleanly).
        name = m.group(1)
        rep = _entity_replacement(name)
        if rep is None:
            return m.group(0)
        # Refuse if immediately preceded by another `&` (e.g. `&&nbsp`)
        if m.start() > 0 and text[m.start() - 1] == "&":
            return m.group(0)
        # A displayed URL (`?a=1&copy=2`) carries a query key, not a sign.
        if text[m.end() : m.end() + 1] == "=":
            return m.group(0)
        count += 1
        return rep

    return _UNTERM_ENTITY_RE.sub(repl, text), count


def _recover_entities_in_attr(attr_name: str, value: str) -> tuple[str, int]:
    is_url_attr = attr_name.lower() in _URL_ATTR_NAMES
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        end = m.end()
        # WHATWG HTML5 attribute rule: never terminate a semicolon-less
        # character reference when followed by `=`.
        if end < len(value) and value[end] == "=":
            return m.group(0)
        # In URL attributes, never rewrite `&name` inside a query string (`?...`)
        if is_url_attr and "?" in value[: m.start()]:
            return m.group(0)
        if m.start() > 0 and value[m.start() - 1] == "&":
            return m.group(0)
        rep = _entity_replacement(m.group(1))
        if rep is None:
            return m.group(0)
        count += 1
        return rep

    return _UNTERM_ENTITY_RE.sub(repl, value), count


def fix_unterminated_entities(text: str) -> tuple[str, int]:
    """Recover unambiguous HTML named entity references missing their trailing
    semicolon (e.g. ``&nbsp `` -> ``&#160; ``) before generic bare-ampersand
    escaping runs (issue #306).

    Refuses documents with internal DTD subsets, protected spans (comments,
    CDATA, ``<script>``, ``<style>``), prefixes of longer names or words
    (``&nbspworld``), references followed by ``=``, URL query
    parameters, and unknown/ambiguous names.
    """
    if "&" not in text or _has_internal_subset(text):
        return text, 0

    def fix_part(part: str) -> tuple[str, int]:
        if "&" not in part:
            return part, 0
        out: list[str] = []
        total = 0
        cursor = 0
        for tm in _TAG_SPLIT_RE.finditer(part):
            before = part[cursor : tm.start()]
            if before:
                fixed_txt, n_txt = _recover_entities_in_text(before)
                out.append(fixed_txt)
                total += n_txt
            tag = tm.group(0)
            if "&" in tag:
                cuts: list[tuple[int, int, str]] = []
                for name, quote, value, _s, _e, vs, ve in walk_attrs(tag, 1):
                    if not quote or "&" not in value:
                        continue
                    fixed_val, n_val = _recover_entities_in_attr(name, value)
                    if n_val:
                        cuts.append((vs, ve, fixed_val))
                        total += n_val
                if cuts:
                    rebuilt = tag
                    for s, e, rep in reversed(cuts):
                        rebuilt = rebuilt[:s] + rep + rebuilt[e:]
                    tag = rebuilt
            out.append(tag)
            cursor = tm.end()
        tail = part[cursor:]
        if tail:
            fixed_tail, n_tail = _recover_entities_in_text(tail)
            out.append(fixed_tail)
            total += n_tail
        return ("".join(out), total) if total else (part, 0)

    return outside_raw_text_map(text, fix_part)


# ---------------------------------------------------------------------------
# Issue #307: Opt-in EPUB 2 Unicode NFC normalization for verified text-only
# surfaces (XHTML prose, safe SVG text, and safe OPF metadata)
# ---------------------------------------------------------------------------

_NFC_SKIP_ELEMENTS = frozenset(
    {
        "script",
        "style",
        "code",
        "pre",
        "tt",
        "kbd",
        "samp",
        "var",
        "math",
        "annotation",
        "annotation-xml",
    }
)
_NFC_SVG_SAFE_TEXT = frozenset({"text", "tspan", "title", "desc"})
_NFC_OPF_SAFE_DC = frozenset(
    {"title", "creator", "subject", "description", "publisher", "contributor"}
)
_DC_NS = "http://purl.org/dc/elements/1.1/"
_OPF_NS = "http://www.idpf.org/2007/opf"


def _normalize_text_nodes_nfc(
    text: str,
    *,
    mode: str,
) -> tuple[str, int]:
    """Normalize demonstrably non-NFC text nodes on safe surfaces only,
    preserving tags, attributes, IDs, hrefs, code/pre, scripts, styles,
    comments, CDATA, and entity syntax."""
    if text.isascii():
        return text, 0
    raw = text.encode("utf-8")
    parser = expat.ParserCreate(namespace_separator="\x1f")
    parser.namespace_prefixes = True

    stack: list[tuple[str, str]] = []  # (uri, local)
    in_cdata = False
    edits: list[tuple[int, int, bytes]] = []
    # Collect contiguous raw text spans between markup boundaries by recording
    # exact raw byte ranges of safe text segments.
    text_spans: list[tuple[int, int]] = []
    has_script = False
    has_internal_dtd = False

    def _is_safe_surface() -> bool:
        if not stack:
            return False
        if mode == "opf":
            uri, local = stack[-1]
            return uri == _DC_NS and local in _NFC_OPF_SAFE_DC
        if mode == "svg":
            return any(
                u in ("", _SVG_NS) and loc in _NFC_SVG_SAFE_TEXT for u, loc in stack
            ) and not any(loc in _NFC_SKIP_ELEMENTS for _, loc in stack)
        # xhtml
        if any(loc in _NFC_SKIP_ELEMENTS for _, loc in stack):
            return False
        uri, local = stack[-1]
        if uri == _SVG_NS:
            return local in _NFC_SVG_SAFE_TEXT
        return uri in ("", _XHTML_NS)

    def start(name: str, _attrs: dict[str, str]) -> None:
        nonlocal has_script
        parts = name.split("\x1f")
        uri, local = (parts[0], parts[1]) if len(parts) >= 2 else ("", name)
        if local == "script" and uri in ("", _XHTML_NS, _SVG_NS):
            has_script = True
        stack.append((uri, local))

    def end(_name: str) -> None:
        if stack:
            stack.pop()

    def data(val: str) -> None:
        if in_cdata or not val or val.isascii() or not _is_safe_surface():
            return
        start_b = parser.CurrentByteIndex
        # Stop at the earliest `<` or `&` so markup and entity references stay
        # verbatim while adjacent literal UTF-8 text still normalizes cleanly.
        next_lt = raw.find(b"<", start_b)
        next_amp = raw.find(b"&", start_b)
        candidates = [p for p in (next_lt, next_amp) if p != -1]
        end_b = min(candidates) if candidates else len(raw)
        if end_b > start_b:
            text_spans.append((start_b, end_b))

    def start_cdata() -> None:
        nonlocal in_cdata
        in_cdata = True

    def end_cdata() -> None:
        nonlocal in_cdata
        in_cdata = False

    def doctype(_n, _s, _p, internal) -> None:
        nonlocal has_internal_dtd
        if internal:
            has_internal_dtd = True

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.StartCdataSectionHandler = start_cdata
    parser.EndCdataSectionHandler = end_cdata
    parser.StartDoctypeDeclHandler = doctype
    try:
        parser.Parse(raw, True)
    except expat.ExpatError:
        return text, 0

    if has_script or has_internal_dtd or not text_spans:
        return text, 0

    # Deduplicate overlapping spans (expat may invoke CharacterDataHandler
    # multiple times for one text node).
    unique_spans: list[tuple[int, int]] = []
    for s, e in sorted(set(text_spans)):
        if unique_spans and s < unique_spans[-1][1]:
            continue
        unique_spans.append((s, e))

    for s, e in unique_spans:
        chunk_bytes = raw[s:e]
        # Skip text nodes carrying entity references (`&...;`) to preserve
        # entity syntax verbatim.
        if b"&" in chunk_bytes:
            continue
        try:
            chunk = chunk_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if not chunk or unicodedata.is_normalized("NFC", chunk):
            continue
        # Refuse leading combining mark (cross-node combining dependency).
        if unicodedata.combining(chunk[0]) != 0:
            continue
        norm = unicodedata.normalize("NFC", chunk)
        if norm == chunk:
            continue
        # Verify canonical equivalence and resulting NFC form.
        if not unicodedata.is_normalized("NFC", norm) or unicodedata.normalize(
            "NFD", chunk
        ) != unicodedata.normalize("NFD", norm):
            continue
        edits.append((s, e, norm.encode("utf-8")))

    return (_apply_byte_edits(raw, edits), len(edits)) if edits else (text, 0)


def normalize_epub2_text_nfc(text: str, *, is_svg: bool = False) -> tuple[str, int]:
    """Normalize non-NFC visible prose text in an EPUB 2 XHTML or SVG document
    (issue #307)."""
    return _normalize_text_nodes_nfc(text, mode="svg" if is_svg else "xhtml")


def normalize_epub2_opf_nfc(opf_text: str) -> tuple[str, int]:
    """Normalize non-NFC text in safe human-readable Dublin Core metadata
    elements of an EPUB 2 OPF package (issue #307)."""
    return _normalize_text_nodes_nfc(opf_text, mode="opf")


# ---------------------------------------------------------------------------
# Issue #308: Extended RFC 3986 path encoding & corroborated malformed
# external link recovery
# ---------------------------------------------------------------------------

_DISALLOWED_URI_PATH_MAP: dict[str, str] = {
    "{": "%7B",
    "}": "%7D",
    "|": "%7C",
    "^": "%5E",
    "`": "%60",
    "\\": "%5C",
    "<": "%3C",
    ">": "%3E",
    '"': "%22",
}


def encode_extended_uri_ref(
    value: str,
    lookup_dir: str,
    present: frozenset[str] | set[str],
) -> str | None:
    """Percent-encode disallowed literal RFC 3986 path characters (``{``, ``}``,
    ``|``, ``^``, `` ` ``, ``\\``, ``<``, ``>``, ``"``) in local references
    when the archive target uniquely exists and decoding preserves the exact
    path (issue #308)."""
    if not value or _URL_SCHEME_RE.match(value) or value.startswith("//"):
        return None
    split = re.search(r"[?#]", value)
    path = value[: split.start()] if split else value
    if not any(ch in path for ch in _DISALLOWED_URI_PATH_MAP):
        return None
    resolved = _resolve_href(lookup_dir, value)
    if resolved is None or resolved not in present:
        return None
    encoded_path = "".join(_DISALLOWED_URI_PATH_MAP.get(ch, ch) for ch in path)
    if encoded_path == path:
        return None
    # Verify exact decoded-path round-trip
    if unquote(encoded_path) != unquote(path):
        return None
    return encoded_path + value[len(path) :]


_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_HTTP_URL_RE = re.compile(
    r"^https?://[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    r"(?::\d{1,5})?(?:/[^\s<>\"']*)?$",
    re.IGNORECASE,
)
_TRAILING_PUNCT = frozenset(".,;:)]!?")
_TAG_STRIP_RE = re.compile(rb"<[^>]+>")


def recover_external_links(text: str) -> tuple[str, int]:
    """Recover clearly malformed external ``<a href="...">`` destinations when
    the anchor's own visible text independently corroborates the exact address
    (issue #308).

    - Email rendered as ``http(s)://user@example.com`` (or ``%40``) whose
      visible label matches ``user@example.com`` -> ``mailto:user@example.com``.
    - External ``http(s)://...`` ending with swept-up sentence punctuation
      (e.g. ``.``, ``,``, ``;``, ``)``) when the visible label independently
      matches the exact trimmed URL (or scheme-less equivalent) without that
      trailing punctuation.
    Refuses contradictory labels, valid FQDNs without corroborating mismatch,
    multiple addresses, local references, and scripted documents.
    """
    if "http" not in text.lower():
        return text, 0
    try:
        nodes, raw = _parse_xml_nodes(text)
    except (expat.ExpatError, _UnsupportedMarkup):
        return text, 0
    if _has_script_element(nodes):
        return text, 0

    edits: list[tuple[int, int, bytes]] = []

    for node in nodes:
        if node.uri not in ("", _XHTML_NS) or node.local != "a":
            continue
        href = (node.attrs.get("href") or "").strip()
        if not href or not re.match(r"^https?://", href, re.IGNORECASE):
            continue
        # Only inspect simple anchors with no nested links or images
        if any(
            isinstance(ch, _Node) and ch.local in ("a", "img", "svg")
            for ch in node.children
        ):
            continue
        open_end = raw.index(b">", node.start) + 1
        if raw[open_end - 2 : open_end] == b"/>":
            continue
        raw_inner = raw[open_end : node.close]
        label = " ".join(
            _TAG_STRIP_RE.sub(b"", raw_inner).decode("utf-8", "ignore").split()
        )
        if not label or " " in label:
            continue

        new_href: str | None = None

        # 1. Email rendered as http(s)://user@domain (or user%40domain)
        after_scheme = re.sub(r"^https?://", "", href, flags=re.IGNORECASE).rstrip("/")
        decoded_after = unquote(after_scheme)
        if (
            "@" in decoded_after
            and "/" not in decoded_after
            and "?" not in decoded_after
            and "#" not in decoded_after
            and _EMAIL_RE.fullmatch(decoded_after)
            and _EMAIL_RE.fullmatch(label)
            and label.lower() == decoded_after.lower()
        ):
            new_href = f"mailto:{label}"

        # 2. Trailing sentence punctuation corroborated by visible label
        elif href[-1] in _TRAILING_PUNCT:
            trimmed = href[:-1]
            # Require the visible label to corroborate the trimmed URL (exact
            # URL or scheme-less URL) and never rewrite if label itself keeps
            # the trailing character (e.g. intentional FQDN trailing dot).
            trimmed_no_scheme = re.sub(r"^https?://", "", trimmed, flags=re.IGNORECASE)
            if (
                _HTTP_URL_RE.fullmatch(trimmed)
                and not label.endswith(href[-1])
                and (
                    label.lower() == trimmed.lower()
                    or label.lower() == trimmed_no_scheme.lower()
                )
            ):
                new_href = trimmed

        if new_href is None or new_href == href:
            continue
        m = _START_TAG_RE.match(raw, node.start)
        if m is None:
            continue
        new_tag = _rewrite_start_tag_attrs(
            m.group(0).decode("utf-8"), replace_values={"href": new_href}
        )
        if new_tag is not None:
            edits.append((node.start, m.end(), new_tag.encode("utf-8")))

    return (_apply_byte_edits(raw, edits), len(edits)) if edits else (text, 0)


def encode_extended_uri_refs(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Percent-encode disallowed literal RFC 3986 path characters (``{``, ``}``,
    ``|``, ``^``, `` ` ``, ``\\``, etc.) in internal markup references whose
    archive target exists (issue #308)."""
    return rewrite_markup_references(
        text,
        lambda value, _: encode_extended_uri_ref(value, lookup_dir, present) or value,
    )


def encode_extended_uri_refs_css(
    text: str, lookup_dir: str, present: frozenset[str] | set[str]
) -> tuple[str, int]:
    """Apply extended RFC 3986 path encoding to stylesheet references."""
    return rewrite_css_references(
        text,
        lambda value: encode_extended_uri_ref(value, lookup_dir, present),
    )
