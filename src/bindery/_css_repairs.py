"""Token-aware CSS syntax, legacy EPUB 2 normalization, and missing-image
repairs (issues #293, #294, #295).

Vendored into the Calibre plugin; stdlib-only and Python 3.11+ parse-clean.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ._archive import norm_path as _norm_path

_CSS_ESCAPE_RE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\r\n\f]?|([^\r\n\f]))")
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_IDENT_RE = re.compile(r"^[A-Za-z_-][A-Za-z0-9_-]*$")

# Initial malformed @charset where UTF-8 decoding already succeeded (#293).
_INITIAL_CHARSET_RE = re.compile(
    r"^(?P<lead>\ufeff?[ \t\r\n\f]*)"
    r"@(?P<kw>charset)[ \t]+(?P<q>[\"'])(?P<enc>utf-?8)(?P=q)"
    r"[ \t]*(?P<semi>;?)",
    re.IGNORECASE,
)

# CSS2 single-colon pseudo-elements equivalent to CSS3 double-colon (#294).
_CSS2_PSEUDO_RE = re.compile(
    r"::(before|after|first-line|first-letter)(?![\w-])", re.IGNORECASE
)

# Standard CSS3 named colors outside CSS 2.1's 17-color table -> exact W3C hex.
_CSS3_TO_HEX: dict[str, str] = {
    "aliceblue": "#f0f8ff",
    "antiquewhite": "#faebd7",
    "aquamarine": "#7fffd4",
    "azure": "#f0ffff",
    "beige": "#f5f5dc",
    "bisque": "#ffe4c4",
    "blanchedalmond": "#ffebcd",
    "blueviolet": "#8a2be2",
    "brown": "#a52a2a",
    "burlywood": "#deb887",
    "cadetblue": "#5f9ea0",
    "chartreuse": "#7fff00",
    "chocolate": "#d2691e",
    "coral": "#ff7f50",
    "cornflowerblue": "#6495ed",
    "cornsilk": "#fff8dc",
    "crimson": "#dc143c",
    "cyan": "#00ffff",
    "darkblue": "#00008b",
    "darkcyan": "#008b8b",
    "darkgoldenrod": "#b8860b",
    "darkgray": "#a9a9a9",
    "darkgreen": "#006400",
    "darkgrey": "#a9a9a9",
    "darkkhaki": "#bdb76b",
    "darkmagenta": "#8b008b",
    "darkolivegreen": "#556b2f",
    "darkorange": "#ff8c00",
    "darkorchid": "#9932cc",
    "darkred": "#8b0000",
    "darksalmon": "#e9967a",
    "darkseagreen": "#8fbc8f",
    "darkslateblue": "#483d8b",
    "darkslategray": "#2f4f4f",
    "darkslategrey": "#2f4f4f",
    "darkturquoise": "#00ced1",
    "darkviolet": "#9400d3",
    "deeppink": "#ff1493",
    "deepskyblue": "#00bfff",
    "dimgray": "#696969",
    "dimgrey": "#696969",
    "dodgerblue": "#1e90ff",
    "firebrick": "#b22222",
    "floralwhite": "#fffaf0",
    "forestgreen": "#228b22",
    "gainsboro": "#dcdcdc",
    "ghostwhite": "#f8f8ff",
    "gold": "#ffd700",
    "goldenrod": "#daa520",
    "greenyellow": "#adff2f",
    "grey": "#808080",
    "honeydew": "#f0fff0",
    "hotpink": "#ff69b4",
    "indianred": "#cd5c5c",
    "indigo": "#4b0082",
    "ivory": "#fffff0",
    "khaki": "#f0e68c",
    "lavender": "#e6e6fa",
    "lavenderblush": "#fff0f5",
    "lawngreen": "#7cfc00",
    "lemonchiffon": "#fffacd",
    "lightblue": "#add8e6",
    "lightcoral": "#f08080",
    "lightcyan": "#e0ffff",
    "lightgoldenrodyellow": "#fafad2",
    "lightgray": "#d3d3d3",
    "lightgreen": "#90ee90",
    "lightgrey": "#d3d3d3",
    "lightpink": "#ffb6c1",
    "lightsalmon": "#ffa07a",
    "lightseagreen": "#20b2aa",
    "lightskyblue": "#87cefa",
    "lightslategray": "#778899",
    "lightslategrey": "#778899",
    "lightsteelblue": "#b0c4de",
    "lightyellow": "#ffffe0",
    "limegreen": "#32cd32",
    "linen": "#faf0e6",
    "magenta": "#ff00ff",
    "mediumaquamarine": "#66cdaa",
    "mediumblue": "#0000cd",
    "mediumorchid": "#ba55d3",
    "mediumpurple": "#9370db",
    "mediumseagreen": "#3cb371",
    "mediumslateblue": "#7b68ee",
    "mediumspringgreen": "#00fa9a",
    "mediumturquoise": "#48d1cc",
    "mediumvioletred": "#c71585",
    "midnightblue": "#191970",
    "mintcream": "#f5fffa",
    "mistyrose": "#ffe4e1",
    "moccasin": "#ffe4b5",
    "navajowhite": "#ffdead",
    "oldlace": "#fdf5e6",
    "olivedrab": "#6b8e23",
    "orangered": "#ff4500",
    "orchid": "#da70d6",
    "palegoldenrod": "#eee8aa",
    "palegreen": "#98fb98",
    "paleturquoise": "#afeeee",
    "palevioletred": "#db7093",
    "papayawhip": "#ffefd5",
    "peachpuff": "#ffdab9",
    "peru": "#cd853f",
    "pink": "#ffc0cb",
    "plum": "#dda0dd",
    "powderblue": "#b0e0e6",
    "rebeccapurple": "#663399",
    "rosybrown": "#bc8f8f",
    "royalblue": "#4169e1",
    "saddlebrown": "#8b4513",
    "salmon": "#fa8072",
    "sandybrown": "#f4a460",
    "seagreen": "#2e8b57",
    "seashell": "#fff5ee",
    "sienna": "#a0522d",
    "skyblue": "#87ceeb",
    "slateblue": "#6a5acd",
    "slategray": "#708090",
    "slategrey": "#708090",
    "snow": "#fffafa",
    "springgreen": "#00ff7f",
    "steelblue": "#4682b4",
    "tan": "#d2b48c",
    "thistle": "#d8bfd8",
    "tomato": "#ff6347",
    "turquoise": "#40e0d0",
    "violet": "#ee82ee",
    "wheat": "#f5deb3",
    "whitesmoke": "#f5f5f5",
    "yellowgreen": "#9acd32",
}

_COLOR_PROPERTIES = frozenset(
    {
        "color",
        "background-color",
        "background",
        "border",
        "border-top",
        "border-right",
        "border-bottom",
        "border-left",
        "border-color",
        "border-top-color",
        "border-right-color",
        "border-bottom-color",
        "border-left-color",
        "outline",
        "outline-color",
    }
)
_BORDER_SHORTHAND_PROPS = frozenset(
    {
        "border",
        "border-top",
        "border-right",
        "border-bottom",
        "border-left",
        "outline",
    }
)
_OBSOLETE_FONT_FACE_DESCRIPTORS = frozenset(
    {
        "font-display",
        "size-adjust",
        "ascent-override",
        "descent-override",
        "line-gap-override",
    }
)
_IMAGE_PROPERTIES = frozenset(
    {"background-image", "background", "list-style-image", "list-style"}
)
_UNSUPPORTED_IMAGE_FUNCS_RE = re.compile(
    r"(?<![\w-])(?:image-set|cross-fade|-webkit-image-set|element)\s*\(",
    re.IGNORECASE,
)


def _unescape_css(value: str) -> str:
    def repl(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            cp = int(m.group(1), 16)
            return chr(cp) if 0 < cp <= 0x10FFFF else "\ufffd"
        return m.group(2)

    return _CSS_ESCAPE_RE.sub(repl, value)


@dataclass(frozen=True)
class _CssScan:
    brace_depth: int
    min_brace_depth: int
    paren_depth: int
    bracket_depth: int
    unterminated_comment: bool
    unterminated_string: bool
    unterminated_url: bool
    trailing_tail: str


def _scan_css_structure(text: str) -> _CssScan:
    """Linear, backslash/comment/string-aware CSS structural scan."""
    n = len(text)
    i = 0
    brace = 0
    min_brace = 0
    paren = 0
    bracket = 0
    unterm_comment = False
    unterm_string = False
    unterm_url = False
    tail_buf: list[str] = []

    while i < n:
        ch = text[i]
        # CSS comment
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                unterm_comment = True
                break
            i = end + 2
            continue
        # Quoted string
        if ch in ('"', "'"):
            q = ch
            j = i + 1
            closed = False
            while j < n:
                cj = text[j]
                if cj == "\\":
                    j += 2
                    continue
                if cj == q:
                    closed = True
                    j += 1
                    break
                if cj in ("\n", "\r", "\f"):
                    break
                j += 1
            if not closed:
                unterm_string = True
                break
            tail_buf.append(text[i:j])
            i = j
            continue
        # Escaped character outside string
        if ch == "\\":
            if i + 1 >= n:
                tail_buf.append("\\")
                i += 1
                break
            tail_buf.append(text[i : i + 2])
            i += 2
            continue
        # url(...) token
        if (
            ch in ("u", "U")
            and text[i : i + 4].lower() == "url("
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in ("_", "-")))
        ):
            j = i + 4
            while j < n and text[j] in " \t\r\n\f":
                j += 1
            if j < n and text[j] in ('"', "'"):
                q = text[j]
                j += 1
                q_closed = False
                while j < n:
                    if text[j] == "\\":
                        j += 2
                        continue
                    if text[j] == q:
                        q_closed = True
                        j += 1
                        break
                    if text[j] in ("\n", "\r", "\f"):
                        break
                    j += 1
                if not q_closed:
                    unterm_string = True
                    break
                while j < n and text[j] in " \t\r\n\f":
                    j += 1
                if j >= n or text[j] != ")":
                    unterm_url = True
                    break
                j += 1
            else:
                closed_u = False
                while j < n:
                    if text[j] == "\\":
                        j += 2
                        continue
                    if text[j] == ")":
                        closed_u = True
                        j += 1
                        break
                    if text[j] in ('"', "'", "(", "\n", "\r"):
                        break
                    j += 1
                if not closed_u:
                    unterm_url = True
                    break
            tail_buf.append(text[i:j])
            i = j
            continue

        if ch == "{":
            brace += 1
            tail_buf.clear()
        elif ch == "}":
            brace -= 1
            if brace < min_brace:
                min_brace = brace
            tail_buf.clear()
        elif ch == ";" and paren == 0 and bracket == 0:
            tail_buf.clear()
        elif ch == "(":
            paren += 1
            tail_buf.append(ch)
        elif ch == ")":
            paren -= 1
            tail_buf.append(ch)
        elif ch == "[":
            bracket += 1
            tail_buf.append(ch)
        elif ch == "]":
            bracket -= 1
            tail_buf.append(ch)
        else:
            tail_buf.append(ch)
        i += 1

    return _CssScan(
        brace_depth=brace,
        min_brace_depth=min_brace,
        paren_depth=paren,
        bracket_depth=bracket,
        unterminated_comment=unterm_comment,
        unterminated_string=unterm_string,
        unterminated_url=unterm_url,
        trailing_tail="".join(tail_buf),
    )


def _tail_is_complete_declaration(tail: str) -> bool:
    stripped = tail.strip()
    if not stripped:
        return True
    if stripped.endswith(("\\", ",", "/", "(", "[", "{")):
        return False
    prop, sep, val = stripped.partition(":")
    if not sep:
        return False
    prop = prop.strip()
    val = val.strip()
    if not prop or not val:
        return False
    return bool(_IDENT_RE.fullmatch(prop))


def fix_css_syntax(
    css_text: str, *, allow_charset: bool = True
) -> tuple[str, dict[str, int]]:
    """Repair malformed initial UTF-8 ``@charset`` declarations and provably
    unterminated CSS blocks at EOF (issue #293).

    Refuses unterminated strings, comments, or URLs, stray closing braces,
    unbalanced parens/brackets, non-UTF-8 charset declarations, and truncated
    trailing declarations.
    """
    text = css_text
    counts: dict[str, int] = {}

    if allow_charset:
        m = _INITIAL_CHARSET_RE.match(text)
        if m is not None:
            has_semi = bool(m.group("semi"))
            rest = text[m.end() :]
            # Without a semicolon, only accept when followed by newline or EOF.
            at_boundary = has_semi or rest == "" or rest[0] in ("\n", "\r")
            canonical = '@charset "utf-8";'
            if at_boundary and not text.startswith(canonical):
                text = canonical + rest
                counts["css_charset_normalized"] = 1

    scan = _scan_css_structure(text)
    if (
        not scan.unterminated_comment
        and not scan.unterminated_string
        and not scan.unterminated_url
        and scan.paren_depth == 0
        and scan.bracket_depth == 0
        and scan.min_brace_depth >= 0
        and scan.brace_depth > 0
        and _tail_is_complete_declaration(scan.trailing_tail)
    ):
        suffix = "}" * scan.brace_depth
        sep = "\n" if text and not text.endswith(("\n", "\r", " ", "{")) else ""
        candidate = text + sep + suffix + ("\n" if text.endswith("\n") else "")
        recheck = _scan_css_structure(candidate)
        if (
            recheck.brace_depth == 0
            and recheck.min_brace_depth == 0
            and not recheck.unterminated_comment
            and not recheck.unterminated_string
            and not recheck.unterminated_url
        ):
            text = candidate
            counts["css_unterminated_blocks_closed"] = scan.brace_depth

    return text, counts


def _strip_comments_and_strings(text: str) -> str:
    """Replace CSS comments and quoted strings with spaces for safe token checks."""
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                out.append(" ")
                break
            out.append(" ")
            i = end + 2
        elif text[i] in ('"', "'"):
            q = text[i]
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == q:
                    j += 1
                    break
                j += 1
            out.append(" ")
            i = j
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _split_top_level_decls(block_body: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans of declarations separated by ``;`` at
    paren/bracket/brace depth 0, respecting comments and strings."""
    spans: list[tuple[int, int]] = []
    n = len(block_body)
    i = 0
    start = 0
    paren = 0
    bracket = 0
    brace = 0
    while i < n:
        ch = block_body[i]
        if ch == "/" and i + 1 < n and block_body[i + 1] == "*":
            end = block_body.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n:
                if block_body[i] == "\\":
                    i += 2
                    continue
                if block_body[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket = max(0, bracket - 1)
        elif ch == "{":
            brace += 1
        elif ch == "}":
            brace = max(0, brace - 1)
        elif ch == ";" and paren == 0 and bracket == 0 and brace == 0:
            spans.append((start, i + 1))
            start = i + 1
        i += 1
    if start < n:
        spans.append((start, n))
    return spans


def _css_url_end(text: str, i: int) -> int:
    """The end of the ``url(...)`` token whose body starts at `i`."""
    quote = ""
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ")":
            return i + 1
        i += 1
    return len(text)


_IMPORTANT_RE = re.compile(r"!\s*important\b", re.IGNORECASE)


def _map_css_value_tokens(
    val_text: str, transform: Callable[[str], str]
) -> tuple[str, int]:
    """Apply `transform` to bare word tokens in a CSS declaration value,
    skipping comments, quoted strings, and ``url(...)`` / function names."""
    out: list[str] = []
    n = len(val_text)
    i = 0
    changed = 0
    while i < n:
        ch = val_text[i]
        if ch == "/" and i + 1 < n and val_text[i + 1] == "*":
            end = val_text.find("*/", i + 2)
            j = n if end == -1 else end + 2
            out.append(val_text[i:j])
            i = j
            continue
        if ch in ('"', "'"):
            q = ch
            j = i + 1
            while j < n:
                if val_text[j] == "\\":
                    j += 2
                    continue
                if val_text[j] == q:
                    j += 1
                    break
                j += 1
            out.append(val_text[i:j])
            i = j
            continue
        if ch.isalpha() or ch in ("_", "-"):
            j = i + 1
            while j < n and (val_text[j].isalnum() or val_text[j] in ("_", "-")):
                j += 1
            word = val_text[i:j]
            if word.lower() == "url" and val_text[j : j + 1] == "(":
                j = _css_url_end(val_text, j + 1)
                out.append(val_text[i:j])
                i = j
                continue
            # Skip function names (followed by '(') and CSS hex/dimension units.
            prev_ch = val_text[i - 1] if i > 0 else " "
            next_ch = val_text[j] if j < n else " "
            if next_ch == "(" or prev_ch in ("#", ".", "!", "-") or prev_ch.isdigit():
                out.append(word)
            else:
                rep = transform(word)
                if rep != word:
                    changed += 1
                out.append(rep)
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out), changed


def _normalize_decl_block(body: str, *, is_font_face: bool) -> tuple[str, int]:
    spans = _split_top_level_decls(body)
    out_parts: list[str] = []
    total = 0

    for s, e in spans:
        chunk = body[s:e]
        # Skip nested rule blocks (e.g. inside @media)
        if "{" in chunk or "}" in chunk:
            out_parts.append(chunk)
            continue
        colon = chunk.find(":")
        if colon == -1:
            out_parts.append(chunk)
            continue
        raw_prop = chunk[:colon]
        prop = _strip_comments_and_strings(raw_prop).strip().lower()
        if not prop or not _IDENT_RE.fullmatch(prop):
            out_parts.append(chunk)
            continue
        # Preserve trailing semicolon separately
        has_semi = chunk.endswith(";")
        raw_val = chunk[colon + 1 : -1 if has_semi else len(chunk)]

        if is_font_face and prop in _OBSOLETE_FONT_FACE_DESCRIPTORS:
            total += 1
            continue

        new_val = raw_val
        if prop in _BORDER_SHORTHAND_PROPS and "currentcolor" in new_val.lower():
            # Strip redundant `currentColor` only when a real value remains:
            # `!important` alone is not one (CSS-008).
            stripped_val, n_cc = _map_css_value_tokens(
                new_val, lambda w: "" if w.lower() == "currentcolor" else w
            )
            remaining = _IMPORTANT_RE.sub("", _strip_comments_and_strings(stripped_val))
            if n_cc and remaining.strip():
                # Collapse double space introduced by token removal
                cleaned = re.sub(r"[ \t]{2,}", " ", stripped_val).rstrip(" \t")
                if cleaned.strip():
                    new_val = cleaned
                    total += n_cc

        if prop in _COLOR_PROPERTIES:
            colored, n_col = _map_css_value_tokens(
                new_val, lambda w: _CSS3_TO_HEX.get(w.lower(), w)
            )
            if n_col:
                new_val = colored
                total += n_col

        out_parts.append(raw_prop + ":" + new_val + (";" if has_semi else ""))

    return "".join(out_parts), total


def fix_legacy_epub2_css(
    css_text: str, *, is_inline_attr: bool = False
) -> tuple[str, int]:
    """Normalize provably equivalent legacy EPUB 2 CSS constructs (issue #294).

    - Converts CSS3 double-colon ``::before``/``::after``/``::first-line``/
      ``::first-letter`` pseudo-elements in selectors to CSS 2.1 single-colon.
    - Converts CSS3 named colors outside CSS 2.1's 17-color table to exact hex
      values in color-valued properties.
    - Drops redundant ``currentColor`` from ``border``/``outline`` shorthands
      when width/style tokens remain.
    - Removes unreferenced prefixed ``@namespace`` declarations at top level.
    - Drops obsolete CSS Fonts Level 4 descriptors inside ``@font-face``.
    Leaves vendor extensions, meaningful RTL, cascades, comments, strings, and
    unbalanced stylesheets untouched.
    """
    scan = _scan_css_structure(css_text)
    if (
        scan.unterminated_comment
        or scan.unterminated_string
        or scan.unterminated_url
        or scan.brace_depth != 0
        or scan.min_brace_depth < 0
    ):
        return css_text, 0

    if is_inline_attr:
        new_body, total = _normalize_decl_block(css_text, is_font_face=False)
        return (new_body, total) if total else (css_text, 0)

    text = css_text
    total = 0

    # 1. Remove unreferenced prefixed @namespace statements at depth 0
    ns_re = re.compile(
        r"""^[ \t]*@namespace[ \t]+([A-Za-z_][\w-]*)[ \t]+"""
        r"""(?:url\(\s*(?:"[^"]*"|'[^']*'|[^)"']*)\s*\)|"[^"]*"|'[^']*')[ \t]*;[ \t]*\r?\n?""",
        re.IGNORECASE | re.MULTILINE,
    )
    stripped_all = _strip_comments_and_strings(text)
    ns_edits: list[tuple[int, int]] = []
    for m in ns_re.finditer(text):
        # Verify the @namespace sits at brace depth 0 outside comments/strings
        prefix_scan = _scan_css_structure(text[: m.start()])
        if prefix_scan.brace_depth != 0 or prefix_scan.unterminated_comment:
            continue
        ns_prefix = m.group(1)
        rest = stripped_all[: m.start()] + stripped_all[m.end() :]
        if not re.search(rf"(?<![\w-]){re.escape(ns_prefix)}\|", rest):
            ns_edits.append((m.start(), m.end()))
    for s, e in reversed(ns_edits):
        text = text[:s] + text[e:]
        total += 1

    # 2. Walk top-level and nested blocks cleanly to rewrite selectors and
    # leaf declaration blocks without touching comments or strings.
    def _rewrite_selector_header(header: str) -> str:
        nonlocal total
        res: list[str] = []
        k = 0
        m_len = len(header)
        while k < m_len:
            ch = header[k]
            if ch == "/" and k + 1 < m_len and header[k + 1] == "*":
                end = header.find("*/", k + 2)
                j = m_len if end == -1 else end + 2
                res.append(header[k:j])
                k = j
            elif ch in ('"', "'"):
                q = ch
                j = k + 1
                while j < m_len:
                    if header[j] == "\\":
                        j += 2
                        continue
                    if header[j] == q:
                        j += 1
                        break
                    j += 1
                res.append(header[k:j])
                k = j
            else:
                pm = _CSS2_PSEUDO_RE.match(header, k)
                if pm is not None:
                    res.append(":" + pm.group(1).lower())
                    total += 1
                    k = pm.end()
                else:
                    res.append(ch)
                    k += 1
        return "".join(res)

    def _process_segment(seg: str) -> str:
        nonlocal total
        parts: list[str] = []
        pos = 0
        seg_len = len(seg)
        hdr_start = 0
        while pos < seg_len:
            ch = seg[pos]
            if ch == "/" and pos + 1 < seg_len and seg[pos + 1] == "*":
                end = seg.find("*/", pos + 2)
                pos = seg_len if end == -1 else end + 2
                continue
            if ch in ('"', "'"):
                q = ch
                pos += 1
                while pos < seg_len:
                    if seg[pos] == "\\":
                        pos += 2
                        continue
                    if seg[pos] == q:
                        pos += 1
                        break
                    pos += 1
                continue
            if ch == ";":
                parts.append(seg[hdr_start : pos + 1])
                pos += 1
                hdr_start = pos
                continue
            if ch == "{":
                header = seg[hdr_start:pos]
                # Find matching closing brace
                depth = 1
                j = pos + 1
                has_nested_block = False
                while j < seg_len and depth > 0:
                    cj = seg[j]
                    if cj == "/" and j + 1 < seg_len and seg[j + 1] == "*":
                        end = seg.find("*/", j + 2)
                        j = seg_len if end == -1 else end + 2
                        continue
                    if cj in ('"', "'"):
                        q = cj
                        j += 1
                        while j < seg_len:
                            if seg[j] == "\\":
                                j += 2
                                continue
                            if seg[j] == q:
                                j += 1
                                break
                            j += 1
                        continue
                    if cj == "{":
                        depth += 1
                        has_nested_block = True
                    elif cj == "}":
                        depth -= 1
                    j += 1
                inner = seg[pos + 1 : j - 1]
                clean_hdr = _strip_comments_and_strings(header).strip().lower()
                is_font_face = clean_hdr == "@font-face"
                if has_nested_block:
                    parts.append(header + "{" + _process_segment(inner) + "}")
                else:
                    new_hdr = (
                        header
                        if clean_hdr.startswith("@")
                        else _rewrite_selector_header(header)
                    )
                    new_inner, n_decls = _normalize_decl_block(
                        inner, is_font_face=is_font_face
                    )
                    total += n_decls
                    parts.append(new_hdr + "{" + new_inner + "}")
                pos = j
                hdr_start = j
                continue
            pos += 1
        if hdr_start < seg_len:
            parts.append(seg[hdr_start:])
        return "".join(parts)

    result = _process_segment(text)
    return (result, total) if total else (css_text, 0)


def _find_css_url_spans(val: str) -> list[tuple[int, int, str, str]]:
    """Return ``(start, end, quote, raw_url)`` for each ``url(...)`` token in
    `val`, skipping comments and outer quoted strings."""
    found: list[tuple[int, int, str, str]] = []
    n = len(val)
    i = 0
    while i < n:
        ch = val[i]
        if ch == "/" and i + 1 < n and val[i + 1] == "*":
            end = val.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n:
                if val[i] == "\\":
                    i += 2
                    continue
                if val[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if (
            ch in ("u", "U")
            and val[i : i + 4].lower() == "url("
            and (i == 0 or not (val[i - 1].isalnum() or val[i - 1] in ("_", "-")))
        ):
            j = i + 4
            while j < n and val[j] in " \t\r\n\f":
                j += 1
            if j < n and val[j] in ('"', "'"):
                q = val[j]
                u_start = j + 1
                j = u_start
                closed = False
                while j < n:
                    if val[j] == "\\":
                        j += 2
                        continue
                    if val[j] == q:
                        closed = True
                        break
                    j += 1
                if not closed:
                    break
                raw_u = val[u_start:j]
                j += 1
                while j < n and val[j] in " \t\r\n\f":
                    j += 1
                if j < n and val[j] == ")":
                    found.append((i, j + 1, q, raw_u))
                    i = j + 1
                    continue
            else:
                u_start = j
                closed = False
                while j < n:
                    if val[j] == "\\":
                        j += 2
                        continue
                    if val[j] == ")":
                        closed = True
                        break
                    if val[j] in ('"', "'", "("):
                        break
                    j += 1
                if closed:
                    raw_u = val[u_start:j].strip()
                    found.append((i, j + 1, "", raw_u))
                    i = j + 1
                    continue
        i += 1
    return found


def _repair_image_decls(
    body: str,
    css_dir: str,
    present: frozenset[str],
    unique_images: Mapping[str, str],
    resolve_href: Callable[[str, str], str | None],
) -> tuple[str, dict[str, int]]:
    spans = _split_top_level_decls(body)
    out_parts: list[str] = []
    counts: dict[str, int] = {}

    for s, e in spans:
        chunk = body[s:e]
        if "{" in chunk or "}" in chunk:
            out_parts.append(chunk)
            continue
        colon = chunk.find(":")
        if colon == -1:
            out_parts.append(chunk)
            continue
        raw_prop = chunk[:colon]
        prop = _strip_comments_and_strings(raw_prop).strip().lower()
        if prop not in _IMAGE_PROPERTIES:
            out_parts.append(chunk)
            continue
        has_semi = chunk.endswith(";")
        raw_val = chunk[colon + 1 : -1 if has_semi else len(chunk)]
        if _UNSUPPORTED_IMAGE_FUNCS_RE.search(_strip_comments_and_strings(raw_val)):
            out_parts.append(chunk)
            continue
        url_spans = _find_css_url_spans(raw_val)
        if not url_spans:
            out_parts.append(chunk)
            continue

        edits: list[tuple[int, int, str]] = []
        for u_start, u_end, quote, raw_url in url_spans:
            cooked = _unescape_css(raw_url).strip()
            if (
                not cooked
                or cooked.startswith(("#", "//"))
                or _URL_SCHEME_RE.match(cooked)
                or "#" in cooked
                or "?" in cooked
            ):
                continue
            resolved = resolve_href(css_dir, cooked)
            if resolved is None or resolved in present:
                continue
            # 1. Try unambiguous archive recovery by unique image basename
            base = posixpath.basename(resolved).casefold()
            target = unique_images.get(base)
            if target is not None:
                rel = posixpath.relpath(target, css_dir) if css_dir else target
                q = quote or '"'
                escaped_rel = rel.replace("\\", "\\\\").replace(q, "\\" + q)
                edits.append((u_start, u_end, f"url({q}{escaped_rel}{q})"))
                counts["css_image_refs_recovered"] = (
                    counts.get("css_image_refs_recovered", 0) + 1
                )
            else:
                # 2. Replace dead image url() with `none`, preserving layers,
                # background color/position/repeat/size, and list-style fallback.
                edits.append((u_start, u_end, "none"))
                counts["css_missing_images_fixed"] = (
                    counts.get("css_missing_images_fixed", 0) + 1
                )

        if not edits:
            out_parts.append(chunk)
            continue
        new_val = raw_val
        for us, ue, rep in reversed(edits):
            new_val = new_val[:us] + rep + new_val[ue:]
        out_parts.append(raw_prop + ":" + new_val + (";" if has_semi else ""))

    return "".join(out_parts), counts


def fix_missing_css_images(
    css_text: str,
    css_dir: str,
    present: frozenset[str],
    unique_images: Mapping[str, str],
    resolve_href: Callable[[str, str], str | None],
    *,
    is_inline_attr: bool = False,
) -> tuple[str, dict[str, int]]:
    """Recover or replace confirmed missing local image references in
    ``background``, ``background-image``, ``list-style``, and
    ``list-style-image`` without collapsing multi-layer declarations (issue #295).

    Never touches ``mask``, ``filter``, ``cursor``, ``content``, remote URLs,
    live undeclared assets, or unsupported nested image functions.
    """
    if "url(" not in css_text.lower():
        return css_text, {}
    if is_inline_attr:
        return _repair_image_decls(
            css_text, css_dir, present, unique_images, resolve_href
        )
    scan = _scan_css_structure(css_text)
    if (
        scan.unterminated_comment
        or scan.unterminated_string
        or scan.unterminated_url
        or scan.brace_depth != 0
        or scan.min_brace_depth < 0
    ):
        return css_text, {}

    total_counts: dict[str, int] = {}

    def _walk(seg: str) -> str:
        parts: list[str] = []
        pos = 0
        seg_len = len(seg)
        hdr_start = 0
        while pos < seg_len:
            ch = seg[pos]
            if ch == "/" and pos + 1 < seg_len and seg[pos + 1] == "*":
                end = seg.find("*/", pos + 2)
                pos = seg_len if end == -1 else end + 2
                continue
            if ch in ('"', "'"):
                q = ch
                pos += 1
                while pos < seg_len:
                    if seg[pos] == "\\":
                        pos += 2
                        continue
                    if seg[pos] == q:
                        pos += 1
                        break
                    pos += 1
                continue
            if ch == "{":
                header = seg[hdr_start:pos]
                depth = 1
                j = pos + 1
                has_nested = False
                while j < seg_len and depth > 0:
                    cj = seg[j]
                    if cj == "/" and j + 1 < seg_len and seg[j + 1] == "*":
                        end = seg.find("*/", j + 2)
                        j = seg_len if end == -1 else end + 2
                        continue
                    if cj in ('"', "'"):
                        q = cj
                        j += 1
                        while j < seg_len:
                            if seg[j] == "\\":
                                j += 2
                                continue
                            if seg[j] == q:
                                j += 1
                                break
                            j += 1
                        continue
                    if cj == "{":
                        depth += 1
                        has_nested = True
                    elif cj == "}":
                        depth -= 1
                    j += 1
                inner = seg[pos + 1 : j - 1]
                clean_hdr = _strip_comments_and_strings(header).strip().lower()
                if has_nested:
                    parts.append(header + "{" + _walk(inner) + "}")
                elif clean_hdr.startswith("@font-face"):
                    parts.append(header + "{" + inner + "}")
                else:
                    new_inner, sub = _repair_image_decls(
                        inner, css_dir, present, unique_images, resolve_href
                    )
                    for k, v in sub.items():
                        total_counts[k] = total_counts.get(k, 0) + v
                    parts.append(header + "{" + new_inner + "}")
                pos = j
                hdr_start = j
                continue
            pos += 1
        if hdr_start < seg_len:
            parts.append(seg[hdr_start:])
        return "".join(parts)

    result = _walk(css_text)
    return (result, total_counts) if total_counts else (css_text, {})


def collect_unique_archive_images(names: list[str]) -> dict[str, str]:
    """Map lowercased image basenames to their unique normalized archive path."""
    image_exts = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"})
    by_base: dict[str, list[str]] = {}
    for raw in names:
        if raw.endswith("/") or raw.upper().startswith("META-INF/"):
            continue
        norm = _norm_path(raw)
        if posixpath.splitext(norm)[1].lower() in image_exts:
            by_base.setdefault(posixpath.basename(norm).casefold(), []).append(norm)
    return {base: paths[0] for base, paths in by_base.items() if len(set(paths)) == 1}
