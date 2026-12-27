"""Verdict formatting and the structured audit report."""

import sys
from pathlib import Path

from ._audit_prose import is_defective, is_ocr_damaged
from ._audit_shape import (
    _IMAGE_CARRIER_FRACTION,
    _IMAGE_CARRIER_MIN_SPINE,
    _LOW_RES_WIDTH,
    COMPLETENESS_UNREADABLE_FLAG,
    classify,
    is_monolithic,
)
from ._reports import write_json


def _shell_dir(r: dict) -> tuple[bool, str, list[str]]:
    lines = [
        f"spine {r['spine_docs']}, manifest-missing {r['missing']} "
        f"({r['missing_frac'] * 100:.0f}%)"
    ]
    status = "OK"
    if r["manifest_total"] and r["genuine_frac"] >= 0.5:
        status = (
            "SHELL: the manifest names files the archive never carried; "
            "re-source, never repair"
        )
    elif r["delim_recoverable"]:
        status = (
            f"ADVISORY: {r['delim_recoverable']} of the missing hrefs resolve "
            "once their raw #/? are percent-encoded (the files are shipped); "
            "--encode-ref-delims territory, not re-source"
        )
    return (False, status, lines)


def _a11y_dir(r: dict) -> tuple[bool, str, list[str]]:
    findings: list[str] = []
    if r["no_alt"]:
        findings.append(
            f"{r['no_alt']}/{r['imgs']} images carry no alt attribute "
            "(decorative roles excluded)"
        )
    if r["docs_without_lang"]:
        names = ", ".join(r["docs_without_lang"][:3])
        more = (
            f" (+{len(r['docs_without_lang']) - 3} more)"
            if len(r["docs_without_lang"]) > 3
            else ""
        )
        findings.append(f"documents with no lang/xml:lang on the root: {names}{more}")
    for state in ("missing", "empty"):
        if names := r["accessibility_metadata"][state]:
            findings.append(f"{state} accessibility metadata: {', '.join(names)}")
    if r["empty_hrefs"]:
        findings.append(f'{r["empty_hrefs"]} empty href="" references')
    if r["root_absolute_hrefs"]:
        findings.append(
            f'{r["root_absolute_hrefs"]} root-absolute href="/..." references'
        )
    status = "ADVISORY" if findings else "OK"
    return (False, status, findings)


def _cover_dir(r: dict) -> tuple[bool, str, list[str]]:
    lines: list[str] = []
    if r["epub2_dangling"]:
        lines.append(f"EPUB2 cover meta names no manifest id ({r['epub2_meta']!r})")
    if r["epub3_declared"]:
        lines.append(f"EPUB3 cover-image property on item {r['epub3_item']!r}")
    elif r["epub2_meta"] is None and not r["epub3_declared"]:
        lines.append("no cover wiring (neither EPUB2 meta nor EPUB3 property)")
    if r["cover_file_absent"]:
        lines.append(f"cover file absent from the archive ({r['cover_file']!r})")
    wired = bool(r["epub2_meta"]) or r["epub3_declared"]
    status = (
        "OK"
        if (wired and not r["epub2_dangling"] and not r["cover_file_absent"])
        else "ADVISORY"
    )
    return (False, status, lines)


def _tocdrift_dir(r: dict) -> tuple[bool, str, list[str]]:
    if not r["ncx_points"] or not r["nav_entries"]:
        return (False, "OK", ["no NCX<->nav comparison possible (one side absent)"])
    lines = []
    if r["missing_in_nav"]:
        lines.append(
            f"{len(r['missing_in_nav'])} NCX point(s) absent from the nav toc"
            f" (e.g. {r['missing_in_nav'][0][1]!r})"
        )
    if r["missing_in_ncx"]:
        lines.append(
            f"{len(r['missing_in_ncx'])} nav entr(ies) absent from the NCX"
            f" (e.g. {r['missing_in_ncx'][0][1]!r})"
        )
    if r["label_mismatches"]:
        lines.append(
            f"{len(r['label_mismatches'])} label mismatch(es)"
            f" (e.g. {r['label_mismatches'][0][1]!r} vs {r['label_mismatches'][0][2]!r})"
        )
    return (False, "ADVISORY" if lines else "OK", lines)


def _archive_owns_body(r: dict) -> bool:
    """True when the archive verdict owns the book's body-text story: a
    corrupt entry decompresses to nothing and DRM-encrypted spine docs read
    as empty text, so emptytext/completeness would report the wrong disease
    (an EMPTY verdict beside the ENCRYPTED skip)."""
    return bool(r["n"]) or bool(r["encrypted_drm_n"])


def _corrupt_verdict(r: dict) -> tuple[bool, str, list[str]]:
    """The archive verdict: damage first, then what the descriptors claim."""
    problem, status, lines = _damage_verdict(r)
    conflicts = r.get("conflicts") or []
    protected = r.get("protected") or []
    if conflicts:
        lines.append(
            f"contradictory encryption: {len(conflicts)} non-font entr(ies) declared "
            f"as obfuscated fonts (first: {conflicts[0]}); repair refuses this book"
        )
        if not problem:
            problem, status = True, "CONFLICT"
    if protected:
        more = f" (+{len(protected) - 1} more)" if len(protected) > 1 else ""
        lines.append(f"protected: {protected[0]}{more}; repair refuses this book")
        if status == "OK":
            status = "ADVISORY"
    return problem, status, lines


def _damage_verdict(r: dict) -> tuple[bool, str, list[str]]:
    dup_line = (
        f"duplicate entries: {r['dup_entries']} (zip resolves last-wins; "
        "which copy wins is undefined)"
        if r.get("dup_entries")
        else None
    )
    if r.get("encrypted_n") and not r.get("encrypted_drm_n"):
        # every unreadable declared entry is font-obfuscation: a broken
        # font, not a business model. Damage; the re-source advice is right.
        lines = [
            f"unreadable obfuscated font(s): {r['encrypted_n']} "
            f"(first: {r['encrypted_first']}): broken, not DRM; re-source"
        ]
        if dup_line:
            lines.append(dup_line)
        return (True, "CORRUPT", lines)
    if r.get("encrypted_n"):
        lines = []
        if r.get("n"):
            lines.append(
                f"corrupt:{r['n']} (first: {r['first']}): damaged archive; re-source"
            )
        lines.append(
            f"encrypted:{r['encrypted_drm_n']} (first: {r['encrypted_first']})"
            ": DRM-protected; not repairable, skip"
        )
        if dup_line:
            lines.append(dup_line)
        return (
            True,
            "ENCRYPTED" if not r.get("n") else "CORRUPT",
            lines,
        )
    if r.get("n"):
        lines = [f"corrupt:{r['n']} (first: {r['first']}): damaged archive; re-source"]
        if dup_line:
            lines.append(dup_line)
        return (True, "CORRUPT", lines)
    if r.get("obfuscated_n"):
        lines = [
            f"obfuscated font(s): {r['obfuscated_n']} "
            f"(first: {r['obfuscated_first']}): publisher embedding, "
            "readable; benign"
        ]
        if dup_line:
            lines.append(dup_line)
        return (False, "OBFUSCATED", lines)
    if dup_line:
        return (False, "ADVISORY", [dup_line])
    return (False, "OK", [])


def _spine_verdict(r: dict) -> tuple[bool, str, list[str]]:
    if r["class"] == "fragment":
        return (
            True,
            "FRAGMENT",
            [f"toc {r['refs']} refs, {r['absent']} absent: span broken"],
        )
    if r["class"] == "convention":
        return (
            False,
            "ADVISORY",
            [
                f"toc {r['refs']} refs, {r['absent']} absent (series-wide manifest convention)"
            ],
        )
    return (
        False,
        "ADVISORY",
        [f"toc {r['refs']} refs, {r['absent']} absent (unjudgeable span)"],
    )


def _record_verdict(
    record: dict,
    key: str,
    verdict: tuple[bool, str, list[str]],
    result: dict | None = None,
) -> None:
    """Fold one analyzer verdict into a book's audit --json record. An
    analyzer that opted into structured records (#289's chapters census)
    rides them under `result`; every existing verdict shape is unchanged."""
    problem, status, lines = verdict
    entry: dict = {
        "problem": problem,
        "status": status,
        "details": list(lines),
    }
    if result is not None:
        entry["result"] = result
    record["verdicts"][key] = entry
    if problem:
        record["status"] = "problem"


def _chapters_dir(r: dict) -> tuple[bool, str, list[str]]:
    """The chapter-structure census is decision material (#289), never a
    verdict: advisory by contract, the exit code never moves. Row counts
    come from the sections' own truthful counts, never the capped lists."""
    lines: list[str] = []
    multi = r["multi_chapter_docs"]
    if multi["count"]:
        names = ", ".join(row["path"] for row in multi["records"][:3])
        more = f" (+{multi['count'] - 3} more)" if multi["count"] > 3 else ""
        lines.append(
            f"{multi['count']} document(s) carry multiple nav targets: {names}{more}"
        )
    spanned = r["spanned_sections"]
    if spanned["count"]:
        names = ", ".join(
            (row["label"] or "(unlabeled)") for row in spanned["records"][:3]
        )
        lines.append(f"{spanned['count']} section(s) span multiple documents: {names}")
    candidates = r["candidates"]
    if candidates["count"]:
        lines.append(
            f"{candidates['count']} chapter-grammar heading(s) the navigation "
            "never addresses"
        )
        for c in candidates["records"][:3]:
            anchor = f"#{c['id']}" if c["id"] else ""
            lines.append(f'    {c["doc"]}{anchor}: h{c["level"]} "{c["text"]}"')
    if candidates["truncated"]:
        lines.append("    (candidate list truncated)")
    status = "OK"
    if lines:
        status = (
            "ADVISORY: chapter census needs review (split planning is human "
            "or agent work, never automatic)"
        )
    return (False, status, lines)


def write_audit_json(
    json_path: str | Path | None,
    records: list[dict],
    *,
    root: Path,
    selected: list[str],
    min_chars: int,
    thin_chars: int,
    max_doc_chars: int,
    scanned: int,
    error_count: int,
    sink: dict | None = None,
) -> bool:
    """Emit the machine-readable audit report (audit --json FILE).

    Same shape as library --json: mode/root/summary plus one record per file
    carrying per-analyzer verdicts (problem/status/details). This is the
    contract every downstream consumer of the phase-1 EPUB slice reads.
    Returns False (and reports) when the write fails: the caller turns that
    into a trouble exit instead of losing the run's summary to a traceback.
    An in-memory capture rides `sink` (issue #227): the payload is built the
    same way and stored instead of written when `json_path` is None, so the
    internal phase-1 capture stops round-tripping a temp report file while
    the public `audit --json FILE` shape is untouched.
    """
    payload = {
        "mode": "audit",
        "root": str(root),
        "analyzers": sorted(set(selected) | {"archive", "spine"}),
        "thresholds": {
            "min_chars": min_chars,
            "thin_chars": thin_chars,
            "max_doc_chars": max_doc_chars,
        },
        "summary": {
            "scanned": scanned,
            "problems": sum(1 for r in records if r["status"] == "problem"),
            "errors": error_count,
        },
        "books": records,
    }
    if sink is not None:
        sink["payload"] = payload
    if json_path is None:
        return True
    try:
        write_json(Path(json_path).expanduser(), payload)
        return True
    except OSError as e:
        print(f"ERROR: could not write --json file {json_path}: {e}", file=sys.stderr)
        return False


def _empty_detail(r: dict) -> str:
    bits = [f"{r['chars']} chars", f"spine {r['spine_len']}", f"{r['images']} images"]
    if r.get("spine_missing"):
        bits.append(
            f"{r['spine_missing']} spine itemref(s) unresolved to archive files"
        )
    if r.get("corrupt_n"):
        bits.append(f"corrupt:{r['corrupt_n']} (first: {r['corrupt_first']})")
    if r["bookmate"]:
        bits.append("bookmate")
    if r.get("placeholder"):
        if r.get("placeholder_sig"):
            bits.append("partial: DRM/placeholder signature")
        else:
            bits.append(
                f"partial: {r['stub_docs']}/{r['spine_len']} identical stub docs"
            )
    return ", ".join(bits)


def _completeness_dir(r: dict) -> tuple[bool, str, list[str]]:
    """Advisory by contract: the archive, spine, and emptytext verdicts own
    the flags; completeness reports the shape a human judges."""
    lines = [
        f"prose {r['prose_docs']}/{r['spine_docs']} spine docs, "
        f"unreadable {r['unreadable']} ({r['unreadable_frac'] * 100:.0f}%)"
    ]
    status = "OK"
    if r["trailing_toc"]:
        lines.append(f"trailing ToC: {r['trailing_toc']}")
        status = "ADVISORY"
    elif r["unreadable_frac"] >= COMPLETENESS_UNREADABLE_FLAG:
        status = "ADVISORY"
    if r["blank_docs"]:
        lines.append(f"{r['blank_docs']} spine doc(s) present but blank")
    lines += [f"{s['doc']}: [{s['opens']}] ... [{s['ends']}]" for s in r["spots"]]
    return (False, status, lines)


def _ocr_detail(r: dict) -> str:
    bits = [
        f"{r['splits']} mid-sentence splits / {r['paras']} paragraphs "
        f"({r['split_rate'] * 100:.1f}%, {r['func_frac'] * 100:.0f}% on function words)"
    ]
    if r["en_dash_words"]:
        bits.append(f"en-dash-in-word x{r['en_dash_words']}")
    if r["doubled_quotes"]:
        bits.append(f"doubled quotes x{r['doubled_quotes']}")
    if r["glued"]:
        bits.append("glued nouns: " + ", ".join(r["glued"][:3]))
    return ", ".join(bits)


def _contamination_dir(r: dict) -> tuple[bool, str, list[str]]:
    lines: list[str] = []
    for f in r["foreign_titles"][:3]:
        lines.append(
            f"foreign title in head/heading text ({f['count']} doc(s), "
            f"e.g. {f['where']}): {f['title']!r}"
        )
    if len(r["foreign_titles"]) > 3:
        lines.append(f"(+{len(r['foreign_titles']) - 3} more foreign titles)")
    for a in r["ads"][:3]:
        lines.append(
            f"fan-bundle ad signature {a['sig']!r} on {a['n']} doc(s) "
            f"(e.g. {a['where']}): {a['snippet']}"
        )
    if len(r["ads"]) > 3:
        lines.append(f"(+{len(r['ads']) - 3} more ad signatures)")
    for rv in r["reviews"][:3]:
        lines.append(
            f"review-paste fingerprint {rv['sig']!r} on {rv['where']}: {rv['snippet']}"
        )
    return (False, "ADVISORY" if lines else "OK", lines)


def _imagescan_dir(r: dict) -> tuple[bool, str, list[str]]:
    """A spine dominated by full-page image carriers is flagged (the text
    battery cannot deep-verify page scans; re-source from a text edition).
    A DECLARED fixed layout stays advisory: the format is legitimate, and
    the median page-image width is the quality line when headers carry it."""
    lines = [
        f"image carriers {r['carriers']}/{r['spine_docs']} spine docs "
        f"({r['carrier_frac'] * 100:.0f}%)",
    ]
    flagged = (
        r["spine_docs"] >= _IMAGE_CARRIER_MIN_SPINE
        and r["carrier_frac"] >= _IMAGE_CARRIER_FRACTION
        and not r["fixed_layout"]
    )
    if flagged:
        lines.append("a book of page scans; re-source from a text edition")
        return (True, "IMAGE-PAGE BOOK", lines)
    if r["fixed_layout"]:
        quality = (
            f"median page-image width {r['median_width']}px"
            if r["median_width"]
            else "page-image dimensions unknown"
        )
        lines.append(f"declared fixed layout; {quality}")
        return (
            r["median_width"] > 0 and r["median_width"] < _LOW_RES_WIDTH,
            "FIXED-LAYOUT",
            lines,
        )
    return (False, "OK", lines)


def _content_verdict(
    hits: list[tuple[str, str]], expected: bool = False
) -> tuple[bool, str, list[str]]:
    if not hits:
        return False, "OK", []
    problem = not expected or any(cat == "INJECTION SIGNATURE" for cat, _ in hits)
    details = [
        f"{cat}: {detail}"
        + (" (expected-foreign)" if expected and cat != "INJECTION SIGNATURE" else "")
        for cat, detail in hits
    ]
    return problem, "REVIEW" if problem else "ADVISORY", details


def _pagenum_dir(r: dict) -> tuple[bool, str, list[str]]:
    if not is_defective(r):
        return False, "OK", []
    mark = "  [watermark]" if r["watermark"] else ""
    lines = [
        f"{r['n_hits']} baked numbers, {r['span'] * 100:.0f}% of book, run {r['run']}{mark}"
    ]
    lines += [
        f"...{ex['prev']}  {ex['v']}  {ex['next']}..." for ex in r["examples"][:2]
    ]
    return True, "REVIEW", lines


def _empty_dir(r: dict, min_chars: int, thin_chars: int) -> tuple[bool, str, list[str]]:
    verdict = classify(r, min_chars, thin_chars)
    if verdict == "OK":
        return False, "OK", []
    if verdict == "CORRUPT":
        return True, "CORRUPT", [_empty_detail(r)]
    return verdict in ("EMPTY", "PARTIAL"), verdict, [_empty_detail(r)]


def _monolithic_dir(r: dict, max_doc_chars: int) -> tuple[bool, str, list[str]]:
    if is_monolithic(r, max_doc_chars):
        return (
            True,
            "FLAG",
            [f"max doc {r['max_doc_chars']:,} chars ({r['worst_doc']})"],
        )
    return False, "OK", [f"max doc {r['max_doc_chars']:,} chars"]


def _ocr_dir(r: dict) -> tuple[bool, str, list[str]]:
    if not is_ocr_damaged(r):
        return False, "OK", []
    lines = [_ocr_detail(r)]
    lines += [f"...{ex['prev']}  /  {ex['next']}..." for ex in r["examples"][:2]]
    return True, "REVIEW", lines
