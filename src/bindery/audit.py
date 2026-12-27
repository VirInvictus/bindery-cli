#!/usr/bin/env python3
"""
bindery audit: read the actual text of every EPUB and flag content problems that
metadata and structural validators cannot see. The analyzer inventory:

  content      non-English bodies (wrong-language editions) and injected
               foreign-language ad-notices (declared lang=eng, body Portuguese
               / Russian / etc.)
  pagenumbers  print page numbers (and running headers) captured as body *text*
               by a bad PDF/OCR conversion, so they reflow into the middle of a
               sentence ("where the hay cart 16 was taking him")
  emptytext    content-less stubs: a "Bookmate" export is cover/promo images
               plus a tiny HTML placeholder, the spine pointing only at the
               placeholder, the book itself absent (passes epubcheck and a
               structural repairer because the one referenced doc is valid)
  ocr          OCR/conversion-damaged prose: paragraphs split mid-sentence
               ("could just make out the shape" / "of another boat"), plus
               dictionary-free side signals (en-dashes inside words, doubled
               opening quotes, space-stripped proper nouns recurring alongside
               their hyphenated form). Character-substitution errors ("sonic"
               for "some") are OUT OF SCOPE: catching those needs a wordlist,
               and this tool is stdlib-only by contract.
  monolithic   one spine doc so large that readers refuse to render it, though
               the book totals normally
  completeness the phase-1 spot-check: prose-doc count against the spine, the
               opening/closing text of the first/middle/last prose doc, a
               trailing-ToC classification of the final doc, and the fraction
               of unreadable docs (advisory: it reports the shape a human
               judges, it never flags the book)
  cover        the package's own cover wiring: EPUB2 meta, EPUB3
               properties declaration, and whether the named file exists
               (advisory)
  tocdrift     the NCX navMap vs EPUB3 nav toc structural diff (advisory)
  contamination fan-bundle cosmetics: another series' name stamped on the
               content docs (head <title> template reuse, headings, running
               text), known ad-page signatures (jnovels, zerobooks), and
               pasted review-site text in the first few spine docs
               (advisory: the phase-1 disposition is judge-and-import, it
               never flags the book)
  shell        a manifest that names mostly files the archive never carried:
               the book is a shell of a series-wide manifest and needs a
               re-source, never a repair (advisory)
  imagescan    image-page books and fixed layouts, including scan resolution
  chapters     the chapter-structure census over the shared inspection graph:
               deduped nav/NCX anchors, document mappings, and unlisted
               chapter-grammar boundary candidates (advisory: split planning
               is human or agent work, it never flags the book)
  a11y         advisory checks for alt text, language, metadata, and link targets
  all          run the available analyzers in one archive read per book

The body-text analyzers began as standalone scripts (audit_epub_content.py /
audit_epub_pagenumbers.py / audit_epub_emptytext.py), merged here because they
shared the same spine resolution, library/directory dual-mode, and exit codes,
differing only in the per-book verdict. `all` opens each EPUB once and feeds
the decoded spine to the analyzers (the expensive part is decompression,
so this is a real win at library scale).

Sister surface, not sibling file: the catalogue audit lives in cquarry (and
its CalibreQuarry CLI), and bindery's own repair/library verbs repair the
structure this tool audits. The scan reads body text and changes nothing; the
one write path is the opt-in --tag TAG, which tags flagged books in
metadata.db through cquarry's trigger-safe write module after the run
(library and single-book modes). The audit's own reads open metadata.db
strictly mode=ro.

Run from the library directory (or pass an explicit path):
    bindery audit all                     # all analyzers, whole library
    bindery audit content                 # one audit, whole library
    bindery audit all ~/Downloads         # vet loose .epub files before import
    bindery audit emptytext ~/Downloads --min-chars 1000
    bindery audit all --id 1234           # single-book mode via cquarry

(`python3 -m bindery audit ...` is the same thing as `bindery audit ...`.)

Library mode pulls the EPUB list (and tags / declared language) from
metadata.db; directory mode scans every .epub it finds recursively, the
workflow for checking downloads before they enter the library.

Exit codes:
    0 = clean (THIN empty-text hits are advisory and do not fail the run)
    1 = a real problem found (foreign content, baked page numbers, empty book,
        OCR-damaged prose) or a scan error
    2 = setup error or failed report or tag write
    3 = findings or a scan error together with a failed report or tag write
"""

import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ._audit_analyzers import analyze_a11y as analyze_a11y
from ._audit_analyzers import analyze_corrupt as analyze_corrupt
from ._audit_analyzers import spine_integrity as spine_integrity
from ._audit_book import _MAX_ENTRY_BYTES as _MAX_ENTRY_BYTES
from ._audit_book import _MAX_EXTRA_HTML_BYTES as _MAX_EXTRA_HTML_BYTES
from ._audit_book import CONTAINER_NS as CONTAINER_NS
from ._audit_book import CONTENT_EXTS as CONTENT_EXTS
from ._audit_book import OPF_NS as OPF_NS
from ._audit_book import Book as Book
from ._audit_book import _image_dimensions as _image_dimensions
from ._audit_book import _safe_xml_parse as _safe_xml_parse
from ._audit_book import load_book as load_book
from ._audit_chapters import analyze_chapters as analyze_chapters
from ._audit_contamination import CONTAM_MARKER_PREFIX as CONTAM_MARKER_PREFIX
from ._audit_contamination import CONTAM_REVIEW_DOCS as CONTAM_REVIEW_DOCS
from ._audit_contamination import CONTAM_RUNHEAD_REPEAT as CONTAM_RUNHEAD_REPEAT
from ._audit_contamination import CONTAM_TITLE_MAX as CONTAM_TITLE_MAX
from ._audit_contamination import CONTAM_TITLE_REPEAT as CONTAM_TITLE_REPEAT
from ._audit_contamination import analyze_contamination as analyze_contamination
from ._audit_language import CAP as CAP
from ._audit_language import SIGNATURE_RE as SIGNATURE_RE
from ._audit_language import STOPWORDS as STOPWORDS
from ._audit_language import WORD_RE as WORD_RE
from ._audit_language import analyze_content as analyze_content
from ._audit_language import findings as findings
from ._audit_language import script_of as script_of
from ._audit_navigation import analyze_cover as analyze_cover
from ._audit_navigation import analyze_tocdrift as analyze_tocdrift
from ._audit_prose import BLOCK_TAGS as BLOCK_TAGS
from ._audit_prose import DOUBLED_QUOTE_RE as DOUBLED_QUOTE_RE
from ._audit_prose import EN_DASH_WORD_RE as EN_DASH_WORD_RE
from ._audit_prose import INT_RE as INT_RE
from ._audit_prose import MIN_BAKED_HITS as MIN_BAKED_HITS
from ._audit_prose import MIN_RUN as MIN_RUN
from ._audit_prose import MIN_SPAN as MIN_SPAN
from ._audit_prose import OCR_FLAG_RATE as OCR_FLAG_RATE
from ._audit_prose import OCR_FUNC_MIN as OCR_FUNC_MIN
from ._audit_prose import OCR_FUNC_WORDS as OCR_FUNC_WORDS
from ._audit_prose import OCR_MIN_PARAS as OCR_MIN_PARAS
from ._audit_prose import OCR_MIN_SPLITS as OCR_MIN_SPLITS
from ._audit_prose import PROSE_MIN as PROSE_MIN
from ._audit_prose import RUNHEAD_MAX_LEN as RUNHEAD_MAX_LEN
from ._audit_prose import RUNHEAD_MIN_REPEAT as RUNHEAD_MIN_REPEAT
from ._audit_prose import analyze_ocr as analyze_ocr
from ._audit_prose import analyze_pagenumbers as analyze_pagenumbers
from ._audit_prose import is_defective as is_defective
from ._audit_prose import is_ocr_damaged as is_ocr_damaged
from ._audit_prose import number_value as number_value
from ._audit_prose import scan_ocr as scan_ocr
from ._audit_prose import scan_pagenumbers as scan_pagenumbers
from ._audit_report import _a11y_dir as _a11y_dir
from ._audit_report import _archive_owns_body as _archive_owns_body
from ._audit_report import _chapters_dir as _chapters_dir
from ._audit_report import _completeness_dir as _completeness_dir
from ._audit_report import _contamination_dir as _contamination_dir
from ._audit_report import _content_verdict as _content_verdict
from ._audit_report import _corrupt_verdict as _corrupt_verdict
from ._audit_report import _cover_dir as _cover_dir
from ._audit_report import _empty_detail as _empty_detail
from ._audit_report import _empty_dir as _empty_dir
from ._audit_report import _imagescan_dir as _imagescan_dir
from ._audit_report import _monolithic_dir as _monolithic_dir
from ._audit_report import _ocr_dir as _ocr_dir
from ._audit_report import _pagenum_dir as _pagenum_dir
from ._audit_report import _record_verdict as _record_verdict
from ._audit_report import _shell_dir as _shell_dir
from ._audit_report import _spine_verdict as _spine_verdict
from ._audit_report import _tocdrift_dir as _tocdrift_dir
from ._audit_report import write_audit_json as write_audit_json
from ._audit_sections import _a11y_sections as _a11y_sections
from ._audit_sections import _archive_advisory_sections as _archive_advisory_sections
from ._audit_sections import _chapters_sections as _chapters_sections
from ._audit_sections import _completeness_sections as _completeness_sections
from ._audit_sections import _contamination_sections as _contamination_sections
from ._audit_sections import _content_sections as _content_sections
from ._audit_sections import _corrupt_sections as _corrupt_sections
from ._audit_sections import _cover_sections as _cover_sections
from ._audit_sections import _empty_sections as _empty_sections
from ._audit_sections import _imagescan_sections as _imagescan_sections
from ._audit_sections import _monolithic_sections as _monolithic_sections
from ._audit_sections import _obfuscated_sections as _obfuscated_sections
from ._audit_sections import _ocr_sections as _ocr_sections
from ._audit_sections import _pagenum_sections as _pagenum_sections
from ._audit_sections import _shell_sections as _shell_sections
from ._audit_sections import _spine_sections as _spine_sections
from ._audit_sections import _tocdrift_sections as _tocdrift_sections
from ._audit_sections import ui as ui
from ._audit_shape import _META_TAG_RE as _META_TAG_RE
from ._audit_shape import BOOKMATE_MARKERS as BOOKMATE_MARKERS
from ._audit_shape import COMPLETENESS_UNREADABLE_FLAG as COMPLETENESS_UNREADABLE_FLAG
from ._audit_shape import DEFAULT_MAX_DOC_CHARS as DEFAULT_MAX_DOC_CHARS
from ._audit_shape import DEFAULT_MIN_CHARS as DEFAULT_MIN_CHARS
from ._audit_shape import DEFAULT_THIN_CHARS as DEFAULT_THIN_CHARS
from ._audit_shape import IMAGE_EXTS as IMAGE_EXTS
from ._audit_shape import PLACEHOLDER_MIN_FRAC as PLACEHOLDER_MIN_FRAC
from ._audit_shape import PLACEHOLDER_MIN_REPEAT as PLACEHOLDER_MIN_REPEAT
from ._audit_shape import PLACEHOLDER_STUB_MAX as PLACEHOLDER_STUB_MAX
from ._audit_shape import PLACEHOLDER_STUB_MIN as PLACEHOLDER_STUB_MIN
from ._audit_shape import PROSE_DOC_MIN_CHARS as PROSE_DOC_MIN_CHARS
from ._audit_shape import SPOT_CHARS as SPOT_CHARS
from ._audit_shape import TRAILING_TOC_LINK_FRAC as TRAILING_TOC_LINK_FRAC
from ._audit_shape import TRAILING_TOC_LONG_BLOCK as TRAILING_TOC_LONG_BLOCK
from ._audit_shape import TRAILING_TOC_MIN_BLOCKS as TRAILING_TOC_MIN_BLOCKS
from ._audit_shape import TRAILING_TOC_SHORT_FRAC as TRAILING_TOC_SHORT_FRAC
from ._audit_shape import TRAILING_TOC_SHORT_MAX as TRAILING_TOC_SHORT_MAX
from ._audit_shape import _trailing_toc as _trailing_toc
from ._audit_shape import _visible_chars as _visible_chars
from ._audit_shape import analyze_completeness as analyze_completeness
from ._audit_shape import analyze_emptytext as analyze_emptytext
from ._audit_shape import analyze_imagescan as analyze_imagescan
from ._audit_shape import analyze_monolithic as analyze_monolithic
from ._audit_shape import analyze_shell as analyze_shell
from ._audit_shape import classify as classify
from ._audit_shape import is_monolithic as is_monolithic
from ._audit_shape import scan_completeness as scan_completeness
from ._audit_shape import scan_emptytext as scan_emptytext
from ._audit_shape import scan_monolithic as scan_monolithic
from ._reports import report_collision
from .library import iter_epubs


def resolve_library_root() -> Path | None:
    """The library root is wherever metadata.db sits: next to this script (the
    copy living inside the library) or the current working directory (running
    the repo copy from inside a library), in that order."""
    for d in (Path(__file__).resolve().parent, Path.cwd()):
        if (d / "metadata.db").is_file():
            return d
    return None


# ANSI colours come from the one styling surface (issue #66): the same
# pre-gated names, now NO_COLOR-aware, with vir-tui's theme verbs one import
# away for anything that wants them.
from bindery._ui import BOLD, GREEN, RED, RESET, YELLOW  # noqa: E402


def _refused_report(
    json_path: str | Path, epubs: list[Path], catalog: Path | None = None
) -> bool:
    """Refuse a report that would overwrite an audited book or the catalogue."""
    hit = report_collision(json_path, [*epubs, *([catalog] if catalog else [])])
    if hit is None:
        return False
    kind = (
        "the library catalogue (metadata.db)"
        if hit == catalog
        else f"the audited EPUB {hit}"
    )
    print(
        f"ERROR: refusing the --json report {json_path}: it would overwrite {kind}",
        file=sys.stderr,
    )
    return True


def run_library(
    selected: list[str],
    min_chars: int,
    thin_chars: int,
    tag: str | None = None,
    max_doc_chars: int = DEFAULT_MAX_DOC_CHARS,
    json_path: str | Path | None = None,
) -> int:
    # The scan loop below reuses `tag` for its per-book display column; keep
    # the --tag argument under a distinct name so it survives that shadowing.
    audit_tag = tag
    library_root = resolve_library_root()
    if library_root is None:
        print(
            "ERROR: no metadata.db next to this script or in the current "
            "directory. Run from the library directory.",
            file=sys.stderr,
        )
        return 2
    db_path = library_root / "metadata.db"

    from cquarry.db import CalibreDB

    try:
        db = CalibreDB(str(db_path))
    except Exception as e:
        print(f"ERROR: cannot open {db_path}: {e}", file=sys.stderr)
        return 2
    try:
        try:
            # Public bulk readers carry the schema joins and the canonical
            # path layout (issue #169), so the audit no longer drops to raw
            # SQL. The audit's own book-id order is applied here; one note
            # changes with the reader: a book's tag list arrives name-ordered
            # instead of in link-table insertion order, so the display tag
            # column shows the alphabetically-first tag (deterministic
            # across audits). The census joins the full Calibre schema, so a
            # damaged or hand-rolled database missing one of those tables
            # fails here with one clean line, like the open above.
            books = sorted(db.get_all_books(), key=lambda r: int(r["id"]))
        except Exception as e:
            print(f"ERROR: cannot read {db_path}: {e}", file=sys.stderr)
            return 2
        booktags: dict[int, list[str]] = {}
        declared: dict[int, set[str]] = {}
        for row in books:
            bid = int(row["id"])
            booktags[bid] = list(row.get("tags") or [])
            declared[bid] = set(row.get("languages") or [])
        # Canonical path resolution (library root / books.path / name.epub)
        # comes from cquarry so the layout logic lives in exactly one place.
        epubs = [
            (
                int(row["id"]),
                row["title"],
                Path(db.get_format_path(int(row["id"]), "EPUB", verify=False)),
            )
            for row in books
            if "EPUB" in (row.get("formats") or [])
        ]
    finally:
        db.close()

    # Issue #193: a report destination that resolves onto any library book
    # is refused before the scan loop reads a single one of them.
    # Issue #213: the library catalogue is report-protected too; a report
    # resolving onto metadata.db would replace the database wholesale.
    if json_path is not None:
        if _refused_report(
            json_path, [full for _, _, full in epubs], library_root / "metadata.db"
        ):
            return 2

    analyzers = _selected_analyzers(selected)
    analyzer_hits: dict[str, list[_AuditHit]] = {key: [] for key, _ in analyzers}
    corrupt_hits: list[tuple] = []
    obfuscated_hits: list[tuple] = []
    advisory_hits: list[tuple] = []
    spine_hits: list[tuple] = []
    spine_advisory: list[tuple] = []
    errors: list[tuple] = []
    json_records: list[dict] = []
    scanned = 0

    for book_id, title, full in ui.tqdm(epubs, desc=ui.info("Scanning library")):
        tags = booktags.get(book_id, [])
        tag = tags[0] if tags else "?"
        record = {
            "id": book_id,
            "title": title,
            "path": str(full),
            "status": "clean",
            "verdicts": {},
        }
        json_records.append(record)
        try:
            book = load_book(full)
            spine_r = spine_integrity(book)
        except Exception as e:
            errors.append((book_id, title, tag, f"{type(e).__name__}: {e}"))
            record["status"] = "error"
            record["error"] = f"{type(e).__name__}: {e}"
            continue
        scanned += 1
        corrupt_r = analyze_corrupt(book)
        # The verdict drives collection, not the corrupt count alone: a
        # DRM-encrypted or broken-obfuscated-font book has n == 0 and must
        # still print, fail the run, and take the tag (issue #51). The
        # obfuscated advisory below and the JSON record stay unchanged.
        c_problem, c_status, c_lines = _corrupt_verdict(corrupt_r)
        if c_problem:
            corrupt_hits.append((book_id, title, tag, c_lines))
        elif corrupt_r["obfuscated_n"]:
            obfuscated_hits.append((book_id, title, tag, corrupt_r))
        elif c_status == "ADVISORY":
            advisory_hits.append((book_id, title, tag, corrupt_r, c_lines))
        # the archive verdict is always recorded: OBFUSCATED/ADVISORY (benign)
        # and OK come back from the verdict with problem False
        _record_verdict(record, "archive", (c_problem, c_status, c_lines))
        if spine_r["class"] == "fragment":
            spine_hits.append((book_id, title, tag, spine_r))
            _record_verdict(record, "spine", _spine_verdict(spine_r))
        elif spine_r["class"] != "ok":
            spine_advisory.append((book_id, title, tag, spine_r))
            _record_verdict(record, "spine", _spine_verdict(spine_r))
        else:
            _record_verdict(record, "spine", (False, "OK", []))

        langs = declared.get(book_id, set())
        options = _AuditOptions(
            min_chars,
            thin_chars,
            max_doc_chars,
            _expected_foreign(langs, tags),
        )
        archive_owns_body = _archive_owns_body(corrupt_r)
        for key, analyzer in analyzers:
            if analyzer.skip_when_archive_owns and archive_owns_body:
                continue
            result = analyzer.analyze(book)
            verdict = analyzer.format_verdict(result, options)
            _record_verdict(
                record, key, verdict, result=result if analyzer.json_result else None
            )
            if verdict[1] != "OK":
                analyzer_hits[key].append(
                    _AuditHit(
                        book_id,
                        title,
                        tag,
                        result,
                        verdict,
                        options.expected_foreign,
                        langs,
                    )
                )

    print(f"Scanned {scanned} EPUBs in {library_root}\n")
    rc = 0
    multi = len(selected) > 1
    for key, analyzer in analyzers:
        if multi:
            print(f"{BOLD}== {key} =={RESET}")
        rc |= analyzer.render_section(analyzer_hits[key])
        if multi:
            print()

    # The archive and spine verdicts are always-on — their scan runs on every
    # book whether or not any content analyzer was selected — so their
    # sections are not gated on --only. A CRC-corrupt book must print and
    # fail the run in library mode exactly as it does in directory mode;
    # leaving these branches inside the ALL loop made them dead code and let
    # a corrupt book exit 0 with "emptytext CLEAN".
    rc |= _corrupt_sections(corrupt_hits)
    rc |= _obfuscated_sections(obfuscated_hits)
    rc |= _archive_advisory_sections(advisory_hits)
    rc |= _spine_sections(spine_hits, spine_advisory)

    if errors:
        print(f"{YELLOW}{BOLD}SCAN ERRORS ({len(errors)}){RESET}")
        for book_id, title, tag, msg in errors:
            print(f"  #{book_id} [{tag}] {title}\n    {msg}")
        print()
        rc |= 1

    if json_path is not None:
        if not write_audit_json(
            json_path,
            json_records,
            root=library_root,
            selected=selected,
            min_chars=min_chars,
            thin_chars=thin_chars,
            max_doc_chars=max_doc_chars,
            scanned=scanned,
            error_count=len(errors),
        ):
            rc |= 2

    if audit_tag:
        rc |= _apply_audit_tag(
            library_root,
            audit_tag,
            {
                **{
                    key: [
                        hit.book_id
                        for hit in hits
                        if _taggable_verdict(*hit.verdict[:2])
                        and hit.verdict[1] != "CORRUPT"
                    ]
                    for key, hits in analyzer_hits.items()
                },
                "archive": [h[0] for h in corrupt_hits],
                "spine": [h[0] for h in spine_hits],
            },
        )
    return rc


def _apply_audit_tag(
    library_root: Path, tag: str, flagged: dict[str, list[int]]
) -> int:
    """Apply ``tag`` to every flagged book via cquarry's opt-in write path.

    Only reached with the explicit --tag flag; the audit itself stays strictly
    read-only. Calibre should be closed so the write does not fight its lock.
    Returns 0 on success, 2 on setup failure.
    """
    from cquarry.write import WritableCalibreDB

    ids = sorted({bid for bids in flagged.values() for bid in bids})
    if not ids:
        print("Nothing flagged; no tags applied.")
        return 0
    db_path = library_root / "metadata.db"
    try:
        with WritableCalibreDB(str(db_path)) as wdb:
            applied = 0
            for bid in ids:
                if wdb.add_tag(bid, tag):
                    applied += 1
    except Exception as e:
        print(f"ERROR: tagging failed ({type(e).__name__}: {e}).", file=sys.stderr)
        print(
            "Is Calibre closed? The write path refuses to fight its lock.",
            file=sys.stderr,
        )
        return 2
    print(
        f"Tagged {applied} of {len(ids)} flagged books with [{tag}]"
        " (already-tagged books skipped)."
    )
    return 0


def _expected_foreign(langs, tags) -> bool:
    return any(lang != "eng" for lang in langs) or any(
        tag.startswith("NonFic.Language.") for tag in tags
    )


_Verdict = tuple[bool, str, list[str]]
_AuditRow = tuple[int, str, str, dict]


@dataclass(frozen=True)
class _AuditOptions:
    min_chars: int
    thin_chars: int
    max_doc_chars: int
    expected_foreign: bool = False


@dataclass(frozen=True)
class _AuditHit:
    book_id: int
    title: str
    tag: str
    result: dict
    verdict: _Verdict
    expected_foreign: bool
    languages: set[str]

    def row(self) -> _AuditRow:
        return self.book_id, self.title, self.tag, self.result


@dataclass(frozen=True)
class AnalyzerSpec:
    analyze: Callable[[Book], dict]
    format_verdict: Callable[[dict, _AuditOptions], _Verdict]
    render_section: Callable[[list[_AuditHit]], int]
    skip_when_archive_owns: bool = False
    json_result: bool = False

    def verdict(self, book: Book, options: _AuditOptions) -> _Verdict:
        return self.format_verdict(self.analyze(book), options)


def _render_content_hits(hits: list[_AuditHit]) -> int:
    nonlatin, latin, signatures = [], [], []
    for hit in hits:
        declaration = ",".join(sorted(hit.languages)) or "?"
        for category, detail in findings(hit.result):
            row = (hit.book_id, hit.title, hit.tag, hit.expected_foreign)
            if category == "NON-LATIN SCRIPT":
                nonlatin.append((*row, f"{detail}; declared={declaration}"))
            elif category == "LATIN-SCRIPT FOREIGN":
                latin.append((*row, f"{detail}; declared={declaration}"))
            else:
                signatures.append((*row, detail))
    return _content_sections(nonlatin, latin, signatures)


def _render_empty_hits(hits: list[_AuditHit]) -> int:
    buckets: dict[str, list[_AuditRow]] = {"EMPTY": [], "PARTIAL": [], "THIN": []}
    for hit in hits:
        if hit.verdict[1] in buckets:
            buckets[hit.verdict[1]].append(hit.row())
    return _empty_sections(buckets["EMPTY"], buckets["PARTIAL"], buckets["THIN"])


def _render_imagescan_hits(hits: list[_AuditHit]) -> int:
    page_scans, fixed_layout = [], []
    for hit in hits:
        problem, status, _ = hit.verdict
        if problem:
            (fixed_layout if status == "FIXED-LAYOUT" else page_scans).append(hit.row())
    return _imagescan_sections(page_scans, fixed_layout)


def _render_a11y_hits(hits: list[_AuditHit]) -> int:
    _a11y_sections([(hit.book_id, hit.title, hit.tag, hit.verdict[2]) for hit in hits])
    return 0


def _standard_analyzer(
    analyze: Callable[[Book], dict],
    format_verdict: Callable[[dict], _Verdict],
    render_section: Callable[[list[_AuditRow]], int],
    *,
    skip_when_archive_owns: bool = False,
    json_result: bool = False,
) -> AnalyzerSpec:
    return AnalyzerSpec(
        analyze,
        lambda result, _: format_verdict(result),
        lambda hits: render_section([hit.row() for hit in hits]),
        skip_when_archive_owns=skip_when_archive_owns,
        json_result=json_result,
    )


_ANALYZERS: dict[str, AnalyzerSpec] = {
    "content": AnalyzerSpec(
        analyze_content,
        lambda result, options: _content_verdict(
            findings(result), options.expected_foreign
        ),
        _render_content_hits,
    ),
    "pagenumbers": _standard_analyzer(
        analyze_pagenumbers, _pagenum_dir, _pagenum_sections
    ),
    "emptytext": AnalyzerSpec(
        analyze_emptytext,
        lambda result, options: _empty_dir(
            result, options.min_chars, options.thin_chars
        ),
        _render_empty_hits,
        skip_when_archive_owns=True,
    ),
    "ocr": _standard_analyzer(analyze_ocr, _ocr_dir, lambda rows: _ocr_sections(rows)),
    "monolithic": AnalyzerSpec(
        analyze_monolithic,
        lambda result, options: _monolithic_dir(result, options.max_doc_chars),
        lambda hits: _monolithic_sections([hit.row() for hit in hits]),
    ),
    "completeness": _standard_analyzer(
        analyze_completeness,
        _completeness_dir,
        _completeness_sections,
        skip_when_archive_owns=True,
    ),
    "cover": _standard_analyzer(analyze_cover, _cover_dir, _cover_sections),
    "tocdrift": _standard_analyzer(analyze_tocdrift, _tocdrift_dir, _tocdrift_sections),
    "contamination": _standard_analyzer(
        analyze_contamination, _contamination_dir, _contamination_sections
    ),
    "chapters": _standard_analyzer(
        analyze_chapters,
        _chapters_dir,
        _chapters_sections,
        skip_when_archive_owns=True,
        json_result=True,
    ),
    "shell": _standard_analyzer(analyze_shell, _shell_dir, _shell_sections),
    "imagescan": AnalyzerSpec(
        analyze_imagescan,
        lambda result, _: _imagescan_dir(result),
        _render_imagescan_hits,
    ),
    "a11y": AnalyzerSpec(
        analyze_a11y, lambda result, _: _a11y_dir(result), _render_a11y_hits
    ),
}
ALL: tuple[str, ...] = tuple(_ANALYZERS)


def _selected_analyzers(selected: list[str]) -> list[tuple[str, AnalyzerSpec]]:
    return [(key, analyzer) for key, analyzer in _ANALYZERS.items() if key in selected]


def _book_verdicts(
    book: Book,
    analyzers: list[tuple[str, AnalyzerSpec]],
    options: _AuditOptions,
    corrupt: dict,
    results: dict[str, dict] | None = None,
) -> Iterator[tuple[str, bool, str, list[str]]]:
    archive_owns_body = _archive_owns_body(corrupt)
    for key, analyzer in analyzers:
        if analyzer.skip_when_archive_owns and archive_owns_body:
            continue
        result = analyzer.analyze(book)
        if results is not None and analyzer.json_result:
            # the structured records an opted-in analyzer rides into the
            # audit --json record (chapters' census + candidates, #289);
            # every other verdict keeps its exact existing shape
            results[key] = result
        yield (key, *analyzer.format_verdict(result, options))


def _taggable_verdict(problem: bool, status: str) -> bool:
    return problem and status != "FIXED-LAYOUT"


def run_directory(
    directory: Path,
    selected: list[str],
    min_chars: int,
    thin_chars: int,
    max_doc_chars: int = DEFAULT_MAX_DOC_CHARS,
    json_path: str | Path | None = None,
    json_sink: dict | None = None,
) -> int:
    if not directory.is_dir():
        print(f"ERROR: {directory} is not a directory.", file=sys.stderr)
        return 2
    epubs = list(iter_epubs(directory))
    if not epubs:
        print(f"No .epub files found under {directory}")
        return 2
    # Issue #193: the report writer replaces its destination wholesale, so a
    # report pointed at an audited book is refused before any book is read.
    if json_path is not None:
        if _refused_report(json_path, epubs):
            return 2

    print(f"Auditing {len(epubs)} EPUB(s) in {directory}\n")
    multi = len(selected) > 1
    analyzers = _selected_analyzers(selected)
    options = _AuditOptions(min_chars, thin_chars, max_doc_chars)
    problems = 0
    errors = 0
    json_records: list[dict] = []
    for path in ui.tqdm(epubs, desc=ui.info("Scanning directory")):
        record: dict = {"path": str(path), "status": "clean", "verdicts": {}}
        json_records.append(record)
        try:
            book = load_book(path)
            spine_r = spine_integrity(book)
        except Exception as e:
            ui.tqdm.write(
                f"  {YELLOW}ERROR {RESET} {path.name}\n      {type(e).__name__}: {e}"
            )
            errors += 1
            record["status"] = "error"
            record["error"] = f"{type(e).__name__}: {e}"
            continue

        corrupt_r = analyze_corrupt(book)
        results: dict[str, dict] = {}
        verdicts = list(_book_verdicts(book, analyzers, options, corrupt_r, results))
        book_problems = any(problem for _, problem, _, _ in verdicts)

        if corrupt_r["n"]:
            book_problems = True
        problem, status, lines = _corrupt_verdict(corrupt_r)
        if problem:
            book_problems = True
        verdicts.append(("archive", problem, status, lines))

        if spine_r["class"] != "ok":
            problem, status, lines = _spine_verdict(spine_r)
            if problem:
                book_problems = True
            verdicts.append(("spine", problem, status, lines))

        # JSON record: the display verdicts; the spine verdict backfilled OK
        # when it was silent (the archive verdict is always present now).
        # emptytext stays absent when the archive verdict owns the story.
        for key, problem, status, lines in verdicts:
            _record_verdict(
                record, key, (problem, status, lines), result=results.get(key)
            )
        if "spine" not in record["verdicts"]:
            _record_verdict(record, "spine", (False, "OK", []))
        if book_problems:
            # the console counter counts books (one line each), matching
            # summary.problems, which counts records
            problems += 1

        if multi:
            ui.tqdm.write(f"  {path.name}")
            for key, problem, status, lines in verdicts:
                color = RED if problem else (YELLOW if status != "OK" else GREEN)
                ui.tqdm.write(f"      {color}{status:<6}{RESET} {key}")
                for ln in lines:
                    ui.tqdm.write(f"          {ln}")
        else:
            visible = [verdict for verdict in verdicts if verdict[2] != "OK"]
            for _key, problem, status, lines in visible or verdicts[:1]:
                color = RED if problem else (YELLOW if status != "OK" else GREEN)
                ui.tqdm.write(f"  {color}{status:<6}{RESET} {path.name}")
                for ln in lines:
                    ui.tqdm.write(f"      {ln}")
    print()

    json_ok = True
    if json_path is not None or json_sink is not None:
        json_ok = write_audit_json(
            json_path,
            json_records,
            root=directory,
            selected=selected,
            min_chars=min_chars,
            thin_chars=thin_chars,
            max_doc_chars=max_doc_chars,
            scanned=len(epubs) - errors,
            error_count=errors,
            sink=json_sink,
        )

    rc = 0 if json_ok else 2
    if problems == 0 and errors == 0:
        print(f"{GREEN}{BOLD}CLEAN{RESET}: no problems in {len(epubs)} file(s).")
        return rc
    print(
        f"{RED}{BOLD}FOUND{RESET}: {problems} problem(s) need review, "
        f"{errors} scan error(s)."
    )
    return 1 | rc


def run_single(
    book_id: int,
    selected: list[str],
    min_chars: int,
    thin_chars: int,
    tag: str | None = None,
    max_doc_chars: int = DEFAULT_MAX_DOC_CHARS,
    json_path: str | Path | None = None,
) -> int:
    """Audit one library book by id — cquarry's single-entity fetch.

    Uses :meth:`CalibreDB.get_book` so only that book's row is read instead
    of caching the entire library layout, then resolves the EPUB through
    cquarry's ``get_format_path``. The audit itself stays strictly read-only;
    ``--tag`` applies via cquarry's opt-in write path only when flagged.
    """
    library_root = resolve_library_root()
    if library_root is None:
        print(
            "ERROR: no metadata.db next to this script or in the current "
            "directory. Run from the library directory.",
            file=sys.stderr,
        )
        return 2

    from cquarry.db import CalibreDB

    try:
        db = CalibreDB(str(library_root / "metadata.db"))
    except Exception as e:
        print(
            f"ERROR: cannot open {library_root / 'metadata.db'}: {e}", file=sys.stderr
        )
        return 2
    try:
        rec = db.get_book(book_id)
        if rec is None:
            print(f"ERROR: no book #{book_id} in {library_root}", file=sys.stderr)
            return 2
        title = rec["title"]
        tags = rec["tags"]
        expected = _expected_foreign(rec.get("languages", ()), tags)
        try:
            path = Path(db.get_format_path(book_id, "EPUB", verify=True))
        except (ValueError, FileNotFoundError) as e:
            print(f"ERROR: book #{book_id} ({title}): {e}", file=sys.stderr)
            return 2
    finally:
        db.close()

    # Issue #193: a single-book audit refuses a report destination that
    # resolves onto that book before reading it.
    # Issue #213: the library catalogue is report-protected here too.
    if json_path is not None:
        if _refused_report(json_path, [path], library_root / "metadata.db"):
            return 2

    try:
        book = load_book(path)
        spine_r = spine_integrity(book)
    except Exception as e:
        print(f"ERROR reading {path.name}: {type(e).__name__}: {e}")
        if json_path is not None and not write_audit_json(
            json_path,
            [
                {
                    "id": book_id,
                    "title": title,
                    "path": str(path),
                    "status": "error",
                    "error": f"{type(e).__name__}: {e}",
                    "verdicts": {},
                }
            ],
            root=library_root,
            selected=selected,
            min_chars=min_chars,
            thin_chars=thin_chars,
            max_doc_chars=max_doc_chars,
            scanned=0,
            error_count=1,
        ):
            return 3
        return 1

    tag_display = tags[0] if tags else "?"
    print(f"Auditing #{book_id} [{tag_display}] {title}\n  {path}\n")
    problems = 0
    multi = len(selected) > 1
    corrupt_r = analyze_corrupt(book)
    single_results: dict[str, dict] = {}
    options = _AuditOptions(min_chars, thin_chars, max_doc_chars, expected)
    verdicts = list(
        _book_verdicts(
            book, _selected_analyzers(selected), options, corrupt_r, single_results
        )
    )
    problems = sum(problem for _, problem, _, _ in verdicts)

    problem, status, lines = _corrupt_verdict(corrupt_r)
    if problem:
        problems += 1
    verdicts.append(("archive", problem, status, lines))

    if spine_r["class"] != "ok":
        problem, status, lines = _spine_verdict(spine_r)
        if problem:
            problems += 1
        verdicts.append(("spine", problem, status, lines))

    record: dict = {
        "id": book_id,
        "title": title,
        "path": str(path),
        "status": "clean",
        "verdicts": {},
    }
    for key, problem, status, lines in verdicts:
        _record_verdict(
            record, key, (problem, status, lines), result=single_results.get(key)
        )
    if "spine" not in record["verdicts"]:
        _record_verdict(record, "spine", (False, "OK", []))
    json_ok = True
    if json_path is not None:
        json_ok = write_audit_json(
            json_path,
            [record],
            root=library_root,
            selected=selected,
            min_chars=min_chars,
            thin_chars=thin_chars,
            max_doc_chars=max_doc_chars,
            scanned=1,
            error_count=0,
        )

    for key, problem, status, lines in verdicts:
        if multi:
            print(f"  {key}")
        color = RED if problem else (YELLOW if status != "OK" else GREEN)
        prefix = "      " if multi else "  "
        print(f"{prefix}{color}{status:<6}{RESET} {key}")
        for ln in lines:
            print(f"{prefix}    {ln}")

    rc = 0 if json_ok else 2
    if problems:
        rc |= 1
        print(f"\n{RED}{BOLD}FOUND{RESET}: {problems} problem(s) need review.")
    else:
        print(f"\n{GREEN}{BOLD}CLEAN{RESET}: book #{book_id} passed the audit.")
    if tag and problems:
        rc |= _apply_audit_tag(
            library_root,
            tag,
            {
                key: [book_id]
                for key, problem, status, _lines in verdicts
                if _taggable_verdict(problem, status)
            },
        )
    return rc
