"""Source/candidate preservation proof (#314, slice 1: the batch shape).

A read-only compare of two EPUBs that reports what a derived copy actually
did to the reading content, because validator counts and resolved-spine
counts never proved anything. Three surfaces, compared independently:

- **Ordered text alignment.** Every spine document's block-level text
  (paragraphs, headings, list items, table cells; ``<pre>`` blocks kept
  byte-exact) becomes a comparison unit in spine order, and the two
  sequences align so content that moved between files or re-wrapped into
  more/fewer paragraphs is recognized instead of counted as loss.
  Alignment is patience-style: unique-block anchors pin the spine, and
  difflib settles the small gaps between anchors, so chapter-length books
  compare quickly and the worst case stays bounded.
- **Asset inventory.** Every image-format entry on both sides is hashed;
  missing, added, and changed entries are named. Cover-marked entries are
  reported separately because cover resize/replacement is a normal
  reviewed change; strict gates only on noncover images.
- **Package metadata.** Title, creator, language, identifier, and EPUB
  version compared as strings; reported, never gated.

Strict mode vetoes unapproved loss: any dropped text unit or missing
noncover image is a loss verdict, and ``--approve-candidate`` binds the
pass to one exact candidate SHA-256 so an approval cannot silently
stretch to a different file. Markup semantics, rendering fidelity, and
cross-document reference remapping are explicitly not compared in this
slice and are reported as coverage, never as proof.
"""

from __future__ import annotations

import difflib
import hashlib
import posixpath
import zipfile
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

from ._archive import resolve_href
from ._audit_book import Book, load_book

OPF_NS = "{http://www.idpf.org/2007/opf}"
DC_NS = "{http://purl.org/dc/elements/1.1/}"

# Block elements whose directly-held text forms one comparison unit. A
# block nested inside another becomes its own unit: <div><p>a</p><p>b</p>
# </div> yields two units, and a text-holding <div> with no block children
# is itself the unit. Inline markup (em, b, span, ruby, ...) is
# transparent: its text flows into the enclosing block, which is exactly
# why markup semantics are a later slice, not this one.
_BLOCK_TAGS = frozenset(
    {
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "li",
        "blockquote",
        "pre",
        "td",
        "th",
        "caption",
        "figcaption",
        "dt",
        "dd",
    }
)

# Bounds: a unit cap per document... the budget is one shared counter per
# book (a hostile or absurd file cannot burn the compare); crossing it
# records coverage rather than raising, so the report says what it did
# and did not read.
_MAX_UNITS_PER_BOOK = 200000
_MAX_ROWS = 40
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp")


class VerifyRefused(Exception):
    """The compare cannot run on this pair (unparsable archive, no
    package document). The CLI turns this into exit 1 with one clean
    line; missing-input paths stay usage-class (exit 2) with argparse."""


@dataclass
class _Unit:
    """One block-level text unit: where it came from and what it says."""

    doc: str
    index: int
    kind: str  # "block" | "pre"
    text: str  # collapsed for blocks, byte-exact for pre


class _BlockCollector(HTMLParser):
    """Walks one content document and emits its block-level text units in
    document order. Text never crosses a block boundary, so a paragraph
    is the atom the aligner sees; ``<pre>`` content keeps its interior
    whitespace byte-exact (collapse-then-compare would hide exactly the
    damage whitespace-sensitivity exists to catch)."""

    def __init__(self, doc: str, budget: list[int]) -> None:
        super().__init__(convert_charrefs=True)
        self.doc = doc
        self.units: list[_Unit] = []
        self.truncated = False
        self.partial = False
        self._budget = budget
        self._stack: list[tuple[str, list[str]]] = []

    def handle_starttag(self, tag, attrs):
        low = tag.lower()
        if low in _BLOCK_TAGS:
            self._stack.append((low, []))

    def handle_endtag(self, tag):
        low = tag.lower()
        if low in _BLOCK_TAGS and self._stack:
            # Tolerate tag soup: pop up to and including the matching
            # open, keeping anything mis-nested above it.
            while self._stack:
                open_tag, chunks = self._stack.pop()
                self._emit(open_tag, chunks)
                if open_tag == low:
                    break

    def handle_data(self, data):
        if self._stack:
            self._stack[-1][1].append(data)

    def _emit(self, tag: str, chunks: list[str]) -> None:
        raw = "".join(chunks)
        if tag == "pre":
            text = raw.strip("\n")
            kind = "pre"
            if not text.strip():
                return
        else:
            text = " ".join(raw.split())
            kind = "block"
            if not text:
                return
        if self._budget[0] <= 0:
            self.truncated = True
            return
        self._budget[0] -= 1
        self.units.append(_Unit(self.doc, len(self.units), kind, text))


def _book_units(book: Book) -> tuple[list[_Unit], list[str]]:
    """Every spine document's text units in spine order, plus the doc
    paths that hit the unit budget (coverage, not a refusal)."""
    budget = [_MAX_UNITS_PER_BOOK]
    units: list[_Unit] = []
    truncated: list[str] = []
    for doc in book.spine:
        html = book.docs.get(doc)
        if html is None:
            continue
        collector = _BlockCollector(doc, budget)
        try:
            collector.feed(html)
            collector.close()
        except Exception:
            collector.partial = True
        units.extend(collector.units)
        if collector.truncated:
            truncated.append(doc)
    return units, truncated


def _anchor_pairs(a: list[_Unit], b: list[_Unit]) -> list[tuple[int, int]]:
    """Patience anchors: norms occurring exactly once on each side, in the
    longest order that increases on both index axes. These pin the spine
    so the aligner never goes quadratic on a whole novel; the difflib
    gaps between anchors stay small."""
    a_counts = Counter(u.text for u in a)
    b_counts = Counter(u.text for u in b)
    a_index: dict[str, int] = {}
    for i, u in enumerate(a):
        if a_counts[u.text] == 1 and b_counts.get(u.text) == 1:
            a_index[u.text] = i
    pairs = [(a_index[u.text], j) for j, u in enumerate(b) if u.text in a_index]
    # Longest increasing subsequence on the candidate axis.
    pairs.sort()
    if not pairs:
        return []
    tails: list[int] = []  # candidate indices of the LIS tails
    tail_idx: list[int] = []  # pair index backing each tail
    prev: list[int] = [-1] * len(pairs)
    for k, (_i, j) in enumerate(pairs):
        lo, hi = 0, len(tails)
        while lo < hi:
            mid = (lo + hi) // 2
            if pairs[tail_idx[mid]][1] < j:
                lo = mid + 1
            else:
                hi = mid
        if lo == len(tails):
            tails.append(j)
            tail_idx.append(k)
        else:
            tails[lo] = j
            tail_idx[lo] = k
        prev[k] = tail_idx[lo - 1] if lo else -1
    out: list[tuple[int, int]] = []
    k = tail_idx[-1]
    while k >= 0:
        out.append(pairs[k])
        k = prev[k]
    out.reverse()
    return out


def _align(
    a: list[_Unit], b: list[_Unit]
) -> tuple[int, int, int, list[_Unit], list[_Unit], int]:
    """Classify the two unit sequences: preserved (equal, including
    split/merge runs whose collapsed joins agree), reordered (the same
    text present on both sides at different positions), lost (gone with
    no replacement), added (new), duplicated (added text that also occurs
    more than once in the candidate)."""
    preserved = 0
    restructured = 0
    lost: list[_Unit] = []
    added: list[_Unit] = []
    matched: list[tuple[int, int]] = []
    ops: list[tuple[str, int, int, int, int]] = []

    def _range(lo_a: int, hi_a: int, lo_b: int, hi_b: int) -> None:
        if lo_a >= hi_a and lo_b >= hi_b:
            return
        sm = difflib.SequenceMatcher(
            None,
            [u.text for u in a[lo_a:hi_a]],
            [u.text for u in b[lo_b:hi_b]],
            autojunk=False,
        )
        ops.extend(
            (tag, lo_a + i1, lo_a + i2, lo_b + j1, lo_b + j2)
            for tag, i1, i2, j1, j2 in sm.get_opcodes()
        )

    cursor_a = cursor_b = 0
    for i, j in _anchor_pairs(a, b):
        _range(cursor_a, i, cursor_b, j)
        matched.append((i, j))
        preserved += 1
        cursor_a, cursor_b = i + 1, j + 1
    _range(cursor_a, len(a), cursor_b, len(b))

    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            preserved += i2 - i1
            matched.extend((i1 + k, j1 + k) for k in range(i2 - i1))
        elif tag == "delete":
            lost.extend(a[i1:i2])
        elif tag == "insert":
            added.extend(b[j1:j2])
        else:  # replace: split/merge when the collapsed joins agree
            a_join = " ".join(u.text for u in a[i1:i2])
            b_join = " ".join(u.text for u in b[j1:j2])
            if a_join and a_join == b_join:
                preserved += i2 - i1
                restructured += i2 - i1
            else:
                lost.extend(a[i1:i2])
                added.extend(b[j1:j2])

    # Reorder passes. Two ways content can move without disappearing:
    # matched pairs whose relative order differs from the source (a swap
    # difflib still matches) show up as matched pairs outside the longest
    # increasing subsequence; and units difflib broke into delete+insert
    # are matched back by equal text (multiset, so repeated paragraphs
    # keep their counts honest).
    matched.sort()
    lis_len = _lis_length([j for _i, j in matched])
    repositioned = len(matched) - lis_len
    reordered = repositioned
    lost_norms: dict[str, list[_Unit]] = {}
    for u in lost:
        lost_norms.setdefault(u.text, []).append(u)
    added_norms: dict[str, list[_Unit]] = {}
    for u in added:
        added_norms.setdefault(u.text, []).append(u)
    for norm in sorted(lost_norms):
        group = lost_norms.get(norm)
        counterpart = added_norms.get(norm)
        if group and counterpart:
            moved = min(len(group), len(counterpart))
            reordered += moved
            del group[:moved]
            del counterpart[:moved]
            if not group:
                del lost_norms[norm]
            if not counterpart:
                del added_norms[norm]
    lost = [u for group in lost_norms.values() for u in group]
    added = [u for group in added_norms.values() for u in group]
    candidate_counts = Counter(u.text for u in b)
    duplicated = sum(1 for u in added if candidate_counts[u.text] > 1)
    return preserved, restructured, reordered, lost, added, duplicated


def _lis_length(seq: list[int]) -> int:
    """Length of the longest strictly increasing subsequence (patience
    tails); matched pairs outside it moved relative to each other."""
    tails: list[int] = []
    for value in seq:
        lo, hi = 0, len(tails)
        while lo < hi:
            mid = (lo + hi) // 2
            if tails[mid] < value:
                lo = mid + 1
            else:
                hi = mid
        if lo == len(tails):
            tails.append(value)
        else:
            tails[lo] = value
    return len(tails)


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _image_hashes(path: Path) -> dict[str, str]:
    """Name -> sha256 for every image-format entry in the archive. Read
    straight from the file so cover vs noncover stays a package question,
    not an extraction one."""
    out: dict[str, str] = {}
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if name.lower().endswith(_IMAGE_SUFFIXES):
                out[name] = hashlib.sha256(z.read(name)).hexdigest()
    return out


def _cover_paths(book: Book) -> set[str]:
    """Archive paths the package marks as the cover: the EPUB 2
    ``meta[name=cover]`` pointer and any EPUB 3 ``cover-image`` property,
    both resolved to archive members. Nothing here guesses from
    filenames."""
    if book.opf is None:
        return set()
    base = posixpath.dirname(book.opf_path)
    ids: set[str] = set()
    for meta in book.opf.iter(f"{OPF_NS}meta"):
        if (meta.get("name") or "").lower() == "cover":
            ids.add(meta.get("content") or "")
    paths: set[str] = set()
    for item in book.opf.iter(f"{OPF_NS}item"):
        props = (item.get("properties") or "").split()
        if (item.get("id") or "") in ids or "cover-image" in props:
            href = item.get("href")
            if href:
                paths.add(resolve_href(href, base))
    return paths


def _metadata(root: ET.Element | None) -> dict[str, list[str]]:
    if root is None:
        return {}
    fields: dict[str, list[str]] = {}
    for tag in ("title", "creator", "language"):
        fields[tag] = [
            (el.text or "").strip()
            for el in root.iter(f"{DC_NS}{tag}")
            if (el.text or "").strip()
        ]
    fields["identifier"] = [
        (el.text or "").strip()
        for el in root.iter(f"{DC_NS}identifier")
        if (el.text or "").strip()
    ]
    fields["epub_version"] = [root.get("version") or ""]
    return fields


def _rows(units: list[_Unit], max_rows: int) -> tuple[list[dict], int]:
    shown = [
        {"doc": u.doc, "index": u.index, "kind": u.kind, "text": u.text[:300]}
        for u in units[:max_rows]
    ]
    return shown, len(units)


def compare_books(
    source_path: Path,
    candidate_path: Path,
    *,
    strict: bool = False,
    approve_candidate: str | None = None,
    max_rows: int = _MAX_ROWS,
) -> dict:
    """The slice-1 compare: ordered text alignment, asset inventory, and
    package metadata, each reported with its coverage. Raises
    VerifyRefused when either file cannot be read as a package; every
    other state is evidence."""
    try:
        source = load_book(source_path)
        candidate = load_book(candidate_path)
    except Exception as e:
        raise VerifyRefused(f"cannot read the books: {type(e).__name__}: {e}") from e

    a_units, a_truncated = _book_units(source)
    b_units, b_truncated = _book_units(candidate)
    preserved, restructured, reordered, lost, added, duplicated = _align(
        a_units, b_units
    )

    lost_rows, lost_total = _rows(lost, max_rows)
    added_rows, added_total = _rows(added, max_rows)
    pre_changed = sum(1 for u in lost if u.kind == "pre") + sum(
        1 for u in added if u.kind == "pre"
    )

    source_digest = _digest(source_path)
    candidate_digest = _digest(candidate_path)
    source_images = _image_hashes(source_path)
    candidate_images = _image_hashes(candidate_path)
    missing = sorted(set(source_images) - set(candidate_images))
    new_images = sorted(set(candidate_images) - set(source_images))
    changed = sorted(
        n
        for n in set(source_images) & set(candidate_images)
        if source_images[n] != candidate_images[n]
    )
    covers = _cover_paths(source) | _cover_paths(candidate)
    missing_noncover = [n for n in missing if n not in covers]

    meta_a = _metadata(source.opf)
    meta_b = _metadata(candidate.opf)

    net_loss = len(lost) + len(missing_noncover)
    approved = bool(approve_candidate) and approve_candidate == candidate_digest
    if net_loss:
        verdict = "loss"
    elif (
        preserved == len(a_units)
        and preserved == len(b_units)
        and not missing
        and not new_images
        and not changed
        and meta_a == meta_b
        and not a_truncated
        and not b_truncated
    ):
        verdict = "identical"
    else:
        verdict = "changed"

    return {
        "source": {"path": str(source_path), "sha256": source_digest},
        "candidate": {"path": str(candidate_path), "sha256": candidate_digest},
        "strict": strict,
        "approved": approved,
        "verdict": verdict,
        "text": {
            "source_units": len(a_units),
            "candidate_units": len(b_units),
            "preserved": preserved,
            "restructured": restructured,
            "reordered": reordered,
            "lost": lost_rows,
            "lost_total": lost_total,
            "added": added_rows,
            "added_total": added_total,
            "duplicated": duplicated,
            "whitespace_sensitive": {
                "pre_changed": pre_changed,
                "policy": "pre blocks compare byte-exact; prose blocks "
                "compare on collapsed inner whitespace",
            },
            "coverage": {
                "source_docs_truncated": a_truncated,
                "candidate_docs_truncated": b_truncated,
                "markup_not_compared": True,
                "rendering_not_compared": True,
            },
        },
        "assets": {
            "source_images": len(source_images),
            "candidate_images": len(candidate_images),
            "missing": missing[:max_rows],
            "missing_total": len(missing),
            "added": new_images[:max_rows],
            "added_total": len(new_images),
            "changed": [
                {
                    "name": n,
                    "source_sha256": source_images[n],
                    "candidate_sha256": candidate_images[n],
                }
                for n in changed[:max_rows]
            ],
            "changed_total": len(changed),
            "cover_entries": sorted(covers),
            "gate": "noncover missing images gate strict; cover resize is a "
            "reported, reviewable change",
        },
        "metadata": {
            "source": meta_a,
            "candidate": meta_b,
            "identical": meta_a == meta_b,
        },
    }
