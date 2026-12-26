"""The fan-bundle contamination analyzer."""

from __future__ import annotations

import re
from collections import Counter

from ._audit_book import Book
from ._audit_prose import _Blocks
from .transforms import visible_text as _visible_text

# Tuned on the 2026-10-14 phase-1 wave (issue #8): the Grandmaster of Demonic
# Cultivation fan bundles stamp another series' name ("Full Metal Panic!
# Volume 5") into every content doc's head <title> — invisible to the
# rendered text — and ship a whole Jnovels/Zerobooks ad page whose own head
# title names a third series ("Kokoro Connect Volume 4"); Hothouse's front
# matter is pasted Amazon review text ("3 of 4 people found the following
# review helpful"). All three books were approved for import regardless (the
# junk is cosmetic inside otherwise sound files), so this analyzer is
# ADVISORY by contract, like completeness/cover/tocdrift: it never flags a
# book and never moves an exit code. The disposition for this class is
# judge-and-import.

CONTAM_TITLE_REPEAT = 3  # identical head titles before template reuse reads
CONTAM_RUNHEAD_REPEAT = 3  # identical visible short blocks before a foreign
# running header reads
CONTAM_TITLE_MAX = 100  # a title-ish block is short
CONTAM_MARKER_PREFIX = 4  # alpha chars required before a volume marker: the
# named title in front of it ("Full Metal Panic! Volume 5"), absent from a
# part label ("BOOK ONE: THE RING SETS OUT") whose marker leads
CONTAM_REVIEW_DOCS = 5  # review paste hides in the first few spine docs

# Sweep (a): a volume/book marker. The marker alone never flags -- the named
# words in front of it are what names a foreign title.
_MARKER_RE = re.compile(
    r"\b(?:vol(?:ume)?s?|book)s?\.?,?\s*(?:no\.?\s*)?(?:\d+|[ivxlcdm]{1,7})\b",
    re.IGNORECASE,
)
_HEAD_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HEAD_STRIP_RE = re.compile(r"<head\b.*?</head>", re.IGNORECASE | re.DOTALL)
_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")

# A repeated head title made only of these words is navigation junk, not a
# foreign title.
_FURNITURE_WORDS = frozenset(
    "contents table cover title page copyright toc chapter index glossary "
    "about navigation colophon dedication part book volume section appendix "
    "notes footnotes introduction foreword afterword the of and a illustration".split()
)

# Sweep (b): known fan-bundle site/ad signatures. Extensible: add a name +
# regex when a new bundle surfaces (the issue's "and kin"). Zerobooks rides
# along because the observed Jnovels ad page plugs it in the same breath.
_AD_SIGNATURES: list[tuple[str, re.Pattern[str]]] = [
    ("jnovels", re.compile(r"\bjnovels\b", re.IGNORECASE)),
    ("kokoro connect", re.compile(r"\bkokoro\s+connect\b", re.IGNORECASE)),
    ("zerobooks", re.compile(r"\bzerobooks\b", re.IGNORECASE)),
    (
        "light-novel plug",
        re.compile(
            r"\bdownload\s+(?:all\s+)?(?:your\s+)?favou?rite\s+"
            r"(?:light\s+)?novels\b",
            re.IGNORECASE,
        ),
    ),
]

# Sweep (c): review-paste fingerprints, scoped to the first CONTAM_REVIEW_DOCS
# spine docs. Strong fingerprints flag a doc alone (review-site UI text has no
# place in a book); weak ones need corroboration -- a second weak pattern in
# the same doc -- because a lone "Reviewer:" can be legitimate attribution and
# a critic star row can be a real praise page.
_REVIEW_STRONG: list[tuple[str, re.Pattern[str]]] = [
    (
        "helpful count",
        re.compile(
            r"\b\d+\s+of\s+\d+\s+people\s+found\s+"
            r"(?:this|the following(?:\s+review)?)\s+helpful\b",
            re.IGNORECASE,
        ),
    ),
    ("helpful prompt", re.compile(r"\bwas this review helpful\b", re.IGNORECASE)),
    ("star rating", re.compile(r"\bout of\s+5\s+stars\b", re.IGNORECASE)),
    ("verified purchase", re.compile(r"\bverified purchase\b", re.IGNORECASE)),
]
_REVIEW_WEAK: list[tuple[str, re.Pattern[str]]] = [
    ("reviewer byline", re.compile(r"\breviewer\s*:", re.IGNORECASE)),
    ("reviews header", re.compile(r"\b(?:top\s+|customer\s+)reviews\b", re.IGNORECASE)),
    ("star row", re.compile(r"[★☆]{3}")),
]


def _norm_key(s: str) -> str:
    """Normalization for title comparison: casefold, punctuation to spaces."""
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _own_names(book: Book) -> tuple[set[str], set[str]]:
    """Return normalized package names and short titles for head-title suffixes."""
    names: set[str] = set()
    short_titles: set[str] = set()
    if book.opf is None:
        return names, short_titles
    for el in book.opf.iter():
        local = el.tag.split("}")[-1]
        if local in ("title", "creator", "publisher") and el.text:
            names.add(_norm_key(el.text))
            if local == "title":
                short, colon, subtitle = el.text.partition(":")
                short_title = _norm_key(short)
                if colon and subtitle.strip() and len(short_title) >= 6:
                    short_titles.add(short_title)
        elif local == "meta":
            name = (el.get("name") or "").lower()
            prop = (el.get("property") or "").lower()
            if name == "calibre:series" and el.get("content"):
                names.add(_norm_key(el.get("content")))
            elif prop == "belongs-to-collection" and el.text:
                names.add(_norm_key(el.text))
    return names, short_titles


def _is_foreign(text: str, own: set[str]) -> bool:
    """Title-looking, short, and matching none of the book's own names
    (containment either way catches 'Series Name' vs 'Series Name Vol. 2';
    the volume-marker-stripped form as well, so a running header reading
    'Series Volume 3' stays the book's own when the metadata spells it
    'Series 3')."""
    t = text.strip()
    if not 3 <= len(t) <= CONTAM_TITLE_MAX:
        return False
    norm = _norm_key(t)
    if not norm:
        return False
    stripped = _norm_key(_MARKER_RE.sub(" ", t))
    for o in own:
        if len(o) < 4:
            continue
        if o in norm or norm in o:
            return False
        if stripped and (o in stripped or stripped in o):
            return False
    return True


def _is_own_phrase(norm: str, own: set[str]) -> bool:
    """Containment either way against the book's own names, for short
    phrases (an ad signature that is itself a series title)."""
    return any(len(o) >= 4 and (o in norm or norm in o) for o in own)


def _marked_foreign_title(text: str, own: set[str]) -> bool:
    """A foreign title carrying its own volume/book marker with named words
    in front of it: the Full Metal Panic shape. A part label whose marker
    leads ("BOOK II: THE RING SETS OUT"; the spelled-out "BOOK ONE" never
    matches the marker grammar at all) has nothing before the marker and
    never flags."""
    if not _is_foreign(text, own):
        return False
    m = _MARKER_RE.search(text)
    if m is None:
        return False
    return sum(c.isalpha() for c in text[: m.start()]) >= CONTAM_MARKER_PREFIX


def _repeated_title_worthy(norm: str) -> bool:
    """A repeated head title worth judging: some real words in it, not a
    furniture phrase ('contents' stamped on every shell page)."""
    if norm == "unknown":
        return False
    words = set(norm.split())
    if words and words <= _FURNITURE_WORDS:
        return False
    return sum(c.isalpha() for c in norm) >= 4


def analyze_contamination(book: Book) -> dict:
    """Fan-bundle contamination over the archive's content documents, three
    sweeps:

    foreign_titles  another title/series named where the book's own identity
                    belongs -- head <title> template reuse (the MDZS stamps)
                    or visible headings / repeated running text
    ads             known fan-bundle ad signatures in visible body text
    reviews         review-paste front matter in the first few content docs

    The corpus is the spine PLUS the archive's non-spine html (Book.extra_docs):
    fan-bundle junk is package furniture, and a broken manifest can leave it
    all off the spine (Hothouse: 53 content docs, a resolved spine of one).
    Advisory by contract (issue #8): every verdict answers problem=False.
    Skipped wholesale on a shell book: with no package metadata there is no
    'own' to judge foreignness against.
    """
    out: dict = {"foreign_titles": [], "ads": [], "reviews": []}
    if book.opf is None:
        return out
    own, short_titles = _own_names(book)
    # spine first in reading order, then the archive's extras in namelist
    # order: the review-paste window ("first few docs") lands on real front
    # matter for a healthy book and on the archive head for a broken one
    corpus = list(book.spine) + list(book.extra_docs)
    src: dict[str, str] = {**book.docs, **book.extra_docs}
    texts = book.visible_texts() + [
        _visible_text(book.extra_docs[d]) for d in book.extra_docs
    ]

    # Sweep (a), head <title>s: the template-reuse stamp sits in every
    # content doc's head, invisible to the rendered text.
    head_counts: Counter = Counter()
    head_first_text: dict[str, str] = {}
    head_first_doc: dict[str, str] = {}
    for doc in corpus:
        m = _HEAD_TITLE_RE.search(src.get(doc, ""))
        if m is None:
            continue
        t = _visible_text(m.group(1))
        norm = _norm_key(t)
        if not norm or not 3 <= len(t) <= CONTAM_TITLE_MAX:
            continue
        head_counts[norm] += 1
        head_first_text.setdefault(norm, t)
        head_first_doc.setdefault(norm, doc)

    foreign: dict[str, dict] = {}

    def _add_foreign(norm: str, text: str, doc: str, count: int) -> None:
        cur = foreign.get(norm)
        if cur is None:
            foreign[norm] = {"title": text.strip(), "count": count, "where": doc}
        else:
            cur["count"] += count

    for norm, n in head_counts.items():
        t0 = head_first_text[norm]
        # Publisher templates use "Section, Short Title". Match the whole
        # suffix so a different title containing those words still reports.
        section, comma, suffix = t0.rpartition(",")
        if comma and section.strip() and _norm_key(suffix) in short_titles:
            continue
        marked = _marked_foreign_title(t0, own)
        repeated = (
            n >= CONTAM_TITLE_REPEAT
            and _repeated_title_worthy(norm)
            and _is_foreign(t0, own)
        )
        if marked or repeated:
            _add_foreign(norm, t0, head_first_doc[norm], n)

    # Sweep (a), visible blocks: headings (a pasted foreign title page) and
    # repeated short blocks (running text), the same marker rule. The head
    # region is stripped first: html.parser reads <title> text as data, and
    # the head-title sweep above already owns that content (feeding the head
    # here double-counted every template stamp).
    block_counts: Counter = Counter()
    block_first_text: dict[str, str] = {}
    block_first_doc: dict[str, str] = {}
    for doc in corpus:
        html_src = _HEAD_STRIP_RE.sub(" ", src.get(doc, ""))
        parser = _Blocks()
        try:
            parser.feed(html_src)
        except Exception:
            continue
        for btag, btext in parser.blocks:
            if len(btext) > CONTAM_TITLE_MAX:
                continue
            if btag in _HEADING_TAGS:
                if _marked_foreign_title(btext, own):
                    _add_foreign(_norm_key(btext), btext, doc, 1)
                continue
            norm = _norm_key(btext)
            if not norm:
                continue
            block_counts[norm] += 1
            block_first_text.setdefault(norm, btext)
            block_first_doc.setdefault(norm, doc)
    for norm, n in block_counts.items():
        if n >= CONTAM_RUNHEAD_REPEAT and _marked_foreign_title(
            block_first_text[norm], own
        ):
            _add_foreign(norm, block_first_text[norm], block_first_doc[norm], n)

    out["foreign_titles"] = sorted(foreign.values(), key=lambda f: -f["count"])

    # Sweep (b): one line per signature, first hit as the sample. A
    # signature that IS one of the book's own names is skipped outright:
    # "kokoro connect" is a series name, and a legitimate volume of that
    # series mentions it in body prose on every doc (site-name signatures
    # like jnovels can never be an own title, so nothing is lost).
    ad_hits: dict[str, list[tuple[str, re.Match]]] = {}
    for name, rx in _AD_SIGNATURES:
        if _is_own_phrase(_norm_key(name), own):
            continue
        for doc, text in zip(corpus, texts, strict=True):
            m = rx.search(text)
            if m:
                ad_hits.setdefault(name, []).append((doc, m))
    for name, hits in sorted(ad_hits.items()):
        doc0, m0 = hits[0]
        text0 = next(t for d, t in zip(corpus, texts, strict=True) if d == doc0)
        out["ads"].append(
            {
                "sig": name,
                "n": len(hits),
                "where": doc0,
                "snippet": f"...{text0[max(0, m0.start() - 30) : m0.end() + 50]}...",
            }
        )

    # Sweep (c): the first few content docs; a doc flags on one strong
    # fingerprint or two weak ones.
    for doc, text in list(zip(corpus, texts, strict=True))[:CONTAM_REVIEW_DOCS]:
        strong = [(n, m) for n, rx in _REVIEW_STRONG if (m := rx.search(text))]
        weak = [(n, m) for n, rx in _REVIEW_WEAK if (m := rx.search(text))]
        if not strong and len(weak) < 2:
            continue
        for name, m in (strong + weak)[:3]:
            out["reviews"].append(
                {
                    "sig": name,
                    "where": doc,
                    "snippet": f"...{text[max(0, m.start() - 30) : m.end() + 50]}...",
                }
            )
    return out
