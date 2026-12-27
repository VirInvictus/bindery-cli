"""The console sections of a library audit."""

from __future__ import annotations

from ._audit_report import (
    _completeness_dir,
    _contamination_dir,
    _cover_dir,
    _empty_detail,
    _ocr_detail,
    _tocdrift_dir,
)
from ._ui import BOLD, GREEN, RED, RESET, YELLOW


class _LazyUI:
    # vir_tui rides the Python 3.14 VirInvictus stack, marker-gated out of
    # 3.12/3.13 installs since the v0.40.0 floor drop. A module-level import
    # would make the whole package unimportable there (and LOAD_GLOBAL never
    # consults module __getattr__), so this proxy defers the import to the
    # first render call, where cli.py's dispatch guard can answer cleanly.
    def __getattr__(self, name: str):
        import vir_tui

        return getattr(vir_tui, name)


ui = _LazyUI()


def _cover_sections(advisory) -> int:
    """Print the cover-wiring advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}COVER WIRING ({len(advisory)} to eyeball;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            _p, _s, lines = _cover_dir(r)
            for ln in lines:
                print(f"    {ln}")
        print()
        print(
            f"{YELLOW}{BOLD}cover DONE{RESET}: wiring opinions, never a failure;"
            f" --fix-cover repairs the EPUB2 half."
        )
        return 0
    print(f"{GREEN}{BOLD}cover CLEAN{RESET}: every book's cover wiring resolves.")
    return 0


def _tocdrift_sections(advisory) -> int:
    """Print the drift advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}NCX<->NAV DRIFT ({len(advisory)} to eyeball;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            _p, _s, lines = _tocdrift_dir(r)
            for ln in lines:
                print(f"    {ln}")
        print()
        print(
            f"{YELLOW}{BOLD}tocdrift DONE{RESET}: the diff is a human decision;"
            f" ToC synthesis is out of charter permanently."
        )
        return 0
    print(f"{GREEN}{BOLD}tocdrift CLEAN{RESET}: no dual-ToC drift found.")
    return 0


def _contamination_sections(advisory) -> int:
    """Print the contamination advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}FAN-BUNDLE CONTAMINATION ({len(advisory)} to eyeball;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            _p, _s, lines = _contamination_dir(r)
            for ln in lines:
                print(f"    {ln}")
        print()
        print(
            f"{YELLOW}{BOLD}contamination DONE{RESET}: fan-bundle cosmetics;"
            f" judge-and-import, never a failure."
        )
        return 0
    print(
        f"{GREEN}{BOLD}contamination CLEAN{RESET}: no fan-bundle contamination found."
    )
    return 0


def _content_sections(nonlatin_hits, latin_foreign, signature_hits) -> int:
    """Print the content sections; return 1 if any unexpected hit or signature."""

    def show(label: str, hits: list[tuple], color: str) -> int:
        unexpected = [h for h in hits if not h[3]]
        expected = [h for h in hits if h[3]]
        if hits:
            print(f"{color}{BOLD}{label} ({len(hits)}){RESET}")
            for book_id, title, tag, _exp, detail in sorted(unexpected):
                print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
                print(f"    {detail}")
            for book_id, title, tag, _exp, detail in sorted(expected):
                print(f"  #{book_id} [{tag}] {title}  {GREEN}(expected-foreign){RESET}")
                print(f"    {detail}")

        return len(unexpected)

    unexpected = 0
    unexpected += show("NON-LATIN SCRIPT", nonlatin_hits, RED)
    unexpected += show("LATIN-SCRIPT FOREIGN (stopword vote)", latin_foreign, RED)
    # An injected piracy/ad notice is a defect no matter what language the book
    # is declared in, so the expected-foreign flag never applies here: without
    # this, a signature hit on a declared-foreign book printed "(expected-
    # foreign)" and "0 file(s) need review" while still failing the run.
    signature_hits = [(b, t, g, False, d) for b, t, g, _e, d in signature_hits]
    unexpected += show("INJECTION SIGNATURE", signature_hits, YELLOW)
    if unexpected == 0 and not signature_hits:
        print(f"{GREEN}{BOLD}content CLEAN{RESET}: no unexpected foreign content.")
        return 0
    print(
        f"{RED}{BOLD}content FOUND{RESET}: {unexpected} file(s) need review "
        f"(replace wrong-language editions with English copies)."
    )
    return 1


def _pagenum_sections(found) -> int:
    if found:
        print(f"{RED}{BOLD}BAKED-IN PAGE NUMBERS ({len(found)}){RESET}")
        for book_id, title, tag, r in sorted(found, key=lambda x: -x[3]["n_hits"]):
            mark = f"  {YELLOW}[watermark]{RESET}" if r["watermark"] else ""
            print(
                f"  {RED}#{book_id}{RESET} [{tag}] {title}{mark}\n"
                f"    {r['n_hits']} baked numbers, {r['span'] * 100:.0f}% of book, run {r['run']}"
            )
            for ex in r["examples"][:3]:
                print(f"      ...{ex['prev']}  {BOLD}{ex['v']}{RESET}  {ex['next']}...")
        print()
        print(
            f"{RED}{BOLD}pagenumbers FOUND{RESET}: {len(found)} file(s) need review "
            f"(re-source and replace bad conversions)."
        )
        return 1
    print(f"{GREEN}{BOLD}pagenumbers CLEAN{RESET}: no baked-in page numbers found.")
    return 0


def _empty_sections(empty, partial, thin) -> int:
    if empty:
        print(f"{RED}{BOLD}EMPTY / NO TEXT ({len(empty)}){RESET}")
        for book_id, title, tag, r in sorted(empty, key=lambda x: x[3]["chars"]):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}\n    {_empty_detail(r)}")
        print()
    if partial:
        print(f"{RED}{BOLD}PARTIAL / PLACEHOLDER EXPORT ({len(partial)}){RESET}")
        for book_id, title, tag, r in sorted(partial, key=lambda x: x[3]["chars"]):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}\n    {_empty_detail(r)}")
        print()
    if thin:
        print(
            f"{YELLOW}{BOLD}THIN (review; may be legitimately short) ({len(thin)}){RESET}"
        )
        for book_id, title, tag, r in sorted(thin, key=lambda x: x[3]["chars"]):
            print(
                f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}\n    {_empty_detail(r)}"
            )
        print()
    found = len(empty) + len(partial)
    if found:
        print(f"{RED}{BOLD}emptytext FOUND{RESET}: {found} file(s) need re-sourcing.")
        return 1
    suffix = f" ({len(thin)} thin, advisory)" if thin else ""
    print(f"{GREEN}{BOLD}emptytext CLEAN{RESET}: every EPUB has body text{suffix}.")
    return 0


def _ocr_sections(found) -> int:
    if found:
        print(f"{RED}{BOLD}OCR-DAMAGED PROSE ({len(found)}){RESET}")
        for book_id, title, tag, r in sorted(found, key=lambda x: -x[3]["split_rate"]):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}\n    {_ocr_detail(r)}")
            for ex in r["examples"][:3]:
                print(f"      ...{ex['prev']}  {BOLD}/{RESET}  {ex['next']}...")
        print()
        print(
            f"{RED}{BOLD}ocr FOUND{RESET}: {len(found)} file(s) need review "
            f"(re-source and replace damaged conversions)."
        )
        return 1
    print(f"{GREEN}{BOLD}ocr CLEAN{RESET}: no OCR-damaged prose found.")
    return 0


def _monolithic_sections(hits) -> int:
    if hits:
        print(f"{RED}{BOLD}MONOLITHIC DOCUMENTS ({len(hits)}){RESET}")
        for book_id, title, tag, r in sorted(
            hits, key=lambda x: -x[3]["max_doc_chars"]
        ):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
            print(
                f"    max doc {r['max_doc_chars']:,} chars ({r['worst_doc']});"
                f" spine {r['spine_len']}"
            )
        print()
        print(
            f"{RED}{BOLD}monolithic FOUND{RESET}: {len(hits)} file(s) need review "
            f"(readers may refuse to render; re-source or split by hand)."
        )
        return 1
    print(f"{GREEN}{BOLD}monolithic CLEAN{RESET}: no oversized single document.")
    return 0


def _corrupt_sections(hits) -> int:
    """The archive flag section. Each hit carries the verdict's own lines, so
    a DRM-encrypted book (issue #51) prints its ENCRYPTED story instead of a
    corrupt count the verdict never measured."""
    if hits:
        print(f"{RED}{BOLD}CORRUPT ARCHIVES ({len(hits)}){RESET}")
        for book_id, title, tag, lines in sorted(hits):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
            for line in lines:
                print(f"    {line}")
        print()
        print(
            f"{RED}{BOLD}archive FOUND{RESET}: {len(hits)} file(s) need re-sourcing "
            f"or are not readable (a damaged archive is not a content decision)."
        )
        return 1
    print(f"{GREEN}{BOLD}archive CLEAN{RESET}: every entry fully readable.")
    return 0


def _spine_sections(hits, advisory) -> int:
    if advisory:
        print(
            f"{YELLOW}{BOLD}TOC MANIFEST CONVENTION ({len(advisory)}; reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            print(f"    toc {r['refs']} refs, {r['absent']} absent ({r['class']})")
        print()
    if hits:
        print(f"{RED}{BOLD}SPINE FRAGMENTS ({len(hits)}){RESET}")
        for book_id, title, tag, r in sorted(hits):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
            print(f"    toc {r['refs']} refs, {r['absent']} absent: span broken")
        print()
        print(
            f"{RED}{BOLD}spine FOUND{RESET}: {len(hits)} file(s) are fragments "
            f"of themselves; quarantine."
        )
        return 1
    if not advisory:
        print(f"{GREEN}{BOLD}spine CLEAN{RESET}: every ToC target present.")
    return 0


def _imagescan_sections(hits, fxl_hits) -> int:
    rc = 0
    if hits:
        print(f"{RED}{BOLD}IMAGE-PAGE BOOKS ({len(hits)}){RESET}")
        for book_id, title, tag, r in sorted(hits):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
            print(
                f"    image carriers {r['carriers']}/{r['spine_docs']} "
                f"({r['carrier_frac'] * 100:.0f}%): re-source from a text edition"
            )
        print()
        print(
            f"{RED}{BOLD}imagescan FOUND{RESET}: {len(hits)} book(s) are page "
            f"scans (the text battery cannot verify them)."
        )
        rc |= 1
    if fxl_hits:
        # declared fixed layouts whose page images run small: a quality
        # signal, a different remedy than a page scan
        print(
            f"{YELLOW}{BOLD}FIXED-LAYOUT, LOW-RESOLUTION ({len(fxl_hits)};"
            f" legitimate format, small page images){RESET}"
        )
        for book_id, title, tag, r in sorted(fxl_hits):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            print(
                f"    median page-image width {r['median_width']}px: check the "
                "scan quality before accepting"
            )
        print()
        rc |= 1
    if not hits and not fxl_hits:
        print(f"{GREEN}{BOLD}imagescan CLEAN{RESET}: no page-scan spine.")
    return rc


def _a11y_sections(advisory) -> None:
    if not advisory:
        print(f"{GREEN}{BOLD}a11y CLEAN{RESET}: no accessibility advisories.")
        return
    print(f"{YELLOW}{BOLD}ACCESSIBILITY ADVISORIES ({len(advisory)}){RESET}")
    for book_id, title, tag, lines in sorted(advisory):
        print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
        for line in lines:
            print(f"    {line}")


def _chapters_sections(advisory) -> int:
    """The chapter-structure census (#289): report-only, like the a11y
    advisories. Rows carry the analyzer result as the fourth element
    (issue #50's shape); candidate counts come from the section's own
    truthful count, not the capped list."""
    if not advisory:
        print(f"{GREEN}{BOLD}chapters CLEAN{RESET}: no chapter-structure advisories.")
        return 0
    print(f"{YELLOW}{BOLD}CHAPTER-STRUCTURE ADVISORIES ({len(advisory)}){RESET}")
    for book_id, title, tag, r in sorted(advisory):
        print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
        print(
            f"    spine docs {r['docs']}, nav targets {r['nav_targets']}, "
            f"toc depth {r['toc_depth']}"
        )
        if r["largest_doc"]:
            print(
                f"    largest doc {r['largest_doc']} "
                f"({r['largest_doc_chars']} chars, {r['targets_in_largest']} targets)"
            )
        for c in r["candidates"]["records"][:5]:
            anchor = f"#{c['id']}" if c["id"] else ""
            print(f'    candidate: {c["doc"]}{anchor} h{c["level"]} "{c["text"]}"')
        if r["candidates"]["count"] > 5:
            print(f"    (+{r['candidates']['count'] - 5} more candidates)")
    return 0


def _shell_sections(advisory) -> int:
    """Print the shell advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}SHELL BOOKS ({len(advisory)} to re-source;"
            f" reported, not flagged){RESET}"
        )
        # the advisory rows carry the analyzer result as a fourth element,
        # exactly like completeness/cover/tocdrift/contamination; unpacking
        # three of four crashed the whole library run (issue #50)
        for book_id, title, tag, _r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
    return 0


def _completeness_sections(advisory) -> int:
    """Print the completeness advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}COMPLETENESS SPOT-CHECK ({len(advisory)} to eyeball;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            _p, _s, lines = _completeness_dir(r)
            for ln in lines:
                print(f"    {ln}")
        print()
        print(
            f"{YELLOW}{BOLD}completeness DONE{RESET}: read the excerpts above;"
            f" a trailing ToC or unreadable docs never fail the run."
        )
        return 0
    print(f"{GREEN}{BOLD}completeness CLEAN{RESET}: every book reads whole.")
    return 0


def _obfuscated_sections(hits) -> int:
    """Print the font-obfuscation advisories; benign, never a failure."""
    if hits:
        print(
            f"{YELLOW}{BOLD}OBFUSCATED FONTS ({len(hits)}; publisher embedding;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(hits):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            print(
                f"    obfuscated font(s): {r['obfuscated_n']} "
                f"(first: {r['obfuscated_first']}): readable; benign"
            )
            if r.get("dup_entries"):
                print(
                    f"    duplicate entries: {r['dup_entries']} "
                    "(zip resolves last-wins; which copy wins is undefined)"
                )
        print()
    return 0


def _archive_advisory_sections(hits) -> int:
    """Print duplicate-entry and protection advisories; never a failure."""
    duplicates = [h for h in hits if h[3].get("dup_entries")]
    protected = [h for h in hits if not h[3].get("dup_entries")]
    for heading, group in (
        ("DUPLICATE ARCHIVE ENTRIES", duplicates),
        ("PROTECTED BOOKS", protected),
    ):
        if not group:
            continue
        print(f"{YELLOW}{BOLD}{heading} ({len(group)}; reported, not flagged){RESET}")
        for book_id, title, tag, _, lines in sorted(group, key=lambda h: h[:3]):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            for ln in lines:
                print(f"    {ln}")
        print()
    return 0
