"""The page-number and OCR-damage analyzers."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from ._audit_book import Book, load_book
from .pagination import ROMAN_MAX, ROMAN_RE, roman_value

INT_RE = re.compile(r"\d{1,4}$")
# The strict roman-numeral grammar lives in pagination.py (the canonical
# home; audit imports it so there is never a second copy to drift -- the
# unification side of the 2026-09-15 "document or unify" box, the copies
# having been byte-identical). History: a character-set match
# ([ivxlcdm]{2,7}) read ordinary words (mid, dim, mix, lid, civil) as page
# numbers, inflating baked-hit counts (reported 2026-09-08). Two gates
# replace it: the numeral must be well-formed (subtractive pairs explicit),
# and its value must stay under 100, because page numbers in roman form do
# not run that high while words do (mix = 1009, civ = 104).
# Block-level elements we track to reconstruct reading order.
BLOCK_TAGS = {
    "p",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "li",
    "td",
    "th",
    "blockquote",
    "section",
    "caption",
    "figcaption",
}

# Tuning, validated by hand against a 3,897-EPUB library (every flagged book and
# the full n>=2 tail inspected). At these values the detector flagged 21 books,
# all true positives; the false-positive tail (experimental footnote-poems,
# scraped web-serial vote counts, placeholder section labels) all fell under
# MIN_BAKED_HITS or MIN_SPAN. Lowering MIN_BAKED_HITS to catch the few remaining
# 3-4 hit books (a localized stray-number patch) starts admitting those.
PROSE_MIN = 120  # a neighbour this long counts as a prose paragraph
RUNHEAD_MIN_REPEAT = 8  # a short block repeated this often is a running header
RUNHEAD_MAX_LEN = 60  # running headers are short
MIN_BAKED_HITS = 5  # below this, a handful of hits is too often coincidence
MIN_SPAN = 0.10  # flagged numbers must cover this fraction of the book (drops
# localized clusters: footnote-poems, scraped comment sections)
MIN_RUN = 1  # ascending run is informative but not gated; the baked test already
# requires genuine sentence interruption, so a short run is not disqualifying


def number_value(text: str) -> int | None:
    """A bare page-number-ish value (1-9999 arabic, or a roman numeral), else None."""
    if INT_RE.fullmatch(text):
        return int(text)
    if 2 <= len(text) <= 7 and ROMAN_RE.fullmatch(text):
        v = roman_value(text)
        return v if v is not None and v < ROMAN_MAX else None
    return None


class _Blocks:
    """Minimal block extractor over html.parser; tracks the innermost block tag
    so each emitted (tag, text) pair is one rendered block in reading order.

    img_before[i] is True when an image (img/svg) appeared between the last
    text before blocks[i] and blocks[i]'s own first text. Used by the ocr
    analyzer to clear paragraphs interrupted by a rendered figure (an inline
    formula or card diagram reads as a mid-sentence split otherwise).
    in_quote[i] is True when blocks[i] was emitted inside a <blockquote>
    (a display quotation legitimately starts and ends mid-sentence). Both are
    ocr-only; pagenumbers ignores them."""

    def __init__(self):
        from html.parser import HTMLParser

        outer = self

        class _P(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.stack: list[str] = []
                self.buf: list[str] = []
                self.img_gap = False  # image seen since the last text content
                self.block_img = False  # img_gap captured at this block's first text
                self.has_text = False

            def handle_starttag(self, tag, attrs):
                del attrs
                if tag in ("img", "image", "svg"):
                    self.img_gap = True
                if tag in BLOCK_TAGS:
                    outer._flush(self)
                    self.stack.append(tag)

            def handle_endtag(self, tag):
                if tag in BLOCK_TAGS:
                    outer._flush(self)
                    # pop only the matching open tag: a stray mis-nested
                    # closer used to pop an unrelated ancestor off the
                    # stack and drop later blocks' in_quote guard
                    if self.stack and self.stack[-1] == tag:
                        self.stack.pop()
                    elif tag in self.stack:
                        idx = len(self.stack) - 1 - self.stack[::-1].index(tag)
                        del self.stack[idx]

            def handle_data(self, data):
                if data.strip():
                    if not self.has_text:
                        self.block_img = self.img_gap
                        self.has_text = True
                    self.img_gap = False
                self.buf.append(data)

        self.blocks: list[tuple[str, str]] = []
        self.img_before: list[bool] = []
        self.in_quote: list[bool] = []
        self._parser = _P()

    def _flush(self, parser):
        text = "".join(parser.buf).strip()
        parser.buf.clear()
        if text:
            tag = parser.stack[-1] if parser.stack else "?"
            self.blocks.append((tag, text))
            self.img_before.append(parser.block_img)
            self.in_quote.append("blockquote" in parser.stack)
        parser.has_text = False
        parser.block_img = False

    def feed(self, html: str):
        self._parser.feed(html)
        self._parser.close()
        self._flush(self._parser)


def analyze_pagenumbers(book: Book) -> dict:
    """Score baked-in page numbers over the (pre-read) spine, skipping nav."""
    blocks: list[tuple[str, str]] = []
    for doc in book.spine:
        if book.nav and doc == book.nav:
            continue
        parser = _Blocks()
        try:
            parser.feed(book.docs.get(doc, ""))
        except Exception:
            continue
        li = sum(1 for t, _ in parser.blocks if t == "li")
        # a doc that is mostly <li> is a TOC / page-list, not body text
        if parser.blocks and li / len(parser.blocks) > 0.5:
            continue
        blocks.extend(parser.blocks)

    text_len = sum(len(t) for _, t in blocks) or 1

    # Running headers / footers / watermarks: short blocks repeated many times.
    freq = Counter(
        t
        for t in (b[1] for b in blocks)
        if len(t) <= RUNHEAD_MAX_LEN and number_value(t) is None
    )
    runheads = {t for t, c in freq.items() if c >= RUNHEAD_MIN_REPEAT}

    hits: list[tuple[int, int]] = []  # (char offset, value)
    examples: list[dict] = []
    offset = 0
    for i, (tag, text) in enumerate(blocks):
        if tag in ("p", "div"):
            v = number_value(text)
            # 1500-2099 are almost always years (chronologies, dated chapters),
            # not page numbers; a real page count rarely reaches them.
            if v is not None and not (1500 <= v <= 2099):
                ptag, ptxt = blocks[i - 1] if i > 0 else ("", "")
                ntag, ntxt = blocks[i + 1] if i + 1 < len(blocks) else ("", "")
                prose_prev = ptag in ("p", "div") and len(ptxt) > PROSE_MIN
                prose_next = ntag in ("p", "div") and len(ntxt) > PROSE_MIN
                if prose_prev or prose_next:
                    prev_runhead = ptxt in runheads
                    next_runhead = ntxt in runheads
                    word_split = (
                        bool(ptxt) and ptxt[-1] == "-" and ptxt[-2:-1].isalpha()
                    )
                    lower_cont = bool(ntxt) and ntxt[0].islower()
                    # the previous body paragraph is unfinished (ends mid-word /
                    # mid-clause), so the number is wedged into a live sentence.
                    prev_unfinished = prose_prev and (
                        ptxt[-1].islower() or ptxt[-1] == ","
                    )
                    baked = (
                        word_split
                        or lower_cont
                        or (prev_unfinished and (prose_next or next_runhead))
                        or (prev_runhead and next_runhead)
                    )
                    if baked:
                        hits.append((offset, v))
                        if len(examples) < 8:
                            examples.append(
                                {"v": text, "prev": ptxt[-60:], "next": ntxt[:60]}
                            )
        offset += len(text)

    vals = [v for _, v in hits]
    if hits:
        span = (hits[-1][0] - hits[0][0]) / text_len
    else:
        span = 0.0
    run = best = 1 if vals else 0
    for i in range(1, len(vals)):
        if vals[i] - vals[i - 1] in (1, 2):
            best += 1
            run = max(run, best)
        else:
            best = 1
    return {
        "n_hits": len(hits),
        "span": span,
        "run": run,
        "watermark": any(
            re.search(r"download|boykma|\.com\b", h, re.IGNORECASE) for h in runheads
        ),
        "examples": examples,
    }


def is_defective(r: dict) -> bool:
    return (
        r["n_hits"] >= MIN_BAKED_HITS and r["span"] >= MIN_SPAN and r["run"] >= MIN_RUN
    )


def scan_pagenumbers(path: Path) -> dict:
    return analyze_pagenumbers(load_book(path))


# Tuning, validated by hand against a 4,605-EPUB library: every book passing
# the joint gate was inspected via its split examples. At these values the
# detector flagged 105 books; 104 were confirmed damage (line-wrap and
# page-break splits, double-spaced OCR text, running headers wedged into
# sentences), with one borderline residue (a book whose display quotes are
# publisher-styled plain <p>s, indistinguishable from damage without CSS).
# The motivating case: a damaged Jingo EPUB measured 80 mid-sentence splits
# where a clean edition of the same text measured 0.
#
# Known misses, by design: damage whose signature is word TRUNCATION ("which
# bel[ong] to western Spain") or whitespace corruption rather than paragraph
# splitting, and low-grade split damage that lands in the same func_frac band
# as literary stream-of-consciousness (Gulag Archipelago at 0.243 vs. The
# Sound and the Fury at 0.242: no threshold separates them).
OCR_MIN_PARAS = 50  # below this the rate is noise, not a signal
OCR_MIN_SPLITS = 10  # absolute floor; a handful of splits is coincidence
OCR_FLAG_RATE = 0.010  # splits per prose paragraph; FLAG at or above
OCR_FUNC_MIN = 0.25  # see func_frac below

# A split only counts when one side is a substantial prose block (reuses the
# pagenumbers notion of prose), so verse and dialogue beats -- short lines that
# legitimately end unpunctuated and start lowercase -- do not accumulate.
_OCR_PROSE_MIN = PROSE_MIN

# Residual false-positive guards, each from a class found in the validation
# sweep. A back-of-book index rendered as <p> blocks reads as a wall of
# unpunctuated lowercase runs ("See also" is its near-universal signature).
# An epistolary sign-off is a dangling sub-40-char fragment with no terminal
# punctuation ("in which hope I rest," / "respected sir,"). A display equation
# set as text is mostly non-alphabetic ("the equation" / "y2 + y = x3 - x ?")
# and renders fine on its own line.
_OCR_INDEX_RE = re.compile(r"\bSee also\b")
_OCR_INDEX_MIN_BLOCKS = 3
_OCR_TAIL_MIN = 40
_OCR_TERMINALS = ".!?\"'’”…)"
_OCR_ALPHA_MIN = 0.5


def _alpha_density(text: str) -> float:
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 0.0
    return sum(c.isalpha() for c in chars) / len(chars)


# The style-vs-damage discriminator. Deliberately unpunctuated literary prose
# (Fosse's Septology, Evaristo's "Girl, Woman, Other", Kingsnorth's "The Wake")
# racks up enormous split rates, but its paragraphs end at CLAUSE boundaries;
# conversion damage splits at line-wrap/page-break positions, so the fragment
# ends on a function word ("sat the disembodied" / "heads who were..."). On the
# reference library, style books measured func_frac <= 0.11 and every hand-
# confirmed damage case >= 0.26, so 0.25 separates cleanly. A small closed
# function-word set, same spirit as the content analyzer's stopword votes --
# not a dictionary.
OCR_FUNC_WORDS = frozenset(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "but",
        "of",
        "to",
        "in",
        "on",
        "at",
        "by",
        "with",
        "for",
        "from",
        "as",
        "that",
        "this",
        "these",
        "those",
        "his",
        "her",
        "their",
        "its",
        "my",
        "your",
        "our",
        "was",
        "were",
        "is",
        "are",
        "be",
        "been",
        "being",
        "had",
        "has",
        "have",
        "he",
        "she",
        "they",
        "it",
        "we",
        "you",
        "i",
        "not",
        "no",
        "so",
        "if",
        "when",
        "than",
        "then",
        "who",
        "whom",
        "which",
        "into",
        "onto",
        "over",
        "under",
        "between",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "up",
        "down",
        "out",
        "off",
        "very",
        "more",
        "most",
        "some",
        "any",
        "each",
        "every",
        "either",
        "neither",
    ]
)

# En-dash embedded inside a word: OCR reads a hyphen as U+2013 ("bottom–feedin'").
EN_DASH_WORD_RE = re.compile(r"[A-Za-z]–[A-Za-z]")
# Doubled opening quote: an opening single quote re-recognized before a
# dialogue contraction ("' 'Course"). Straight or curly. The first quote must
# follow whitespace: a closing quote hugs the word before it, so this stays
# blind to legitimate close-then-open sequences ("...said.' 'No...") that
# single-quote-dialogue books produce constantly.
DOUBLED_QUOTE_RE = re.compile(r"(?<=\s)['‘]\s+['‘’]\w")
# A space-stripped proper-noun compound: CamelCase with 2+ humps
# ("AnkhMorpork"); only damage when the hyphenated form also appears.
_CAMEL_RE = re.compile(r"\b[A-Z][a-z]+(?:[A-Z][a-z]+)+\b")
_HUMP_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")


def analyze_ocr(book: Book) -> dict:
    """Score OCR/conversion damage over the (pre-read) spine, skipping nav.

    Primary signal: mid-sentence paragraph splits -- a prose block ends without
    terminal punctuation (last char a lowercase letter or comma) and the next
    prose block starts lowercase. Splits are only paired within one spine doc;
    chapter-file boundaries never produce a pair, and a pair interrupted by a
    rendered image (inline formula, card diagram) is cleared."""
    paras = 0
    splits = 0
    func_splits = 0
    examples: list[dict] = []
    for doc in book.spine:
        if book.nav and doc == book.nav:
            continue
        parser = _Blocks()
        try:
            parser.feed(book.docs.get(doc, ""))
        except Exception:
            continue
        li = sum(1 for t, _ in parser.blocks if t == "li")
        # a doc that is mostly <li> is a TOC / page-list, not body text
        if parser.blocks and li / len(parser.blocks) > 0.5:
            continue
        # a back-of-book index rendered as <p> blocks is not body text either
        if (
            sum(1 for _, t in parser.blocks if _OCR_INDEX_RE.search(t))
            >= _OCR_INDEX_MIN_BLOCKS
        ):
            continue
        paras += sum(1 for t, _ in parser.blocks if t in ("p", "div"))
        # pairs must be adjacent in reading order: an intervening heading /
        # scene-break block means a boundary, not a mid-sentence split
        for i in range(len(parser.blocks) - 1):
            ptag, prev = parser.blocks[i]
            ntag, nxt = parser.blocks[i + 1]
            if ptag not in ("p", "div") or ntag not in ("p", "div"):
                continue
            if parser.img_before[i + 1]:
                continue
            # a display quotation starts (and its resumption ends) mid-sentence
            # by design; never pair into or out of a <blockquote>
            if parser.in_quote[i] or parser.in_quote[i + 1]:
                continue
            # a dangling short unterminated fragment is a sign-off, not a
            # sentence remnant; a mostly-non-alphabetic fragment is display math
            if len(nxt) < _OCR_TAIL_MIN and nxt[-1] not in _OCR_TERMINALS:
                continue
            if min(_alpha_density(prev), _alpha_density(nxt)) < _OCR_ALPHA_MIN:
                continue
            unfinished = prev[-1].islower() or prev[-1] == ","
            lower_start = nxt[0].islower()
            substantial = len(prev) > _OCR_PROSE_MIN or len(nxt) > _OCR_PROSE_MIN
            if unfinished and lower_start and substantial:
                words = prev.rstrip(",").split()
                last = words[-1].lower() if words else ""
                # "Lordat noticed that" / lowercase block is the block-
                # quotation idiom of academic prose, not damage: an attribution
                # ending on "that" introduces a quote set as its own block,
                # which rightly starts lowercase
                if last == "that":
                    continue
                splits += 1
                if last in OCR_FUNC_WORDS:
                    func_splits += 1
                if len(examples) < 8:
                    examples.append({"prev": prev[-60:], "next": nxt[:60]})

    # Side signals over the visible text (dictionary-free by design).
    text = " ".join(book.visible_texts())
    glued: list[str] = []
    for w in set(_CAMEL_RE.findall(text)):
        hyphenated = _HUMP_RE.sub("-", w)
        if hyphenated in text:
            glued.append(f"{w}~{hyphenated}")
    return {
        "paras": paras,
        "splits": splits,
        "split_rate": splits / paras if paras else 0.0,
        "func_frac": func_splits / splits if splits else 0.0,
        "en_dash_words": len(EN_DASH_WORD_RE.findall(text)),
        "doubled_quotes": len(DOUBLED_QUOTE_RE.findall(text)),
        "glued": sorted(glued)[:8],
        "examples": examples,
    }


def is_ocr_damaged(r: dict) -> bool:
    return (
        r["paras"] >= OCR_MIN_PARAS
        and r["splits"] >= OCR_MIN_SPLITS
        and r["split_rate"] >= OCR_FLAG_RATE
        and r["func_frac"] >= OCR_FUNC_MIN
    )


def scan_ocr(path: Path) -> dict:
    return analyze_ocr(load_book(path))
