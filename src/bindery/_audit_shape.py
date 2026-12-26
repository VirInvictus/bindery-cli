"""The empty, monolithic, incomplete, shell, and image-page analyzers."""

from __future__ import annotations

import html
import os
import re
from collections import Counter
from pathlib import Path

from ._archive import resolve_href
from ._audit_book import Book, load_book
from .transforms import body_visible_text as _body_visible_text
from .transforms import has_image_element, without_script_or_style
from .transforms import visible_text as _visible_text

DEFAULT_MIN_CHARS = 2000  # at or below this: EMPTY (real defect)
DEFAULT_THIN_CHARS = 20000  # below this: THIN (advisory review)
# Monolithic-document floor (phase-1 skill: "roughly 300-500k" chars is where
# readers start refusing). A single content doc at or above this flags.
DEFAULT_MAX_DOC_CHARS = 300_000

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
BOOKMATE_MARKERS = ("bookmate.css", "calibre_bookmarks.txt")

# Partial / placeholder exports: a DRM-locked or sample export leaves most
# chapters as the same tiny "content unavailable" placeholder, so the book
# validates and clears the total-char floor on the strength of one or two real
# chapters (the whole-book char count is fooled). Detect by a known signature,
# or by the same short stub repeated across a large fraction of the spine.
# Seen cases: BookShout ("something went wrong loading... bookshout.com").
_PLACEHOLDER_SIG = re.compile(
    r"bookshout|something went wrong loading|failed to load|"
    r"(content|page|book)\s+(is\s+)?(not available|unavailable|could not be loaded)",
    re.IGNORECASE,
)
PLACEHOLDER_STUB_MIN = 12  # ignore blank / trivial spine docs
PLACEHOLDER_STUB_MAX = 600  # a placeholder stub is short
PLACEHOLDER_MIN_REPEAT = 3  # the same stub across at least this many spine docs
PLACEHOLDER_MIN_FRAC = 0.30  # ...and at least this fraction of the spine


def _visible_chars(html: str) -> int:
    return len(_visible_text(html))


# Stub identity pools BODY text (the image-carrier fix, 2026-10-06): a
# converter stamps the same head <title> on every shell page, so
# whole-document text welded unrelated docs into a fake stub class (the Great
# Change divider-page misfire, issue #1). An image-carrier rule (empty body
# text, an <img>/<image> present) marks divider pages: furniture, never
# stubs. Mirrored by epub._stub_body_text / epub._stub_is_image_carrier, with
# one deliberate divergence since 2026-11-23: the repair side exempts ANY
# image carrier (placeholder text on an image page never licenses a drop;
# the oceanofpdf cover that read as the stub class), while this audit side
# keeps the empty-text carrier rule so an ad-stamped gutting still reads as
# the placeholder class it is.
def _is_image_carrier(html: str, body_text: str) -> bool:
    """True for a doc with no body text that carries an image element: a
    divider page (furniture), never a stub."""
    return body_text == "" and has_image_element(html)


def analyze_emptytext(book: Book) -> dict:
    """Count visible text across the (pre-read) spine and gather triage signals."""
    texts = book.visible_texts()
    chars = sum(len(t) for t in texts)
    images = sum(1 for n in book.names if n.lower().endswith(IMAGE_EXTS))
    bookmate = any(any(m in n.lower() for m in BOOKMATE_MARKERS) for n in book.names)

    # Partial / placeholder export: a known DRM signature anywhere, or the same
    # short stub repeated across a large fraction of the spine (most chapters
    # replaced by an identical "content unavailable" notice). Blank docs are
    # excluded by PLACEHOLDER_STUB_MIN so well-made books full of small section
    # dividers (each with distinct text) do not trip it. The pool is the BODY
    # text, and image-carrier pages are excluded outright: the four Kobo
    # divider pages of the Great Change carry only a full-bleed <img>, and
    # their identical head <title> used to be the "stub" every one of them
    # matched (offering a --strip-stub-docs that deleted real illustrations).
    sig = any(_PLACEHOLDER_SIG.search(t) for t in texts)
    body_texts = []
    carriers = []
    for d in book.spine:
        doc_html = book.docs.get(d, "")
        body = _body_visible_text(doc_html)
        body_texts.append(body)
        carriers.append(_is_image_carrier(doc_html, body))
    stubs = Counter(
        t
        for t, carrier in zip(body_texts, carriers, strict=True)
        if not carrier and PLACEHOLDER_STUB_MIN <= len(t) <= PLACEHOLDER_STUB_MAX
    )
    stub_n = stubs.most_common(1)[0][1] if stubs else 0
    spine_n = max(1, len(book.spine))
    repeated = (
        stub_n >= PLACEHOLDER_MIN_REPEAT and stub_n / spine_n >= PLACEHOLDER_MIN_FRAC
    )
    return {
        "chars": chars,
        "spine_len": len(book.spine),
        "spine_missing": book.spine_missing,
        "images": images,
        "bookmate": bookmate,
        "placeholder": bool(sig or repeated),
        "placeholder_sig": sig,
        "stub_docs": stub_n,
        "corrupt_n": len(book.corrupt),
        "corrupt_first": book.corrupt[0] if book.corrupt else "",
    }


def classify(r: dict, min_chars: int, thin_chars: int) -> str:
    # A corrupt archive entry reads as empty text; reporting EMPTY here would
    # be the right alarm for the wrong disease. The corruption verdict owns it.
    if r.get("corrupt_n"):
        return "CORRUPT"
    if r["chars"] <= min_chars:
        return "EMPTY"
    if r.get("placeholder"):
        return "PARTIAL"
    if r["chars"] < thin_chars:
        return "THIN"
    return "OK"


def scan_emptytext(path: Path) -> dict:
    return analyze_emptytext(load_book(path))


# The fixed-layout/image-page thresholds (issue #43), stated where the
# verdict reads them: a spine dominated by full-page image carriers is a
# page-scan book the text battery cannot deep-verify; a DECLARED fixed
# layout is a legitimate format and stays advisory, with the resolution
# signal as the quality line.
_IMAGE_CARRIER_CHARS = 200
_IMAGE_CARRIER_FRACTION = 0.6
_IMAGE_CARRIER_MIN_SPINE = 8
_LOW_RES_WIDTH = 800


_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_NAME_VIEWPORT_RE = re.compile(
    r"(?<![\w:.-])name\s*=\s*[\"\']viewport[\"\']", re.IGNORECASE
)
_META_CONTENT_RE = re.compile(
    r"(?<![\w:.-])content\s*=\s*([\"\'])(.*?)\1", re.IGNORECASE
)


def _meta_declares_pixel_viewport(tag: str) -> bool:
    """A `<meta name=viewport>` whose content declares explicit pixel
    dimensions is the fixed-layout signal (issue #71): EPUB's fixed-layout
    viewport spell is `content="width=1200, height=1600"`, while the
    responsive `content="width=device-width,initial-scale=1"` every
    reflowable HTML5 book cargo-cults is not a layout declaration. The name
    and content attributes are checked independently of their order (the
    prefixed-meta rev-order lesson)."""
    m = _META_CONTENT_RE.search(tag)
    if m is None:
        return False
    value = m.group(2)
    if re.search(r"width\s*=\s*device-width", value, re.IGNORECASE):
        return False
    return bool(
        re.search(r"(?<![\w-])width\s*=\s*\d+", value, re.IGNORECASE)
        and re.search(r"(?<![\w-])height\s*=\s*\d+", value, re.IGNORECASE)
    )


def analyze_imagescan(book: Book) -> dict:
    """The page-scan detector (issue #43): what fraction of the spine is
    full-page image carriers (an <img>/<svg:image> carrying near-no text),
    whether the package declares a fixed layout (`rendition:layout`
    pre-paginated or a viewport meta), and the median page-image width when
    the headers carry dimensions. AZW3-to-EPUB page-scan conversions pass
    the text battery on thin OCR; this names the shape before import."""
    spine_docs = len(book.spine)
    carriers = 0
    pixel_viewports = 0
    widths: list[int] = []
    for doc in book.spine:
        html_text = book.docs.get(doc, "")
        if not html_text:
            continue
        if not re.search(r"<img\b|<image\b", html_text, re.IGNORECASE):
            continue
        if _visible_chars(_body_visible_text(html_text)) >= _IMAGE_CARRIER_CHARS:
            continue
        carriers += 1
        # the viewport meta names the page's own layout: it is a
        # fixed-layout signal only on the carrier docs themselves, only
        # when it declares pixel dimensions (issue #71: a responsive
        # `width=device-width` meta is reflowable markup), and only when a
        # majority of the carriers declare it (one pixel-viewport cover
        # plate in a reflowable book is not a fixed-layout declaration)
        for meta_m in _META_TAG_RE.finditer(html_text):
            tag = meta_m.group(0)
            if _META_NAME_VIEWPORT_RE.search(tag) and _meta_declares_pixel_viewport(
                tag
            ):
                pixel_viewports += 1
                break
        doc_dir = os.path.dirname(doc)
        img_its = re.finditer(
            r"<img\b[^>]*(?<![\w:.-])src\s*=\s*([\"'])(.*?)\1",
            html_text,
            re.IGNORECASE,
        )
        image_its = re.finditer(
            r"<image\b[^>]*(?<![\w:.-])(?:xlink:)?href\s*=\s*([\"'])(.*?)\1",
            html_text,
            re.IGNORECASE,
        )
        for im in list(img_its) + list(image_its):
            dims = book.image_dims.get(
                resolve_href(html.unescape(im.group(2)), doc_dir)
            )
            if dims is None:
                continue
            widths.append(dims[0])
            break
    fraction = (carriers / spine_docs) if spine_docs else 0.0
    median_w = 0
    if widths:
        ws = sorted(widths)
        median_w = ws[len(ws) // 2]
    # The viewport spelling elevates only when the carriers dominate the
    # spine (the same dominance the IMAGE-PAGE flag demands) AND a majority
    # of them declare pixel dimensions: one pixel-viewport cover plate in a
    # reflowable book is neither a fixed layout nor a page scan (issue #71).
    viewport_majority = (
        carriers > 0
        and pixel_viewports * 2 >= carriers
        and fraction >= _IMAGE_CARRIER_FRACTION
    )
    return {
        "spine_docs": spine_docs,
        "carriers": carriers,
        "carrier_frac": fraction,
        "fixed_layout": viewport_majority or _declared_pre_paginated(book),
        "median_width": median_w,
    }


def _declared_pre_paginated(book: Book) -> bool:
    if book.opf is None:
        return False
    for meta in book.opf.iter():
        if meta.tag.split("}")[-1] != "meta":
            continue
        if (meta.get("property") or "").lower() != "rendition:layout":
            continue
        if (meta.text or "").strip().lower() == "pre-paginated":
            return True
    return False


def analyze_monolithic(book: Book) -> dict:
    """Find the largest single content document, in characters.

    Monolithic documents are invisible to emptytext (whole-book volume, not
    per-doc shape) and to epubcheck (which never sees renderer memory limits):
    a "clean" 30M-char dictionary that will not render past a point on real
    readers. Reuses the shared visible_texts() cache, so this adds no second
    decompression pass.
    """
    texts = book.visible_texts()
    worst_i = max(range(len(texts)), key=lambda i: len(texts[i]), default=None)
    return {
        "max_doc_chars": len(texts[worst_i]) if worst_i is not None else 0,
        "worst_doc": book.spine[worst_i] if worst_i is not None else "",
        "spine_len": len(book.spine),
    }


def is_monolithic(r: dict, max_doc_chars: int) -> bool:
    """Flag only at or above the threshold; high-but-under stays silent
    (advisory silence, like THIN)."""
    return r["max_doc_chars"] >= max_doc_chars


def scan_monolithic(path: Path) -> dict:
    return analyze_monolithic(load_book(path))


# A spine doc at or above this many visible chars is real content; under it is
# front/back matter (title pages, colophons) or furniture.
PROSE_DOC_MIN_CHARS = 400
SPOT_CHARS = 120  # opening/closing excerpt length per sampled doc
# A book this far unreadable (corrupt entries + unresolved itemrefs against
# all spine itemrefs) draws the advisory, though it never fails a run.
COMPLETENESS_UNREADABLE_FLAG = 0.10

# Trailing-ToC detection, tuned on the 2026-09-10 Redwall run: Lord
# Brocktree's trailing ToC is a 520-char link list sitting AFTER a real
# Epilogue doc, while Mattimeo's final doc carries chapter headings with real
# prose after every one of them and must never classify as a ToC. A ToC page
# is dense with short link lines and carries no real paragraphs.
TRAILING_TOC_MIN_BLOCKS = 4  # fewer lines is a colophon or pager, not a ToC
TRAILING_TOC_SHORT_MAX = 100  # a chapter-heading line is short
TRAILING_TOC_SHORT_FRAC = 0.75  # most lines are short
TRAILING_TOC_LONG_BLOCK = 400  # a real paragraph runs longer than any ToC line
TRAILING_TOC_LINK_FRAC = 0.5  # at least half the lines carry a link

_TOC_BLOCK_SPLIT_RE = re.compile(r"</(?:p|div|li|h[1-6]|td)>", re.IGNORECASE)
_A_TAG_RE = re.compile(r"<a[\s>]", re.IGNORECASE)


def _trailing_toc(html_src: str) -> bool:
    """Is this document a chapter list? Short link lines dominate and no
    block runs to paragraph length; a heading followed by real prose (the
    Mattimeo split-doc case) keeps a document out."""
    body = without_script_or_style(html_src)
    blocks: list[str] = []
    for chunk in _TOC_BLOCK_SPLIT_RE.split(body):
        text = _visible_text(chunk)
        if text:
            blocks.append(text)
    if len(blocks) < TRAILING_TOC_MIN_BLOCKS:
        return False
    short = sum(1 for b in blocks if len(b) <= TRAILING_TOC_SHORT_MAX)
    if short / len(blocks) < TRAILING_TOC_SHORT_FRAC:
        return False
    if any(len(b) > TRAILING_TOC_LONG_BLOCK for b in blocks):
        return False
    links = len(_A_TAG_RE.findall(body))
    return links >= len(blocks) * TRAILING_TOC_LINK_FRAC


def analyze_completeness(book: Book) -> dict:
    """The phase-1 completeness spot-check, over the (pre-read) spine.

    Reports the shape a human needs in order to judge "does this book reach
    its end": the prose-doc count against the spine, opening/closing excerpts
    of the first/middle/last prose doc, a trailing-ToC classification of the
    final doc, and the fraction of spine docs that could not be read at all
    (corrupt entries plus unresolved itemrefs). A trailing ToC is book
    furniture: it is excluded from the prose sampling so the closing excerpt
    comes from the real back matter (Lord Brocktree's Epilogue, not its
    520-char ToC). Reuses the shared visible_texts() cache: no second pass.
    """
    texts = book.visible_texts()
    spine_n = len(book.spine)
    trailing = ""
    if spine_n >= 2 and _trailing_toc(book.docs.get(book.spine[-1], "")):
        trailing = book.spine[-1]
    prose = [
        (book.spine[i], texts[i])
        for i in range(spine_n)
        if len(texts[i]) >= PROSE_DOC_MIN_CHARS and book.spine[i] != trailing
    ]
    corrupt_set = set(book.corrupt)
    unreadable = (
        sum(1 for i in range(spine_n) if not texts[i] and book.spine[i] in corrupt_set)
        + book.spine_missing
    )
    blank_docs = sum(
        1 for i in range(spine_n) if not texts[i] and book.spine[i] not in corrupt_set
    )
    spots: list[dict] = []
    if prose:
        picks = sorted({0, len(prose) // 2, len(prose) - 1})
        spots = [
            {
                "doc": prose[i][0],
                "chars": len(prose[i][1]),
                "opens": prose[i][1][:SPOT_CHARS],
                "ends": prose[i][1][-SPOT_CHARS:],
            }
            for i in picks
        ]
    total = spine_n + book.spine_missing
    return {
        "spine_docs": spine_n,
        "spine_missing": book.spine_missing,
        "prose_docs": len(prose),
        "unreadable": unreadable,
        "unreadable_frac": (unreadable / total) if total else 0.0,
        "blank_docs": blank_docs,
        "trailing_toc": trailing,
        "spots": spots,
    }


def scan_completeness(path: Path) -> dict:
    return analyze_completeness(load_book(path))


def analyze_shell(book: Book) -> dict:
    """The shell-book detector (the 2026-11-04 Wandering Inn diagnosis):
    what fraction of the manifest's content hrefs name files the archive
    does not contain. The loader's `spine_missing` already counts the
    itemrefs that could not resolve; a high fraction on a book that still
    opens means the converter wrote the series-wide manifest and shipped a
    sliver of the archive -- 738 and 736 manifest items missing of 755 and
    752 on the two shells. Re-source territory: no repair can fabricate
    the missing files, and the spine guard correctly refuses to drop them.

    The delim-recoverable slice (`spine_missing_delim`, issue #26) is NOT
    missing content: the file is in the archive and the raw #/? in the
    href is what defeats resolution. The shell verdict runs on the
    GENUINE fraction (missing minus recoverable) -- the Elminster shape
    (36 of 38 hrefs defeated, all 36 files shipped) read as a shell and
    said re-source while the repair was one encode away. Advisory by
    contract, like completeness."""
    spine_n = len(book.spine)
    missing = book.spine_missing
    delim = book.spine_missing_delim
    genuine = max(0, missing - delim)
    # the denominator is resolved + missing (the manifest the book claims),
    # not the resolved spine alone: on a shell the resolved spine is the
    # sliver (14 of 752), so a spine-only denominator read shells at over
    # 100% (the 2026-11-04 display quirk, fixed v1.0.0)
    total = spine_n + missing
    frac = (missing / total) if total else 0.0
    return {
        "spine_docs": spine_n,
        "missing": missing,
        "manifest_total": total,
        "missing_frac": frac,
        "delim_recoverable": delim,
        "genuine_missing": genuine,
        "genuine_frac": (genuine / total) if total else 0.0,
    }
