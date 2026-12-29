"""Deterministic repair transforms for (X)HTML/XML text.

Every transform is a pure function `str -> (str, int)` returning the rewritten text
and how many fixes it made. The five the core pipeline runs (HTML_TRANSFORMS /
XML_TRANSFORMS) change document semantics not at all: they only make
already-intended markup well-formed (self-close void elements, turn undeclared named
entities into numeric character references, escape stray ampersands, strip junk before
the XML prolog, drop a duplicated root xmlns). The same module also hosts the opt-in
repairs: structural ones that alter markup or fabricate minimal content
(--fix-empty-body, --unwrap-illegal-tags, ...) and the lossy strips this package
ships (--strip-broken-tags), all fenced behind explicit CLI flags and the
epubcheck acceptance bars. See spec.md.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from functools import wraps
from html import unescape
from html.entities import html5, name2codepoint
from xml.sax.saxutils import escape as _xml_escape

Transform = Callable[[str], tuple[str, int]]

VOID = "area|base|br|col|embed|hr|img|input|link|meta|param|source|track|wbr"
XML_PREDEFINED = {"amp", "lt", "gt", "quot", "apos"}

# Match an open void-element tag. The lookahead after the name is essential: without
# it `<col` matches inside `<colgroup>` and we self-close a non-void element, orphaning
# its end-tag (the bug that introduced fatals on real books). A plain `\b` is not
# enough either: `-`, `:`, and `.` are valid XML name characters but not \w, so `\b`
# still matched `<col` inside a custom `<col-group>`. Attributes are matched
# quote-aware so a `>` inside an attribute value does not end the tag early. Group 3
# captures an existing trailing slash, including invalid whitespace after it.
_VOID_RE = re.compile(
    rf"""<({VOID})(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/\s*)?>""",
    re.IGNORECASE | re.DOTALL,
)
_VOID_END_RE = re.compile(rf"""</(?:{VOID})\s*>""", re.IGNORECASE)
_NAMED_ENTITY_RE = re.compile(r"&([a-zA-Z][a-zA-Z0-9]*);")
_BARE_AMP_RE = re.compile(r"&(?![a-zA-Z][a-zA-Z0-9]*;|#[0-9]+;|#[xX][0-9a-fA-F]+;)")
# A start tag (quote-aware) and an attribute within it, for invalid-attribute stripping.
_START_TAG_RE = re.compile(r"""<[a-zA-Z][\w:.-]*(?:"[^"]*"|'[^']*'|[^>])*+>""")
# The unquoted-value branch stops at whitespace or the end of the tag, and the `/?>`
# lookahead is what keeps it off the tag's own self-closing slash: a plain `[^\s>]+`
# swallowed it, so dropping the attribute in `<img 31=x/>` left `<img>` and turned a
# well-formed tag into an unclosed one. A `/` mid-value (a URL) is still consumed,
# because only a `/` immediately before `>` can be the tag's.
_ATTR_RE = re.compile(
    r"""(\s+)([^\s=/>]+)(\s*=\s*)("[^"]*"|'[^']*'|[^\s>]*?(?=\s|/?>))"""
)
_XMLNS_DECL_RE = re.compile(r"xmlns:([A-Za-z_][\w.-]*)\s*=")
_HTML_ROOT_RE = re.compile(r"<html(?=[\s/>])", re.IGNORECASE)
_EPUB_PREFIX_ATTR_RE = re.compile(
    r"""(?:\bepub:)?prefix\s*=\s*(?:"([^"]*)"|'([^']*)')"""
)
_EPUB_PREFIX_VAL_RE = re.compile(r"(?:^|\s)([A-Za-z_][\w.-]*)\s*:\s*\S+")

# CDATA sections and comments hold literal text: a bare `&`, an entity name, or a
# `<br>` inside them is already legal XML, and rewriting it would change the content
# (e.g. `&` in CDATA-wrapped CSS/JS renders as `&`; escaped, it renders as `&amp;`).
# Splitting on this regex yields alternating outside/protected segments, so the
# markup transforms run only on the even (outside) indices.
#
# The first alternative is Calibre's inline-CSS wrapper idiom
# `/*<![CDATA[*/ ... /*]]>*/`: the bare CDATA alternative ends at the first `]]>`
# (inside the closing `/*]]>`), leaving the trailing `*/` as an outside segment,
# where strip_prolog_junk amputated it as "stray bytes before the first `<"` (a
# phantom fix that truncated the CSS comment and manufactured one CSS-008
# "Premature end of file" per wrapped file; the 2026-10-24 whole-library dry run
# gate-rejected 111 books on exactly this). The wrapper is protected as one unit.
_PROTECTED_RE = re.compile(
    r"(/\*<!\[CDATA\[\*/.*?/\*\]\]>\*/|<!\[CDATA\[.*?\]\]>|<!--.*?-->)",
    re.DOTALL,
)


_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_VISIBLE_TAG_RE = re.compile(r"<[^>]+>")
_VISIBLE_WS_RE = re.compile(r"\s+")
_BODY_SPAN_RE = re.compile(r"<body\b[^>]*>(.*)</body>", re.IGNORECASE | re.DOTALL)
_IMAGE_TAG_RE = re.compile(r"<(?:img|image)\b", re.IGNORECASE)


def collapse_fragment_text(markup: str) -> str:
    """Strip tags with word boundaries and collapse decoded whitespace."""
    return _VISIBLE_WS_RE.sub(" ", unescape(_VISIBLE_TAG_RE.sub(" ", markup))).strip()


def without_script_or_style(markup: str) -> str:
    return _SCRIPT_STYLE_RE.sub(" ", markup)


def visible_text(markup: str) -> str:
    return collapse_fragment_text(without_script_or_style(markup))


def body_visible_text(markup: str) -> str:
    body = _BODY_SPAN_RE.search(markup)
    return visible_text(body[1] if body else markup)


def has_image_element(markup: str) -> bool:
    return bool(_IMAGE_TAG_RE.search(markup))


def _mask_protected(s: str) -> str:
    """Hide comments and CDATA for a scan whose offsets index the source."""
    return _PROTECTED_RE.sub(lambda match: " " * len(match[0]), s) if "<!" in s else s


def outside_protected_map(s: str, fn: Transform) -> tuple[str, int]:
    """Run a transform over every span that is not a CDATA section or comment.

    The decorator form (`_outside_protected`) only fits single-argument
    transforms; the context-carrying repairs (book-level file/id sets) call
    this directly with a partially-applied transform.
    """
    if "<!" not in s:  # fast path: nothing to protect
        return fn(s)
    parts = _PROTECTED_RE.split(s)
    total = 0
    for i in range(0, len(parts), 2):
        parts[i], n = fn(parts[i])
        total += n
    return "".join(parts), total


def raw_text_element(names: str) -> str:
    """The pattern source for one whole element among `names` (alternatives),
    for text that XHTML readers hand to another language. A close tag inside
    the element's own CDATA or comment does not end it, and a self-closing
    tag has no content to protect."""
    return (
        rf"<(?P<raw>(?:[\w.-]+:)?(?:{names}))(?=[\s>])"
        r"(?:\"[^\"]*\"|'[^']*'|[^>\"'])*+(?<!/)>"
        r"(?P<raw_body>(?:[^<]++|(?!</(?P=raw)\s*>)"
        r"(?><!\[CDATA\[.*?\]\]>|<!--.*?-->|<))*+)"
        r"</(?P=raw)\s*>"
    )


_RAW_TEXT_RE = re.compile(
    _PROTECTED_RE.pattern + "|" + raw_text_element("script|style"),
    re.IGNORECASE | re.DOTALL,
)


def outside_raw_text_map(s: str, fn: Transform) -> tuple[str, int]:
    """`outside_protected_map` that also leaves script and style contents
    alone. The elements' own start tags are still handed to `fn`."""
    out: list[str] = []
    total = cursor = 0
    for m in _RAW_TEXT_RE.finditer(s):
        start, end = m.span("raw_body") if m["raw"] else m.span()
        fixed, n = fn(s[cursor:start])
        out += (fixed, s[start:end])
        total += n
        cursor = end
    fixed, n = fn(s[cursor:])
    out.append(fixed)
    return "".join(out), total + n


def _attr_escape(value: str, quote: str) -> str:
    """XML-attribute-escape the decoded `value` for an attribute quoted with
    `quote`.

    A decoded uid value's spellings are legal as element text and illegal
    inside an attribute: a raw `"` or `<`, a bare `&`. Encoding the VALUE
    once for the destination quote (issue #222) makes the sync a fixed
    point: the re-read attribute decodes back to the value, so a second pass
    compares equal and writes nothing. The caller decodes the uid's
    serialized spelling first; escaping the serialized text would
    double-encode (`&amp;` becoming `&amp;amp;`).
    """
    escaped = value.replace("&", "&amp;").replace("<", "&lt;")
    if quote == "'":
        return escaped.replace("'", "&apos;")
    return escaped.replace('"', "&quot;")


def _outside_protected(fn: Callable) -> Callable:
    """Wrap a transform so it never touches CDATA sections or comments.

    Extra args and keyword arguments are forwarded, so context-carrying
    transforms (unwrap_illegal_tags takes a protected_tags set) can be
    decorated too.
    """

    @wraps(fn)
    def wrapped(s: str, *args, **kwargs):
        return outside_protected_map(s, lambda part: fn(part, *args, **kwargs))

    return wrapped


@_outside_protected
def self_close_void(s: str) -> tuple[str, int]:
    """Self-close void elements that were left open (`<br>` -> `<br/>`).

    Normalize a slash followed by whitespace and `>` to a single `/>`.
    Already-self-closed tags are returned unchanged and not counted, so the fix is
    idempotent and reports only real changes.
    """
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        if m.group(0).endswith("/>"):
            return m.group(0)
        count += 1
        return f"<{m.group(1)}{m.group(2)}/>"

    s = _VOID_RE.sub(repl, s)

    # Strip any remaining end tags for void elements (e.g. </br>) which would
    # otherwise cause fatal XML parse errors since we self-closed their start tags.
    s, end_count = _VOID_END_RE.subn("", s)
    count += end_count

    return s, count


def strip_invalid_attributes(s: str) -> tuple[str, int]:
    """Remove attributes that make the XML unparseable: a name starting with a digit
    (e.g. a mangled `31=""`), or a namespaced name whose prefix is not declared anywhere
    in the document (e.g. Office VML `v:shapes` with no `xmlns:v`).

    A well-formed document has no such attributes by definition, so this is a no-op on
    good files and only touches already-malformed ones. The fix is surgical: only the
    offending attribute is dropped, everything else is preserved byte-for-byte.
    """
    # The declared-prefix set is computed over the whole document (over-collecting
    # from comments only makes the fix more conservative), but tags are rewritten
    # only outside CDATA/comment spans.
    declared = set(_XMLNS_DECL_RE.findall(s)) | {"xml", "xmlns"}
    for m in _EPUB_PREFIX_ATTR_RE.finditer(s):
        val = m.group(1) or m.group(2) or ""
        declared.update(_EPUB_PREFIX_VAL_RE.findall(val))
    count = 0

    def fix_tag(tag: re.Match) -> str:
        def drop(attr: re.Match) -> str:
            nonlocal count
            name = attr.group(2)
            prefix = name.split(":", 1)[0] if ":" in name else None
            if name[0].isdigit() or (prefix is not None and prefix not in declared):
                count += 1
                return ""
            return attr.group(0)

        return _ATTR_RE.sub(drop, tag.group(0))

    parts = _PROTECTED_RE.split(s)
    for i in range(0, len(parts), 2):
        parts[i] = _START_TAG_RE.sub(fix_tag, parts[i])
    return "".join(parts), count


def _entity_refs(name: str) -> str | None:
    """Numeric character reference(s) for an HTML entity name, or None if unknown.

    Most entities are one codepoint; the handful that expand to several (`&fjlig;`,
    `&NotEqualTilde;`, ...) become one numeric reference per codepoint, which renders
    identically.
    """
    if name in name2codepoint:
        return f"&#{name2codepoint[name]};"
    ch = html5.get(name + ";") or html5.get(name)
    if not ch:
        return None
    return "".join(f"&#{ord(c)};" for c in ch)


def _has_internal_subset(text: str) -> bool:
    """True when the document's DOCTYPE carries a bracketed internal subset.

    A subset can declare a name the entity tables treat as unknown, or
    redefine one they treat as known, so every entity rewrite skips such
    documents wholesale; a genuine undeclared entity inside an internal-subset
    document is left for manual repair (issue #221). The walk is quote-aware:
    the naive `[^>\\[]*\\[` scan this replaces stopped at the `>` inside a
    quoted system literal before a real subset (defeating the skip) and saw a
    `[` inside a quoted literal as a subset opener (false-skipping a
    subset-free document). Only the subset's PRESENCE is in question, so the
    first unquoted `[` after `<!DOCTYPE` answers it; the closing `>` (or a
    `<` that starts the next tag) answers "no" without walking the whole
    document."""
    masked = _mask_protected(text)
    for token in _CONTENT_MARKUP_RE.finditer(masked):
        # The prolog scanner consumes processing instructions as opaque markup.
        if token[0].upper() == "<!DOCTYPE":
            break
        if token["name"]:
            return False
    else:
        return False
    quote: str | None = None
    for ch in masked[token.end() :]:
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch == '"' or ch == "'":
            quote = ch
        elif ch == "[":
            return True
        elif ch == ">" or ch == "<":
            return False
    return False


def fix_named_entities(s: str) -> tuple[str, int]:
    """Replace undeclared HTML named entities with numeric refs (`&nbsp;` -> `&#160;`).

    XML only predefines five entity names; everything else (`&nbsp;`, `&deg;`,
    `&eacute;`, ...) is a fatal "entity not declared" unless turned into a numeric
    reference, which every XML parser understands. Documents with a DOCTYPE
    internal subset are skipped wholesale: the subset can declare or redefine
    any name, so a table-driven rewrite would replace DTD-supplied text with
    the table's meaning (issue #221: a redefined `&copy;` became the copyright
    sign instead of the DTD's own expansion).
    """
    if _has_internal_subset(s):
        return s, 0
    return outside_protected_map(s, _fix_named_entities_part)


def _fix_named_entities_part(s: str) -> tuple[str, int]:
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        name = m.group(1)
        if name in XML_PREDEFINED:
            return m.group(0)
        refs = _entity_refs(name)
        if refs is None:
            return m.group(0)
        count += 1
        return refs

    return _NAMED_ENTITY_RE.sub(repl, s), count


@_outside_protected
def _escape_unknown_part(s: str) -> tuple[str, int]:
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        name = m.group(1)
        if name in XML_PREDEFINED or _entity_refs(name) is not None:
            return m.group(0)
        count += 1
        return "&amp;" + m.group(0)[1:]

    return _NAMED_ENTITY_RE.sub(repl, s), count


def escape_unknown_entities(s: str) -> tuple[str, int]:
    """Escape entity references whose name is unknown (`&foo;` -> `&amp;foo;`).

    An undeclared entity outside the HTML5 table stays a fatal "entity not declared";
    escaping it renders exactly as browsers already render an unknown entity (the
    literal text `&foo;`). Conditionally semantics-preserving: identical rendering
    EXCEPT against a document whose DOCTYPE internal subset declares the entity, so
    any document carrying an internal subset is skipped wholesale. Opt-in
    (--escape-unknown-entities), never a core transform.
    """
    if _has_internal_subset(s):
        return s, 0
    return _escape_unknown_part(s)


# An <img> start tag, quote-aware like _VOID_RE; group 1 is the attribute block and
# group 2 an existing self-closing slash, so the tag is rebuilt without reordering.
_IMG_TAG_RE = re.compile(
    r"""<img(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/?)>""",
    re.IGNORECASE | re.DOTALL,
)
# Whitespace before `alt` keeps data-alt/xml:alt-style names from matching; a quoted
# value containing ` alt=` can false-positive, which only makes the fix skip that tag.
_ALT_PRESENT_RE = re.compile(r"""(?:^|\s)alt\s*=""", re.IGNORECASE)


@_outside_protected
def add_img_alt(s: str) -> tuple[str, int]:
    """Add `alt=""` to an <img> that has no alt attribute (the RSC-005 "missing
    required attribute" error).

    Rendering is unchanged (empty alt draws nothing), but this is the one transform
    that ADDS markup the author never wrote, and `alt=""` asserts "decorative" to a
    screen reader where a missing alt did not. Hence opt-in (--add-img-alt), never a
    core transform. Idempotent: a tag that already carries alt is left untouched.
    """
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        attrs, slash = m.group(1), m.group(2)
        if _ALT_PRESENT_RE.search(attrs):
            return m.group(0)
        count += 1
        return f'<img{attrs} alt=""{slash}>'

    return _IMG_TAG_RE.sub(repl, s), count


def escape_bare_amp(s: str) -> tuple[str, int]:
    """Escape a `&` that does not begin a valid entity/character reference.

    Documents with a DOCTYPE internal subset are skipped wholesale: the
    subset can declare entities whose names the bare-amp matcher reads as
    bare (`_` and other non-alphanumeric names), and escaping one would
    rewrite DTD-supplied text (issue #221).
    """
    if _has_internal_subset(s):
        return s, 0
    return outside_protected_map(s, lambda part: _BARE_AMP_RE.subn("&amp;", part))


def _first_prolog_markup_index(s: str) -> int | None:
    """The character index where the document's prolog ends, or None when
    there is no markup at all.

    The first `<` bounds the prolog whatever it opens: plain markup ends the
    search, and a comment or CDATA section opener ends it too, because an
    opener necessarily precedes any `<` inside its body and a document may
    legally open with a comment. The body itself never anchors the scan, and
    the opener's index keeps the comment out of the junk that gets stripped.
    """
    i = s.find("<")
    return None if i == -1 else i


def strip_prolog_junk(s: str) -> tuple[str, int]:
    """Remove a BOM or stray bytes before the first `<` ("content not allowed in prolog").

    The scan is document-scoped: prolog is only ever the bytes before the
    document's first markup token, where a leading comment or CDATA section
    counts as a token and is never junk. An earlier version ran that rule on
    every outside-protected segment, so the text between a mid-document
    comment and the next tag was amputated as "prolog" (issue #58), a loss
    the gate accepted whenever another document's repair let epubcheck pass
    the book.

    Leading whitespace is junk only when an XML declaration follows it (a declaration
    must be the very first thing in the document). Before a DOCTYPE or the root element
    it is legal prolog whitespace and is left alone: counting it as a fix marked the
    document changed, which forced repair_epub's decode("utf-8", "replace") round-trip
    on a file that had nothing wrong with it.
    """
    i = _first_prolog_markup_index(s)
    if i is None or i == 0:
        return s, 0
    removed = s[:i]
    if not removed.strip(" \t\r\n") and not s[i:].startswith("<?xml"):
        return s, 0
    return s[i:], 1


def drop_duplicate_xmlns(s: str) -> tuple[str, int]:
    """Keep the root HTML element's first default namespace declaration."""
    root = _START_TAG_RE.search(_mask_protected(s))
    if root is None or not _HTML_ROOT_RE.match(root[0]):
        return s, 0
    tag = s[root.start() : root.end()]
    declarations = [
        (start, end)
        for name, quote, _, start, end, _, _ in walk_attrs(tag, 1)
        if quote and name == "xmlns"
    ]
    for start, end in reversed(declarations[1:]):
        tag = tag[:start].rstrip() + tag[end:]
    count = max(0, len(declarations) - 1)
    return (s[: root.start()] + tag + s[root.end() :], count) if count else (s, 0)


# The playOrder contract epubcheck enforces (the RSC-005 playOrder findings):
# elements whose <content src> point at the SAME target share one value,
# distinct targets carry distinct values, and the value set is one contiguous
# run (any base; the oracle never demands it start at 1) across navPoint +
# navTarget + pageTarget elements together.
_PLAYORDER_EL_RE = re.compile(
    r"<(?:[\w.-]+:)?(?:navPoint|navTarget|pageTarget)(?=[\s/>])[^>]*>", re.IGNORECASE
)
_PLAYORDER_ATTR_RE = re.compile(
    r"\s+playOrder\s*=\s*(\"[^\"]*\"|'[^']*')", re.IGNORECASE
)
_CONTENT_SRC_RE = re.compile(
    r"<(?:[\w.-]+:)?content(?=[\s/>])[^>]*?\ssrc\s*=\s*(\"[^\"]*\"|'[^']*')",
    re.IGNORECASE,
)


def fix_ncx_playorder(s: str, *, force: bool = False) -> tuple[str, int]:
    """Re-sequence `playOrder` values so the NCX satisfies epubcheck's playOrder
    contract, and touch nothing when it already does.

    `force` (v0.64.0, the shell repair's coordination) skips the
    satisfied-contract early return and re-sequences to 1..K
    unconditionally. The prune-dead-spine flag needs it: epubcheck 5.3
    flagged "the first playOrder value is not 1" on the surviving 448..461
    run of a shell NCX whose dead navPoints had just been pruned -- the
    base-free clause reads that run satisfied, but on the post-prune shape
    the oracle demands the 1-base (the v0.62.0 minimal matrix missed this
    shape; the contract is base-free only where the oracle says so).

    Contract-gated (the 2026-10-24 whole-library surgery): the previous form
    renumbered every `<navPoint>` to document-order 1..N unconditionally, which
    rewrote VALID TOCs into violations -- navPoints whose `<content src>` share
    a target must share one playOrder (splitting them is a finding), pageTarget/
    navTarget elements participate in the same sequence (ignoring them leaves
    gaps), and the gate rejected 211 of the 579 books it fired on, against 17
    real fixes. The resequencing here assigns each distinct target one value in
    first-appearance order and rewrites only the attributes whose value changes.

    Anchored to start tags of the three playOrder-bearing elements: the word
    `playOrder` inside a nav label's text is content, not markup, and is never
    touched. A navPoint with no playOrder attribute is not part of the sequence
    (adding attributes is not this repair), and an element whose `<content src>`
    cannot be located is treated as its own target. Known limit: the tag match
    ends at the first `>`, so a `>` inside a quoted attribute value before the
    playOrder attribute hides the element (the same single-class shape every
    tag matcher here documents).
    """
    elements: list[dict] = []  # (start, end, raw_value, target, order)
    current: dict | None = None
    markup = _mask_protected(s)
    for m in _PLAYORDER_EL_RE.finditer(markup):
        tag = s[m.start() : m.end()]
        attr = _PLAYORDER_ATTR_RE.search(tag)
        if attr is None:
            continue
        if current is not None:
            elements.append(current)
        current = {
            "start": m.start(),
            "end": m.end(),
            "tag": tag,
            "raw": attr.group(1),
            "value": attr.group(1).strip("\"'"),
            "target": None,
        }
    if current is not None:
        elements.append(current)
    if not elements:
        return s, 0

    # Assign each element the src of the first <content> following its own start
    # tag and before the next playOrder-bearing element starts (flat and
    # parent-content-first nesting both assign correctly; children-content-first
    # nesting is the documented limit).
    for i, el in enumerate(elements):
        next_start = elements[i + 1]["start"] if i + 1 < len(elements) else len(s)
        m = _CONTENT_SRC_RE.search(markup, el["end"], next_start)
        if m is not None:
            el["target"] = m.group(1).strip("\"'")

    def key_of(el: dict) -> str:
        # An element whose content src cannot be located is its own target
        # (keyed by position so two such elements never merge).
        return el["target"] if el["target"] is not None else f"\0{el['start']}"

    groups: dict[str, list[dict]] = {}
    for el in elements:
        groups.setdefault(key_of(el), []).append(el)

    # Contract check: every target group carries exactly one integer value,
    # groups never share a value, and the value set is one contiguous run.
    # The run's BASE is free (v0.62.0 tightening): the 2026-11-03 observatory
    # run measured 107 whole-library firings that renumbered 0-based runs to
    # 1-based for zero measured change -- epubcheck 5.3 polices sharing,
    # distinctness, and gaps (the 2026-10-24 chronomancy evidence), never the
    # base (Age of Innocence 0..43 validates clean).
    used: set[int] = set()
    contract_ok = True
    for members in groups.values():
        vals: set[int] = set()
        for el in members:
            try:
                vals.add(int(el["value"]))
            except ValueError:
                contract_ok = False
                break
        if not contract_ok or len(vals) != 1 or vals & used:
            contract_ok = False
            break
        used |= vals
    if not force and contract_ok and used and len(used) == len(groups):
        lo = min(used)
        if used == set(range(lo, lo + len(used))):
            return s, 0

    # Violating: re-sequence by first appearance of each target.
    assigned: dict[str, int] = {}
    out = []
    last = 0
    count = 0
    for el in elements:
        key = key_of(el)
        if key not in assigned:
            assigned[key] = len(assigned) + 1
        new = str(assigned[key])
        if el["value"] != new:
            count += 1
            attr = _PLAYORDER_ATTR_RE.search(el["tag"])
            new_tag = (
                el["tag"][: attr.start()]
                + f' playOrder="{new}"'
                + el["tag"][attr.end() :]
            )
            out.append(s[last : el["start"]])
            out.append(new_tag)
            last = el["end"]
    out.append(s[last:])
    return "".join(out), count


_ANY_TAG_RE = re.compile(r"""<(/?)([a-zA-Z][\w:.-]*)(?:"[^"]*"|'[^']*'|[^>"'])*+>""")
_UNWRAPPED_BLOCKS = frozenset({"div", "p", "blockquote"})


class _OpenElement:
    """One element on the unwrap walk's stack, and what bounds its content."""

    __slots__ = ("name", "tag", "first", "last", "leading_text", "end", "balanced")

    def __init__(self, name: str, tag: re.Match[str]):
        self.name = name
        self.tag = tag
        # The first and last child as (name, start tag), seen through any span
        # that is itself unwrapped.
        self.first: tuple[str, re.Match[str]] | None = None
        self.last: tuple[str, re.Match[str]] | None = None
        self.leading_text = False
        self.end = tag.end()  # where the content seen so far stops
        self.balanced = True

    def add(self, first, last) -> None:
        self.first = self.first or first
        self.last = last


def unwrap_block_in_inline(s: str) -> tuple[str, int]:
    """Unwrap a <span> whose content starts and ends with the same kind of block
    (`<span><div>...</div></span>` -> the div alone).

    Opt-in (--unwrap-block-in-inline): it restructures nesting, not just
    well-formedness tokens, so it is never part of the core pass. Text, comments
    and every inner tag are preserved. The span's id moves to its first block,
    and a span whose id has nowhere to go is left alone.

    The tags are paired by a stack walk, so each start tag goes with its own end
    tag at any nesting depth (issue #286: a lazy match took an inner `</span>`
    and left the document unparseable). An element with a crossed or missing
    end tag is never unwrapped.
    """
    view = _mask_protected(s)
    stack: list[_OpenElement] = []
    open_names: Counter[str] = Counter()  # keeps a stray end tag O(1)
    cuts: list[tuple[int, int, str]] = []
    taken: set[int] = set()  # start tags that already received an id
    count = 0
    raw_until = 0

    def content_seen(tag: re.Match[str]) -> None:
        """Note direct text between the last child and this tag."""
        if stack:
            top = stack[-1]
            if top.first is None and view[top.end : tag.start()].strip():
                top.leading_text = True

    for tag in _ANY_TAG_RE.finditer(view):
        if tag.start() < raw_until:
            continue  # markup spelled inside a script or style block
        closing, name = tag[1], tag[2].lower()
        if not closing:
            content_seen(tag)
            if name in _VOID_NAMES or tag[0].endswith("/>"):
                if stack:
                    stack[-1].add((name, tag), (name, tag))
                    stack[-1].end = tag.end()
                continue
            if name in ("script", "style"):
                end = re.compile(rf"</{name}(?=[\s>])", re.IGNORECASE).search(
                    view, tag.end()
                )
                raw_until = end.start() if end else len(view)
            stack.append(_OpenElement(name, tag))
            open_names[name] += 1
            continue
        if not open_names[name]:
            if stack:
                stack[-1].balanced = False
            continue
        while stack[-1].name != name:
            open_names[stack.pop().name] -= 1
            stack[-1].balanced = False
        element = stack.pop()
        open_names[name] -= 1
        first = last = (name, element.tag)
        if (
            name == "span"
            and element.balanced
            and not element.leading_text
            and element.first is not None
            and element.last is not None
            and element.first[0] == element.last[0]
            and element.first[0] in _UNWRAPPED_BLOCKS
            and not view[element.end : tag.start()].strip()
        ):
            edit = _moved_id(element.tag[0], element.first[1], taken)
            if edit is not None:
                cuts += [(*element.tag.span(), ""), (*tag.span(), ""), *edit]
                first, last = element.first, element.last
                count += 1
        if stack:
            stack[-1].add(first, last)
            stack[-1].end = tag.end()

    out, at = [], 0
    for start, end, new in sorted(cuts):
        out += [s[at:start], new]
        at = end
    out.append(s[at:])
    return "".join(out), count


def _id_bearing(tag: str) -> bool:
    return any(name.lower() in ("id", "xml:id") for name, *_ in walk_attrs(tag, 1))


def _moved_id(
    span: str, block: re.Match[str], taken: set[int]
) -> list[tuple[int, int, str]] | None:
    """The insert that keeps a dropped span's id on its block, or None when the
    block cannot take it."""
    ids = [
        span[start:end]
        for name, _, _, start, end, *_ in walk_attrs(span, 1)
        if name.lower() in ("id", "xml:id")
    ]
    if not ids:
        return []
    if len(ids) > 1 or block.start() in taken or _id_bearing(block[0]):
        return None
    taken.add(block.start())
    at = block.end(2)
    return [(at, at, f" {ids[0]}")]


def strip_attrs_in_start_tags(s: str, attr_re: re.Pattern[str]) -> tuple[str, int]:
    """Remove attribute occurrences matching `attr_re`, but only inside real
    start tags, and never inside a CDATA section or comment.

    A bare attribute-name regex run over whole-document text also matches prose
    like ``Use epub:type="chapter" here``; anchoring on the quote-aware
    start-tag matcher and running outside the protected spans confines the
    edit to actual markup attributes.
    """
    count = 0

    def scrub_tag(m: re.Match) -> str:
        nonlocal count
        tag, n = attr_re.subn("", m.group(0))
        count += n
        return tag

    def run(text: str) -> tuple[str, int]:
        before = count
        return _START_TAG_RE.sub(scrub_tag, text), count - before

    return outside_protected_map(s, run)


@_outside_protected
def strip_invalid_value(s: str) -> tuple[str, int]:
    r"""Strip misplaced `value="..."` attributes from non-form elements.

    Opt-in (--strip-invalid-value): deleting attributes goes beyond making markup
    parseable, so it is never part of the core pass.

    The attribute is found by the sequential walker inside real start tags
    (issue #47): the old whole-document regex's `(\s+[^>]*\b)?` prefix read a
    `value="..."` spelled inside another attribute's quoted value
    (`<a title='see value="x" here'>`) as the element's attribute and deleted
    the tooltip text."""
    count = 0
    out: list[str] = []
    last = 0
    for tag_m in _START_TAG_RE.finditer(s):
        tag = tag_m.group(0)
        name_m = re.match(r"<([a-zA-Z][\w:.-]*)", tag)
        if name_m is None or name_m.group(1).lower() not in _VALUE_STRIP_TAGS:
            continue
        drops = []
        for name, q, _val, a, b, _vs, _ve in walk_attrs(tag, 1):
            if q and name.lower() == "value":
                drops.append((a, b))
        if not drops:
            continue
        new = tag
        for a, b in sorted(drops, reverse=True):
            # remove the whitespace run immediately before the attribute too
            i = a - 1
            while i >= 0 and new[i] in " \t\r\n":
                i -= 1
            new = new[: i + 1] + new[b:]
            count += 1
        out.append(s[last : tag_m.start()])
        out.append(new)
        last = tag_m.end()
    out.append(s[last:])
    return "".join(out), count


# The element whitelist --strip-invalid-value drops the attribute from (the
# old regex's tag alternation, as a set: a prefix like `<divider` must not
# read as `<div`).
_VALUE_STRIP_TAGS = frozenset(
    {
        "div",
        "span",
        "p",
        "a",
        "img",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "ul",
        "li",
        "meta",
        "table",
        "tr",
        "td",
        "th",
    }
)


# The tags --unwrap-illegal-tags removes wherever they appear. A tag name that any
# stylesheet references as an element selector is skipped for that book (see
# css_protected_tags): unwrapping styled elements would silently destroy formatting,
# which no lossy convenience is worth.
ILLEGAL_TAGS = ("st", "sentence", "o", "w", "pagebreak")

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>(.*?)</style>", re.IGNORECASE | re.DOTALL)


def css_protected_tags(
    *sheets: str, tags: tuple[str, ...] = ILLEGAL_TAGS
) -> frozenset[str]:
    """Element-selector-referenced tag names in the given CSS text(s),
    from `tags` (default: the illegal-tag set).

    Selector-aware, so `.st { ... }` (a class) or `#w { ... }` (an id) does NOT
    protect anything while `st { ... }` or `p st, x > w { ... }` does. Comments are
    stripped first; matching is case-insensitive and returns lowercase names. This
    ports scripts/find_css_illegal_tags.py into the library so the transform can
    enforce its own precondition instead of trusting callers to scan.
    """
    found: set[str] = set()
    for css in sheets:
        stripped = _CSS_COMMENT_RE.sub("", css)
        # Candidate selector lists are whatever precedes a '{'. Scanning this way
        # (rather than splitting on '}') keeps nested at-rules working: in
        # `@media print { o > sentence {} }`, `o > sentence` precedes the INNER '{'
        # and is found, where a naive outer split would lose it. Declarations never
        # precede a '{'.
        for m in re.finditer(r"([^{}]*)\{", stripped):
            selectors = m.group(1)
            for tag in tags:
                # The trailing boundary includes . and #: `pagebreak.new:after`
                # styles pagebreak ELEMENTS, so it must protect the name, while a
                # LEADING . or # stays unprotected (`div.st` styles a class). The
                # leading boundary also covers namespaced (`svg|st`) and functional
                # (`:is(st, w)`) selector forms; the trailing one a closing paren.
                if re.search(
                    rf"(^|[\s,>+~|(]){tag}([\s,>+~:\[.#)|]|$)", selectors, re.IGNORECASE
                ):
                    found.add(tag)
    return frozenset(found)


def style_block_tags(doc: str, tags: tuple[str, ...] = ILLEGAL_TAGS) -> frozenset[str]:
    """css_protected_tags over every inline `<style>` block in a content document."""
    return css_protected_tags(*_STYLE_BLOCK_RE.findall(doc), tags=tags)


@_outside_protected
def unwrap_illegal_tags(
    s: str, protected_tags: frozenset[str] = frozenset()
) -> tuple[str, int]:
    """Remove illegal/deprecated tags (`<st>`, `<sentence>`, `<o>`, `<w>`,
    `<pagebreak>`) outright, keeping their inner text.

    Opt-in (`--unwrap-illegal-tags`) because deleting elements is more than
    well-formedness repair. Names in `protected_tags` (the union of every
    stylesheet's element selectors, see css_protected_tags/style_block_tags) are
    left untouched: if a book styles one of these tags, unwrapping it would change
    how the text renders, so preservation wins. CDATA sections and comments are
    never edited: a `<w>` mentioned in either is literal text, not markup.
    """
    count = 0
    for tag in ILLEGAL_TAGS:
        if tag in protected_tags:
            continue
        # quote-aware start-tag match (same shape as _VOID_RE): a `>` inside
        # an attribute value would otherwise end the match early and mangle
        # the tag into a malformed edit the gate then rejects. The branches
        # overlap ([^>] also matches quotes), so the possessive `*+` bounds
        # the re-partitioning that spun CPU on failing candidates in 0.41.0
        # (see unwrap_block_in_inline).
        s, n1 = re.subn(
            rf"""<{tag}\b(?:(?:"[^"]*"|'[^']*'|[^>])*+)>""",
            "",
            s,
            flags=re.IGNORECASE,
        )
        s, n2 = re.subn(rf"</{tag}\s*>", "", s, flags=re.IGNORECASE)
        count += n1 + n2
    return s, count


@_outside_protected
def fix_empty_body(s: str) -> tuple[str, int]:
    """Give a strictly empty `<body></body>` one minimal paragraph, the exact
    literal `<p>&#160;</p>` ("body incomplete").

    That literal, not the bare `&nbsp;` this fix shipped with (issue #25):
    epubcheck validates EPUB2 content docs against the
    with (issue #25): epubcheck validates EPUB2 content docs against the
    XHTML 1.1 DTD, whose body content model is block elements only, so bare
    character data never cleared the error, and `&nbsp;` is not one of XML's
    five predefined entities, so under every DOCTYPE whose DTD epubcheck does
    not load locally the injection was itself a parse-fatal RSC-016 ("The
    entity "nbsp" was referenced, but not declared"). The numeric
    character reference needs no DTD at all, and the wrapping `<p>` is the
    block the content model demands.

    Opt-in (--fix-empty-body): this ADDS visible content the author never wrote,
    the same reason --add-img-alt is opt-in; it is never part of the core pass.
    """
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        count += 1
        return m.group(1) + "<p>&#160;</p>" + m.group(2)

    s, n = re.subn(r"(<body[^>]*>\s*)(</body>)", repl, s, flags=re.IGNORECASE)
    return s, n


_HEAD_OPEN_RE = re.compile(
    r"""<(head)(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)
_HEAD_CLOSE_RE = re.compile(r"</head\s*>", re.IGNORECASE)
_TITLE_OPEN_RE = re.compile(
    r"""<title(?=[\s/>])(?:"[^"]*"|'[^']*'|[^>])*+>""", re.IGNORECASE
)
_EMPTY_TITLE_CLOSE_RE = re.compile(r"\s*</title\s*>", re.IGNORECASE)
_SVG_ELEMENT_RE = re.compile(
    r"""<svg(?=[\s>])(?:"[^"]*"|'[^']*'|[^>])*+(?<!/)>.*?</svg\s*>""",
    re.IGNORECASE | re.DOTALL,
)


def fix_missing_title(
    s: str, title: str | Callable[[], str | None] | None = None
) -> tuple[str, int]:
    """Fill an empty title or inject a title into the actual HTML head.

    In headless input the empty-title fill still applies outside SVG. The
    markup scan can cross comments, and never counts an SVG title as the
    document title.
    """
    markup = _mask_protected(s)
    head = _HEAD_OPEN_RE.search(markup)
    escaped: str | None = None

    def title_text() -> str:
        nonlocal escaped
        if escaped is None:
            value = title() if callable(title) else title
            escaped = _xml_escape(value or "Unknown")
        return escaped

    def title_markup() -> str:
        return f"<title>{title_text()}</title>"

    if head and head[0].endswith("/>"):
        opening = s[head.start() : head.end() - 2].rstrip()
        return s[: head.start()] + f"{opening}>\n{title_markup()}</{head[1]}>" + s[
            head.end() :
        ], 1
    if head:
        closing_head = _HEAD_CLOSE_RE.search(markup, head.end())
        start, stop = head.end(), closing_head.start() if closing_head else len(s)
    else:
        start, stop = 0, len(s)

    markup = _SVG_ELEMENT_RE.sub(lambda match: " " * len(match[0]), markup)
    pieces: list[str] = []
    last = 0
    for opening in _TITLE_OPEN_RE.finditer(markup, start, stop):
        closing = _EMPTY_TITLE_CLOSE_RE.match(markup, opening.end(), stop)
        if opening[0].endswith("/>"):
            pieces.extend((s[last : opening.start()], title_markup()))
            last = opening.end()
        elif closing:
            content = s[opening.end() : closing.end()]
            if "<![CDATA[" in content:
                continue
            pieces.extend(
                (
                    s[last : opening.start()],
                    title_markup()
                    if "<!--" not in content
                    else s[opening.start() : opening.end()] + title_text() + content,
                )
            )
            last = closing.end()
    if pieces:
        return "".join(pieces) + s[last:], len(pieces) // 2
    if not head or _TITLE_OPEN_RE.search(markup, start, stop):
        return s, 0
    return s[: head.end()] + "\n" + title_markup() + s[head.end() :], 1


# A reference target that is not a file inside this package: an absolute URI
# with a scheme (`http://`, `kindle:`, `file://`) or a protocol-relative
# `//host/path`. Its fragment names a position in that other document and is
# never this package's business.
_EXTERNAL_TARGET_RE = re.compile(r"^(?:[a-zA-Z][\w+.-]*:|//)")


# --fix-double-colon-tags: an XML name can carry at most one colon (the QName
# production is (NCName ':')? NCName), so a pseudo-tag whose name contains
# `::` can never be markup -- every occurrence is unescaped author text, and
# the parser reads it as a fatal RSC-016 (the Book of Debugging's C++ code
# samples: `std::vector<std::shared_ptr>` with the template's closing bracket
# escaped as `&gt;` but the pseudo-tag itself raw). Escaping both ends
# restores exactly the text the author wrote.
# The tail is bounded (v0.62.2, 120 chars): a pseudo-tag whose own bracket
# was escaped (`<b::c&gt;` -- only the leading `<` raw) would otherwise run
# the lazy tail to the next REAL tag's `>` and swallow prose plus markup
# into display text, damage the gate cannot always see. Real code
# constructs are short; the bound keeps any failure local.
# The tail stops at the construct's own closing bracket, raw `>` or
# entity-escaped `&gt;` (issue #39): a tempered class refuses to pass a
# `&gt;`, so an escaped-bracket construct can no longer run its tail to
# the next REAL tag's `>` and escape that tag too. The v0.62.2 120-char
# runaway budget stays, possessive per the matcher rules.
_DOUBLE_COLON_TAG_RE = re.compile(
    r"</?[A-Za-z_][\w.-]*(?:::[\w.-]+)+(?:(?!&gt;)[^>]){0,120}+(?:>|&gt;)"
)


@_outside_protected
def fix_double_colon_tags(s: str) -> tuple[str, int]:
    """Escape `<`/`>` around pseudo-tags whose name contains `::`.

    Opt-in (--fix-double-colon-tags): it rewrites document bytes, though the
    result renders exactly the text the author intended. The `::` lives in
    the NAME grammar, which no real tag can carry (a legal QName holds at
    most one colon), so real markup is unreachable by construction; prose
    comparisons (`a < b`) never match because the name must start the
    construct and carry the double colon. A nested template
    (`std::vector<std::string>`) leaves the innermost pseudo-tag for the
    next pass -- the sub runs until stable (capped), and the trailing
    `>`s of a fully-escaped nesting stay raw, which is legal text. The
    tempered tail crosses a nested `<` on purpose and stops at the
    construct's own closing bracket, raw `>` or entity-escaped `&gt;`,
    within the 120-character budget: a runaway tail can neither reach the
    next real tag's end nor escape it (issue #39), and the gate rejects
    any escape that measures worse.
    """
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        count += 1
        body = m.group(0)
        # body[0] is the leading `<` (and the `/` of a closing construct
        # stays): escape both ends, plus any raw & or nested < the tail
        # crossed. An entity-escaped closing bracket (issue #39) is kept
        # verbatim: the match ends at the `&gt;`, and stripping one
        # character would leave a dangling `g`.
        tail = 4 if body.endswith("&gt;") else 1
        inner = _BARE_AMP_RE.sub("&amp;", body[1:-tail]).replace("<", "&lt;")
        return "&lt;" + inner + "&gt;"

    for _ in range(16):
        s, n = _DOUBLE_COLON_TAG_RE.subn(repl, s)
        if not n:
            break
    return s, count


# The XML NCName check and rename scheme, shared with epub.py's manifest half
# (`fix_manifest_ids` uses the same predicate and the same id_ base): an id
# must be an NCName -- no colon, every char a NameChar, first char a letter
# or underscore. The message epubcheck prints names only colons, which is
# how the apostrophe-bearing calibre ids and the digit-led scraped shapes
# (`<body id="0-25c...">`) hid from colon-only checks (issue #3, 2026-10-06).
_XML_NAMECHAR_RE = re.compile(
    r"[\w.\-\u00B7\u00C0-\u00D6\u00D8-\u00F6\u02FF-\u037D\u037F-\u1FFF\u200C\u200D\u203F-\u2040\u2C00-\u2FEF\u3001-\uD7FF\uF900-\uFDCF\uFDF0-\uFFFD]+"
)


def _is_invalid_ncname(s: str) -> bool:
    """True if `s` cannot be an XML id (NCName): empty, containing a colon,
    or carrying any character outside the XML NameChar set at any position,
    or not starting with a letter or underscore."""
    if not s:
        return True
    if ":" in s:
        return True
    return not (s[0].isalpha() or s[0] == "_") or not _XML_NAMECHAR_RE.fullmatch(s)


def _sanitize_ncname(old: str) -> str:
    """The rename base for an invalid id: every character the id could not
    keep becomes `_`. Callers that need a name-legal START add their own
    prefix (`_plan_renames` and the content-doc half use `id_`); this
    function deliberately does not, so the manifest scheme stays
    single-prefixed."""
    return "".join(ch if _XML_NAMECHAR_RE.fullmatch(ch) else "_" for ch in old)


def _ncname_rename(old: str) -> str:
    """The content-doc half's full rename: sanitize, then the `id_` prefix
    when the result could not START a name (the digit-led scraped shape)."""
    new = _sanitize_ncname(old)
    if not (new[:1].isalpha() or new[:1] == "_"):
        new = "id_" + new
    return new


# The IDREF-bearing attributes the id rename keeps in sync: the ARIA
# reference pair, the table `headers` list, and label/output `for`. All are
# unprefixed (ARIA and form attributes carry no namespace in the HTML
# serialization); a prefixed spelling is not one of these attributes.
_IDREF_SYNC_ATTRS = frozenset({"aria-labelledby", "aria-describedby", "headers", "for"})


def fix_id_colons(s: str) -> tuple[str, int]:
    """Rename content-document `id` values that cannot be XML NCNames, and
    sync the matching internal `#fragment` references.

    Opt-in (--fix-id-colons): it rewrites id-bearing attributes and internal
    fragment references, so it stays out of the core pass despite being
    rendering-neutral. Only the bare `id` attribute is matched (a lookbehind
    keeps `data-id` and `xml:id` values untouched: the former is arbitrary
    data, and renaming the latter would need its own reference graph), and a
    fragment is translated only in an internal reference: the fragment of an
    external URL (`http://example.com/page#sec:1`) names a position in that
    other document, so it must survive verbatim.

    v0.63.0 broadened the predicate from colon-bearing to every value
    `_is_invalid_ncname` rejects -- digit-led scraped ids
    (`<body id="0-25c121ec...">`, apostrophe-bearing calibre ids), not just
    colons -- with the rename base the manifest half's `_plan_renames` uses
    (`id_` + sanitized), so both halves of a book agree. A fragment is
    normalized by the same function when its target is internal, so the two
    sides stay in sync whatever the defect was.

    Both passes walk real start tags and processing instructions with the
    sequential attribute walker (issue #47): the old whole-document `id=`
    and `href=` regexes rewrote prose and code samples (`id="sec:1"`
    quoted in a paragraph, `id="0-hero"` inside an escaped `<code>` demo)
    and read a phantom `id='c1'` inside another attribute's quoted value as
    the element's id. Only the bare `id` attribute is matched (`xml:id`
    keeps its own reference graph); the href pass keeps its optional
    namespace prefix (`xlink:href`).
    """
    count = 0
    edits: list[tuple[int, int, str]] = []
    id_renames: dict[str, str] = {}
    taken: set[str] = set()
    invalid_ids: list[str] = []
    markup = _mask_protected(s)

    for tag_m in _START_TAG_OR_PI_RE.finditer(markup):
        tag = s[tag_m.start() : tag_m.end()]
        walk_from = 2 if tag.startswith("<?") else 1
        for name, q, val, _a, _b, _vs, _ve in walk_attrs(tag, walk_from):
            if not q:
                continue
            local = name.rpartition(":")[2].lower()
            if local == "id" and ":" not in name:
                if _is_invalid_ncname(val):
                    invalid_ids.append(val)
                else:
                    taken.add(val)

    for val in invalid_ids:
        if val in id_renames:
            continue
        base_name = _ncname_rename(val)
        cand = base_name
        suffix = 2
        while cand in taken:
            cand = f"{base_name}_{suffix}"
            suffix += 1
        taken.add(cand)
        id_renames[val] = cand

    for tag_m in _START_TAG_OR_PI_RE.finditer(markup):
        tag = s[tag_m.start() : tag_m.end()]
        base = tag_m.start()
        walk_from = 2 if tag.startswith("<?") else 1
        for name, q, val, _a, _b, vs, ve in walk_attrs(tag, walk_from):
            if not q:
                continue
            local = name.rpartition(":")[2].lower()
            if local == "id" and ":" not in name:
                if val not in id_renames:
                    continue
                count += 1
                edits.append((base + vs, base + ve, id_renames[val]))
            elif local == "href":
                hash_at = val.find("#")
                if hash_at < 0:
                    continue
                prefix, frag = val[:hash_at], val[hash_at + 1 :]
                # the escaped-fragment refusal (see fix_ncx_src_fragments): a
                # percent-escape or an entity reference names its target under
                # decoding, not NCName spelling
                if (
                    _EXTERNAL_TARGET_RE.match(prefix)
                    or not _is_invalid_ncname(frag)
                    or "%" in frag
                    or "&" in frag
                ):
                    continue
                count += 1
                new_frag = (
                    id_renames.get(frag, _ncname_rename(frag))
                    if not prefix
                    else _ncname_rename(frag)
                )
                edits.append((base + vs, base + ve, prefix + "#" + new_frag))

    if not edits:
        return s, 0

    # The IDREF half (the Calibre polish check's intra-document sync): an
    # id rename without it leaves every aria-labelledby, aria-describedby,
    # headers, and label `for` pointing at the OLD id -- a dangling
    # accessibility reference epubcheck's RSC-005 pass never names. The
    # values are space-separated id lists (`headers` and output `for`
    # carry several), so tokens are renamed individually and a token with
    # no rename in this document survives verbatim. IDREF is same-document
    # by definition, so the map above is the whole reference graph.
    for tag_m in _START_TAG_OR_PI_RE.finditer(markup):
        tag = s[tag_m.start() : tag_m.end()]
        base = tag_m.start()
        walk_from = 2 if tag.startswith("<?") else 1
        for name, q, val, _a, _b, vs, ve in walk_attrs(tag, walk_from):
            if not q:
                continue
            local = name.rpartition(":")[2].lower()
            if local not in _IDREF_SYNC_ATTRS or ":" in name:
                continue
            tokens = val.split()
            if not any(t in id_renames for t in tokens):
                continue
            new_val = " ".join(id_renames.get(t, t) for t in tokens)
            if new_val == val:
                continue
            count += 1
            edits.append((base + vs, base + ve, new_val))

    out = s
    for a, b, rep in sorted(edits, reverse=True):
        out = out[:a] + rep + out[b:]
    return out, count


@_outside_protected
def fix_ncx_src_fragments(ncx: str) -> tuple[str, int]:
    """Translate invalid-NCName fragments in NCX `content src` references to
    the `id_`+sanitized rename, mirroring what fix_id_colons just did to the
    content documents.

    Opt-in (--fix-id-colons): a content id rename without this NCX half
    manufactures dangling ToC references end to end (every navPoint pointing
    at a renamed id lands on nothing). The predicate and the rename are the
    same `_is_invalid_ncname`/`_ncname_rename` pair the content half uses
    (issue #28: the old colon-only check left digit-led and
    apostrophe-bearing fragments untouched while fix_id_colons renamed their
    ids -- the ToC dangled -- and a digit-led COLON-bearing id translated to
    different spellings on the two sides). External targets keep their
    fragments verbatim.
    """
    count = 0

    def repl_fragment(prefix: str, frag: str) -> str | None:
        # An escaped fragment names its target under decoding, not NCName
        # spelling: a percent-escape (`#caf%C3%A9` naming id="café") or an
        # entity reference (`#caf&eacute;`, `#&#x44E;`) renamed here would
        # manufacture a target that exists nowhere and undo the anchor
        # cleaners' decode match (issue #29's input class, against #28's
        # rename). The refs_delim_encoded entity-refusal precedent.
        if (
            _EXTERNAL_TARGET_RE.match(prefix)
            or not _is_invalid_ncname(frag)
            or "%" in frag
            or "&" in frag
        ):
            return None
        return _ncname_rename(frag)

    ncx, count = _rewrite_src_attrs(ncx, count, repl_value=repl_fragment)
    return ncx, count


def _rewrite_src_attrs(s: str, count: int, repl_value) -> tuple[str, int]:
    """Shared body of the fragment-rewriting passes: walk real start tags
    with the sequential attribute walker (issue #47; the old whole-document
    `src=`/`href=` regex read a value spelled inside another attribute's
    quoted value), keep the optional namespace prefix, and translate the
    fragment of every internal reference the caller's predicate accepts.
    `repl_value(prefix, frag)` returns the replacement fragment or None to
    keep it."""
    edits: list[tuple[int, int, str]] = []
    for tag_m in _START_TAG_OR_PI_RE.finditer(s):
        tag = tag_m.group(0)
        base = tag_m.start()
        walk_from = 2 if tag.startswith("<?") else 1
        for name, q, val, _a, _b, vs, ve in walk_attrs(tag, walk_from):
            if not q:
                continue
            if name.rpartition(":")[2].lower() != "src":
                continue
            hash_at = val.find("#")
            if hash_at < 0:
                continue
            new_frag = repl_value(val[:hash_at], val[hash_at + 1 :])
            if new_frag is None:
                continue
            count += 1
            edits.append((base + vs, base + ve, val[:hash_at] + "#" + new_frag))
    if not edits:
        return s, count
    out = s
    for a, b, rep in sorted(edits, reverse=True):
        out = out[:a] + rep + out[b:]
    return out, count


# The reference-rewriting walks (encode_url_spaces here, the space-rename
# rewrite in epub.py) anchor on this instead of _START_TAG_RE alone: an
# xml-stylesheet processing instruction can carry an href to a stylesheet
# too, and dropping it from the walk would leave a raw-space reference
# unrewritten exactly where the unanchored regex used to fix it. The two
# branches are prefix-disjoint (`<?` vs `<[a-zA-Z]`), but the loop
# alternations are NOT disjoint on their first characters (`[^?]` matches
# quotes, `[^>]` matches quotes too -- the original 0.41 overlap); the
# possessive `*+` is what keeps a failing candidate linear, exactly as in
# _START_TAG_RE. Never drop it on the belief that the branches suffice.
_START_TAG_OR_PI_RE = re.compile(
    r"""<\?[\w.-]+(?:"[^"]*"|'[^']*'|\?(?!>)|[^?])*+\?>"""
    r"""|<[a-zA-Z][\w:.-]*(?:"[^"]*"|'[^']*'|[^>])*+>"""
)

# One attribute of a start tag or processing instruction, consumed
# SEQUENTIALLY: walk_attrs resumes where the previous attribute ended, so a
# name= spelled inside another attribute's quoted value is never read as an
# attribute (issue #47's corruption class: `title="see id='c1' here"` renamed
# a phantom id, and a `value="x"` inside a title deleted tooltip text). The
# value is the tempered-quote idiom for the quoted branch and a bare class
# for the unquoted one; every loop is possessive per the matcher rules.
_ATTR_STEP_RE = re.compile(
    r"""(?P<name>[\w:.-]++)\s*+=\s*+"""
    r"""(?:(?P<q>["'])(?P<qval>(?:(?!(?P=q)).)*+)(?P=q)|(?P<bval>[^\s>]++))""",
    re.DOTALL,
)

_ATTR_WS_RE = re.compile(r"\s+")


def walk_attrs(tag: str, start: int):
    """Yield (name, quote, value, attr_start, attr_end, val_start, val_end)
    for every REAL attribute of one start tag or processing instruction,
    offsets into `tag`. `start` is 1 for a tag (past the `<`) and 2 for a
    processing instruction (past the `<?`). Consumption is sequential, so
    only top-level attributes are ever yielded; a malformed region advances
    one character and re-syncs at the next whitespace, which costs edits
    (conservative), never correctness. Unquoted values carry quote ""."""
    i = start
    n = len(tag)
    while i < n:
        ws = _ATTR_WS_RE.match(tag, i)
        if ws is not None:
            i = ws.end()
        if i >= n:
            break
        c = tag[i]
        if c in ">/?":
            break
        m = _ATTR_STEP_RE.match(tag, i)
        if m is None:
            i += 1
            continue
        q = m.group("q")
        if q:
            vs, ve = m.start("qval"), m.end("qval")
            val = m.group("qval")
        else:
            vs = ve = 0
            val = m.group("bval")
        yield m.group("name"), q or "", val, m.start(), m.end(), vs, ve
        i = m.end()


_RENAME_CSS_URL_QUOTED_RE = re.compile(
    r"""(url\(\s*)(["'])((?:(?!\2)[\s\S])*+)(\2)(\s*\))""", re.IGNORECASE
)
_RENAME_CSS_URL_BARE_RE = re.compile(r"""(url\(\s*)([^()'"]*?)(\s*\))""", re.IGNORECASE)

_CSS_COMMENT_OR_STRING_RE = re.compile(
    r"""(/\*.*?(?:\*/|\Z))|"(?:\\.|[^"\\])*+"|'(?:\\.|[^'\\])*+'""",
    re.DOTALL,
)

_CSS_BARE_IMPORT_RE = re.compile(r"""(@import\s+)(["'])([^"']+?)\2""", re.IGNORECASE)


def rewrite_css_references(
    text: str, transform: Callable[[str], str | None]
) -> tuple[str, int]:
    """Rewrite CSS url() and quoted imports while leaving comments untouched."""
    count = 0

    def rewrite(part: str) -> str:
        for pattern, value_group in (
            (_RENAME_CSS_URL_QUOTED_RE, 3),
            (_RENAME_CSS_URL_BARE_RE, 2),
            (_CSS_BARE_IMPORT_RE, 3),
        ):

            def replace(match: re.Match[str], group: int = value_group) -> str:
                nonlocal count
                value = transform(match[group])
                if value is None:
                    return match[0]
                count += 1
                start, end = match.span(group)
                return (
                    match[0][: start - match.start()]
                    + value
                    + match[0][end - match.start() :]
                )

            part = pattern.sub(replace, part)
        return part

    if "/*" not in text:
        return rewrite(text), count
    out: list[str] = []
    last = 0
    for token in _CSS_COMMENT_OR_STRING_RE.finditer(text):
        if token[1] is not None:
            out.extend((rewrite(text[last : token.start()]), token[0]))
            last = token.end()
    out.append(rewrite(text[last:]))
    return "".join(out), count


def rewrite_markup_references(
    text: str,
    transform: Callable[[str, str], str],
    *,
    style: Callable[[str, str], tuple[str, int]] | None = None,
) -> tuple[str, int]:
    """Rewrite quoted reference attributes in actual tags and processing instructions."""

    def rewrite(part: str) -> tuple[str, int]:
        count = 0

        def rewrite_tag(match: re.Match[str]) -> str:
            nonlocal count
            tag = match[0]
            offset = 2 if tag.startswith("<?") else 1
            edits = []
            for name, quote, value, _, _, begin, end in walk_attrs(tag, offset):
                if not quote:
                    continue
                local = name.lower().rsplit(":", 1)[-1]
                if local in {"src", "href", "poster", "data"}:
                    replacement = transform(value, quote)
                    if replacement != value:
                        edits.append((begin, end, replacement))
                        count += 1
                elif local == "style" and style is not None:
                    replacement, edits_made = style(value, quote)
                    if edits_made:
                        edits.append((begin, end, replacement))
                        count += edits_made
            for begin, end, replacement in reversed(edits):
                tag = tag[:begin] + replacement + tag[end:]
            return tag

        return _START_TAG_OR_PI_RE.sub(rewrite_tag, part), count

    return outside_protected_map(text, rewrite)


def encode_url_spaces(s: str) -> tuple[str, int]:
    """Percent-encode raw spaces in reference attribute values
    (`href="a b.htm"` -> `href="a%20b.htm"`; `poster` and `data` encode
    too, the media attributes the rename rewrite covers, so a
    rename-refused entry still gets a resolvable reference).

    Opt-in (--encode-url-spaces): it rewrites URL references across the
    package, so it never runs in the core pass. A URL with a literal space is
    not a valid URL (epubcheck RSC-020 'not a valid URL') and unresolvable on
    strict readers; the encoded form denotes the same file and renders
    identically. Scope is fixed to the space character: extend only with a
    named epubcheck finding, never speculatively.

    The match is anchored inside real start tags and processing instructions,
    outside comments and CDATA (the strip_attrs_in_start_tags shape): a book
    that TEACHES HTML carries href="a b.htm" in its display text, and the
    bare attribute regex paired the phantom quote with the next real markup
    quote -- encoding a space inside the following start tag's element name
    and breaking the document's parse (issue #19: two RSC-016 parse fatals on
    a web-exploitation handbook).
    """
    return rewrite_markup_references(s, lambda value, _: value.replace(" ", "%20"))


# XML comments end at the first `-->`; CDATA sections do not contain comments
# (a `<!--` inside one is literal text). The double-hyphen fix splits on CDATA
# only, so the comment spans it edits are the ones a parser would see.
_CDATA_ONLY_RE = re.compile(r"(<!\[CDATA\[.*?\]\]>)", re.DOTALL)
_COMMENT_SPAN_RE = re.compile(r"(<!--)(.*?)(-->)", re.DOTALL)

# The comment-body replacement for the RSC-016 fix: a `--` sequence is illegal
# inside an XML comment, and the en-dash is what a typographically-minded hand
# fix writes in its place (the 2026-09-16 Theaetetus hand-repair).
EN_DASH = "–"


def fix_comment_double_hyphen(s: str) -> tuple[str, int]:
    """Replace `--` inside XML comments with an en-dash (the RSC-016 fatal:
    "-- is not permitted within comments").

    Opt-in (--fix-comment-double-hyphen): it edits comment content, which
    every other transform protects, so it never runs in the core pass. The
    edit is confined to comment bodies: text nodes are never touched (a `--`
    in character data is legal XML), CDATA sections are never touched, and
    each comment's `-->` terminator is left intact (the span ends there, so
    the body replacement cannot reach it). Every replaced sequence is
    counted. An unclosed `<!--` runs the span to the first later `-->`, which is
    exactly what an XML parser sees (once the opener never closes, that whole
    region is comment content), so the fix rewrites wherever a parser reads a
    comment; CDATA is protected either way, and the fix claims only the
    double-hyphen class.
    """
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        body = m.group(2)
        if "--" not in body:
            return m.group(0)
        count += body.count("--")
        return m.group(1) + body.replace("--", EN_DASH) + m.group(3)

    if "<!" not in s:  # fast path: no comments, no CDATA
        return s, 0
    parts = _CDATA_ONLY_RE.split(s)
    for i in range(0, len(parts), 2):  # even indices are outside CDATA
        parts[i] = _COMMENT_SPAN_RE.sub(repl, parts[i])
    return "".join(parts), count


# A truncated CDATA-terminator comment inside an inline <style> block:
# `/*]]>` with no `*/` after it (optionally separated by whitespace, which a
# real closer may carry). The `/*` opens a CSS comment the parser never sees
# closed, so epubcheck answers CSS-008 'Premature end of file' once per
# affected document; completing the closer is byte-minimal and renders
# identically. Standalone (not _outside_protected): the token spans the
# protection machinery's own CDATA boundary, since `/*<![CDATA[*/ ... /*]]>`
# is exactly the shape whose closer got truncated.
_CDATA_TERMINATOR_RE = re.compile(r"/\*]]>(?!\s*\*/)")
_STYLE_BLOCK_SPAN_RE = re.compile(
    r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL
)


def fix_cdata_terminator(s: str) -> tuple[str, int]:
    """Complete a truncated CDATA-terminator comment in an inline <style>
    block: `/*]]>` -> `/*]]>*/` (the CSS-008 'Premature end of file' class).

    Opt-in (--fix-cdata-terminator). Deliberately narrow: only the
    malformed-terminator token class, inside <style> blocks only. Invalid CSS
    properties and selectors stay unfixed (renderers degrade gracefully), and
    stylesheet FILE entries are not touched; extend only with a named
    epubcheck finding.
    """
    count = 0

    def fix_block(m: re.Match) -> str:
        nonlocal count
        block, n = _CDATA_TERMINATOR_RE.subn("/*]]>*/", m.group(0))
        count += n
        return block

    return _STYLE_BLOCK_SPAN_RE.sub(fix_block, s), count


# An id attribute inside a real start tag (the tempered-quote value idiom: a
# double-quoted value may carry an apostrophe). Anchored to start tags so
# literal `id="x"` text in element content is never renamed.
_SVG_TAG_RE = re.compile(r"""<[a-zA-Z][\w:.-]*(?:"[^"]*"|'[^']*'|[^>])*+>""")
# The lookbehind is the fix_id_colons guard (issue #30): `\b` alone also
# matches right after a hyphen or colon, so `data-id="c1"` read as THE id,
# the real `id="c1"` became a "duplicate" and was renamed away from the
# fragments pointing at it.


def _rename_duplicate_ids(s: str) -> tuple[str, int]:
    """The shared duplicate-id rename: first occurrence keeps its name, every
    later one gains `_2`, `_3`, ... (prefixed with `_` until free), in
    document order. Internal references are never rewritten because they
    already resolve to the first definition under every reader's first-match
    lookup, so first-keeps-id preserves exactly what was rendered.

    Commented-out and CDATA-hidden tags do not count: they are invisible to
    epubcheck's parser and to every reader, so counting them renamed the REAL
    definition away from its name and dangled every fragment that referenced
    it (issue #21, Seven Principles: an id present once in markup and once in
    a comment read as duplicate, the markup copy became ``_2``, and the
    index's ``#id`` link lost its target)."""
    # The id attribute is found by the sequential walker (issue #47): the
    # old in-tag regex search read an id= spelled inside another attribute's
    # quoted value (`title="see id='c1' here"`) as the element's id, renamed
    # the phantom, and shifted the real duplicates' suffixes.
    id_tags = []
    for tag in _SVG_TAG_RE.finditer(_mask_protected(s)):
        for name, q, val, _a, _b, vs, ve in walk_attrs(tag.group(0), 1):
            if not q:
                continue
            # exact spelling: XML attribute names are case-sensitive, and the
            # pre-walker regex had no IGNORECASE, so ID="x" was never an id
            # anchor and must not become a duplicate seed (review of 43c8595)
            if name == "id":
                id_tags.append((tag.start(), val, vs, ve))
                break
    counts: dict[str, int] = {}
    taken = {v for _, v, _, _ in id_tags}
    renames: list[tuple[int, int, int, str]] = []
    for pos, v, vs, ve in id_tags:
        if not v:
            continue
        n = counts.get(v, 0) + 1
        counts[v] = n
        if n == 1:
            continue
        new = f"{v}_{n}"
        while new in taken:
            new = "_" + new
        taken.add(new)
        renames.append((pos, vs, ve, new))
    if not renames:
        return s, 0
    out = s
    for pos, vs, ve, new in sorted(renames, reverse=True):
        out = out[: pos + vs] + new + out[pos + ve :]
    return out, len(renames)


def fix_svg_dup_ids(s: str) -> tuple[str, int]:
    """Rename duplicate `id` values within one SVG document, keeping the
    FIRST occurrence (the RSC-005 'Duplicate "glNNNN"' class from old
    calibre SVG page renders).

    Opt-in (--fix-svg-dup-ids). The first occurrence keeps its name, every
    later one gains `_2`, `_3`, ... (prefixed with `_` until free), in
    document order; internal `xlink:href="#x"` / `url(#x)` references are
    never rewritten because they already resolve to the first definition
    under every reader's first-match lookup, so first-keeps-id preserves
    exactly what was rendered. Runs on standalone `.svg` entries only:
    content-document duplicates are the separate --fix-duplicate-ids flag.
    """
    return _rename_duplicate_ids(s)


def fix_duplicate_ids(s: str) -> tuple[str, int]:
    """Rename duplicate `id` values within one content document, keeping the
    FIRST occurrence (the RSC-005 'Duplicate id' class on .xhtml/.html
    carriers; the Calcutta Chromosome `heading_id_2` shape).

    Opt-in (--fix-duplicate-ids). The first occurrence keeps its name, so
    every reference that points at the name — internal `href="#x"` anchors,
    CSS `#x` selectors, cross-document and NCX fragment references — still
    resolves exactly as before, to the first definition: under a duplicate
    id the target was ambiguous anyway, and first-match is what readers
    actually did (the rule proven by the SVG fix). The later duplicates
    gain `_2`, `_3`, ... and lose whatever invalid double-styling the
    second definition carried; the book keeps the styling it could render
    deterministically.
    """
    return _rename_duplicate_ids(s)


# The mis-nested inline pair (the Mobipocket drop-cap shape `<i><b>S</i></b>`):
# two style tags opened, then closed in the WRONG order (`</i>` fires while
# `<b>` is still open, so the closers read `</\1></\2>`; a WELL-FORMED pair
# closes `</\2></\1>` and must not match, or the fix would phantom-count
# healthy markup). The Exile variant (Life, Txt_014) carries a short
# punctuation run between the reversed closers (`<i><b>xile</i>,</b>`); a
# LETTER run there is excluded on purpose (`[^<\w]`): `<i><b>S</i>ome</b>`
# spans b over `Some` and i over `S`, and which span the letters keep has no
# deterministic answer, so it stays with manual rescue. Any match is XML
# fatal, and swapping the closers is the unique well-formed form carrying
# the same two spans over the same shared text. The shared-text run is
# bounded (no tags inside, so `[^<]` alone; 64 covers every real drop-cap
# and short emphasis) and the tag names are bare (attribute-bearing starts
# keep their own shape).
_MISNESTED_INLINE_RE = re.compile(
    r"""<(i|b|em|strong)><(i|b|em|strong)>([^<]{1,64})</\1>([^<\w]{0,8})</\2>""",
    re.IGNORECASE,
)


@_outside_protected
def fix_misnested_inline(s: str) -> tuple[str, int]:
    """Rewrite `<i><b>X</i></b>` to `<i><b>X</b></i>` (and the em/strong
    variants, either order); a punctuation run between the reversed
    closers (`<i><b>xile</i>,</b>`) survives outside both spans.

    Opt-in (--fix-misnested-inline). Only the both-open-then-reversed-close
    shape is rewritten; general mis-nesting has no deterministic repair and
    stays with manual rescue. A same-tag pair (`<i><i>x</i></i>`) is already
    well-formed and is returned untouched and uncounted.
    """
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        if m.group(1).lower() == m.group(2).lower():
            return m.group(0)
        count += 1
        return (
            f"<{m.group(1)}><{m.group(2)}>{m.group(3)}"
            f"</{m.group(2)}></{m.group(1)}>{m.group(4)}"
        )

    return _MISNESTED_INLINE_RE.sub(repl, s), count


# One scan token: comments and CDATA sections are matched only when CLOSED
# (an unclosed opener is handled by the walk, which stops there, because the
# parser treats the whole rest as comment/CDATA content); start tags are the
# quote-aware possessive matcher; end tags are plain.
_STRAY_TOKEN_RE = re.compile(
    r"""<!--.*?-->|<!\[CDATA\[.*?\]\]>"""
    r"""|<([a-zA-Z][\w:.-]*)((?:"[^"]*"|'[^']*'|[^>])*+)>"""
    r"""|</([\w:.-]+)\s*>""",
    re.DOTALL,
)
_VOID_NAMES = frozenset(VOID.split("|"))
_RAW_TEXT_END = {
    name: re.compile(rf"</{name}\s*>", re.IGNORECASE) for name in ("script", "style")
}


def fix_stray_close(s: str) -> tuple[str, int]:
    """Remove an end tag whose element has no open start tag anywhere above
    it (the stray extra `</div>` on a shell page, which cascades to 'body
    must be terminated by the matching end-tag').

    Opt-in (--fix-stray-close). The rule is deliberately narrower than a
    nesting repair: a close is removed only when NOTHING by that name is
    open, so a merely mis-nested pair (`<div><span></div></span>`) is left
    exactly as written. Open-bookkeeping skips self-closed and void starts;
    a close whose name is open but not on top pops nothing (conservative:
    the stack may be stale, and under-popping only suppresses removals,
    never causes them); raw-text elements (script/style) are skipped to
    their end tag so JS/CSS text is never read as markup; the walk stops at
    an unclosed comment or CDATA opener, where the parser stops reading
    markup too.
    """
    stack: list[str] = []
    removals: list[tuple[int, int]] = []
    pos = 0
    while True:
        m = _STRAY_TOKEN_RE.search(s, pos)
        if m is None:
            break
        # An unclosed comment/CDATA opener between tokens owns the rest of
        # the document: no markup after it, so nothing left to judge.
        opener = s.rfind("<!--", pos, m.start())
        cdata_op = s.rfind("<![CDATA[", pos, m.start())
        if max(opener, cdata_op) != -1:
            break
        token = m.group(0)
        if token.startswith("<!--") or token.startswith("<![CDATA["):
            pos = m.end()
            continue
        if m.group(1) is not None:  # start tag
            name = m.group(1).lower()
            attrs = m.group(2)
            # the self-closing check runs FIRST (issue #48): `<script
            # src="a.js"/>` is a legal XML empty element with no closing tag
            # to find, and reading it as an unclosed raw-text element made
            # the scan leap to a later </script> (skipping every start tag
            # between, so their closers read "stray" and were deleted) or
            # abandon the scan outright
            if attrs.rstrip().endswith("/") or name in _VOID_NAMES:
                pos = m.end()
                continue
            if name in _RAW_TEXT_END:
                end = _RAW_TEXT_END[name].search(s, m.end())
                pos = end.end() if end else m.end()
                if not end:
                    break
                continue
            stack.append(name)
        else:  # end tag
            name = m.group(3).lower()
            if name in stack:
                if stack[-1] == name:
                    stack.pop()
            else:
                removals.append(m.span())
        pos = m.end()
    if not removals:
        return s, 0
    out: list[str] = []
    last = 0
    for start, end in removals:
        out.append(s[last:start])
        last = end
    out.append(s[last:])
    return "".join(out), len(removals)


# --fix-unclosed-inline (issue #267). The formatting elements whose whole effect
# is styling the text they hold. `a` is absent: where a link ends is meaning.
_FORMATTING = frozenset(
    "b i em strong u s strike small big sub sup tt code cite span".split()
)
_TEXT_BLOCKS = frozenset("p h1 h2 h3 h4 h5 h6 div li dt dd td th blockquote".split())


class _Frame:
    """One open element on the unclosed-inline walk."""

    __slots__ = ("name", "tag", "has_block")

    def __init__(self, name: str, tag: re.Match[str]):
        self.name = name
        self.tag = tag
        self.has_block = False


def fix_unclosed_inline(s: str) -> tuple[str, int]:
    """End a formatting element where its block ends, and put one that
    crosses its only block inside that block.

    Opt-in (--fix-unclosed-inline), for two shapes that are always a fatal
    parse error:

    - `<p><b>Text</p>`: the missing end tag is written before the block's own.
    - `<i><p>Text</i></p>`: the start tag moves inside the block, so the same
      text keeps the same formatting.

    The document is returned untouched when any other element is crossed or
    left open, or when an end tag later in the document could be the missing
    one: then the author's intended span is not known.
    """
    view = _mask_protected(s)
    stack: list[_Frame] = []
    open_names: Counter[str] = Counter()
    edits: list[tuple[int, int, str]] = []
    closed_here: set[str] = set()
    count = 0
    raw_until = 0
    for tag in _ANY_TAG_RE.finditer(view):
        if tag.start() < raw_until:
            continue
        name = tag[2].lower()
        if not tag[1]:
            if name in _TEXT_BLOCKS:
                for frame in reversed(stack):
                    if frame.has_block:
                        break  # and so do all the frames around it
                    frame.has_block = True
            if name in _VOID_NAMES or tag[0].endswith("/>"):
                continue
            if name in _RAW_TEXT_END:
                end = _RAW_TEXT_END[name].search(view, tag.end())
                if end is None:
                    return s, 0
                raw_until = end.end()
                continue
            stack.append(_Frame(name, tag))
            open_names[name] += 1
            continue
        if stack and stack[-1].name == name:
            stack.pop()
            open_names[name] -= 1
            continue
        if not open_names[name]:
            if name in closed_here:
                return s, 0  # this may be the end tag that was missing
            continue  # a stray end tag, --fix-stray-close's shape
        if name in _TEXT_BLOCKS:
            closers = []
            while stack[-1].name != name:
                frame = stack.pop()
                if frame.name not in _FORMATTING or frame.has_block:
                    return s, 0
                closers.append(f"</{frame.tag[2]}>")
                closed_here.add(frame.name)
                open_names[frame.name] -= 1
                count += 1
            stack.pop()
            open_names[name] -= 1
            edits.append((tag.start(), tag.start(), "".join(closers)))
            continue
        # A formatting end tag inside the one block its element opened around.
        inner, outer = stack[-1], stack[-2] if len(stack) > 1 else None
        after = _ANY_TAG_RE.search(view, tag.end())
        if (
            outer is None
            or outer.name != name
            or name not in _FORMATTING
            or inner.name not in _TEXT_BLOCKS
            or inner.has_block
            or _id_bearing(outer.tag[0])
            or view[outer.tag.end() : inner.tag.start()].strip()
            or after is None
            or not after[1]
            or after[2].lower() != inner.name
            or view[tag.end() : after.start()].strip()
        ):
            return s, 0
        edits.append((*outer.tag.span(), ""))
        edits.append((inner.tag.end(), inner.tag.end(), outer.tag[0]))
        del stack[-2]
        open_names[name] -= 1
        count += 1
    if not count or stack:
        return s, 0
    out, at = [], 0
    for start, end, new in sorted(edits):
        out += [s[at:start], new]
        at = end
    out.append(s[at:])
    return "".join(out), count


# --wrap-bare-xhtml (issue #267). A fragment opens with one of these; anything
# else (text, svg, a script) is not a page body and is left alone.
_FRAGMENT_START_RE = re.compile(
    r"\ufeff?\s*<(?:p|div|h[1-6]|blockquote|ul|ol|dl|table|pre|hr|a|b|i|em|strong|u"
    r"|small|span|img|br|center)(?=[\s/>])",
    re.IGNORECASE,
)
_DOCUMENT_MARKUP_RE = re.compile(
    r"<\?xml[\s?]|<!doctype\b|</?(?:html|head|body|frameset)(?=[\s/>])", re.IGNORECASE
)


def is_bare_fragment(s: str) -> bool:
    """True when a page is body markup alone, with no document around it."""
    return bool(
        _FRAGMENT_START_RE.match(s)
        and not _DOCUMENT_MARKUP_RE.search(_mask_protected(s))
    )


def wrap_bare_fragment(s: str, doctype: str, title: str) -> str:
    """Put the declaration, DOCTYPE, head and body around a bare fragment."""
    return (
        f'<?xml version="1.0" encoding="utf-8"?>\n{doctype}\n'
        '<html xmlns="http://www.w3.org/1999/xhtml">\n'
        f"<head>\n<title>{_xml_escape(title)}</title>\n</head>\n<body>\n"
        f"{s.removeprefix(chr(0xFEFF))}\n</body>\n</html>\n"
    )


# An attribute value whose closing quote is missing before the tag's own `>`:
# `<p class="footnote>` — the parser swallows everything up to the NEXT quote
# as the value, meets a `<` inside it, and dies with RSC-016 ("the value of
# attribute ... must not contain the '<' character"). The rewrite re-closes
# the quote at the `>` that was meant to end the tag. Three guards keep it
# off legal `>`-bearing values: the value is one bare word (no whitespace, no
# angle brackets, no quotes), the `>` must be followed by markup or text but
# NOT by a quote before the next `<` (`(?![^<]*")` — a real multi-line value
# closes somewhere quote-first), and only double-quoted values are judged.
_UNTERMINATED_ATTR_RE = re.compile(r"""(\s[\w:.-]+\s*=\s*")([^\s"<>]+)>(?![^<]*")""")


@_outside_protected
def fix_unterminated_attr(s: str) -> tuple[str, int]:
    """Close an attribute value left open to the tag's own `>`
    (`<p class="footnote>` -> `<p class="footnote">`, the RSC-016
    'must not contain the < character' fatal).

    Opt-in (--fix-unterminated-attr). Run it before --fix-stray-close: the
    stack walk needs real tag boundaries, and an unterminated value makes
    the start-tag matcher swallow markup into one pseudo-tag.
    """
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        count += 1
        return f'{m.group(1)}{m.group(2)}">'

    return _UNTERMINATED_ATTR_RE.sub(repl, s), count


# --fix-unbound-prefix (issue #9). One tokenizer walks the whole document so
# prefix scope can be tracked: comments, CDATA sections, PIs, and doctypes are
# consumed as opaque tokens (markup-looking text inside them must never touch
# the element stack), end tags and start tags carry their names. The
# quote-aware loops are possessive per the house convention: the three
# branches are mutually exclusive, so a failing candidate fails linearly.
_OPF_TOKEN_RE = re.compile(
    r"""<!--(?:(?!-->).)*+-->"""
    r"""|<!\[CDATA\[(?:(?!\]\]>).)*+\]\]>"""
    r"""|<\?(?:(?!\?>).)*+\?>"""
    r"""|<![^>]*+>"""
    r"""|</([A-Za-z_][\w.:-]*)((?:"[^"]*+"|'[^']*+'|[^>"'])*+)>"""
    r"""|<([A-Za-z_][\w.:-]*)((?:"[^"]*+"|'[^']*+'|[^>"'])*+)>""",
    re.DOTALL,
)
# Any quoted attribute (declarations and uses alike); group 3 is the value
# exactly as spelled in the document, re-emitted verbatim when binding.
_OPF_ATTR_RE = re.compile(r"""([A-Za-z_][\w.:-]*)\s*=\s*(["'])((?:(?!\2).)*+)\2""")
_OPF_NS = "http://www.idpf.org/2007/opf"
_DC_NS = "http://purl.org/dc/elements/1.1/"
# Pre-bound in every XML document; never candidates for binding.
_PREBOUND_PREFIXES = frozenset({"xml", "xmlns"})


def _unescape_attr(v: str) -> str:
    """The five predefined XML entities, the only escapes a namespace URI
    could legitimately carry."""
    for ent, ch in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'")):
        v = v.replace(ent, ch)
    return v.replace("&amp;", "&")


def fix_unbound_prefixes(opf: str) -> tuple[str, int]:
    """Bind an undeclared namespace prefix inline on each element that uses it.

    Calibre's embed_metadata writer has been observed to leave one dc: element
    carrying an attribute prefix (``ns0:scheme``) whose xmlns declaration never
    made it into the document: the declaration sits on a sibling, and XML scope
    ends at the sibling's end tag. A later writer build (Calibre 9.7.0, issue
    #22) leaves one dc: element's own ELEMENT prefix unbound the same way: it
    self-declares ``xmlns:dc`` on every dc: element but one, and that one
    (``<dc:date>``) dies with RSC-016. Both scars are the same defect — a
    prefix used where XML scope has no binding for it — and the repair is the
    shape the file's own healthy siblings already use: declare the prefix on
    the element that uses it, on its name or its attribute alike.

    The URI is evidence-based, never guessed: (1) the same prefix declared
    elsewhere in the document, every declaration agreeing on one URI; (2) the
    prefix declared nowhere, but the use site is Dublin Core under a package
    element that declares the OPF namespace — for an attribute, the carrying
    element is DC (its element prefix resolves to the DC namespace, or the
    literal ``dc:`` spelling when that is itself unbound) and the canonical
    EPUB 2 ``opf:scheme``/``opf:role`` shape names the OPF namespace; for an
    element, the literal ``dc:`` spelling IS the Dublin Core element, and its
    namespace is the DC one; (3) anything else refuses the whole document (an
    invented URI would be a guess, and a half-bound package is still fatal, so
    a partial fix would buy nothing). Declarations scoped to an ancestor (or
    to the element itself) satisfy the check without an edit, so clean
    documents are byte-identical.

    Opt-in (--fix-unbound-prefix). Runs on the OPF only: content documents
    have the invalid-attribute drop (--strip-bad-attrs) for the same defect
    class.
    """
    # Document-wide declaration evidence, prefix -> the URIs it is bound to.
    # Scanned over start-tag tokens only: a raw scan would also read
    # commented-out or prose-mentioned xmlns spellings, and a junk URI that
    # exists only inside a comment must never become binding evidence (nor
    # poison the agreement check against a real declaration).
    decl_uris: dict[str, set[str]] = {}
    for m in _OPF_TOKEN_RE.finditer(opf):
        if m.group(3) is None:
            continue
        for am in _OPF_ATTR_RE.finditer(m.group(4)):
            name = am.group(1)
            if name.startswith("xmlns:"):
                decl_uris.setdefault(name[len("xmlns:") :], set()).add(am.group(3))

    scope: list[tuple[str, dict[str, str]]] = []
    edits: list[tuple[int, str]] = []
    count = 0
    pkg_ns = False
    pkg_seen = False

    for m in _OPF_TOKEN_RE.finditer(opf):
        if m.group(3) is None:
            if m.group(1) is None:
                continue  # comment / CDATA / PI / doctype: opaque
            # End tag: pop to the matching start; a stray end tag with no
            # open element pops nothing. Mismatched nesting pops through
            # intermediate levels, which can only ever cause a redundant
            # inline re-declaration of a prefix that was still in scope,
            # never a semantic change: the evidence URI is document-wide,
            # so it equals whatever the dropped scope held.
            ename = m.group(1)
            for i in range(len(scope) - 1, -1, -1):
                if scope[i][0] == ename:
                    del scope[i:]
                    break
            continue

        name, body = m.group(3), m.group(4)
        # The possessive body loop always swallows a self-closing slash (the
        # [^>"'] catch-all is disjoint from `>` but not from `/`), so
        # self-closing is read off the body, never a group.
        slash = body.rstrip().endswith("/")
        decls: dict[str, str] = {}
        attr_names: list[str] = []
        default_uri = None
        for am in _OPF_ATTR_RE.finditer(body):
            aname = am.group(1)
            if aname == "xmlns":
                default_uri = am.group(3)
            elif aname.startswith("xmlns:"):
                decls[aname[len("xmlns:") :]] = am.group(3)
            else:
                attr_names.append(aname)
        if not pkg_seen and name.split(":")[-1] == "package":
            pkg_seen = True
            pkg_ns = any(
                u == _OPF_NS or _unescape_attr(u) == _OPF_NS
                for u in (default_uri, *decls.values())
                if u
            )
        # Push before the checks: the element's own declarations apply to its
        # own name and its own attributes alike.
        scope.append((name, decls))
        # (prefix, fallback) pairs awaiting a URI: every use site whose prefix
        # is unbound in scope. The fallback is the URI rule 2 names for that
        # use site, or "" when rule 2 has nothing to say (it needs a Dublin
        # Core use site under an OPF-namespaced package; anything else would
        # be a guess and refuses instead).
        elem_prefix, esep, _ = name.partition(":")
        elem_ns = None
        for _, d in reversed(scope):
            if elem_prefix in d:
                elem_ns = d[elem_prefix]
                break
        wanted: list[tuple[str, str]] = []
        # One declaration per prefix per start tag (XML forbids a duplicate
        # attribute): the element's own binding names the prefix for the
        # whole tag, so an attribute on the same tag never queues it again.
        pending: set[str] = set()
        if (
            esep
            and elem_prefix not in _PREBOUND_PREFIXES
            and not any(elem_prefix in d for _, d in scope)
        ):
            # The element's own name can carry the scar (issue #22): the
            # embed writer self-declares xmlns:dc on every dc: element but
            # one, and that element's own prefix is then unbound. A
            # dc:-prefixed element under an OPF-namespaced package is Dublin
            # Core by the spec, so its fallback URI is the DC namespace.
            fallback = _DC_NS if pkg_ns and elem_prefix == "dc" else ""
            wanted.append((elem_prefix, fallback))
            pending.add(elem_prefix)
        for aname in attr_names:
            prefix, sep, _ = aname.partition(":")
            if not sep or prefix in _PREBOUND_PREFIXES:
                continue
            if any(prefix in d for _, d in scope):
                continue
            if prefix in pending:
                continue
            # The canonical EPUB 2 attribute shape: opf:scheme/opf:role ride
            # on Dublin Core elements with the OPF namespace.
            fallback = (
                _OPF_NS
                if pkg_ns
                and (elem_ns == _DC_NS or (elem_ns is None and elem_prefix == "dc"))
                else ""
            )
            wanted.append((prefix, fallback))
            pending.add(prefix)
        binds: list[str] = []
        for prefix, fallback in wanted:
            uris = decl_uris.get(prefix)
            if uris is not None:
                if len(uris) != 1:
                    return opf, 0  # one prefix, two URIs: intent unreadable
                uri = next(iter(uris))
            elif fallback:
                uri = fallback
            else:
                return opf, 0  # no evidence: refuse the whole document
            binds.append(f' xmlns:{prefix}="{uri}"')
        if binds:
            # Insert directly after the element name, the position the
            # file's own healthy inline declarations occupy.
            edits.append((m.start(4), "".join(binds)))
            count += len(binds)
        if slash:
            scope.pop()

    for at, text in reversed(edits):
        opf = opf[:at] + text + opf[at:]
    return opf, count


# The always-on core for full (X)HTML content documents, in order: prolog and
# root-tag fixes first, then ampersand/entity normalization, then void
# self-closing. Exactly the five semantics-preserving well-formedness fixes the
# spec names, nothing else. Everything that adds markup, deletes attributes, or
# removes/restructures elements lives behind an explicit CLI flag (threaded through
# repair_epub), so the default pass can never change more than parsing requires.
# See spec.md "Transforms" and the per-flag sections.
HTML_TRANSFORMS = (
    strip_prolog_junk,
    drop_duplicate_xmlns,
    escape_bare_amp,
    fix_named_entities,
    self_close_void,
)

# A lighter set for XML sidecars (NCX): no HTML-specific element rewriting.
XML_TRANSFORMS = (
    strip_prolog_junk,
    escape_bare_amp,
    fix_named_entities,
    fix_ncx_playorder,
)


def apply_transforms(
    s: str, transforms: Iterable[Transform]
) -> tuple[str, dict[str, int]]:
    """Run a pipeline of transforms, returning the result and per-transform counts."""
    counts: dict[str, int] = {}
    for fn in transforms:
        s, n = fn(s)
        if n:
            counts[fn.__name__] = counts.get(fn.__name__, 0) + n
    return s, counts


def _scan_doctype_span(text: str) -> tuple[int, int] | None:
    """The exact (start, end) span of a DOCTYPE declaration, honouring the
    bracketed internal subset: a naive `[^>]*` stops at the first `>`, which
    a subset's conditional sections can carry. None when unterminated -- and
    a `<` met at bracket depth 0 before the closing `>` IS unterminated (the
    next tag has begun, so the declaration's true end is unknowable and the
    span must not swallow it)."""
    text = _mask_protected(text)
    m = re.search(r"<!DOCTYPE(?=\s)", text, re.IGNORECASE)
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


# Consume complete markup so text and attribute values cannot be mistaken for
# element names. The disjoint branches and possessive quantifiers also keep a
# truncated tag from backtracking across later markup.
_CONTENT_MARKUP_RE = re.compile(
    _PROTECTED_RE.pattern
    + r"|<!--.*\Z|<!\[CDATA\[.*\Z|<\?.*?(?:\?>|\Z)|<!DOCTYPE(?=\s)"
    + r"""|<(?P<close>/)?(?P<name>[a-zA-Z][\w:.-]*+)(?=[\s/>])"""
    + r"""(?:"[^"]*+"|'[^']*+'|[^<>"'])*+>""",
    re.IGNORECASE | re.DOTALL,
)
_RAW_TEXT_ELEMENTS = frozenset({"script", "style", "textarea", "title"})


def _iter_content_markup(text: str) -> Iterator[tuple[re.Match[str], int, str]]:
    """Yield markup, its end offset, and the body of any raw-text element.

    A raw-text opener consumes its whole body and closing tag. Comments,
    CDATA, processing instructions, and doctypes have no element name.
    """
    masked = None
    end = 0
    while tag := _CONTENT_MARKUP_RE.search(text, end):
        end = tag.end()
        body = ""
        name = tag["name"]
        if tag[0].upper() == "<!DOCTYPE":
            span = _scan_doctype_span(text[tag.start() :])
            end = tag.start() + span[1] if span else len(text)
        elif (
            name
            and not tag["close"]
            and not tag[0].endswith("/>")
            and name.lower().rsplit(":", 1)[-1] in _RAW_TEXT_ELEMENTS
        ):
            if masked is None:
                masked = _mask_protected(text)
            closer = re.compile(rf"</{re.escape(name)}\s*>", re.IGNORECASE)
            close = closer.search(masked, end)
            if close is not None:
                body = text[end : close.start()]
                end = close.end()
            else:
                end = len(text)
        yield tag, end, body


# A fully escaped closing tag can be intentionally displayed on its own.
# Require a fragment missing its opening bracket, at a text boundary.
_BROKEN_TAGS_RE = re.compile(r"(?<!\S)/[a-zA-Z]+&gt;", re.IGNORECASE)
_LITERAL_TEXT_ELEMENTS = frozenset({"code", "kbd", "pre", "samp", "var"})


def strip_broken_tags(text: str) -> tuple[str, int]:
    """Strip incomplete closing tags in prose, preserving literal examples."""
    if not _BROKEN_TAGS_RE.search(text):
        return text, 0

    parts: list[str] = []
    literal: list[str] = []
    count = 0
    end = 0

    def keep_or_strip(prose: str) -> str:
        nonlocal count
        if literal or "<" in prose:
            return prose
        while True:
            prose, stripped = _BROKEN_TAGS_RE.subn("", prose)
            if not stripped:
                break
            count += stripped
        return prose

    for tag, next_end, _ in _iter_content_markup(text):
        parts.append(keep_or_strip(text[end : tag.start()]))
        parts.append(text[tag.start() : next_end])
        end = next_end
        name = (tag["name"] or "").lower()
        if name.rsplit(":", 1)[-1] in _LITERAL_TEXT_ELEMENTS:
            if tag["close"]:
                if literal and name == literal[-1]:
                    literal.pop()
            elif not tag[0].endswith("/>"):
                literal.append(name)
    parts.append(keep_or_strip(text[end:]))
    return "".join(parts), count


# --strip-presentational-attrs: the 2026-11-04 family census's largest
# attribute slice. Every member is a deprecated presentational hint the
# XHTML 1.1 DTD rejects wherever it appears (align/valign/border/bgcolor/
# vspace/hspace/compact are element-agnostic presentation; the Amazon
# data-AmznRemoved family is scraper junk). Two members are ELEMENT-SCOPED
# because their names are legal elsewhere: body's link/vlink/alink/text/
# background color family (a `link` attribute on anything but <body> is a
# different beast), and type on the list elements (legal -- and load-bearing
# -- on <style>/<link>/<script>). HONEST CAVEAT, Brandon-approved 2026-11-04:
# these are presentational hints, and readers that honor them (bgcolor
# colors, align centers) render differently after the strip. Opt-in for
# exactly that reason; the gate measures the RSC-005 decrease.
_PRESENTATIONAL_ATTRS = frozenset(
    {
        "align",
        "valign",
        "border",
        "bgcolor",
        "vspace",
        "hspace",
        "compact",
        "data-amznremoved",
    }
)
_PRESENTATIONAL_BODY_ATTRS = frozenset({"link", "vlink", "alink", "text", "background"})
_PRESENTATIONAL_LIST_TAGS = frozenset({"ol", "ul", "li"})


@_outside_protected
def strip_presentational_attrs(s: str) -> tuple[str, int]:
    """Strip the deprecated presentational attributes (the 2026-11-04
    census's largest attribute family) from real start tags, plus the
    body-scoped color family on `<body>` and the marker-style `type` on
    list elements. See the set block above for the honesty note."""
    count = 0

    def scrub(m: re.Match) -> str:
        nonlocal count
        tag = m.group(0)
        element = re.match(r"<([A-Za-z][\w.:-]*)", tag)[1].lower()
        attrs = _PRESENTATIONAL_ATTRS
        if element == "body":
            attrs |= _PRESENTATIONAL_BODY_ATTRS
        elif element in _PRESENTATIONAL_LIST_TAGS:
            attrs |= {"type"}
        edits = [
            (start, end)
            for name, quote, _, start, end, _, _ in walk_attrs(tag, 1)
            if quote
            and (name.lower() in attrs or name.lower().startswith("data-amznremoved-"))
        ]
        for start, end in reversed(edits):
            tag = tag[:start].rstrip() + tag[end:]
        count += len(edits)
        return tag

    def run(t: str) -> tuple[str, int]:
        before = count
        # the delta, not the cumulative: outside_protected_map sums every
        # segment's return
        return _START_TAG_RE.sub(scrub, t), count - before

    return outside_protected_map(s, run)
