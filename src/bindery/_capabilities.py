"""The restoration-workbench capability contract (#318).

The architecture issue's first deliverable, in one place: the declared
profile vocabulary and its read-only detection, the operation x feature
impact matrix, and the conformance fixture plan. The contract document
lives in spec.md ("The restoration workbench contract"); this module is
its machine surface, so CLI, TUI and agent consumers all read the same
statuses instead of each carrying a private copy of what Bindery can
safely do.

Three rules hold throughout:

* **Derive, never restate.** The mechanical rows are derived from the
  repair registry (`_repair_options._REPAIRS`), the same list
  `--help-repairs` renders. A new RepairSpec appears in the matrix with
  no edit here. Its `edits` field says which parts of the book it touches;
  hand-maintained knowledge here is limited to the code-to-edge map and
  the reviewed-surgery rows.
* **Unknown is a hold, not a clean bill.** Profile detection reports
  what the package declares and what the grammar shows; every
  contradiction or legacy shape lands in `holds`, and a held feature
  downgrades affected operations at classification time
  (`effective_classification`) instead of silently repairing.
* **Statuses are facts about proof instruments.** `supported-proven`
  means the acceptance bars and the verify engine prove the outcome;
  `supported-after-review` means a human consents to a documented
  loss or approves each edit in a plan; `inspect-only` means Bindery reports and does not change;
  `unsupported-or-unsafe` means refuse. Nothing here executes an
  operation: this module classifies, the repair engine and the review
  issues (#290/#291/#316) act.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bindery._audit_book import Book

from bindery._repair_options import _REPAIRS

CONTRACT_VERSION = 1

# The classification vocabulary (#318: "supported and proven / supported
# only after explicit review / inspect-only / unsupported or unsafe").
CLASSIFICATIONS = (
    "supported-proven",
    "supported-after-review",
    "inspect-only",
    "unsupported-or-unsafe",
)

# The controlled feature-edge vocabulary. Every matrix row names the
# edges its edit can touch; a profile hold names the edges it freezes,
# and an operation whose edges intersect a hold is downgraded before it
# runs (the policy, not a per-flag opinion).
FEATURE_EDGES = (
    "markup",
    "stylesheet",
    "package-opf",
    "container",
    "nav-toc",
    "ncx",
    "metadata",
    "references",
    "images",
    "fonts",
    "spine",
    "text-content",
    "pagination",
    "scripting",
    "overlays",
    "encryption",
    "zip-structure",
)

# EPUBCheck code families to feature edges. Codes outside the map stay
# unmapped in the row rather than guessed (`edges_unknown`).
_CODE_EDGES: dict[str, tuple[str, ...]] = {
    "HTM": ("markup",),
    "CSS": ("stylesheet",),
    "OPF": ("package-opf", "metadata"),
    "NCX": ("ncx", "nav-toc"),
    "PKG": ("zip-structure", "container"),
    "RSC": ("references", "spine"),
}

# The profile vocabulary. `mixed-legacy` covers OEB/unknown/absent
# version declarations (#318: an explicit classify/hold case, never an
# automatic upgrade); EPUB 3.4's CRD is an advisory marker, not a
# repair trigger.
PROFILE_NAMES = (
    "epub2",
    "epub3",
    "mixed-legacy",
    "undecidable",
)

PROFILE_VARIANTS = (
    "reflowable",
    "fixed-layout",
    "scripted",
    "overlays",
    "multi-rootfile",
)

# The advisory ceiling: a declared version above this line is recorded
# and held (draft rules never force edits or strip legacy constructs).
_ADVISORY_VERSION = (3, 4)

# A script element that runs: no type, a JavaScript type, or a module. Any
# other type marks a data block.
_SCRIPT_RE = re.compile(
    r"<(?:[\w.-]+:)?script(?=[\s/>])"
    r"(?![^>]*\btype\s*=\s*[\"'](?!\s*(?:module|[a-z]+/(?:x-)?(?:java|ecma)script))"
    r"[^\"'>])",
    re.IGNORECASE,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

_DOTTED_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*")


def _parse_version(declared: str) -> tuple[int, int] | None:
    """(major, minor) of a dotted version; `3.0.1` is a 3.0 book."""
    if not _DOTTED_VERSION_RE.fullmatch(declared):
        return None
    major, minor, *_ = [*map(int, declared.split(".")), 0]
    return major, minor


def runs_script(markup: str) -> bool:
    """Whether a document holds a script element that a reader would run."""
    return bool("script" in markup and _SCRIPT_RE.search(_COMMENT_RE.sub("", markup)))


def classify_profile(book: Book) -> dict[str, Any]:
    """Declared profile detection from the loader's own evidence: the
    parsed package, the manifest rows, nav/NCX presence, and the
    protection flags. Read-only; builds on the one inspection graph
    parser (#312) and reads the already-parsed OPF the loader owns. A
    damaged book classifies like any other; its damage is evidence."""
    opf = book.opf
    declared_raw = (opf.get("version") or "").strip() if opf is not None else ""
    declared = _parse_version(declared_raw)

    properties: list[str] = []
    media_types: set[str] = set()
    if opf is not None:
        ns = "{http://www.idpf.org/2007/opf}"
        for item in opf.iter(f"{ns}item"):
            props = (item.get("properties") or "").split()
            properties.extend(props)
            if item.get("media-type"):
                media_types.add(item.get("media-type"))
    propset = set(properties)
    # EPUB 2 has no property to declare a script with, and EPUB 3 books forget.
    scripted = "scripted" in propset or any(map(runs_script, book.docs.values()))

    # Grammar signals: a nav document marks EPUB 3 grammar even when the
    # version attribute disagrees; a guide element is EPUB 2 legacy
    # (allowed, but it names the declared grammar as the authority).
    has_nav = bool(book.nav)
    has_ncx = bool(book.ncx_path)
    has_guide = opf is not None and opf.find(f"{opf_namespace(opf)}guide") is not None

    holds: list[str] = []
    if declared is None:
        if declared_raw:
            holds.append(f"unparseable version attribute: {declared_raw!r}")
        else:
            holds.append("no version attribute")
    elif declared[0] not in (2, 3):
        holds.append(f"declared version {declared_raw} is outside EPUB 2 and 3")
    if len(book.rootfiles) > 1:
        holds.append(f"multiple rootfiles ({len(book.rootfiles)}): rendition ambiguity")
    if scripted:
        holds.append(
            "scripted content "
            + ("declared" if "scripted" in propset else "found")
            + ": script payloads and DOM-dependent "
            "markup are frozen for surgery"
        )
    if "overlay" in propset or "application/smil+xml" in media_types:
        holds.append(
            "media overlays declared: SMIL targets and their text markup "
            "are frozen for surgery"
        )
    if declared is not None and declared[0] == 2 and has_nav:
        holds.append("declared EPUB 2 but a nav document is present")
    if declared is not None and declared[0] == 3 and has_guide:
        # EPUB 3 allows a legacy guide; recorded as grammar mixing, not
        # an error (#318: read the declared grammar, do not infer).
        holds.append("declared EPUB 3 with a legacy guide element")
    if declared is not None and declared >= _ADVISORY_VERSION:
        holds.append(
            f"declared EPUB {declared_raw}: advisory profile above the "
            "stable baseline (3.3); draft rules never drive edits"
        )
    if book.encrypted:
        holds.append("encryption.xml present; protection classification governs")
    # The same evidence `repair` and `split` refuse on (issue #320).
    holds.extend(f"protected: {reason}" for reason in book.protected)
    holds.extend(
        f"protected: {name} is declared an obfuscated font but is not a font"
        for name in book.conflicts
    )

    if declared is None:
        name = "undecidable"
    elif declared[0] == 2:
        name = "epub2"
    elif declared[0] == 3:
        name = "epub3"
    else:
        name = "mixed-legacy"

    variants: list[str] = []
    if (
        "pre-paginated" in _meta_values(book, "rendition:layout")
        or "fixed-format-layout" in propset
    ):
        variants.append("fixed-layout")
    if scripted:
        variants.append("scripted")
    if propset & {"overlay"} or "application/smil+xml" in media_types:
        variants.append("overlays")
    if len(book.rootfiles) > 1:
        variants.append("multi-rootfile")
    if not variants:
        variants.append("reflowable")

    return {
        "declared_version": declared_raw or None,
        "profile": name,
        "variants": variants,
        "grammar": {
            "nav": has_nav,
            "ncx": has_ncx,
            "guide": has_guide,
            "nav_properties_declared": "nav" in propset,
        },
        "features": {
            "scripted": scripted,
            "mathml": "mathml" in propset,
            "svg": "svg" in propset,
            "remote_resources": "remote-resources" in propset,
            "media_overlays": "overlay" in propset
            or "application/smil+xml" in media_types,
            "smil_documents": sum(
                1 for mt in media_types if mt == "application/smil+xml"
            ),
        },
        "holds": holds,
        "evidence": {
            "rootfiles": len(book.rootfiles),
            "manifest_properties": sorted(propset),
            "encrypted_entries": len(book.encrypted),
            "protection_problems": len(book.protected) + len(book.conflicts),
        },
    }


def opf_namespace(opf: Any) -> str:
    """The package element's own namespace (EPUB 2 and EPUB 3 share the
    OPF namespace; reading it instead of assuming one keeps mixed books
    honest)."""
    if opf.tag.startswith("{"):
        return "{" + opf.tag[1:].partition("}")[0] + "}"
    return ""


def _meta_values(book: Book, prop: str) -> set[str]:
    """The lowercased text of every package `meta` carrying `prop`."""
    if book.opf is None:
        return set()
    return {
        (meta.text or "").strip().lower()
        for meta in book.opf.iter(f"{opf_namespace(book.opf)}meta")
        if meta.get("property") == prop
    }


def _edges_for_codes(codes: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """(edges, unknown) for a spec's clearable codes: the code family
    names the surface the edit touches. Unmapped codes are reported,
    never guessed into an edge."""
    edges: list[str] = []
    unknown: list[str] = []
    for code in codes:
        family = code.split("-")[0]
        mapped = _CODE_EDGES.get(family)
        if mapped:
            for edge in mapped:
                if edge not in edges:
                    edges.append(edge)
        else:
            unknown.append(code)
    return edges, unknown


def _mechanical_row(spec: Any) -> dict[str, Any]:
    """One matrix row derived from a RepairSpec. The classification is
    the acceptance bar restated in contract vocabulary; the proof
    instrument names the machinery that enforces it (spec.md's three
    acceptance bars, the structural veto, and the verify verb)."""
    if spec.lossy:
        classification = "supported-after-review"
        proof = "no-worse bar + recorded lossy consent (--apply-lossy in run phase1)"
    elif spec.acceptance == "no_worse":
        classification = "supported-proven"
        proof = "no-worse bar (epubcheck before/after counts)"
    elif spec.acceptance == "delimiter":
        classification = "supported-proven"
        proof = "delimiter bar (fires only on its own measured fix)"
    else:
        classification = "supported-proven"
        proof = "gate bar (measured improvement) + structural veto + verify verb"
    edges, unknown = _edges_for_codes(spec.codes)
    edges += [edge for edge in spec.edits if edge not in edges]
    return {
        "operation": spec.dest,
        "flag": "--" + (spec.flag_field or spec.dest).replace("_", "-"),
        "family": "mechanical-repair",
        "summary": spec.summary,
        "classification": classification,
        "acceptance": spec.acceptance,
        "lossy": spec.lossy,
        "edges": edges,
        "edges_unknown": unknown,
        "counters": list(spec.counters),
        "write_set": ["candidate archive rewrite"],
        "evidence_required": ["epubcheck before/after", "source/candidate sha256"],
        "proof": proof,
    }


# The reviewed surgical families (#318 coordinates #288-#292 and
# #312-#317). A shipped family is `supported-after-review`; an
# `inspect-only` row is still planned and states what proof it must
# carry BEFORE it exists. Reclassify the row in the change that ships
# the verb.
_REVIEWED_OPERATIONS: tuple[dict[str, Any], ...] = (
    {
        "operation": "chapter-split",
        "family": "reviewed-surgery",
        "issue": 291,
        "summary": "execute a reviewed, source-bound chapter split plan",
        "classification": "supported-after-review",
        "write_set": ["new candidate archive"],
        "edges": ["spine", "nav-toc", "ncx", "references", "markup", "package-opf"],
        "requires": "versioned plan bound to source sha256 with per-boundary approval (#290)",
        "proof": "gate + verify verb on the staged candidate + reference remap evidence",
    },
    {
        "operation": "monolith-restructure",
        "family": "reviewed-surgery",
        "issue": 292,
        "summary": "split a flattened document at blocks a person chose",
        "classification": "supported-after-review",
        "write_set": ["new candidate archive"],
        "edges": ["spine", "nav-toc", "ncx", "references", "markup", "package-opf"],
        "requires": "a split plan with an approval per cut, or a reviewed decision to "
        "leave the document whole; never inferred from size targets",
        "proof": "gate + verify verb on the staged candidate + outline evidence",
    },
    {
        "operation": "spine-restoration",
        "family": "reviewed-surgery",
        "issue": 316,
        "summary": "restore, move or join documents, and rebuild the contents",
        "classification": "supported-after-review",
        "write_set": ["new candidate archive"],
        "edges": ["spine", "nav-toc", "ncx", "references", "markup", "package-opf"],
        "requires": "a structure plan bound to source sha256 with an approval per "
        "changed document and contents entry; missing source content is re-source, never invention",
        "proof": "gate + verify verb on the staged candidate + location map",
    },
    {
        "operation": "archive-recovery",
        "family": "reviewed-surgery",
        "issue": 318,
        "summary": "save the readable files of a damaged archive in a new EPUB",
        "classification": "supported-after-review",
        "write_set": ["new candidate archive"],
        "edges": ["zip-structure", "container"],
        "requires": "a recorded checksum for every file that is kept; lost content is "
        "re-source, never invention",
        "proof": "every kept file read back against its digest, and a list of what "
        "is missing",
    },
    {
        "operation": "differential-render",
        "family": "reviewed-surgery",
        "issue": 321,
        "summary": "compare how the same passages look before and after an edit",
        "classification": "supported-after-review",
        "write_set": [],
        "edges": ["stylesheet", "markup", "images", "pagination"],
        "requires": "an installed Chrome or Chromium; scripts and network stay off",
        "proof": "the browser, page size and fonts on record; evidence from one "
        "browser, and what it cannot compare stays unproven",
    },
)


def operation_matrix() -> list[dict[str, Any]]:
    """The full operation x feature impact matrix: derived mechanical
    rows first (registry order), then the reviewed-surgery rows."""
    rows = [_mechanical_row(spec) for spec in _REPAIRS]
    rows.extend(dict(row) for row in _REVIEWED_OPERATIONS)
    return rows


# Which feature edges each profile hold freezes. A hold freezes its
# edge: an operation touching a frozen edge downgrades to inspect-only
# until a reviewed path exists for it (#318: "Unknown feature presence
# or unresolved dependency blocks affected surgery").
_GRAMMAR_EDGES = ("package-opf", "metadata", "nav-toc", "ncx")
_HOLD_EDGES: dict[str, tuple[str, ...]] = {
    # Substring keys matched against the hold text: a scripted or
    # overlay book freezes markup-level edits (the transforms rewrite
    # the documents those features depend on), and a multiple-rootfile
    # hold freezes package surgery (which rootfile is the authority is
    # unresolved). `repair` and `split` refuse a protected book outright,
    # so those holds freeze every edge.
    "scripted content": ("scripting", "markup", "text-content"),
    "media overlays": ("overlays", "markup", "text-content"),
    "encryption.xml present": FEATURE_EDGES,
    "protected: ": FEATURE_EDGES,
    "multiple rootfiles": ("package-opf",),
    # Without a settled version, which grammar the package, the NCX, and
    # the navigation must follow is a guess.
    "no version attribute": _GRAMMAR_EDGES,
    "unparseable version": _GRAMMAR_EDGES,
    "is outside EPUB 2 and 3": _GRAMMAR_EDGES,
    "but a nav document is present": _GRAMMAR_EDGES,
}
# Recorded, but freezing nothing: a guide is legal in EPUB 3, and a book above
# the stable baseline is still repaired by the stable rules.
_RECORDED_HOLDS = ("legacy guide element", "advisory profile")


# The holds `split` refuses. A wider set would stop splits that shipped
# releases allow on books whose version declaration is merely unclear.
SPLIT_REFUSALS = ("scripted content", "media overlays", "multiple rootfiles")


def surgery_refusals(
    profile: dict[str, Any], keys: tuple[str, ...] = tuple(_HOLD_EDGES)
) -> list[str]:
    """The profile's holds that stop a reviewed structural edit: by default,
    every hold that freezes anything."""
    return [hold for hold in profile["holds"] if any(key in hold for key in keys)]


def effective_classification(row: dict[str, Any], profile: dict[str, Any]) -> str:
    """The row's classification for one classified book: a held feature
    downgrades every operation whose edges it freezes. Nothing upgrades:
    holds can only make an operation more conservative. This REPORTS
    the contract's stance; it never enforces anything -- the repair
    engine's own gates are unchanged, and protection refusals keep
    outranking every flag."""
    frozen: set[str] = set()
    for hold in profile.get("holds", ()):
        for key, edges in _HOLD_EDGES.items():
            if key in hold:
                frozen.update(edges)
    if frozen and set(row.get("edges", ())) & frozen:
        return "inspect-only"
    return row["classification"]


# The conformance fixture plan (#318: "Minimal supported fixtures"). Status
# `shipped` means `tests/corpus.py` builds the book and `tests/test_corpus.py`
# pins what the review commands say about it; `planned` names the owning lane.
# Fixtures are synthetic or licensed; no private-collection book ever ships (the
# observe census is the opt-in, read-only real-library instrument, not a corpus).
FIXTURE_PLAN: tuple[dict[str, str], ...] = (
    {
        "name": "clean-epub2",
        "purpose": "EPUB 2/OPS+OPF 2.0.1 baseline control",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "clean-epub3",
        "purpose": "EPUB 3.3 baseline control",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "ncx-only",
        "purpose": "EPUB 2 navigation without a nav document",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "nav-and-ncx",
        "purpose": "EPUB 3 nav plus legacy NCX",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "fallback-chain",
        "purpose": "manifest fallback chains incl. cycles",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "monolith",
        "purpose": "one XHTML holding many chapters",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "chapter-spanning-chunks",
        "purpose": "one chapter across physical files",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "nonlinear-notes",
        "purpose": "footnote/endnote documents off the linear spine",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "moved-headings",
        "purpose": "anchors and heading drift evidence",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "missing-nav-content-present",
        "purpose": "nav absent, content intact: a repair target, not a loss",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "truly-missing-content",
        "purpose": "a hold/refusal case, never filled",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "duplicate-id",
        "purpose": "manifest and HTML id collisions",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "rich-text-profiles",
        "purpose": "poetry/code/RTL tables: never graded against a chapter-per-file ideal",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "fixed-layout",
        "purpose": "rendition:layout pre-paginated profile",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "svg-mathml",
        "purpose": "linked SVG and MathML content",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "font-obfuscated",
        "purpose": "declared obfuscation: protected-path refusals",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "encryption-descriptor",
        "purpose": "encryption.xml classification and refusals",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "malformed-zip",
        "purpose": "damaged container: evidence, not a crash",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "smil-overlays",
        "purpose": "media overlays: inspect/hold",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "scripted-item",
        "purpose": "scripted content: never executed, held for surgery",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "remote-resource",
        "purpose": "remote references recorded, never fetched",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "multiple-rootfiles",
        "purpose": "rendition ambiguity hold",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "version-grammar-contradiction",
        "purpose": "declared version vs grammar mismatch",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
    {
        "name": "advisory-version-34",
        "purpose": "EPUB 3.4 CRD advisory marker",
        "status": "shipped",
        "owner": "tests/corpus.py",
    },
)


def capabilities_document(book: Book | None = None) -> dict[str, Any]:
    """The whole contract as one JSON-shape document. With a book, the
    profile classification and the per-operation effective
    classifications ride along; without one, the static contract."""
    matrix = operation_matrix()
    doc: dict[str, Any] = {
        "tool": "bindery",
        "contract": "restoration-workbench",
        "contract_version": CONTRACT_VERSION,
        "classifications": list(CLASSIFICATIONS),
        "feature_edges": list(FEATURE_EDGES),
        "profiles": {
            "names": list(PROFILE_NAMES),
            "variants": list(PROFILE_VARIANTS),
            "advisory_ceiling": "3.3 stable; 3.4 CRD recorded, never enforce",
        },
        "operations": matrix,
        "fixtures": [dict(row) for row in FIXTURE_PLAN],
    }
    if book is not None:
        profile = classify_profile(book)
        doc["profile"] = profile
        doc["effective"] = [
            {
                "operation": row["operation"],
                "declared": row["classification"],
                "effective": effective_classification(row, profile),
            }
            for row in matrix
        ]
    return doc
