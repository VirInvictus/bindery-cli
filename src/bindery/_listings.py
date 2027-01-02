"""The code-listing and companion-file inventory (#322): what a technical
book presents as code, and which files and links go with it.

Read-only, and it reports only what the book states. A language or file name
appears when the markup or caption gives one; neither is inferred from the
code. What a listing is follows from its elements, classes, and prompts, and
everything that rests on less (a bare ``<pre>``, a monospace style, a picture
with a listing caption) is marked uncertain. Nothing runs, and no link is
followed.

The records hold positions, counts, and digests, never the code itself.
`listing_text` gives one chosen listing. Digests cover the decoded text
exactly, so a lost tab or a no-break space changes them; the notes say what
may already differ from what the author typed.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._archive import EpubArchive, resolve_href
from ._graph import _EXTERNAL_RE, manifest_items, scan_content
from ._verify import VOID_TAGS

if TYPE_CHECKING:
    from bindery._audit_book import Book

CONTRACT_VERSION = 1
MAX_LISTINGS = 5000
MAX_INLINE = 1000
MAX_LINKS = 1000
MAX_SHOWN_LINES = 200
MAX_SHOWN_CHARS = 20000
_MAX_LABEL = 160
_MAX_CSS_BYTES = 4 * 1024 * 1024

_INLINE_CODE = frozenset({"code", "samp", "kbd", "tt"})
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BLOCKS = _HEADINGS | frozenset(
    "address article aside blockquote body caption dd div dl dt figcaption figure "
    "footer header hr li main nav ol p section table td th tr ul".split()
)
_LANGUAGE_RE = re.compile(
    r"(?:^|\s)(?:language|lang|brush:?)[-:\s]\s*([\w+#.-]+)", re.I
)
_LANGUAGE_ATTRS = ("data-language", "data-lang", "data-code-language")
_FILENAME_ATTRS = ("data-filename", "data-file", "data-path")
_CODE_CLASS_RE = re.compile(
    r"(?:^|[\s_-])(?:source-?code|program-?listing|code-?(?:block|listing|area)"
    r"|listing|highlight|screen|hljs|prettyprint)(?:$|[\s_-])",
    re.I,
)
_TERMINAL_CLASS_RE = re.compile(
    r"(?:^|[\s_-])(?:console|terminal|shell-session|transcript|repl)(?:$|[\s_-])", re.I
)
_VERSE_RE = re.compile(r"(?:^|[\s:_-])(?:verse|poem|poetry|stanza)(?:$|[\s_-])", re.I)
_MATH_RE = re.compile(r"(?:^|[\s_-])(?:equation|math|formula)(?:$|[\s_-])", re.I)
_PSEUDO_RE = re.compile(r"(?:^|[\s_-])(?:algorithm|pseudo-?code)(?:$|[\s_-])", re.I)
_WRAPPER_RE = re.compile(
    "|".join(
        r.pattern
        for r in (_CODE_CLASS_RE, _TERMINAL_CLASS_RE, _VERSE_RE, _MATH_RE, _PSEUDO_RE)
    ),
    re.I,
)
_GUTTER_CLASS_RE = re.compile(r"line-?(?:no|nr|num|number)s?|gutter", re.I)
_PROMPT_RE = re.compile(
    r"^\s*(?:[$%]\s|>>>\s|\.\.\.\s|In ?\[\d*\]:|Out ?\[\d*\]:|PS [A-Z]:\\|[A-Z]:\\[^>]*>"
    r"|[\w.-]+@[\w.-]+[:~][^$#]*[$#]\s|irb\(|mysql>|sqlite>)"
)
_CAPTION_RE = re.compile(
    r"^(?:listing|example|program|code|snippet|algorithm|screen)\b[\s\u00a0]*"
    r"(?:\d|[A-Z][.\d-]|[:.])",
    re.I,
)
# "Example 4" before a picture is more often a worked example than code.
_IMAGE_CAPTION_RE = re.compile(
    r"^(?:listing|program|code|snippet|algorithm)\b[\s\u00a0]*(?:\d|[A-Z][.\d-]|[:.])",
    re.I,
)
_FILENAME_RE = re.compile(
    r"(?<![\w/.-])((?:[\w-]+/)*[\w-][\w.-]*\.[A-Za-z][\w+]{0,7})\b"
)
_MONO_RE = re.compile(
    r"font(?:-family)?\s*:[^;]*(?:monospace|courier|consolas|menlo|monaco|\bmono\b"
    r"|lucida console|typewriter)",
    re.I,
)
_WRAP_RE = re.compile(
    r"white-space\s*:\s*pre-(?:wrap|line)|(?:word-break|overflow-wrap|word-wrap)\s*:"
    r"\s*(?:break|anywhere)",
    re.I,
)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_SIMPLE_SELECTOR_RE = re.compile(r"(?:^|[\s>+~])([\w-]*)(?:\.([\w-]+))?\s*$")
_CONTINUATION_RE = re.compile("[\u21a9\u21aa\u21b5\u27a5\u2937\u21b3\u23ce]")
_GUTTER_RE = re.compile(r"^\s*(\d+)(?=\D|$)")

# What a code repository or sample download usually looks like.
_CODE_SUFFIXES = frozenset(
    ".bas .bash .bat .c .cc .clj .cpp .cs .csv .dart .el .ex .f90 .go .gradle .h .hpp "
    ".hs .ini .ipynb .java .jl .json .kt .lisp .lua .m .md .ml .pas .patch .php .pl "
    ".ps1 .py .r .rb .rs .scala .scm .sh .sql .swift .tcl .tex .toml .ts .txt .vb .yaml "
    ".yml .zip .tar .gz .tgz .bz2 .xz .7z .rar .jar".split()
)
_CODE_HOSTS = (
    "bitbucket.org codeberg.org codepen.io crates.io gist.github.com github.com "
    "gitlab.com jsfiddle.net npmjs.com pypi.org repl.it sourceforge.net sr.ht"
).split()
_URL_RE = re.compile(
    r"^(?:https?:)?//(?:[^/@]*@)?([^/:?#]+)[^?#]*?(\.[A-Za-z0-9]+)?(?:[?#]|$)"
)


@dataclass
class Listing:
    """One listing as it is read. `chunks` is the decoded text."""

    member: str
    offset: int
    element: str
    attrs: list[dict[str, str]]
    inline: bool
    heading: str
    chunks: list[str] = field(default_factory=list)
    inner: Counter[str] = field(default_factory=Counter)
    inner_attrs: list[dict[str, str]] = field(default_factory=list)
    caption: str = ""
    style: bool = False
    image: str = ""
    complete: bool = True

    @property
    def text(self) -> str:
        return "".join(self.chunks)


class _Styles:
    """Which simple selectors set a monospace font, or let lines wrap."""

    def __init__(self, sheets: list[str]) -> None:
        self.mono: set[tuple[str, str]] = set()
        self.wrap: set[tuple[str, str]] = set()
        for sheet in sheets:
            sheet = re.sub(r"/\*.*?\*/", "", sheet, flags=re.S)
            for selectors, body in _CSS_RULE_RE.findall(sheet):
                for found, rule in ((self.mono, _MONO_RE), (self.wrap, _WRAP_RE)):
                    if rule.search(body):
                        for selector in selectors.split(","):
                            m = _SIMPLE_SELECTOR_RE.search(selector.strip())
                            if m and (m[1] or m[2]):
                                found.add((m[1].lower(), m[2] or ""))

    @staticmethod
    def match(rules: set[tuple[str, str]], tag: str, attrs: dict[str, str]) -> bool:
        classes = ["", *attrs.get("class", "").split()]
        return any((t, c) in rules for t in ("", tag) for c in classes if t or c)


class _Walker(HTMLParser):
    """One document's listings, in order."""

    def __init__(self, member: str, text: str, styles: _Styles) -> None:
        super().__init__(convert_charrefs=True)
        self.member, self.styles = member, styles
        self.starts = [0, *(m.end() for m in re.finditer("\n", text))]
        self.found: list[Listing] = []
        self.monospace_spans = 0
        self._open: list[tuple[str, dict[str, str]]] = []
        # The listing being read, and how deep its element is.
        self._now: Listing | None = None
        self._depth = 0
        self._heading = ""
        # Text of the current block, for headings and captions.
        self._block: list[str] = []
        # The caption-like block, or listing, that the last edge ended.
        self._caption = ""
        self._last: Listing | None = None
        self._figures: list[dict[str, Any]] = []

    def _offset(self) -> int:
        line, column = self.getpos()
        return self.starts[line - 1] + column

    def _begin(self, tag: str, attrs: dict[str, str], *, inline: bool) -> Listing:
        # A wrapper such as <div class="highlight"> often carries the facts.
        around = [
            a
            for name, a in reversed(self._open[-2:])
            if name in ("div", "figure")
            and _WRAPPER_RE.search(a.get("class", "") + " " + a.get("epub:type", ""))
        ]
        listing = Listing(
            self.member,
            self._offset(),
            tag,
            [attrs, *(around if not inline else [])],
            inline,
            self._heading,
        )
        self._now, self._depth = listing, len(self._open)
        return listing

    def _finish(self) -> None:
        listing, self._now = self._now, None
        if listing is None or not (listing.text.strip() or listing.image):
            return
        if listing.inner["br"]:
            listing.inline = False  # it is set as lines of its own
        last = self._last
        if listing.style and last and last.style and not self._caption:
            # one listing set as a run of monospace paragraphs
            last.chunks += ["\n", *listing.chunks]
            last.inner["p"] += 1
            return
        if not listing.inline:
            listing.caption = self._caption
            self._caption, self._last = "", listing
            if self._figures:
                self._figures[-1]["listings"].append(listing)
        self.found.append(listing)

    def _edge(self, tag: str) -> None:
        """A block starts or ends: what was the text before it?"""
        text = " ".join("".join(self._block).split())
        self._block = []
        if not text:
            return
        if tag in _HEADINGS:
            self._heading = text[:_MAX_LABEL]
        short = len(text) <= _MAX_LABEL
        if tag != "figcaption" and short and _CAPTION_RE.match(text):
            if self._last is not None and not self._last.caption:
                self._last.caption = text
            else:
                self._caption = text
        elif tag == "figcaption" and self._figures:
            self._figures[-1]["caption"] = text[:_MAX_LABEL]
        else:
            self._caption = ""
        self._last = None

    def handle_starttag(self, tag: str, attrs_list: list) -> None:
        attrs = {name.lower(): value or "" for name, value in attrs_list}
        now = self._now
        if now is not None:
            now.inner[tag] += 1
            if attrs:
                now.inner_attrs.append(attrs)
            if tag == "br" or (
                # one element per line, as highlighters write it
                tag in _BLOCKS and now.text.strip() and not now.text.endswith("\n")
            ):
                now.chunks.append("\n")
        elif tag == "pre":
            self._edge("pre")
            self._begin(tag, attrs, inline=False)
        elif tag in _INLINE_CODE:
            self._begin(tag, attrs, inline=True)
        elif tag in _BLOCKS:
            self._edge(tag)
            if tag in ("p", "div", "td") and self._is_mono(tag, attrs):
                self._begin(tag, attrs, inline=False).style = True
        elif tag == "span" and self._is_mono(tag, attrs):
            self.monospace_spans += 1
        if tag == "figure":
            self._figures.append({"caption": "", "listings": [], "image": None})
        if tag == "img":
            self._image(attrs)
        if tag not in VOID_TAGS:
            self._open.append((tag, attrs))

    def _is_mono(self, tag: str, attrs: dict[str, str]) -> bool:
        return bool(_MONO_RE.search(attrs.get("style", ""))) or self.styles.match(
            self.styles.mono, tag, attrs
        )

    def _image(self, attrs: dict[str, str]) -> None:
        source = attrs.get("src", "")
        if not source or self._now is not None:
            return
        image = Listing(
            self.member, self._offset(), "img", [attrs], False, self._heading
        )
        image.image = source
        if _IMAGE_CAPTION_RE.match(alt := " ".join(attrs.get("alt", "").split())):
            image.caption = alt[:_MAX_LABEL]
            self.found.append(image)
        elif (
            _IMAGE_CAPTION_RE.match(self._caption) and not "".join(self._block).strip()
        ):
            image.caption, self._caption = self._caption, ""
            self.found.append(image)
        elif self._figures:
            self._figures[-1]["image"] = image

    def handle_endtag(self, tag: str) -> None:
        depth = next(
            (i for i in range(len(self._open) - 1, -1, -1) if self._open[i][0] == tag),
            None,
        )
        if depth is None:
            return
        del self._open[depth:]
        if self._now is not None and depth <= self._depth:
            self._now.complete = self._now.element == tag
            self._finish()
            if tag in _BLOCKS or tag == "pre":
                self._block = []
        elif self._now is None and tag in _BLOCKS:
            self._edge(tag)
        if tag == "figure" and self._figures:
            figure = self._figures.pop()
            for listing in figure["listings"]:
                listing.caption = listing.caption or figure["caption"]
            image = figure["image"]
            if (
                image
                and not figure["listings"]
                and _IMAGE_CAPTION_RE.match(figure["caption"])
            ):
                image.caption = figure["caption"]
                self.found.append(image)

    def handle_data(self, data: str) -> None:
        if self._open and self._open[-1][0] in ("script", "style", "title"):
            return
        if self._now is not None:
            self._now.chunks.append(data)
        if self._now is None or self._now.inline:
            self._block.append(data)

    def close(self) -> None:
        super().close()
        if self._now is not None:
            self._now.complete = False
            self._finish()


def _first(attrs: list[dict[str, str]], names: tuple[str, ...]) -> str:
    return next(
        (a[n].strip() for a in attrs for n in names if a.get(n, "").strip()), ""
    )


def _language(attrs: list[dict[str, str]]) -> str | None:
    if stated := _first(attrs, _LANGUAGE_ATTRS):
        return stated[:40]
    for each in attrs:
        if m := _LANGUAGE_RE.search(each.get("class", "")):
            return m[1][:40]
    return None


def _classify(listing: Listing, attrs: list[dict[str, str]]) -> tuple[str, list[str]]:
    """(kind, the evidence for it). A kind without evidence is uncertain."""
    names = " ".join(a.get("class", "") + " " + a.get("epub:type", "") for a in attrs)
    inner = listing.inner
    if listing.image:
        return "image", []
    if _VERSE_RE.search(names):
        return "verse", ["the markup says verse"]
    if inner["math"] or _MATH_RE.search(names):
        return "math", ["the markup says math"]
    if listing.inline:
        kinds = {"samp": "output", "kbd": "input"}
        return kinds.get(listing.element, "code"), [f"<{listing.element}>"]
    lines = [line for line in listing.text.splitlines() if line.strip()]
    prompts = sum(bool(_PROMPT_RE.match(line)) for line in lines)
    if _TERMINAL_CLASS_RE.search(names):
        return "transcript", ["the class says terminal"]
    if inner["kbd"] and inner["samp"]:
        return "transcript", ["<kbd> and <samp>"]
    if prompts:
        return "transcript", [f"{prompts} line(s) start with a prompt"]
    if inner["samp"] and not inner["code"]:
        return "output", ["<samp>"]
    if _PSEUDO_RE.search(names) or listing.caption.lower().startswith("algorithm"):
        return "pseudocode", ["the class or caption says algorithm"]
    if _language(attrs):
        return "code", ["a stated language"]
    if inner["code"]:
        return "code", ["<code>"]
    if _CODE_CLASS_RE.search(names):
        return "code", ["the class says listing"]
    if _CAPTION_RE.match(listing.caption):
        return "code", ["the caption"]
    return ("monospace" if listing.style else "preformatted"), []


def _notes(listing: Listing, attrs: list[dict[str, str]], styles: _Styles) -> list[str]:
    """What may differ between this text and what the author typed."""
    text, notes = listing.text, []
    lines = text.splitlines()
    body = [line for line in lines if line.strip()]
    indents = [line[: len(line) - len(line.lstrip(" \t\u00a0"))] for line in body]
    if any("\t" in i for i in indents) and any(" " in i for i in indents):
        notes.append("mixes tabs and spaces")
    if "\u00a0" in text:
        notes.append("has no-break spaces")
    if re.search("[\u200b\u200c\u200d\u2060\ufeff\u00ad]", text):
        notes.append("has invisible characters")
    if re.search("[\u2018\u2019\u201c\u201d]", text):
        notes.append("has curly quotes")
    if listing.inner["br"]:
        notes.append("line breaks come from <br>")
    elif not listing.style and _BLOCKS & listing.inner.keys():
        notes.append("line breaks come from elements")
    if listing.style:
        notes.append("each paragraph is taken as a line")
        if not any(indents) and len(body) > 1:
            notes.append("indentation may come from styles")
    if "\ufffd" in text:
        notes.append("has undecodable characters")
    numbers = [int(m[1]) for line in body if (m := _GUTTER_RE.match(line))]
    counted = len(numbers) > 2 and len(numbers) == len(body)
    if counted and all(b - a in (1, 5, 10) for a, b in pairwise(numbers)):
        notes.append("line numbers are part of the text")
    elif any(_GUTTER_CLASS_RE.search(a.get("class", "")) for a in listing.inner_attrs):
        notes.append("line numbers are part of the text")
    if _CONTINUATION_RE.search(text):
        notes.append("has marks for wrapped lines")
    if any(styles.match(styles.wrap, listing.element, a) for a in attrs[:1]):
        notes.append("long lines wrap on screen")
    if listing.inner["img"]:
        notes.append("contains pictures")
    if not listing.complete:
        notes.append("its element is not closed correctly")
    return notes


def _indentation(text: str) -> str:
    kinds = {
        "tabs" if line[0] == "\t" else "spaces"
        for line in text.splitlines()
        if line[:1] in ("\t", " ", "\u00a0") and line.strip()
    }
    return kinds.pop() if len(kinds) == 1 else "mixed" if kinds else "none"


def _sheets(path: Path, book: Book) -> tuple[list[str], list[str]]:
    """The book's stylesheets, and the ones that could not be read."""
    sheets, unread = [], []
    with EpubArchive(path, cache_bytes=0) as archive:
        for name in dict.fromkeys(book.names):
            if not name.lower().endswith(".css"):
                continue
            try:
                if archive.getinfo(name).file_size > _MAX_CSS_BYTES:
                    raise ValueError
                sheets.append(archive.read(name).decode("utf-8", "replace"))
            except Exception:
                unread.append(name)
    return sheets, unread


def _read(path: Path, book: Book) -> tuple[list[Listing], dict[str, Any], _Styles]:
    sheets, unread = _sheets(path, book)
    styles = _Styles(sheets)
    listings: list[Listing] = []
    spans, partial = 0, []
    documents = {doc: book.docs.get(doc, "") for doc in book.spine}
    documents.update(book.extra_docs)
    for member, text in documents.items():
        walker = _Walker(member, text, styles)
        try:
            walker.feed(text)
            walker.close()
        except Exception:
            partial.append(member)
        listings += sorted(walker.found, key=lambda row: row.offset)
        spans += walker.monospace_spans
    missing = [doc for doc, text in documents.items() if not text]
    coverage = {
        "documents": len(documents),
        "unreadable": missing,
        "partly_read": partial,
        "unlisted_documents_truncated": book.extra_docs_truncated,
        "stylesheets_unread": unread,
        "monospace_spans": spans,
    }
    return listings, coverage, styles


def _number(listings: list[Listing]) -> list[tuple[str, Listing]]:
    """Block listings are L1, L2, and so on; inline ones are C1, C2."""
    counts: Counter[str] = Counter()
    rows = []
    for listing in listings:
        letter = "C" if listing.inline else "L"
        counts[letter] += 1
        rows.append((f"{letter}{counts[letter]}", listing))
    return rows


def inventory(path: Path, book: Book) -> dict[str, Any]:
    """Every listing, companion file, and code link, without any code."""
    listings, coverage, styles = _read(path, book)
    spine = {doc: i for i, doc in reversed(list(enumerate(book.spine)))}
    blocks, inline = [], []
    seen: dict[str, str] = {}
    elements: Counter[str] = Counter()
    for name, listing in _number(listings):
        attrs = [*listing.attrs, *listing.inner_attrs]
        kind, evidence = _classify(listing, attrs)
        text = listing.text
        digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
        row: dict[str, Any] = {
            "id": name,
            "kind": kind,
            "uncertain": not evidence,
            "evidence": evidence,
            "member": listing.member,
            "spine_index": spine.get(listing.member),
            "offset": listing.offset,
            "element": listing.element,
            "heading": listing.heading or None,
        }
        if listing.inline:
            elements[listing.element] += 1
            inline.append(row | {"chars": len(text), "text_sha256": digest})
            continue
        row["caption"] = listing.caption or None
        row["language"] = _language(attrs)
        row["filename"] = _filename(listing, attrs)
        if listing.image:
            row["image"] = resolve_href(
                listing.image, posixpath.dirname(listing.member)
            )
            row["notes"] = ["the text is only in a picture"]
        else:
            row |= {
                "lines": len(text.strip("\r\n").splitlines()),
                "chars": len(text),
                "indentation": _indentation(text),
                "text_sha256": digest,
                "same_text_as": seen.get(digest),
                "notes": _notes(listing, attrs, styles),
            }
            seen.setdefault(digest, name)
        blocks.append(row)
    return {
        "contract_version": CONTRACT_VERSION,
        "listings": _bounded(blocks, MAX_LISTINGS),
        "inline": _bounded(inline, MAX_INLINE) | {"elements": dict(elements)},
        **_companions(path, book),
        "coverage": coverage,
    }


def _bounded(rows: list[dict[str, Any]], most: int) -> dict[str, Any]:
    return {"count": len(rows), "records": rows[:most], "truncated": len(rows) > most}


def _filename(listing: Listing, attrs: list[dict[str, str]]) -> str | None:
    if stated := _first(attrs, _FILENAME_ATTRS):
        return stated[:_MAX_LABEL]
    m = _FILENAME_RE.search(listing.caption)
    return m[1] if m else None


def _companions(path: Path, book: Book) -> dict[str, Any]:
    """Files in the book that look like samples or downloads, and the links
    that lead to such files. No link is opened."""
    declared = {
        item.path: item.media_type for item in manifest_items(book.opf, book.opf_path)
    }
    linked: dict[str, set[str]] = {}
    links, external = [], 0
    names = set(book.names)
    for member, text in {**book.docs, **book.extra_docs}.items():
        if not text:
            continue
        for reference in scan_content(text).refs:
            target = reference["target"].strip()
            if reference["kind"] != "a" or not target or target.startswith("#"):
                continue
            row = {"from": member, "target": target[:500]}
            if problem := _unsafe(target, member):
                links.append(row | {"status": "unsafe", "reason": problem})
            elif _EXTERNAL_RE.match(target):
                m = _URL_RE.match(target)
                external += bool(m)
                if m and _is_code_url(m[1].lower(), (m[2] or "").lower()):
                    links.append(row | {"status": "external", "reason": "not opened"})
            else:
                bare = re.split(r"[?#]", target, maxsplit=1)[0]
                where = resolve_href(bare, posixpath.dirname(member))
                linked.setdefault(where, set()).add(member)
                if where not in names and _suffix(where) in _CODE_SUFFIXES:
                    links.append(
                        row | {"status": "missing", "reason": "not in the book"}
                    )
    files = []
    with EpubArchive(path, cache_bytes=0) as archive:
        for name in sorted(names):
            if name.startswith("META-INF/") or name == "mimetype":
                continue
            if name.endswith("/") or _suffix(name) not in _CODE_SUFFIXES:
                continue
            files.append(
                {
                    "path": name,
                    "bytes": archive.getinfo(name).file_size,
                    "media_type": declared.get(name),
                    "linked_from": sorted(linked.get(name, ())),
                }
            )
    return {
        "companions": _bounded(files, MAX_LINKS),
        "links": _bounded(links, MAX_LINKS) | {"external_total": external},
    }


def _suffix(path: str) -> str:
    return posixpath.splitext(path)[1].lower()


def _is_code_url(host: str, suffix: str) -> bool:
    known = any(host == h or host.endswith("." + h) for h in _CODE_HOSTS)
    return known or suffix in _CODE_SUFFIXES


def _unsafe(target: str, member: str) -> str:
    """Why a link should not be followed, or an empty string."""
    scheme = re.match(r"([a-zA-Z][\w+.-]*):", target)
    if re.match(r"[a-zA-Z]:[\\/]", target) or target.startswith("\\\\"):
        return "names a file on a computer"
    if scheme and scheme[1].lower() in ("file", "javascript", "vbscript", "data"):
        return f"is a {scheme[1].lower()}: address"
    if scheme or target.startswith("//"):
        return ""
    if target.startswith("/"):
        return "names a file on a computer"
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(member), target))
    return "leads outside the book" if joined.startswith("../") else ""


def listing_text(path: Path, book: Book, name: str) -> tuple[str, bool] | None:
    """(the text of one listing, whether it was cut short), or None when the
    book has no listing of that name."""
    for found, listing in _number(_read(path, book)[0]):
        if found == name:
            lines = listing.text.strip("\r\n").splitlines()
            text = "\n".join(lines[:MAX_SHOWN_LINES])
            cut = len(lines) > MAX_SHOWN_LINES or len(text) > MAX_SHOWN_CHARS
            return text[:MAX_SHOWN_CHARS], cut
    return None


def printable(text: str) -> str:
    """`text` with control characters spelled out, so a book cannot send
    commands to the terminal."""
    return "".join(
        ch
        if ch in "\n\t" or ch.isprintable() or ch == "\u00a0"
        else f"\\x{ord(ch):02x}"
        for ch in text
    )
