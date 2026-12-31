"""The chapter-structure analyzer (#289): a read-only census of the
logical chapters an EPUB already declares (nav/NCX targets) against the
heading structure its spine documents actually carry, with reviewable
boundary evidence for chapters the navigation never lists.

Built on the shared inspection graph (#312), never on a second parser.
Advisory by contract: the census is decision material for a human (or the
split-plan workflow #290), never a verdict and never a rewrite -- ToC
synthesis and automatic splitting stay out of the repair charter
permanently (programmer contracts; the monolithic threshold is the review
trigger, never an instruction).

Every derived field is marked as such by living under `candidates` or
carrying a mapping name; the raw census numbers are graph evidence. Each
derived row section is {"records", "count", "truncated"} with a truthful
count past its cap.
"""

from __future__ import annotations

import os

from ._audit_book import Book
from ._graph import _norm_toc_target, build_graph
from .pagination import number_value

# Caps: the census rows are bounded so a pathological book cannot flood
# the report or the JSON record; each section's count stays truthful
# past its cap.
_MAX_MULTI_ROWS = 50
_MAX_SPANNED_ROWS = 50
_MAX_CANDIDATES = 200
_MAX_SNIPPET = 120

# Chapter-name grammar: the first token carries the signal. Markers and
# named sections accept the bare word (both english spellings of
# acknowledgements); numerals delegate to pagination's canonical
# page-number grammar, which accepts an optional trailing period
# ("12. The Whore of Lorien"), roman numerals under 100, and excludes
# year-range numbers and roman-shaped prose words ("mix", "div") -- so a
# heading that is exactly "1850" is not chapter evidence.
_CHAPTER_MARKERS = ("chapter", "part", "book", "volume", "section")
_NAMED_SECTIONS = (
    "prologue",
    "epilogue",
    "interlude",
    "foreword",
    "afterword",
    "preface",
    "introduction",
    "acknowledgements",
    "acknowledgments",
    "appendix",
)


def _chapter_grammar(text: str) -> bool:
    t = text.strip().lower()
    if not t or len(t) > 80:
        return False
    words = t.split(maxsplit=1)
    head = words[0].rstrip(".:") if words else ""
    if head in _CHAPTER_MARKERS or head in _NAMED_SECTIONS:
        return True
    return number_value(head) is not None


def _tree_depth(nodes: list) -> int:
    depth = 0
    for node in nodes:
        depth = max(depth, 1 + _tree_depth(node.get("children") or []))
    return depth


def _section(rows: list, cap: int) -> dict:
    return {
        "records": rows[:cap],
        "count": len(rows),
        "truncated": len(rows) > cap,
    }


def analyze_chapters(book: Book, *, graph: dict | None = None) -> dict:
    """The chapters census over one loaded Book (see the module docstring
    for the contract). Reuses the graph's single render of the spine, so
    `audit all` adds no second text pass."""
    if graph is None:
        graph = build_graph(book)
    out = {
        "docs": len(book.spine),
        "nav_targets": 0,
        "toc_depth": 0,
        "multi_chapter_docs": {"records": [], "count": 0, "truncated": False},
        "spanned_sections": {"records": [], "count": 0, "truncated": False},
        "candidates": {"records": [], "count": 0, "truncated": False},
        "largest_doc": "",
        "largest_doc_chars": 0,
        "targets_in_largest": 0,
    }
    if book.opf is None:
        return out

    # --- targets: nav and NCX leaves, resolved against their own dirs ----
    nav_dir = _dir_of(graph["nav"]["path"])
    ncx_dir = _dir_of(graph["ncx"]["path"])
    targets: list[tuple[str, str | None, str]] = []

    def _collect(tree: list, base: str, depth: int) -> None:
        if depth > 100:
            return  # mirrors the graph's own construction depth bound
        for node in tree:
            href = node.get("href")
            if href:
                path, frag = _resolve_target(href, base)
                if path:
                    targets.append((path, frag, node.get("label") or ""))
            _collect(node.get("children") or [], base, depth + 1)

    _collect(graph["nav"]["toc"], nav_dir, 0)
    _collect(graph["ncx"]["toc"], ncx_dir, 0)
    # an EPUB 3 book describes its chapters twice (nav + NCX); one
    # logical anchor counts once no matter how many sides declare it
    seen: set[tuple[str, str | None]] = set()
    deduped: list[tuple[str, str | None, str]] = []
    for path, frag, label in targets:
        key = (path, frag)
        if key in seen:
            continue
        seen.add(key)
        deduped.append((path, frag, label))
    targets = deduped
    out["nav_targets"] = len(targets)
    out["toc_depth"] = max(
        _tree_depth(graph["nav"]["toc"]), _tree_depth(graph["ncx"]["toc"])
    )

    # --- mappings ---------------------------------------------------------
    per_doc: dict[str, int] = {}
    for path, _frag, _label in targets:
        per_doc[path] = per_doc.get(path, 0) + 1
    multi = sorted(
        ({"path": path, "targets": n} for path, n in per_doc.items() if n > 1),
        key=lambda row: -row["targets"],
    )
    out["multi_chapter_docs"] = _section(multi, _MAX_MULTI_ROWS)

    def _subtree_docs(nodes: list, acc: set, base: str, depth: int) -> None:
        if depth > 100:
            return
        for node in nodes:
            href = node.get("href")
            if href:
                path, _frag = _resolve_target(href, base)
                if path:
                    acc.add(path)
            _subtree_docs(node.get("children") or [], acc, base, depth + 1)

    # one section spanning documents counts once even when both ToC sides
    # describe it: the resolved document set is the identity, first label
    # wins (label drift between the sides is tocdraft's story, not here)
    spanned: list[dict] = []
    spanned_seen: set[frozenset] = set()
    for tree, base in ((graph["nav"]["toc"], nav_dir), (graph["ncx"]["toc"], ncx_dir)):
        for node in tree:
            if not node.get("children"):
                continue
            docs: set[str] = set()
            _subtree_docs([node], docs, base, 0)
            key = frozenset(docs)
            if len(docs) > 1 and key not in spanned_seen:
                spanned_seen.add(key)
                spanned.append({"label": node.get("label") or "", "docs": sorted(docs)})
    out["spanned_sections"] = _section(spanned, _MAX_SPANNED_ROWS)

    # --- boundary candidates: chapter-grammar headings the nav never
    # addresses -----------------------------------------------------------
    spine_index = {path: i for i, path in enumerate(book.spine)}
    addressed: set[tuple[str, str | None]] = set()
    top_addressed: set[str] = set()
    fragment_addressed: set[str] = set()
    for path, frag, _label in targets:
        addressed.add((path, frag))
        if frag is None:
            top_addressed.add(path)
        else:
            fragment_addressed.add(path)
    candidate_rows: list[dict] = []
    for row in graph["documents"]:
        if row["source"] != "spine":
            continue
        doc = row["path"]
        for position, heading in enumerate(row["outline"]):
            if heading["level"] > 2 or not _chapter_grammar(heading["text"]):
                continue
            frag = heading["id"]
            if (doc, frag) in addressed:
                continue
            if doc in top_addressed and position == 0:
                # a no-fragment target names the top of the document by
                # convention: its first heading IS the listed chapter start
                continue
            if frag is None and doc in fragment_addressed:
                # ambiguous by construction: the document's navigation
                # addresses anchors inside it, and an id-less heading
                # cannot prove itself unaddressed; reporting it would
                # manufacture candidates
                continue
            candidate_rows.append(
                {
                    "doc": doc,
                    "index": spine_index.get(doc),
                    "level": heading["level"],
                    "text": heading["text"][:_MAX_SNIPPET],
                    "id": frag,
                }
            )
    out["candidates"] = _section(candidate_rows, _MAX_CANDIDATES)

    # --- size evidence (the monolithic analyzer owns the verdict) ---------
    worst = max(
        (row for row in graph["documents"] if row["source"] == "spine"),
        key=lambda row: row["decoded_chars"],
        default=None,
    )
    if worst is not None:
        out["largest_doc"] = worst["path"]
        out["largest_doc_chars"] = worst["decoded_chars"]
        out["targets_in_largest"] = per_doc.get(worst["path"], 0)
    return out


def _dir_of(path: str | None) -> str:
    return os.path.dirname(path) if path else ""


def _resolve_target(href: str, base: str) -> tuple[str, str | None]:
    path, frag = _norm_toc_target(href, base)
    return path, frag
