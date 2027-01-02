"""Source/candidate preservation proof (#314, slice 1: the batch shape).

A read-only compare of two EPUBs that reports what a derived copy actually
did to the reading content, because validator counts and resolved-spine
counts never proved anything. The surfaces, compared independently:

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
- **Markup, links, and contents.** Emphasis, code, verse, heading levels,
  and alternative text on the aligned units; internal links and the entries
  of the nav document, NCX, and page list by the document they reach.

Strict mode vetoes unapproved loss: any dropped text unit, missing
noncover image, lost markup meaning, link, or contents entry is a loss
verdict, and ``--approve-candidate`` binds the
pass to one exact candidate SHA-256 so an approval cannot silently
stretch to a different file. Rendering fidelity and link fragments are not
compared; the report says so as coverage, never as proof.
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

from ._archive import (
    ArchiveTooLarge,
    file_sha256,
    refuse_oversized_entry,
    resolve_href,
)
from ._audit_book import Book, load_book
from ._graph import cover_paths, manifest_items, scan_content, table_entries
from ._reports import file_record

DC_NS = "{http://purl.org/dc/elements/1.1/}"

# Block elements whose directly-held text forms one comparison unit. A
# block nested inside another becomes its own unit: <div><p>a</p><p>b</p>
# </div> yields two units, and a text-holding <div> with no block children
# is itself the unit. Inline markup rides the unit's fingerprint (#314
# slice 2) instead of vanishing: formatting elements are compared as
# semantics on aligned pairs, not as bytes.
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

# Elements that hold blocks. Text placed straight into one of these has no
# block of its own, and a flattened book can hold all of its text that way.
_CONTAINER_TAGS = _BLOCK_TAGS | frozenset(
    "address article aside body center details dialog div dl fieldset figure "
    "footer form header hgroup hr main nav ol section summary table tbody tfoot "
    "thead tr ul".split()
)
_UNREAD_TAGS = ("script", "style", "template")

# Inline formatting whose presence is reading semantics: emphasis, stress,
# inline code, ruby, and the deletion/insertion pair a reviewed repair
# never silently applies. The words they wrap ride the fingerprint.
_INLINE_TAGS = frozenset(
    {
        "em",
        "i",
        "strong",
        "b",
        "code",
        "sub",
        "sup",
        "ruby",
        "s",
        "del",
        "ins",
        "q",
        "cite",
    }
)

# Tags that carry an epub:type (or calibre-related type) token worth
# reading for the verse flag; anything else contributes nothing.
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

# HTML elements that never have an end tag: they hold no content, so they are
# never an ancestor of anything.
VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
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
    """One block-level text unit: where it came from, what it says, and
    the markup semantics the slice-2 compare reads (the block tag, the
    formatted runs' tags wrapped around collapsed text, and flags)."""

    doc: str
    index: int
    kind: str  # "block" | "pre" | "image"
    # collapsed for blocks, byte-exact for pre, the alt text for a block
    # that holds nothing but images
    text: str
    tag: str = "p"
    # One entry per formatted run: ("em", "these words"). Runs appear in
    # document order; plain text contributes nothing.
    runs: tuple[tuple[str, str], ...] = ()
    # Reading flags this unit carries: "code" (a <pre> block or a
    # <code> run), "verse" (an epub:type verse token on the block or an
    # ancestor), "alt" (an image inside the block carries alt text).
    flags: frozenset[str] = frozenset()
    # The archive paths of an "image" unit's pictures.
    images: tuple[str, ...] = ()

    @property
    def heading_level(self) -> int | None:
        if self.tag in _HEADING_TAGS:
            return int(self.tag[1])
        return None


class _BlockCollector(HTMLParser):
    """Walks one content document and emits its block-level text units in
    document order. Text never crosses a block boundary, so a paragraph
    is the atom the aligner sees; ``<pre>`` content keeps its interior
    whitespace byte-exact (collapse-then-compare would hide exactly the
    damage whitespace-sensitivity exists to catch). Inline formatting
    opens a run: the run's tag and its collapsed text ride the unit's
    fingerprint so slice 2 compares emphasis, stress, inline code, and
    alt text on aligned pairs instead of declaring markup uncompared.
    Text that sits in a container such as a ``<div>`` and in no block is a
    unit too, from one container or block edge to the next."""

    def __init__(self, doc: str, budget: list[int]) -> None:
        super().__init__(convert_charrefs=True)
        self.doc = doc
        self.units: list[_Unit] = []
        self.truncated = False
        self.partial = False
        self._budget = budget
        self._stack: list[tuple[str, list[str], list[tuple[str, str]]]] = []
        # Every open element's tag and whether it sits in verse, itself
        # included, plus how many of each tag are open.
        self._ancestry: list[tuple[str, bool]] = []
        self._open_tags: Counter[str] = Counter()
        self._inline: list[str] = []  # open inline formatting tags
        self._images: list[str] = []  # pictures since the last unit
        # Text and runs outside every block, since the last edge
        self._loose: tuple[list[str], list[tuple[str, str]]] = ([], [])

    def _verse_open(self) -> bool:
        return bool(self._ancestry) and self._ancestry[-1][1]

    def _flush_loose(self) -> None:
        chunks, runs = self._loose
        if chunks:
            self._loose = ([], [])
            self._emit("div", chunks, runs)

    def close(self) -> None:
        super().close()
        self._flush_loose()

    def handle_starttag(self, tag, attrs):
        low = tag.lower()
        if low in _CONTAINER_TAGS:
            self._flush_loose()
        if low not in VOID_TAGS:
            types = ""
            for name, value in attrs:
                if (name or "").lower() in ("epub:type", "type"):
                    types = value or ""
                    break
            verse = self._verse_open() or any(
                token == "verse" or token.endswith(":verse")
                for token in types.lower().split()
            )
            self._ancestry.append((low, verse))
            self._open_tags[low] += 1
        if low in _BLOCK_TAGS:
            self._stack.append((low, [], []))
        elif low in _INLINE_TAGS:
            self._inline.append(low)
        elif low == "img":
            src = dict(attrs).get("src")
            if src and self._stack:
                self._images.append(resolve_href(src, posixpath.dirname(self.doc)))
            alt = ""
            for name, value in attrs:
                if (name or "").lower() == "alt":
                    alt = (value or "").strip()
                    break
            if alt and self._stack:
                # Alt text is accessibility content: it rides the
                # fingerprint like any run, so its loss compares.
                self._stack[-1][2].append(("alt", alt))

    def handle_endtag(self, tag):
        low = tag.lower()
        if low in _CONTAINER_TAGS:
            self._flush_loose()
        if low in _INLINE_TAGS and self._inline:
            # Tolerate tag soup: close the nearest matching inline.
            for k in range(len(self._inline) - 1, -1, -1):
                if self._inline[k] == low:
                    del self._inline[k]
                    break
        if low in _BLOCK_TAGS and self._stack:
            # Tolerate tag soup: pop up to and including the matching
            # open, keeping anything mis-nested above it.
            while self._stack:
                open_tag, chunks, runs = self._stack.pop()
                self._emit(open_tag, chunks, runs)
                if open_tag == low:
                    break
        # Close the matching element and anything left open inside it. An end
        # tag that matches nothing closes nothing.
        if self._open_tags[low]:
            while True:
                closed, _verse = self._ancestry.pop()
                self._open_tags[closed] -= 1
                if closed == low:
                    break

    def handle_data(self, data):
        if self._stack:
            _tag, chunks, runs = self._stack[-1]
        elif self._open_tags["body"] and not any(
            self._open_tags[name] for name in _UNREAD_TAGS
        ):
            chunks, runs = self._loose
        else:
            return
        chunks.append(data)
        if self._inline:
            collapsed = " ".join(data.split())
            if collapsed:
                # Nested formatting is all in force at once.
                runs.extend((name, collapsed) for name in dict.fromkeys(self._inline))

    def _emit(self, tag: str, chunks: list[str], runs: list[tuple[str, str]]) -> None:
        raw = "".join(chunks)
        flags: set[str] = set()
        images, self._images = tuple(self._images), []
        if tag == "pre":
            text = raw.strip("\n")
            kind = "pre"
        else:
            text = " ".join(raw.split())
            kind = "block"
        if not text.strip():
            # A block of images alone still says something when they carry
            # alt text, and that text is what the unit compares on.
            text = " ".join(" ".join(t.split()) for name, t in runs if name == "alt")
            kind = "image"
            if not text:
                return
        elif tag == "pre":
            flags.add("code")
        if any(name == "code" for name, _t in runs):
            flags.add("code")
        if self._verse_open():
            flags.add("verse")
        if any(name == "alt" for name, _t in runs):
            flags.add("alt")
        if self._budget[0] <= 0:
            self.truncated = True
            return
        self._budget[0] -= 1
        self.units.append(
            _Unit(
                self.doc,
                len(self.units),
                kind,
                text,
                tag,
                tuple(runs),
                frozenset(flags),
                images if kind == "image" else (),
            )
        )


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
) -> tuple[
    int,
    int,
    int,
    list[_Unit],
    list[_Unit],
    int,
    list[tuple[int, int]],
    list[tuple[tuple[int, int], tuple[int, int]]],
    list[tuple[str, str]],
]:
    """Classify the two unit sequences: preserved (equal, including
    split/merge runs whose collapsed joins agree), reordered (the same
    text present on both sides at different positions), lost (gone with
    no replacement), added (new), duplicated (added text that also occurs
    more than once in the candidate). Also returns the 1:1 matched pairs
    and the split/merge runs whose joins agree, so the slice-2 compare
    reads markup on exactly the pairs the aligner already trusts, and the
    (source document, candidate document) of every preserved unit, moved
    ones included."""
    preserved = 0
    restructured = 0
    lost: list[_Unit] = []
    added: list[_Unit] = []
    matched: list[tuple[int, int]] = []
    runs: list[tuple[tuple[int, int], tuple[int, int]]] = []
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
                runs.append(((i1, i2), (j1, j2)))
            else:
                lost.extend(a[i1:i2])
                added.extend(b[j1:j2])

    # Reorder passes. Two ways content can move without disappearing:
    # matched pairs whose relative order differs from the source (a swap
    # difflib still matches) show up as matched pairs outside the longest
    # increasing subsequence; and units difflib broke into delete+insert
    # are matched back by equal text (multiset, so repeated paragraphs
    # keep their counts honest).
    moves = [(a[i].doc, b[j].doc) for i, j in matched]
    for (i1, i2), (j1, j2) in runs:
        origins = {u.doc for u in a[i1:i2]}
        moves.extend((origin, u.doc) for u in b[j1:j2] for origin in origins)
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
            moves.extend(
                (u.doc, v.doc)
                for u, v in zip(group[:moved], counterpart[:moved], strict=True)
            )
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
    return (
        preserved,
        restructured,
        reordered,
        lost,
        added,
        duplicated,
        matched,
        runs,
        moves,
    )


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


def _image_hashes(path: Path) -> dict[str, str]:
    """Name -> sha256 for every image-format entry in the archive. Read
    straight from the file so cover vs noncover stays a package question,
    not an extraction one. An image that cannot be read whole within the
    loader's entry bound refuses the compare: its bytes would otherwise go
    unproven."""
    out: dict[str, str] = {}
    try:
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                if name.lower().endswith(_IMAGE_SUFFIXES):
                    out[name] = _entry_sha256(z, name, path)
    except VerifyRefused:
        raise
    except Exception as e:
        raise VerifyRefused(f"cannot read {path}: {type(e).__name__}: {e}") from e
    return out


def _entry_sha256(z: zipfile.ZipFile, name: str, path: Path) -> str:
    try:
        refuse_oversized_entry(z.getinfo(name))
    except ArchiveTooLarge as e:
        raise VerifyRefused(f"cannot compare an image in {path}: {e}") from e
    digest = hashlib.sha256()
    try:
        with z.open(name) as f:
            while chunk := f.read(1 << 20):
                digest.update(chunk)
    except Exception as e:
        raise VerifyRefused(
            f"cannot read image {name!r} in {path}: {type(e).__name__}: {e}"
        ) from e
    return digest.hexdigest()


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


def _wrapped_chars(runs: tuple[tuple[str, str], ...], tag: str) -> int:
    """Total collapsed characters one formatting tag wraps in a unit."""
    return sum(len(text) for name, text in runs if name == tag)


def _run_keys(runs: tuple[tuple[str, str], ...]) -> frozenset[tuple[str, str]]:
    return frozenset(runs)


def _fingerprint(unit: _Unit) -> tuple:
    return unit.text, unit.tag, unit.runs, unit.flags


def _compare_unit_markup(a: _Unit, b: _Unit) -> list[str]:
    """The semantic kinds one aligned pair lost. Only full losses gate:
    a formatting tag that wrapped text in the source and wraps none in
    the candidate is a loss of that semantics; partial re-wrapping is a
    reported change, never a gate (a reviewed strip may redistribute
    emphasis, and counting that as loss would veto honest work)."""
    kinds: list[str] = []
    level_a = a.heading_level
    level_b = b.heading_level
    if level_a is not None and level_b is None:
        kinds.append("heading-lost")
    elif level_a is not None and level_b is not None and level_a != level_b:
        kinds.append(f"heading-level-{level_a}-to-{level_b}")
    # Tag-level semantic loss, weighted by wrapped characters. em/i and
    # strong/b are one emphasis class each (retagging between them is a
    # stress change a reviewed strip may make, not a loss); code and alt
    # are their own classes; the rarer inline marks gate per tag.
    _CLASSES = (
        ("emphasis", ("em", "i", "strong", "b"), "emphasis-lost"),
        ("code", ("code",), "code-lost"),
        ("alt", ("alt",), "accessibility-lost"),
    )
    for _label, tags, kind in _CLASSES:
        src_wrapped = sum(_wrapped_chars(a.runs, t) for t in tags)
        cand_wrapped = sum(_wrapped_chars(b.runs, t) for t in tags)
        if src_wrapped > 0 and cand_wrapped == 0 and kind not in kinds:
            kinds.append(kind)
    for tag in sorted({name for name, _t in a.runs}):
        if tag in ("em", "i", "strong", "b", "code") or tag == "alt":
            continue
        if _wrapped_chars(a.runs, tag) > 0 and _wrapped_chars(b.runs, tag) == 0:
            kinds.append(f"{tag}-lost")
    # Flag loss: code and verse semantics can also live on the block
    # itself (a pre turned prose, a verse section flattened).
    for flag, kind in (("code", "code-lost"), ("verse", "verse-lost")):
        if flag in a.flags and flag not in b.flags and kind not in kinds:
            kinds.append(kind)
    return kinds


def _markup_compare(
    a: list[_Unit],
    b: list[_Unit],
    matched: list[tuple[int, int]],
    runs: list[tuple[tuple[int, int], tuple[int, int]]],
    max_rows: int,
) -> dict:
    """Slice 2's markup semantics: aligned pairs (the 1:1 matches plus
    the split/merge runs whose joins agree) compare their formatting
    fingerprints. Full losses are gate-class; everything else is a
    reported change. Coverage names what is still not proof: rendering
    fidelity, and any pair the aligner could not match."""
    losses: list[dict] = []
    changed = 0
    compared = len(matched)
    pairs: list[tuple[_Unit, _Unit]] = [(a[i], b[j]) for i, j in matched]
    for (i1, i2), (j1, j2) in runs:
        # A split/merge run compares as one merged pair: the candidate
        # side's units are concatenated fingerprint-wise.
        merged_a = _Unit(
            a[i1].doc,
            a[i1].index,
            a[i1].kind,
            " ".join(u.text for u in a[i1:i2]),
            a[i1].tag,
            tuple(r for u in a[i1:i2] for r in u.runs),
            frozenset(f for u in a[i1:i2] for f in u.flags),
        )
        merged_b = _Unit(
            b[j1].doc,
            b[j1].index,
            b[j1].kind,
            " ".join(u.text for u in b[j1:j2]),
            b[j1].tag,
            tuple(r for u in b[j1:j2] for r in u.runs),
            frozenset(f for u in b[j1:j2] for f in u.flags),
        )
        pairs.append((merged_a, merged_b))
        compared += 1
    have_a, have_b = (Counter(map(_fingerprint, units)) for units in (a, b))
    for pa, pb in pairs:
        kinds = _compare_unit_markup(pa, pb)
        # Words that occur as a heading and again as a plain line can pair up
        # crosswise once one of them moves. Nothing is lost while the
        # candidate holds as many units with exactly this text and markup.
        mark = _fingerprint(pa)
        if kinds and have_a[mark] and have_b[mark] >= have_a[mark]:
            changed += 1
        elif kinds:
            losses.append(
                {
                    "doc": pa.doc,
                    "index": pa.index,
                    "kinds": kinds,
                    "source_tag": pa.tag,
                    "candidate_tag": pb.tag,
                    "text": pa.text[:200],
                }
            )
        elif _run_keys(pa.runs) != _run_keys(pb.runs) or pa.flags != pb.flags:
            changed += 1
    return {
        "compared_pairs": compared,
        "changed_units": changed,
        "losses": losses[:max_rows],
        "losses_total": len(losses),
        "heading_order": _heading_order(a, b),
        "coverage": {
            "rendering_not_compared": True,
            "partial_rewrapping_not_gated": True,
            "policy": "full semantic losses gate; re-wrapped emphasis is "
            "a reported change, never a veto",
        },
    }


def _heading_order(a: list[_Unit], b: list[_Unit]) -> dict:
    """The heading sequence as order evidence: lost/added headings and
    how many kept their relative order. Reported, never gated -- heading
    loss already gates through the text alignment and markup compare."""
    heads_a = [(u.text, u.heading_level) for u in a if u.heading_level is not None]
    heads_b = [(u.text, u.heading_level) for u in b if u.heading_level is not None]
    lost = added = kept = 0
    counts_a = Counter(heads_a)
    counts_b = Counter(heads_b)
    for entry in counts_a:
        kept += min(counts_a[entry], counts_b.get(entry, 0))
    lost = len(heads_a) - kept
    added = len(heads_b) - (len(heads_a) - lost)
    seq = difflib.SequenceMatcher(
        None, [h for h in heads_a], [h for h in heads_b], autojunk=False
    )
    # Kept heads that sit at a different relative position are the
    # reorder evidence; equal blocks are the ones that stayed put.
    equal_len = sum(
        i2 - i1 for tag, i1, i2, _j1, _j2 in seq.get_opcodes() if tag == "equal"
    )
    reordered = max(0, kept - equal_len)
    return {
        "source_headings": len(heads_a),
        "candidate_headings": len(heads_b),
        "kept": kept,
        "lost": lost,
        "added": added,
        "reordered": reordered,
        "gated": False,
    }


def _internal_links(book: Book) -> dict[str, list[str]]:
    """Per spine document, the resolved archive paths of every internal
    link (an href that resolves to a spine member). Fragments are
    deliberately not kept: the reviewed split re-anchors fragment
    targets, so fragment equality is re-anchoring work, not proof
    (#314)."""
    out: dict[str, list[str]] = {}
    spine = set(book.spine)
    for doc in book.spine:
        scan = scan_content(book.docs.get(doc) or "")
        targets: list[str] = []
        for href in [] if scan.partial else scan.links:
            path = href.split("#", 1)[0]
            if not path:
                continue
            resolved = resolve_href(path, posixpath.dirname(doc))
            if resolved in spine:
                targets.append(resolved)
        out[doc] = targets
    return out


def _doc_origins(
    source_spine: list[str],
    candidate_spine: list[str],
    moves: list[tuple[str, str]],
    candidate_texts: set[str],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """The doc movement map from the aligner's preserved units: which
    source document each candidate document's content came from (majority
    vote), and every candidate document each source document became, in
    reading order.

    A page with no text to align (a plate, a cover, the lead-in a split cut
    off) has only its place to go by: the source page of the same name, or,
    among the pieces of a source page that no longer exists, that page.
    `candidate_texts` names the candidate documents that do have text."""
    votes: dict[str, Counter[str]] = {}
    for origin, cand in moves:
        votes.setdefault(cand, Counter())[origin] += 1
    b_to_a: dict[str, str] = {
        cand: min(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        for cand, counter in votes.items()
    }
    kept = set(candidate_spine)
    sources = set(source_spine)
    unaligned = sources - {origin for origin, _cand in moves}
    spine = list(dict.fromkeys(candidate_spine))
    # Pieces before a mapped one in the first pass, after it in the second.
    for order in (reversed(spine), iter(spine)):
        neighbor = None
        for cand in order:
            if cand not in b_to_a:
                silent = cand not in candidate_texts
                if cand in unaligned or (silent and cand in sources):
                    b_to_a[cand] = cand
                elif silent and neighbor is not None and neighbor not in kept:
                    b_to_a[cand] = neighbor
            neighbor = b_to_a.get(cand)
    a_to_b: dict[str, list[str]] = {}
    for cand in spine:
        if cand in b_to_a:
            a_to_b.setdefault(b_to_a[cand], []).append(cand)
    return b_to_a, a_to_b


def _joined_into(
    source_spine: list[str],
    moves: list[tuple[str, str]],
    b_to_a: dict[str, str],
    a_to_b: dict[str, list[str]],
) -> dict[str, str]:
    """Source documents whose text now sits in a file that came mostly from
    another document -> that other document. A link or contents entry to one
    of them is kept when it reaches the joined file."""
    homes: dict[str, Counter[str]] = {}
    for origin, cand in moves:
        homes.setdefault(origin, Counter())[cand] += 1
    joined = {}
    for doc in source_spine:
        if doc in homes and doc not in a_to_b:
            cand = min(homes[doc].items(), key=lambda kv: (-kv[1], kv[0]))[0]
            if cand in b_to_a:
                joined[doc] = b_to_a[cand]
    return joined


def _link_compare(
    a_links: dict[str, list[str]],
    b_links: dict[str, list[str]],
    b_to_a: dict[str, str],
    a_to_b: dict[str, list[str]],
    max_rows: int,
) -> dict:
    """Slice 2's linked target equivalence: a source link from document D
    to target T is preserved when the candidate's links from the documents
    D became include one into content that came from T, at matching
    multiplicity.
    Link loss is gate-class where the involved documents were mapped;
    documents with no matched content anywhere are coverage (their links
    cannot be attributed, and claiming equivalence there would be
    guessing)."""
    lost: list[dict] = []
    unmapped_links = 0
    compared_sources = 0
    for src_doc, targets in sorted(a_links.items()):
        dest_docs = a_to_b.get(src_doc)
        if not dest_docs:
            unmapped_links += len(targets)
            continue
        compared_sources += 1
        actual = Counter(
            b_to_a.get(t, "?" + t) for dest in dest_docs for t in b_links.get(dest, ())
        )
        for target, want in sorted(Counter(targets).items()):
            if actual[target] < want:
                lost.append(
                    {
                        "from_source_doc": src_doc,
                        "from_candidate_doc": dest_docs[0],
                        "from_candidate_docs": dest_docs,
                        "target": target,
                        "missing": want - actual[target],
                    }
                )
    return {
        "source_internal": sum(len(v) for v in a_links.values()),
        "candidate_internal": sum(len(v) for v in b_links.values()),
        "compared_source_docs": compared_sources,
        "lost": lost[:max_rows],
        "lost_total": len(lost),
        "unmapped_links": unmapped_links,
        "coverage": {
            "fragment_not_compared": True,
            "external_links_not_compared": True,
            "policy": "targets are source documents; a link gates when no "
            "candidate link from the same content reaches content that came "
            "from its target, but unmapped source docs contribute coverage "
            "only",
        },
    }


_Entries = list[tuple[str, str, int]]


def _nav_entries(book: Book, kind: str, *, pages: bool = False) -> _Entries | None:
    """One table's entries that reach a spine document, as (label, resolved
    target, level), or None when the book has no such table."""
    found = table_entries(book, kind, pages=pages)
    if found is None:
        return None
    member, entries = found
    spine = set(book.spine)
    resolved = []
    for label, href, level in entries:
        path = href.split("#", 1)[0]
        if path and (target := resolve_href(path, posixpath.dirname(member))) in spine:
            resolved.append((label, target, level))
    return resolved


def _page_entries(book: Book) -> _Entries:
    """The page list, from the navigation document or else the NCX."""
    return _nav_entries(book, "nav", pages=True) or (
        _nav_entries(book, "ncx", pages=True) or []
    )


def _nav_compare(
    a_nav: tuple[str, _Entries],
    b_nav: tuple[str, _Entries],
    b_to_a: dict[str, str],
    max_rows: int,
) -> dict:
    """Slice 2's nav mapping: entry (label, resolved target) multisets,
    candidate targets normalized through the doc movement map. A lost
    entry is gate-class (the reading TOC is content); added entries are
    reported; fragment-only differences are re-anchoring, not compared."""
    kind_a, rows_a = a_nav
    kind_b, rows_b = b_nav
    rows_b = [(label, b_to_a.get(t, "?" + t), level) for label, t, level in rows_b]
    entries_a = [row[:2] for row in rows_a]
    norm_b = [row[:2] for row in rows_b]
    counts_a = Counter(entries_a)
    counts_b = Counter(norm_b)
    lost: list[dict] = []
    for label, target in sorted(counts_a):
        want = counts_a[(label, target)]
        have = counts_b.get((label, target), 0)
        if have < want:
            lost.append(
                {"label": label[:120], "target": target, "missing": want - have}
            )
    added_total = sum(
        count for key, count in counts_b.items() if counts_a.get(key, 0) < count
    )
    fragment_only = sum(
        1
        for (label, target), count in counts_a.items()
        for (label2, target2), count2 in counts_b.items()
        if label == label2 and target != target2
    )
    return {
        "kind": kind_a if kind_a != "none" else kind_b,
        "source_entries": len(entries_a),
        "candidate_entries": len(norm_b),
        "lost": lost[:max_rows],
        "lost_total": len(lost),
        "added_total": added_total,
        # the same entries in another order, or nested differently
        "rearranged": counts_a == counts_b and rows_a != rows_b,
        "fragment_only_diffs": fragment_only,
        "coverage": {
            "fragment_not_compared": True,
            "policy": "added nav entries are reported, never gated; a "
            "'?name' target is an entry into content the candidate "
            "moved or lost",
        },
    }


def _multiplicity_compare(
    source: Book,
    candidate: Book,
    source_images: dict[str, str],
    candidate_images: dict[str, str],
    max_rows: int,
) -> dict:
    """How many manifest items reference each distinct image digest on
    each side. A digest losing manifest references is multiplicity loss:
    reported, never gated -- usage-count edits are a reviewed layout
    change, and only the bytes themselves gate (the asset inventory)."""

    def _manifest_counts(book: Book, hashes: dict[str, str]) -> Counter[str]:
        return Counter(
            hashes[item.path]
            for item in manifest_items(book.opf, book.opf_path)
            if item.path in hashes
        )

    counts_a = _manifest_counts(source, source_images)
    counts_b = _manifest_counts(candidate, candidate_images)
    changes = []
    for digest in sorted(set(counts_a) & set(counts_b)):
        if counts_a[digest] != counts_b[digest]:
            changes.append(
                {
                    "sha256": digest[:16],
                    "source_items": counts_a[digest],
                    "candidate_items": counts_b[digest],
                }
            )
    return {
        "source_digests": len(counts_a),
        "candidate_digests": len(counts_b),
        "changed": changes[:max_rows],
        "changed_total": len(changes),
        "gated": False,
        "coverage": {
            "policy": "manifest reference counts per byte-identical "
            "digest; usage edits are a reviewed layout change, only "
            "missing/changed bytes gate",
        },
    }


def location_map(source_path: Path, candidate_path: Path) -> dict:
    """Where each text block of the source went, for carrying bookmarks and
    notes to the candidate. Blocks count from 0 inside their document, and
    offsets are UTF-16 units into the block's text, the unit EPUB CFIs use.

    `same` and `relocated` blocks were aligned, or their text occurs once in
    each book. `ambiguous` text occurs several times, so its place is not
    guessed, and `unmapped` text is not in the candidate."""
    books = [load_book(source_path), load_book(candidate_path)]
    (a, a_cut), (b, b_cut) = (_book_units(book) for book in books)
    _p, _r, _m, _lost, _added, _d, matched, runs, _moves = _align(a, b)
    spines = [{doc: i for i, doc in reversed([*enumerate(x.spine)])} for x in books]

    def place(unit: _Unit, side: int, **extra: int) -> dict:
        return {
            "doc": unit.doc,
            "spine_index": spines[side][unit.doc],
            "block": unit.index,
            **extra,
        }

    found: dict[int, list[dict]] = {
        i: [place(b[j], 1, source_offset=0, offset=0)] for i, j in matched
    }
    for (i1, i2), (j1, j2) in runs:
        # Both sides join to the same text: cut it at every block edge.
        starts = [_utf16_starts(units) for units in (a[i1:i2], b[j1:j2])]
        for i, (at, end) in enumerate(starts[0], i1):
            found[i] = [
                place(
                    b[j],
                    1,
                    source_offset=max(at, other) - at,
                    offset=max(at, other) - other,
                )
                for j, (other, other_end) in enumerate(starts[1], j1)
                if max(at, other) < min(end, other_end)
            ]
    counts = [Counter(u.text for u in units) for units in (a, b)]
    only = {u.text: u for u in b if counts[1][u.text] == 1}
    rows = []
    for i, unit in enumerate(a):
        targets = found.get(i, [])
        if not targets and counts[0][unit.text] == 1 and unit.text in only:
            targets = [place(only[unit.text], 1, source_offset=0, offset=0)]
        source = place(unit, 0)
        if not targets:
            status = "ambiguous" if counts[1][unit.text] else "unmapped"
        elif targets == [{**source, "source_offset": 0, "offset": 0}]:
            status = "same"
        else:
            status = "relocated"
        rows.append({"source": source, "candidate": targets, "status": status})
    return {
        "blocks": rows,
        "counts": {
            status: sum(row["status"] == status for row in rows)
            for status in ("same", "relocated", "ambiguous", "unmapped")
        },
        "truncated_documents": {"source": a_cut, "candidate": b_cut},
    }


def _utf16_starts(units: list[_Unit]) -> list[tuple[int, int]]:
    """Each unit's (start, end) in the units' space-joined text."""
    out, at = [], 0
    for unit in units:
        end = at + len(unit.text.encode("utf-16-le", "surrogatepass")) // 2
        out.append((at, end))
        at = end + 1
    return out


def compare_books(
    source_path: Path,
    candidate_path: Path,
    *,
    strict: bool = False,
    approve_candidate: str | None = None,
    max_rows: int = _MAX_ROWS,
) -> dict:
    """The compare: ordered text alignment, asset inventory, package
    metadata, and -- since slice 2 (#314) -- markup semantics on aligned
    pairs, linked target equivalence, nav mapping, and manifest
    multiplicity, each reported with its coverage. Raises VerifyRefused
    when either file cannot be read as a package; every other state is
    evidence."""
    try:
        path = source_path
        source = load_book(path)
        path = candidate_path
        candidate = load_book(path)
    except Exception as e:
        raise VerifyRefused(f"cannot read {path}: {type(e).__name__}: {e}") from e

    a_units, a_truncated = _book_units(source)
    b_units, b_truncated = _book_units(candidate)
    (
        preserved,
        restructured,
        reordered,
        lost,
        added,
        duplicated,
        matched,
        runs,
        moves,
    ) = _align(a_units, b_units)

    covers = cover_paths(source) | cover_paths(candidate)
    # A cover page may be replaced or removed: its alt text goes with it.
    kept_lost = [u for u in lost if not u.images or not covers.issuperset(u.images)]
    cover_alt_lost = len(lost) - len(kept_lost)
    lost = kept_lost

    lost_rows, lost_total = _rows(lost, max_rows)
    added_rows, added_total = _rows(added, max_rows)
    pre_changed = sum(1 for u in lost if u.kind == "pre") + sum(
        1 for u in added if u.kind == "pre"
    )

    source_digest = file_sha256(source_path)
    candidate_digest = file_sha256(candidate_path)
    source_images = _image_hashes(source_path)
    candidate_images = _image_hashes(candidate_path)
    missing = sorted(set(source_images) - set(candidate_images))
    new_images = sorted(set(candidate_images) - set(source_images))
    changed = sorted(
        n
        for n in set(source_images) & set(candidate_images)
        if source_images[n] != candidate_images[n]
    )
    missing_noncover = [n for n in missing if n not in covers]

    meta_a = _metadata(source.opf)
    meta_b = _metadata(candidate.opf)

    # Slice 2 (#314): markup semantics, linked targets, nav mapping, and
    # multiplicity on the same engine. Each reports its own coverage.
    markup = _markup_compare(a_units, b_units, matched, runs, max_rows)
    b_to_a, a_to_b = _doc_origins(
        source.spine, candidate.spine, moves, {u.doc for u in b_units}
    )
    joined = _joined_into(source.spine, moves, b_to_a, a_to_b)
    source_links: dict[str, list[str]] = {}
    for doc, targets in _internal_links(source).items():
        source_links.setdefault(joined.get(doc, doc), []).extend(
            joined.get(target, target) for target in targets
        )
    links = _link_compare(
        source_links,
        _internal_links(candidate),
        b_to_a,
        a_to_b,
        max_rows,
    )

    def compare_table(a: tuple[str, _Entries], b: tuple[str, _Entries]) -> dict:
        rows = [(label, joined.get(t, t), level) for label, t, level in a[1]]
        return _nav_compare((a[0], rows), b, b_to_a, max_rows)

    def primary(book: Book) -> tuple[str, _Entries]:
        for kind in ("nav", "ncx"):
            if (rows := _nav_entries(book, kind)) is not None:
                return kind, rows
        return "none", []

    nav = compare_table(primary(source), primary(candidate))
    # A book with both tables gets its NCX compared too. Dropping the whole
    # NCX is a format choice; the navigation document still carries the entries.
    ncx = None
    if nav["kind"] == "nav":
        ncx_a, ncx_b = (_nav_entries(book, "ncx") for book in (source, candidate))
        if ncx_a is not None and ncx_b is not None:
            ncx = compare_table(("ncx", ncx_a), ("ncx", ncx_b))
    pages = compare_table(
        ("page-list", _page_entries(source)), ("page-list", _page_entries(candidate))
    )
    tables = [table for table in (nav, ncx, pages) if table is not None]
    multiplicity = _multiplicity_compare(
        source, candidate, source_images, candidate_images, max_rows
    )

    net_loss = (
        len(lost)
        + len(missing_noncover)
        + markup["losses_total"]
        + links["lost_total"]
        + sum(table["lost_total"] for table in tables)
    )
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
        and markup["losses_total"] == 0
        and markup["changed_units"] == 0
        and links["lost_total"] == 0
        and not any(t["added_total"] or t["rearranged"] for t in tables)
        and multiplicity["changed_total"] == 0
        and links["source_internal"] == links["candidate_internal"]
        and all(t["source_entries"] == t["candidate_entries"] for t in tables)
    ):
        verdict = "identical"
    else:
        verdict = "changed"

    return {
        "source": file_record(source_path, source_digest),
        "candidate": file_record(candidate_path, candidate_digest),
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
            "cover_alt_lost": cover_alt_lost,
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
                "rendering_not_compared": True,
            },
        },
        "markup": markup,
        "links": links,
        "nav": nav,
        "ncx": ncx,
        "pages": pages,
        "multiplicity": multiplicity,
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
