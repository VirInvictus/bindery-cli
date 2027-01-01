"""The profile-aware technical quality grade (#288).

A read-only composite over the audit battery's own analyzers: the same
single-pass loader evidence (visible texts, protection flags, the
chapter census, the graph) graded by a versioned rubric into dimension
scores, one weighted score, and a letter grade. NOT a literary rating
and NOT EPUBCheck certification: a validator-clean monolith with real
chapters is a reading-ergonomics finding, and a well-made EPUB 2 with
an NCX is not penalized for lacking a nav document.

The honesty rules, in one place:

* **Unknown is not zero.** The conformance dimension scores only from a
  caller-supplied validator record (`--validator-report`, the JSON a
  prior sweep already wrote); without one the dimension is UNKNOWN,
  excluded from the weighted score, and the confidence number says how
  much of the rubric actually answered. A missing or failed check is
  never a clean finding.
* **Fatal overrides.** Unreadable or placeholder-stubbed content is an
  F regardless of how favorable the average is; severity cannot be
  improved by losing content, and correlated evidence fires once (each
  evidence key is deduplicated per dimension).
* **Profiles, not punishment.** `reflowable` (default) treats a
  monolithic document as an ergonomics finding; `prose-monolith`
  (poetry, reference, technical works) records the signal as advisory
  and does not penalize it; `fixed-layout` (auto-detected from the
  imagescan's viewport/carrier signals) suppresses text-volume
  penalties for image-driven books; `epub2-legacy` treats the NCX as
  the canonical navigation (no nav-document penalty). A profile
  override is transparent and recorded in the envelope; chapter
  separation is stewardship evidence, never a conformance demand.

The envelope carries the tool/rubric versions, profile, per-dimension
evidence and reasons, recommendations (repair / manual review /
re-source), confidence, and coverage -- deterministic order, stable
keys -- so the same book can be compared before and after a repair
without silently comparing incompatible profiles. The caller attaches
the source digest (the verb owns the file bytes).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bindery._audit_book import Book

from bindery._audit_analyzers import analyze_a11y
from bindery._audit_chapters import analyze_chapters
from bindery._audit_contamination import analyze_contamination
from bindery._audit_navigation import analyze_cover, analyze_tocdrift
from bindery._audit_prose import analyze_ocr, is_ocr_damaged
from bindery._audit_shape import (
    analyze_completeness,
    analyze_emptytext,
    analyze_imagescan,
    analyze_monolithic,
    classify,
    is_monolithic,
)
from bindery._checks import epubveri_summary_counts
from bindery._graph import build_graph

RUBRIC_VERSION = 1

PROFILES = ("reflowable", "prose-monolith", "fixed-layout", "epub2-legacy")

# Weight, description. conformance is optional: it scores only from a
# supplied validator record, and its weight participates in confidence
# either way (an unscored dimension lowers confidence honestly).
DIMENSIONS: dict[str, dict[str, Any]] = {
    "archive": {"weight": 2.0, "about": "container, spine resolution, readability"},
    "structure": {
        "weight": 2.0,
        "about": "chapter shape, document sizes, census evidence",
    },
    "content": {"weight": 2.0, "about": "text volume, OCR damage, contamination"},
    "navigation": {"weight": 1.0, "about": "nav/NCX wiring and drift"},
    "presentation": {"weight": 1.0, "about": "images, cover, accessibility"},
    "conformance": {"weight": 1.5, "about": "validator codes (optional record)"},
}

_MINOR_PENALTY = 5.0
_MAJOR_PENALTY = 20.0
_MINOR_CAP = 30.0
_MAJOR_CAP = 60.0

FATAL_STUB_FRACTION = 0.25
FATAL_UNREADABLE_FRACTION = 0.2

__all__ = [
    "RUBRIC_VERSION",
    "PROFILES",
    "DIMENSIONS",
    "grade_quality",
    "load_validator_record",
]


class _Dimension:
    """One dimension's accumulator: penalties by class, deduplicated
    evidence keys, and the reason lines that explain every subtraction."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.minor = 0.0
        self.major = 0.0
        self.evidence: list[str] = []
        self.reasons: list[str] = []
        self.fatal = False
        self.known = True

    def minor_hit(self, key: str, reason: str) -> None:
        if key in self.evidence:
            return  # correlated evidence fires once
        self.evidence.append(key)
        if self.minor < _MINOR_CAP:
            self.minor += _MINOR_PENALTY
            self.reasons.append(reason)

    def major_hit(self, key: str, reason: str) -> None:
        if key in self.evidence:
            return
        self.evidence.append(key)
        if self.major < _MAJOR_CAP:
            self.major += _MAJOR_PENALTY
            self.reasons.append(reason)

    def fatal_hit(self, key: str, reason: str) -> None:
        if key in self.evidence:
            return
        self.evidence.append(key)
        self.fatal = True
        self.reasons.append(reason)

    def advisory(self, key: str, reason: str) -> None:
        if key not in self.evidence:
            self.evidence.append(key)
            self.reasons.append(reason)

    def mark_unknown(self, reason: str) -> None:
        self.known = False
        self.reasons.append(reason)

    def score(self) -> float:
        return max(
            0.0, 100.0 - min(self.minor, _MINOR_CAP) - min(self.major, _MAJOR_CAP)
        )

    def row(self) -> dict[str, Any]:
        return {
            "score": round(self.score(), 1),
            "known": self.known,
            "evidence": sorted(self.evidence),
            "reasons": list(self.reasons),
            "fatal": self.fatal,
        }


def load_validator_record(path: str | None) -> dict[str, Any] | None:
    """A validator record a prior sweep already wrote (epubcheck JSON or
    the sweep's oracle-out summary). Parsed leniently; a file that will
    not parse is an explicit error, never a silent clean sheet."""
    if path is None:
        return None
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as e:
        raise ValueError(f"validator record {path} is not JSON: {e}") from None
    if not isinstance(data, dict):
        raise ValueError(f"validator record {path} must be a JSON object")
    return data


def _finding_counts(
    findings: object, *, epubveri: bool, allow_empty: bool = False
) -> tuple[int, int, int]:
    if not isinstance(findings, list) or (not findings and not allow_empty):
        raise ValueError("validator findings require a list and evidence when empty")
    totals = {"fatal": 0, "error": 0, "warning": 0}
    for finding in findings:
        if not isinstance(finding, dict) or (
            epubveri and finding.get("type") != "finding"
        ):
            raise ValueError("invalid validator finding")
        severity = finding.get("severity")
        if not isinstance(severity, str):
            raise ValueError("validator finding is missing its severity")
        level = severity.lower()
        if level in totals:
            totals[level] += 1
        elif level not in ("info", "usage"):
            raise ValueError("unknown or suppressed validator severity")
    return totals["fatal"], totals["error"], totals["warning"]


def _epubveri_counts(
    record: dict[str, Any], entry: dict[str, Any]
) -> tuple[int, int, int]:
    counts = epubveri_summary_counts(entry.get("summary"))
    if "summary" in entry and counts is None:
        raise ValueError("invalid epubveri validator summary")
    if "items" in entry:
        measured = _finding_counts(
            entry["items"], epubveri=True, allow_empty=counts is not None
        )
        if counts is not None and measured != counts:
            raise ValueError("epubveri validator findings disagree with summary")
        counts = measured
    if counts is None:
        raise ValueError("epubveri validator report has no measured findings")
    verdict = "problems" if counts[0] or counts[1] else "ok"
    if (
        record.get("convention", "0.7") != "0.7"
        or record.get("status", verdict) != verdict
        or entry.get("status", verdict) != verdict
    ):
        raise ValueError("unsupported or inconsistent epubveri validator report")
    return counts


def _validator_counts(record: dict[str, Any]) -> tuple[int, int, int]:
    """Read one measured result. Missing or conflicting counts cannot certify a book."""
    tool = record.get("tool")
    explicit = {"before", "after", "fatal", "fatals", "errors", "warnings"}
    if tool == "epubveri" and "inputs" in record:
        inputs = record["inputs"]
        if (
            not isinstance(inputs, list)
            or len(inputs) != 1
            or not isinstance(inputs[0], dict)
            or record.keys() & (explicit | {"messages", "checker", "items", "summary"})
            or "summary" not in inputs[0]
        ):
            raise ValueError("epubveri validator report must describe one input")
        return _epubveri_counts(record, inputs[0])

    if "messages" in record or "checker" in record:
        # EPUBCheck includes manifest `items`, not findings. A bare, nonempty
        # messages excerpt is supported, but an empty array alone establishes
        # no successful check; require the checker counts for that case.
        if (
            tool not in (None, "epubcheck")
            or record.keys() & (explicit | {"inputs", "summary"})
            or ("items" in record and "checker" not in record)
        ):
            raise ValueError("ambiguous or unrecognized EPUBCheck validator report")
        checker = record.get("checker")
        counts = _finding_counts(
            record.get("messages"),
            epubveri=False,
            allow_empty=isinstance(checker, dict),
        )
        if "checker" in record:
            if not isinstance(checker, dict):
                raise ValueError("invalid EPUBCheck validator counts")
            measured = tuple(checker.get(k) for k in ("nFatal", "nError", "nWarning"))
            if any(type(n) is not int or n < 0 for n in measured) or measured != counts:
                raise ValueError(
                    "EPUBCheck validator messages disagree with checker counts"
                )
        return counts

    if "items" in record or tool == "epubveri":
        # A single, nonempty excerpt of findings remains a supported input.
        # Empty items require a complete count summary and the tool identity.
        if (
            tool not in (None, "epubveri")
            or record.keys() & (explicit | {"inputs"})
            or ("summary" in record and tool != "epubveri")
        ):
            raise ValueError("ambiguous or unrecognized epubveri validator report")
        return _epubveri_counts(record, record)

    # A repair can have a measurement only before the attempted change.
    nested = "after" in record or "before" in record
    data = record.get("after") if nested else record
    if data is None:
        data = record.get("before")
    if not isinstance(data, dict) or ("fatal" in data and "fatals" in data):
        raise ValueError("invalid validator counts")
    counts = (
        data.get("fatals", data.get("fatal")),
        data.get("errors"),
        data.get("warnings", 0 if nested else None),
    )
    if any(type(n) is not int or n < 0 for n in counts):
        raise ValueError(
            "expected non-negative integer validator counts for fatal, errors and warnings"
        )
    return counts


def _conformance_dimension(dim: _Dimension, record: dict[str, Any] | None) -> None:
    if record is None:
        dim.mark_unknown(
            "no validator record supplied: conformance is UNKNOWN, not clean"
        )
        return
    fatals, errors, warnings = _validator_counts(record)
    if fatals:
        dim.fatal_hit("validator-fatal", f"{fatals} fatal validator finding(s)")
    if errors:
        dim.major_hit("validator-errors", f"{errors} validator error finding(s)")
    if warnings:
        dim.minor_hit("validator-warnings", f"{warnings} validator warning(s)")
    if not dim.evidence:
        dim.reasons.append("validator record carried no findings")


def grade_quality(
    book: Book,
    *,
    profile_override: str | None = None,
    validator_record: dict[str, Any] | None = None,
    max_doc_chars: int = 400_000,
    min_chars: int = 20,
    thin_chars: int = 2000,
) -> dict[str, Any]:
    """Grade one loaded book. Every input analyzer is the audit
    battery's own; nothing reopens the archive and nothing runs a
    validator."""
    if profile_override is not None and profile_override not in PROFILES:
        raise ValueError(
            f"unknown profile {profile_override!r}; profiles are {', '.join(PROFILES)}"
        )

    dims = {name: _Dimension(name) for name in DIMENSIONS}

    # Resolve the profile before charging any profile-sensitive penalties.
    imagescan = analyze_imagescan(book)
    if profile_override:
        profile = profile_override
        profile_source = "override"
    elif imagescan.get("fixed_layout"):
        profile = "fixed-layout"
        profile_source = "declared-signals"
    else:
        version = (
            (book.opf.get("version") or "").strip() if book.opf is not None else ""
        )
        profile = "epub2-legacy" if version.startswith("2") else "reflowable"
        profile_source = "declared-version"

    # -- archive ----------------------------------------------------------
    completeness = analyze_completeness(book)
    unread = int(completeness.get("unreadable") or 0)
    spine_len = max(1, len(book.spine))
    if unread:
        if completeness.get("unreadable_frac", 0.0) >= FATAL_UNREADABLE_FRACTION:
            dims["archive"].fatal_hit(
                "unreadable-spine",
                f"{unread} spine document(s) unreadable "
                f"({completeness.get('unreadable_frac', 0.0):.0%})",
            )
        else:
            dims["archive"].major_hit(
                "partial-unreadable", f"{unread} spine document(s) unreadable"
            )
    if book.corrupt:
        dims["archive"].major_hit(
            "corrupt-entries",
            f"{len(book.corrupt)} archive entr(ies) failed their read",
        )
    if book.spine_missing:
        dims["archive"].major_hit(
            "missing-spine-items",
            f"{book.spine_missing} spine item(s) resolve to nothing",
        )
    if book.dup_entries:
        dims["archive"].minor_hit(
            "duplicate-entries", f"{book.dup_entries} duplicate archive entr(ies)"
        )

    # -- content (text volume, stubs, OCR, contamination) -----------------
    empty = analyze_emptytext(book)
    verdict = classify(empty, min_chars, thin_chars)
    if profile != "fixed-layout" and verdict in ("EMPTY", "PARTIAL"):
        dims["content"].major_hit(
            "text-volume", f"book-wide visible text verdict: {verdict}"
        )
    elif profile != "fixed-layout" and verdict == "THIN":
        dims["content"].minor_hit(
            "thin-text", "book-wide visible text under the thin bound"
        )
    elif verdict == "CORRUPT":
        dims["archive"].fatal_hit(
            "corrupt-text", "text volume unreadable because of corrupt entries"
        )
    stubs = empty.get("stub_docs")
    stub_total = sum(stubs.values()) if isinstance(stubs, dict) else int(stubs or 0)
    # stub_docs counts even a single short caption. On picture pages require
    # the analyzer's actual placeholder signal (a signature or repeated text).
    if stub_total and (profile != "fixed-layout" or empty.get("placeholder")):
        # The fatal arm is for partial exports: MANY identical stubs. A
        # one- or two-document book whose single doc looks stubby is a
        # grading artifact, not a DRM casualty.
        if stub_total >= 3 and stub_total / spine_len >= FATAL_STUB_FRACTION:
            dims["content"].fatal_hit(
                "placeholder-stubs",
                f"{stub_total}/{spine_len} documents carry a placeholder/DRM stub",
            )
        else:
            dims["content"].major_hit(
                "placeholder-stubs", f"{stub_total} placeholder stub document(s)"
            )
    elif profile == "fixed-layout" and empty.get("placeholder"):
        # A signature can occur in a notice too long for the short-stub pool.
        dims["content"].major_hit(
            "placeholder-stubs", "placeholder/DRM signature detected in spine content"
        )
    ocr = analyze_ocr(book)
    if is_ocr_damaged(ocr):
        dims["content"].major_hit("ocr-damage", "OCR conversion damage signals present")
    contamination = analyze_contamination(book)
    for kind in ("foreign_titles", "ads", "reviews"):
        if contamination.get(kind):
            dims["content"].minor_hit(
                f"contamination-{kind}", f"fan-bundle contamination: {kind}"
            )
            break  # one contamination finding per book: the class names it

    # -- structure (monolith + census) --------------------------------------
    monolithic = analyze_monolithic(book)
    graph = build_graph(book)
    chapters = analyze_chapters(book, graph=graph)
    multi = chapters["multi_chapter_docs"]["count"]
    # Boundary candidates omit headings already listed in the table of contents.
    if chapters["docs"] and not any(
        doc["outline"] for doc in graph["documents"] if doc["source"] == "spine"
    ):
        dims["structure"].minor_hit(
            "no-chapter-structure",
            "no heading structure detected in any spine document",
        )

    # -- navigation -----------------------------------------------------------
    toc = analyze_tocdrift(book)
    if toc.get("missing_in_nav") or toc.get("missing_in_ncx"):
        dims["navigation"].major_hit(
            "toc-drift", "nav and NCX disagree about the table of contents"
        )
    elif toc.get("label_mismatches"):
        dims["navigation"].minor_hit(
            "toc-labels", "nav and NCX labels disagree on some targets"
        )

    # -- presentation -----------------------------------------------------------
    cover = analyze_cover(book)
    if not cover.get("cover_file"):
        dims["presentation"].minor_hit("no-cover", "no declared cover image")
    if cover.get("epub2_dangling"):
        dims["presentation"].minor_hit(
            "dangling-cover", "the EPUB 2 cover meta names a missing resource"
        )
    if imagescan.get("carriers") and profile != "fixed-layout":
        dims["presentation"].minor_hit(
            "scanned-images", "image-carrier pages detected outside a fixed layout"
        )
    a11y = analyze_a11y(book)
    if a11y.get("no_alt"):
        dims["presentation"].minor_hit(
            "missing-alt", f"{a11y['no_alt']} image(s) without alt text"
        )
    if a11y.get("docs_without_lang") or not book.lang:
        dims["presentation"].minor_hit("no-language", "content language undeclared")

    # -- conformance (optional record) --------------------------------------------
    _conformance_dimension(dims["conformance"], validator_record)

    # -- profile-specific structure and navigation -------------------------
    if is_monolithic(monolithic, max_doc_chars):
        if profile == "prose-monolith":
            dims["structure"].advisory(
                "monolithic-advisory",
                "monolithic document recorded as advisory under the "
                "prose-monolith profile",
            )
        elif profile == "fixed-layout":
            dims["structure"].advisory(
                "monolithic-fixed-layout",
                "monolithic document not penalized under the fixed-layout profile",
            )
        else:
            dims["structure"].major_hit(
                "monolithic",
                f"largest document holds {monolithic['max_doc_chars']} visible chars",
            )
    if multi and profile not in ("prose-monolith", "fixed-layout"):
        dims["structure"].minor_hit(
            "multi-chapter-docs",
            f"{multi} document(s) carry several logical chapters",
        )
    if profile == "epub2-legacy":
        if not book.ncx_path:
            dims["navigation"].major_hit(
                "no-ncx", "no NCX navigation document under the EPUB 2 profile"
            )
    elif not book.nav and not book.ncx_path:
        dims["navigation"].major_hit("no-nav", "neither nav nor NCX present")

    # -- aggregate ------------------------------------------------------------
    fatal = any(d.fatal for d in dims.values())
    weight_total = sum(d["weight"] for d in DIMENSIONS.values())
    weight_known = sum(
        d["weight"] for name, d in DIMENSIONS.items() if dims[name].known
    )
    weighted = (
        sum(
            dims[name].score() * d["weight"]
            for name, d in DIMENSIONS.items()
            if dims[name].known
        )
        / weight_known
        if weight_known
        else 0.0
    )
    if fatal:
        score = min(weighted, 39.9)
        grade = "F"
    else:
        score = weighted
        grade = (
            "A"
            if score >= 90
            else "B"
            if score >= 75
            else "C"
            if score >= 60
            else "D"
            if score >= 40
            else "F"
        )
    confidence = round(weight_known / weight_total, 3)

    recommendations: list[str] = []
    if "ocr-damage" in dims["content"].evidence:
        recommendations.append("re-source: OCR damage is repair-limited")
    if fatal:
        recommendations.append("manual review: a fatal finding overrides the score")
    if dims["structure"].known and dims["structure"].score() < 100:
        recommendations.append(
            "repair: structural findings map to the repair registry's flags"
        )
    if "toc-drift" in dims["navigation"].evidence:
        recommendations.append(
            "manual review: ToC synthesis is out of the repair charter"
        )
    if not recommendations:
        recommendations.append("none: no actionable finding at this profile")

    return {
        "rubric_version": RUBRIC_VERSION,
        "profile": profile,
        "profile_source": profile_source,
        "dimensions": {name: dims[name].row() for name in DIMENSIONS},
        "score": round(score, 1),
        "grade": grade,
        "confidence": confidence,
        "coverage": {
            "dimensions_known": sum(1 for d in dims.values() if d.known),
            "dimensions_total": len(DIMENSIONS),
            "weights": {name: d["weight"] for name, d in DIMENSIONS.items()},
        },
        "recommendations": recommendations,
        "notes": [
            "a quality grade is not EPUBCheck certification",
            "a quality grade is not a judgment of literary merit",
        ],
    }
