"""Rendering evidence for an edit (#321): does the same text still look the
same?

`verify` proves that the words survived. It cannot see that a cut changed
which paragraph is ``:first-child``, restarted a counter, or lost a font.
This module lays out the documents an edit touched in an installed browser,
before and after, lines up the same passages, and compares what the browser
computed for each: fonts, indents, alignment, direction, generated text, and
picture sizes. For a fixed-layout book it compares positions too.

It is evidence from one browser at one size, not proof for every reading
app, and the report says so. What could not be lined up or rendered is
``unproven``, never passed as the same.
"""

from __future__ import annotations

import base64
import hashlib
import posixpath
import re
from collections import deque
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ._archive import EpubArchive, resolve_href
from ._audit_book import Book, load_book
from ._browser import ORIGIN, Browser, BrowserError, find_browser
from ._capabilities import classify_profile
from ._graph import manifest_items
from ._protection import require_repairable
from ._verify import _align, _Unit

CONTRACT_VERSION = 1
DEFAULT_VIEWPORT = (800, 1200)
MAX_DOCUMENTS = 200
MAX_RECORDS = 1000
MAX_SCREENSHOTS = 20
_DOCUMENT_SECONDS = 60
_EXCERPT = 80
# Layout rounds to fractions of a pixel, so less than this is no change.
_TOLERANCE = 1.0

_BLOCK_STYLES = (
    "text-align",
    "text-indent",
    "line-height",
    "white-space-collapse",
    "text-wrap-mode",
    "direction",
    "writing-mode",
    "text-orientation",
    "list-style-type",
    "break-before",
    "break-after",
    "break-inside",
    "margin-top",
    "margin-bottom",
    "float",
    "opacity",
)
_TEXT_STYLES = (
    "font-family",
    "font-size",
    "font-weight",
    "font-style",
    "font-variant-caps",
    "color",
    "text-transform",
    "text-decoration-line",
    "vertical-align",
    "letter-spacing",
    "word-spacing",
    "unicode-bidi",
    "text-emphasis-style",
    "visibility",
)
_OTHER = (
    "background",
    "font-used",
    "generated-text",
    "image",
    "image-size",
    "missing-file",
    "page-order",
    "position",
)
KINDS = tuple(sorted({*_BLOCK_STYLES, *_TEXT_STYLES, *_OTHER}))
_STYLES = ("display", "background-color", *_BLOCK_STYLES, *_TEXT_STYLES)
_AT = {name: i for i, name in enumerate(_STYLES)}
_REPLACED = frozenset({"img", "image", "svg", "video", "audio", "object", "iframe"})
_HTML = frozenset({"application/xhtml+xml", "text/html", "image/svg+xml"})
_TYPES = {
    ".css": "text/css",
    ".gif": "image/gif",
    ".htm": "application/xhtml+xml",
    ".html": "application/xhtml+xml",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".otf": "font/otf",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ttf": "font/ttf",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".xhtml": "application/xhtml+xml",
}


@dataclass
class Block:
    """One laid-out block: its words, and how the browser set them."""

    document: str
    index: int
    bounds: list[float]
    style: dict[str, str]
    text: str = ""
    # (characters, text styles), in order
    runs: list[tuple[int, dict[str, str]]] = field(default_factory=list)
    generated: str = ""
    # (digest of the picture, width, height)
    images: list[tuple[str, float, float]] = field(default_factory=list)

    @property
    def key(self) -> str:
        pictures = " ".join(digest for digest, _w, _h in self.images)
        return self.text or f"\ufffc{pictures}"

    @property
    def excerpt(self) -> str:
        return self.text[:_EXCERPT] or "(picture)"


class _Side:
    """One of the two books, and what was seen of it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.book: Book = load_book(path)
        self.archive = EpubArchive(path, cache_bytes=0)
        items = manifest_items(self.book.opf, self.book.opf_path)
        self.types = {item.path: item.media_type.lower() for item in items}
        require_repairable(self.archive, self.types)
        self.names = set(self.archive.namelist())
        self.digests = {
            name: self._digest(name) for name in self.names if not name.endswith("/")
        }
        self.spine = list(dict.fromkeys(self.book.spine))
        self.blocks: list[Block] = []
        self.missing: set[str] = set()
        self.blocked: set[str] = set()
        self.failed: dict[str, str] = {}
        self.rendered: list[str] = []

    def _digest(self, name: str) -> str:
        try:
            return hashlib.sha256(self.archive.read(name)).hexdigest()
        except Exception:
            return "unreadable"

    def serve(self, path: str) -> tuple[str, bytes] | None:
        if path not in self.names:
            return None
        kind = self.types.get(path) or _TYPES.get(posixpath.splitext(path)[1].lower())
        try:
            return kind or "application/octet-stream", self.archive.read(path)
        except Exception:
            return None

    def resources(self) -> dict[str, str]:
        """Every file that can change how a document looks."""
        skip = {*self.spine, self.book.opf_path, self.book.nav, self.book.ncx_path}
        return {
            name: digest
            for name, digest in self.digests.items()
            if name not in skip
            and not name.startswith("META-INF/")
            and name != "mimetype"
            and self.types.get(name) not in ("application/xhtml+xml", "text/html")
        }


def _url(path: str) -> str:
    return ORIGIN + quote(path)


def _is_inline(display: str) -> bool:
    return (
        display.startswith("inline")
        or "ruby" in display
        or "math" in display
        or display == "contents"
    )


def _read_blocks(browser: Browser, side: _Side, document: str) -> list[Block]:
    """Every block of the loaded page that holds text or a picture itself."""
    snapshot = browser.call(
        "DOMSnapshot.captureSnapshot", {"computedStyles": list(_STYLES)}
    )
    strings = snapshot["strings"]
    page = snapshot["documents"][0]
    nodes, layout = page["nodes"], page["layout"]
    parents = nodes["parentIndex"]
    names = [strings[i].lower() for i in nodes["nodeName"]]
    values = nodes["nodeValue"]
    pseudo = set(nodes["pseudoType"]["index"])
    styles: dict[int, list[int]] = {}
    bounds: dict[int, list[float]] = {}
    for node, style, box in zip(
        layout["nodeIndex"], layout["styles"], layout["bounds"], strict=True
    ):
        if style and node not in styles:
            styles[node], bounds[node] = style, box
    if "parsererror" in names:
        raise BrowserError("the browser cannot parse this document")

    def value(node: int, name: str) -> str:
        return strings[styles[node][_AT[name]]]

    holders: dict[int, int | None] = {}

    def holder(node: int) -> int | None:
        """The block a node is set in, or None inside a drawing."""
        path = []
        while node >= 0 and node not in holders:
            path.append(node)
            if names[node] == "svg":
                holders[node] = None
            elif node in styles and not _is_inline(value(node, "display")):
                holders[node] = node
            else:
                node = parents[node]
        found = holders.get(node) if node >= 0 else None
        for each in path:
            holders.setdefault(each, found)
        return found

    def background(node: int) -> str:
        while node >= 0:
            if node in styles:
                color = value(node, "background-color")
                if color not in ("rgba(0, 0, 0, 0)", "transparent"):
                    return color
            node = parents[node]
        return "none"

    blocks: dict[int, Block] = {}
    longest: dict[tuple[str, str, str], tuple[int, int]] = {}

    def block_of(node: int) -> Block | None:
        home = holder(node)
        if home is None:
            return None
        if home not in blocks:
            style = {name: value(home, name) for name in _BLOCK_STYLES}
            if value(home, "display") != "list-item":
                del style["list-style-type"]
            style["background"] = background(home)
            ends = ("left", "right")
            if style["direction"] == "rtl":
                ends = ends[::-1]
            sides = dict(zip(("start", "end"), ends, strict=True))
            style["text-align"] = sides.get(style["text-align"], style["text-align"])
            blocks[home] = Block(document, 0, bounds[home], style)
        return blocks[home]

    for at, node in enumerate(layout["nodeIndex"]):
        text = layout["text"][at]
        name = names[node]
        if node in pseudo:
            if text >= 0 and (block := block_of(parents[node])):
                block.generated += strings[text]
        elif name == "#text":
            block = block_of(parents[node])
            if block is None or values[node] < 0 or node not in styles:
                continue
            words = re.sub(r"\s+", " ", strings[values[node]])
            if not block.text or block.text.endswith(" "):
                words = words.lstrip(" ")
            if not words:
                continue
            look = {key: value(node, key) for key in _TEXT_STYLES}
            if parents[node] in styles:
                # Text has no alignment of its own to report.
                look["vertical-align"] = value(parents[node], "vertical-align")
            font = (look["font-family"], look["font-weight"], look["font-style"])
            if len(words) > longest.get(font, (0, 0))[0]:
                longest[font] = (len(words), parents[node])
            block.text += words
            block.runs.append((len(words), look))
        elif name in _REPLACED and (
            block := block_of(parents[node] if name == "svg" else node)
        ):
            _x, _y, width, height = bounds.get(node, [0, 0, 0, 0])
            block.images.append(
                (_picture(nodes, strings, node, side, document), width, height)
            )
    used = _fonts_used(browser, nodes, longest)
    found = [b for _n, b in sorted(blocks.items()) if b.text.strip() or b.images]
    for index, block in enumerate(found):
        block.index = index
        block.generated = " ".join(block.generated.split())
        extra = len(block.text) - len(block.text.rstrip())
        block.text = block.text.rstrip()
        if extra and block.runs:
            size, look = block.runs[-1]
            block.runs[-1] = (size - extra, look)
        for _size, look in block.runs:
            font = (look["font-family"], look["font-weight"], look["font-style"])
            look["font-used"] = used.get(font, "unknown")
    return found


def _picture(
    nodes: dict[str, Any], strings: list[str], node: int, side: _Side, document: str
) -> str:
    """What identifies a picture: the digest of its file, or of its markup."""
    pairs = nodes["attributes"][node]
    attrs = {
        strings[name]: strings[value]
        for name, value in zip(pairs[::2], pairs[1::2], strict=True)
    }
    source = next(
        (attrs[k] for k in ("src", "data", "xlink:href", "href") if attrs.get(k)), ""
    )
    if source and not source.startswith("data:"):
        path = resolve_href(source, posixpath.dirname(document))
        return side.digests.get(path, "missing")[:16]
    attrs.pop("id", None)
    return hashlib.sha256(repr(sorted(attrs.items())).encode()).hexdigest()[:16]


def _fonts_used(
    browser: Browser,
    nodes: dict[str, Any],
    longest: dict[tuple[str, str, str], tuple[int, int]],
) -> dict[tuple[str, str, str], str]:
    """The font the browser really drew each requested font with."""
    if not longest:
        return {}
    fonts = list(longest)
    browser.call("DOM.getDocument", {"depth": 0})
    backend = [nodes["backendNodeId"][longest[font][1]] for font in fonts]
    ids = browser.call(
        "DOM.pushNodesByBackendIdsToFrontend", {"backendNodeIds": backend}
    )["nodeIds"]
    used = {}
    for font, node in zip(fonts, ids, strict=True):
        if not node:
            continue
        found = browser.call("CSS.getPlatformFontsForNode", {"nodeId": node})["fonts"]
        if found:
            most = max(found, key=lambda row: row["glyphCount"])
            where = "from the book" if most["isCustomFont"] else "installed"
            used[font] = f"{most['familyName']} ({where})"
    return used


def _render(browser: Browser, side: _Side, documents: list[str]) -> None:
    browser.serve = side.serve
    for document in documents:
        try:
            browser.open(document, _url(document), seconds=_DOCUMENT_SECONDS)
            side.blocks += _read_blocks(browser, side, document)
            side.rendered.append(document)
        except BrowserError as e:
            if browser.stopped:
                raise
            side.failed[document] = str(e)
        side.missing |= {p for p in browser.missing if p != "favicon.ico"}
        side.blocked |= set(browser.blocked)


def _pairs(a: list[Block], b: list[Block]) -> list[tuple[int, int]]:
    """The same passages on both sides, in place first and then moved."""
    units = [
        [_Unit(block.document, block.index, "block", block.key) for block in side]
        for side in (a, b)
    ]
    matched = [(i, j) for i, j in _align(*units)[6] if a[i].key == b[j].key]
    left_a = set(range(len(a))) - {i for i, _j in matched}
    waiting: dict[str, deque[int]] = {}
    for j in sorted(set(range(len(b))) - {j for _i, j in matched}):
        waiting.setdefault(b[j].key, deque()).append(j)
    for i in sorted(left_a):
        if waiting.get(a[i].key):
            matched.append((i, waiting[a[i].key].popleft()))
    return sorted(matched)


def _compare(a: Block, b: Block, *, fixed: bool) -> dict[str, tuple[str, str]]:
    """{what changed: (before, after)} for one passage."""
    found: dict[str, tuple[str, str]] = {}

    def note(kind: str, before: object, after: object) -> None:
        if before != after:
            found.setdefault(kind, (str(before), str(after)))

    for name in a.style.keys() | b.style.keys():
        note(name, a.style.get(name, "none"), b.style.get(name, "none"))
    note("generated-text", a.generated, b.generated)
    edges = sorted({0, *_ends(a.runs), *_ends(b.runs)})
    for start, _end in pairwise(edges):
        before, after = _look(a.runs, start), _look(b.runs, start)
        if before is not after:
            for name in before.keys() & after.keys():
                note(name, before[name], after[name])
    note("image", [i[0] for i in a.images], [i[0] for i in b.images])
    if "image" not in found:
        for (_d, *before), (_e, *after) in zip(a.images, b.images, strict=True):
            if _differs(before, after):
                note("image-size", _size(before), _size(after))
    # Reflowing text has no height worth comparing, only its left and right edge.
    parts = (0, 1, 2, 3) if fixed else (0, 2)
    before, after = ([block.bounds[i] for i in parts] for block in (a, b))
    if _differs(before, after):
        note("position", _place(before), _place(after))
    return found


def _ends(runs: list[tuple[int, dict[str, str]]]) -> list[int]:
    total, ends = 0, []
    for size, _styles in runs:
        total += size
        ends.append(total)
    return ends


def _look(runs: list[tuple[int, dict[str, str]]], at: int) -> dict[str, str]:
    for size, look in runs:
        if at < size:
            return look
        at -= size
    return {}


def _differs(before: list[float], after: list[float]) -> bool:
    return any(abs(x - y) > _TOLERANCE for x, y in zip(before, after, strict=True))


def _size(pair: list[float]) -> str:
    return " x ".join(f"{n:.0f}" for n in pair)


def _place(box: list[float]) -> str:
    names = ("left", "width") if len(box) == 2 else ("left", "top", "width", "height")
    return ", ".join(f"{name} {n:.0f}" for name, n in zip(names, box, strict=True))


def compare_rendering(
    source: Path,
    candidate: Path,
    *,
    browser_path: str | None = None,
    viewport: tuple[int, int] = DEFAULT_VIEWPORT,
    expect: frozenset[str] = frozenset(),
    max_documents: int = MAX_DOCUMENTS,
    screenshots: Path | None = None,
) -> dict[str, Any]:
    """Render what differs between two books and compare the same passages.
    Raises ProtectedBook for a book that may not be opened this way."""
    a, b = _Side(source), _Side(candidate)
    found = find_browser(browser_path)
    base = {"contract_version": CONTRACT_VERSION, "coverage": _coverage(a, b)}
    if found is None:
        reason = "no Chrome or Chromium was found"
        return base | {"status": "skipped", "reason": reason, "verdict": "unproven"}
    fixed = all("fixed-layout" in _variants(side.book) for side in (a, b))
    same_look = a.resources() == b.resources()
    unchanged = {
        name
        for name in set(a.spine) & set(b.spine)
        if same_look and a.digests.get(name) == b.digests.get(name)
    }
    wanted = [[d for d in side.spine if d not in unchanged] for side in (a, b)]
    pictures: list[str] = []
    try:
        with Browser(found, width=viewport[0], height=viewport[1]) as browser:
            version = browser.version
            for side, documents in zip((a, b), wanted, strict=True):
                _render(browser, side, documents[:max_documents])
            pairs = _pairs(a.blocks, b.blocks)
            records = _records(a, b, pairs, expect, fixed=fixed)
            if screenshots is not None:
                pictures = _photograph(browser, a, b, records, screenshots)
    except BrowserError as e:
        return base | {"status": "skipped", "reason": str(e), "verdict": "unproven"}
    for row in records:
        row.pop("_pair", None)
    unpaired = [
        [
            {"document": block.document, "block": block.index, "text": block.excerpt}
            for i, block in enumerate(side.blocks)
            if i not in {pair[at] for pair in pairs}
        ]
        for at, side in enumerate((a, b))
    ]
    skipped = [
        [*side.failed, *documents[max_documents:]]
        for side, documents in zip((a, b), wanted, strict=True)
    ]
    unexpected = sum(row["unexpected"] for row in records)
    if unexpected:
        verdict = "changed"
    elif any(unpaired) or any(skipped):
        verdict = "unproven"
    else:
        verdict = "expected" if records else "same"
    return base | {
        "status": "compared",
        "reason": "",
        "verdict": verdict,
        "environment": {
            "browser": version,
            "viewport": list(viewport),
            "locale": "en-US",
            "fonts": sorted(
                {
                    look["font-used"]
                    for side in (a, b)
                    for block in side.blocks
                    for _size, look in block.runs
                }
            ),
            "scripts": False,
            "network": False,
        },
        "layout": "fixed" if fixed else "reflowable",
        "expected_kinds": sorted(expect),
        "documents": {
            "unchanged": len(unchanged),
            "source_rendered": len(a.rendered),
            "candidate_rendered": len(b.rendered),
            "source_not_rendered": skipped[0],
            "candidate_not_rendered": skipped[1],
            "failures": {**a.failed, **b.failed},
        },
        "passages": {
            "source": len(a.blocks),
            "candidate": len(b.blocks),
            "compared": len(pairs),
            "only_in_source": _bounded(unpaired[0]),
            "only_in_candidate": _bounded(unpaired[1]),
        },
        "changes": _bounded(records) | {"unexpected": unexpected},
        "summary": _bounded(_summary(records)),
        "addresses_refused": sorted(a.blocked | b.blocked)[:100],
        "screenshots": pictures,
    }


def _bounded(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "count": len(rows),
        "records": rows[:MAX_RECORDS],
        "truncated": len(rows) > MAX_RECORDS,
    }


def _variants(book: Book) -> list[str]:
    return classify_profile(book)["variants"]


def _records(
    a: _Side,
    b: _Side,
    pairs: list[tuple[int, int]],
    expect: frozenset[str],
    *,
    fixed: bool,
) -> list[dict[str, Any]]:
    def row(where: dict[str, Any], changes: dict[str, tuple[str, str]]) -> dict:
        return where | {
            "changes": [
                {
                    "kind": kind,
                    "before": before,
                    "after": after,
                    "expected": kind in expect,
                }
                for kind, (before, after) in sorted(changes.items())
            ],
            "unexpected": not expect.issuperset(changes),
        }

    records = []
    for name in sorted(b.missing - a.missing):
        records.append(row({"file": name}, {"missing-file": ("shown", "missing")}))
    if fixed:
        order = [[d for d in s.spine if d in {*a.spine} & {*b.spine}] for s in (a, b)]
        if order[0] != order[1]:
            at = next(i for i, (x, y) in enumerate(zip(*order, strict=True)) if x != y)
            change = {"page-order": (order[0][at], order[1][at])}
            records.append(row({"page": at + 1}, change))
    for i, j in pairs:
        before, after = a.blocks[i], b.blocks[j]
        if changes := _compare(before, after, fixed=fixed):
            where = {
                "source": {"document": before.document, "block": before.index},
                "candidate": {"document": after.document, "block": after.index},
                "text": before.excerpt,
                "_pair": (before, after),
            }
            records.append(row(where, changes))
    return records


def _photograph(
    browser: Browser, a: _Side, b: _Side, records: list[dict], folder: Path
) -> list[str]:
    """Save the changed passages as pictures, unexpected changes first."""
    chosen = [row for row in records if "_pair" in row]
    chosen = sorted(chosen, key=lambda row: not row["unexpected"])[:MAX_SCREENSHOTS]
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    for at, (side, name) in enumerate(((a, "before"), (b, "after"))):
        browser.serve = side.serve
        shown = ""
        for number, row in sorted(
            enumerate(chosen, 1), key=lambda pair: pair[1]["_pair"][at].document
        ):
            block = row["_pair"][at]
            if block.document != shown:
                shown = block.document
                browser.open(shown, _url(shown), seconds=_DOCUMENT_SECONDS)
            x, y, width, height = block.bounds
            clip = {
                "x": max(0, x - 20),
                "y": max(0, y - 20),
                "width": max(1, min(width + 40, 2000)),
                "height": max(1, min(height + 40, 2000)),
                "scale": 1,
            }
            shot = browser.call(
                "Page.captureScreenshot",
                {"format": "png", "clip": clip, "captureBeyondViewport": True},
            )
            path = folder / f"{number:03d}-{name}.png"
            with path.open("xb") as out:
                out.write(base64.b64decode(shot["data"]))
            row.setdefault("screenshots", {})[name] = path.name
            saved.append(path.name)
    return sorted(saved)


def _coverage(a: _Side, b: _Side) -> list[str]:
    """What this comparison does not show."""
    notes = ["one browser at one page size, not every reading app"]
    for side in (a, b):
        profile = classify_profile(side.book)
        for hold in profile["holds"]:
            if "script" in hold:
                notes.append("scripts are off, so what they would draw is not compared")
            if "overlay" in hold:
                notes.append("synchronized audio is not compared")
        if "META-INF/encryption.xml" in side.names:
            notes.append("obfuscated fonts are not decoded, so another font shows")
        if any(t.startswith(("audio/", "video/")) for t in side.types.values()):
            notes.append("audio and video are not played")
    return list(dict.fromkeys(notes))


def _summary(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each distinct change once, most common first, so that one lost
    stylesheet reads as a few lines and not a thousand."""
    found: dict[tuple, dict[str, Any]] = {}
    for row in records:
        for change in row["changes"]:
            entry = found.setdefault(tuple(change.values()), change | {"count": 0})
            entry["count"] += 1
            if "text" in row:
                where = {"document": row["source"]["document"], "text": row["text"]}
                entry.setdefault("first", where)
    return sorted(found.values(), key=lambda entry: -entry["count"])
