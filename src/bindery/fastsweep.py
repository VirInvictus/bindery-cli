"""The multi-core JVM epubcheck sweep, folded into the package (issue #67).

The old shape lived in scripts/ and paid a javac step (--release 25) that
wrote its .class next to the source: a PyPI install has neither a writable
site-packages nor Java 25. The harness now launches through the same JEP 330
single-file source launcher as validate's daemon -- the JVM compiles the
source in memory from a tempdir, so there is no javac step and no javac/java
version skew. A warm-JVM parallel sweep turns a full-library census from
hours into minutes: the 2026-12-01 sweep ran 7,749 books in ~26 minutes
multi-core against the serial oracle sweep's ~1-3 books/s tail.

Two modes, both reading one EPUB path per line on stdin and counting the
aggregated checker JSON (the scale the gate measures, never raw
occurrences):

- ``audit``: the CSV ``fatals,errors,warnings,path`` for every book, clean
  ones included -- the format ``bindery library --audit CSV`` consumes. A
  book that produces no row stays a candidate on the bindery side, so the
  caller is warned about missing rows by name.
- ``extract``: ``path ||| CODE,CODE`` for every book with findings, the
  error-code profile the per-code reports aggregate (``--summary``).

Path collection rides ``library.iter_epubs`` so ``.caltrash`` (deletions
pending Calibre's own cleanup) is never swept.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

from bindery._oracle_launcher import (
    JAVA_PARALLEL_REPORT,
    JAVA_REPORT_FIELDS,
    OracleSetupError,
    find_epubcheck_jar,
)
from bindery._oracle_launcher import MIN_EPUBVERI_VERSION as MIN_EPUBVERI_VERSION
from bindery._oracle_launcher import (
    MIN_EPUBVERI_VERSION_TEXT as MIN_EPUBVERI_VERSION_TEXT,
)
from bindery._oracle_launcher import classpath as classpath
from bindery._oracle_launcher import probe_epubveri as _probe_epubveri
from bindery.library import iter_epubs
from bindery.validate import oracle_timeout_for


class FastSweepError(RuntimeError):
    """A clean one-line condition: no epubcheck jar, no java, bad root."""


class EpubcheckBook(NamedTuple):
    counts: tuple[int, int, int]
    codes: dict[str, int]


class EpubveriBook(NamedTuple):
    status: int | None
    codes: dict[str, int]


_FASTSWEEP_JAVA = (
    r"""
import java.io.File;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.util.Scanner;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import com.adobe.epubcheck.api.EpubCheck;
import com.adobe.epubcheck.reporting.CheckingReport;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

/**
 * Parallel JVM epubcheck sweep. Reads one EPUB path per line from stdin and
 * validates all of them on a parallel stream, paying JVM startup once instead
 * of per book (the Python subprocess loop costs ~3 s of startup per book; this
 * turns a 7,000-book dry-run sweep from hours into minutes).
 *
 * Modes:
 *   --mode=audit    CSV "fatals,errors,warnings,path" for every book, clean
 *                   ones included: the format `bindery library --audit` reads.
 *   --mode=extract  "path ||| CODE,CODE" for every book with findings: the
 *                   error-code profile the candidate REPORT aggregates.
 */
public class FastSweep {
    // Issue #194: the audit CSV's path field rides the same quoting rule
    // csv.reader answers, so a comma or quote in a book's name stays one
    // four-field row instead of splitting and dropping the book.
    static String csvQuote(String field) {
        if (field.indexOf(',') < 0 && field.indexOf('"') < 0
                && field.indexOf('\r') < 0 && field.indexOf('\n') < 0) {
            return field;
        }
        return '"' + field.replace("\"", "\"\"") + '"';
    }

    private static String comparisonRow(String path, JsonNode report) throws Exception {
        JsonNode checker = report.path("checker");
        JsonNode messages = report.path("messages");
        int f = checker.path("nFatal").asInt(-1);
        int e = checker.path("nError").asInt(-1);
        int w = checker.path("nWarning").asInt(-1);
        if (f < 0 || e < 0 || w < 0 || !messages.isArray()) return null;
        Map<String, Integer> codes = new TreeMap<>();
        for (JsonNode message : messages) {
            String id = messageID(message);
            if (id.isEmpty()) return null;
            codes.merge(id, messageOccurrences(message), Integer::sum);
        }
        return REPORT_JSON.writeValueAsString(List.of(path, List.of(f, e, w), codes));
    }

    // Counts must match the subprocess oracle by construction, never by
    // imitation: the live report getters count message occurrences while the
    // JSON checker block that generate() serializes (what epubcheck --json
    // emits and what bindery's gate is calibrated on) counts aggregated
    // messages. Same scan shape the embedded FastDaemon uses (validate.py).
"""
    + JAVA_REPORT_FIELDS
    + JAVA_PARALLEL_REPORT
    + """

    static List<String> extractCodes(JsonNode messages) {
        List<String> codes = new ArrayList<>();
        for (JsonNode message : messages) {
            String id = messageID(message);
            if (!id.isEmpty()) {
                for (int count = messageOccurrences(message); count > 0; count--) codes.add(id);
            }
        }
        return codes;
    }

    public static void main(String[] args) throws Exception {
        String mode = "audit";
        for (String a : args) {
            if (a.startsWith("--mode=")) mode = a.substring("--mode=".length()).trim();
        }
        if (!mode.equals("audit") && !mode.equals("extract") && !mode.equals("compare")) {
            System.err.println("unknown mode: " + mode + " (use --mode=audit or --mode=extract)");
            System.exit(2);
        }
        final boolean extract = mode.equals("extract");
        final boolean compare = mode.equals("compare");

        List<String> paths = readPaths();
        if (mode.equals("audit")) {
            System.out.println("fatals,errors,warnings,path");
        }

        paths.parallelStream().forEach(path -> {
            File epub = new File(path);
            if (!epub.exists()) return;
            try {
                JsonNode result = validateBook(epub, false);
                if (compare) {
                    String row = comparisonRow(epub.getCanonicalPath(), result);
                    if (row != null) {
                        synchronized (System.out) { System.out.println(row); }
                    }
                } else if (extract) {
                    List<String> codes = extractCodes(result.path("messages"));
                    if (codes.isEmpty()) return;
                    synchronized (System.out) {
                        System.out.println(epub.getCanonicalPath() + " ||| "
                                + String.join(",", codes));
                    }
                } else {
                    // generate() first, then read the aggregated checker
                    // totals out of the JSON document itself: the getters
                    // alone answer in raw occurrences, which would feed
                    // `bindery library --audit` a different count scale
                    // than the gate measures (the 2026-09-15 pin).
                    JsonNode checker = result.path("checker");
                    int f = countField(checker, "nFatal");
                    int e = countField(checker, "nError");
                    int w = countField(checker, "nWarning");
                    if (f < 0 || e < 0 || w < 0) {
                        return;
                    }
                    String res = f + "," + e + "," + w + ","
                            + csvQuote(epub.getCanonicalPath());
                    synchronized (System.out) {
                        System.out.println(res);
                    }
                }
            } catch (Exception e) {
                // Same contract as the prototypes: a book the JVM cannot read is
                // absent from the output. The audit CSV keeps it a candidate on the
                // bindery side; extract counts are per book with findings.
            }
        });
    }
}
"""
)


def find_jar(explicit: str | None = None) -> Path:
    """Locate epubcheck for fast-sweep, preserving its setup exception."""
    try:
        return find_epubcheck_jar(explicit)
    except OracleSetupError as exc:
        raise FastSweepError(str(exc)) from exc


def collect_paths(root: Path | None, from_file: str | None) -> list[str]:
    """The EPUB paths to sweep: --from-file (a file or '-', stdin) or
    iter_epubs over the root, so .caltrash stays excluded (#67)."""
    if from_file is not None and not from_file.strip():
        raise FastSweepError("--from-file names no file; pass a path or '-'")
    if from_file and root is not None:
        raise FastSweepError("pass a directory or --from-file, not both")
    if from_file:
        if from_file == "-":
            return [p.strip() for p in sys.stdin if p.strip()]
        text = Path(from_file).expanduser().read_text(encoding="utf-8")
        return [p.strip() for p in text.splitlines() if p.strip()]
    if root is None:
        raise FastSweepError("a directory or --from-file is required")
    if not root.is_dir():
        raise FastSweepError(f"not a directory: {root}")
    return [str(p) for p in iter_epubs(root)]


def run(paths: list[str], mode: str, jar: Path) -> list[str]:
    """Feed the paths to one JVM and return its output lines. audit mode
    accounts for every book: a missing row would leave that book a candidate
    forever on the bindery side, so the caller is warned by count."""
    if mode not in ("audit", "extract", "compare"):
        raise FastSweepError(f"unknown mode: {mode}")
    if not paths:
        return []
    # Issue #216: the JVM runs with its working directory in a tempdir, so a
    # relative path resolves against the tempdir inside the JVM and produces
    # no row. Resolve in the caller's cwd and feed each book once so that
    # aliases in --from-file cannot inflate the census or the summary.
    paths = list(dict.fromkeys(str(Path(p).expanduser().resolve()) for p in paths))
    workdir = tempfile.mkdtemp(prefix="bindery-fastsweep-")
    try:
        java_file = Path(workdir) / "FastSweep.java"
        java_file.write_text(_FASTSWEEP_JAVA)
        cmd = [
            "java",
            "-Dfile.encoding=UTF-8",
            "-cp",
            os.pathsep.join((".", classpath(jar))),
            str(java_file),
            f"--mode={mode}",
        ]
        t0 = time.monotonic()
        proc = subprocess.run(
            cmd,
            cwd=workdir,
            input="\n".join(paths) + "\n",
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        elapsed = time.monotonic() - t0
        print(
            f"[fast-sweep] {len(paths)} books in {elapsed:.1f}s "
            f"({len(paths) / elapsed:.1f} books/s), {len(lines)} line(s) out",
            file=sys.stderr,
        )
        if mode == "audit":
            # audit mode's first line is the CSV header, not a data row:
            # counting it as one hid a single unreadable book's warning
            # entirely and understated every larger miss by one
            missing = len(paths) - (len(lines) - 1 if lines else 0)
            if missing > 0:
                print(
                    f"warning: {missing} book(s) produced no audit "
                    "row (unreadable or missing); they stay candidates in a --audit run",
                    file=sys.stderr,
                )
        return lines
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def probe_epubveri() -> tuple[str, str] | None:
    try:
        return _probe_epubveri()
    except OracleSetupError as exc:
        raise FastSweepError(str(exc)) from exc


def find_epubveri() -> str | None:
    install = probe_epubveri()
    return install[0] if install else None


def _epubveri_book(binary: str, path: str) -> EpubveriBook:
    try:
        result = subprocess.run(
            [binary, "-i", path, "--format", "ids"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=oracle_timeout_for(Path(path)),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return EpubveriBook(None, {})
    codes = result.stdout.split()
    if any(
        not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*[-_][A-Za-z0-9_-]+", code)
        for code in codes
    ):
        return EpubveriBook(None, {})
    return EpubveriBook(result.returncode, Counter(codes))


def run_comparison(
    paths: list[str], jar: Path, binary: str
) -> tuple[dict[str, EpubcheckBook], dict[str, EpubveriBook]]:
    paths = sorted({str(Path(path).expanduser().resolve()) for path in paths})
    checker: dict[str, EpubcheckBook] = {}
    for line in run(paths, "compare", jar):
        path, counts, codes = json.loads(line)
        checker[path] = EpubcheckBook(tuple(counts), codes)
    with ThreadPoolExecutor(max_workers=min(os.cpu_count() or 1, 8)) as pool:
        results = pool.map(lambda path: _epubveri_book(binary, path), paths)
        veri = dict(zip(paths, results, strict=True))
    return checker, veri


def comparison_output(checker: dict[str, EpubcheckBook], mode: str) -> list[str]:
    if mode == "audit":
        # Issue #194: rows ride the csv writer so a comma or quote in a
        # book's path stays one four-field row for `library --audit`, the
        # same rule the embedded Java audit row applies. The returned list
        # stays one line per book because a newline can never reach the
        # path field: both producers are fed by the line-based JVM stdin
        # list, so a newline-named path dies at the feed and surfaces in
        # the missing-row warning instead.
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["fatals", "errors", "warnings", "path"])
        for path, ((f, e, w), _) in sorted(checker.items()):
            writer.writerow([f, e, w, path])
        return buf.getvalue().splitlines()
    return [
        f"{path} ||| {_code_list(book.codes)}"
        for path, book in sorted(checker.items())
        if book.codes
    ]


def _code_list(codes: dict[str, int]) -> str:
    return ",".join(Counter(dict(sorted(codes.items()))).elements())


def epubveri_output(veri: dict[str, EpubveriBook]) -> list[str]:
    return [
        f"{path} ||| {status if status is not None else '-'} ||| {_code_list(codes)}"
        for path, (status, codes) in sorted(veri.items())
    ]


def has_epubveri_result(book: EpubveriBook) -> bool:
    return book.status == 0 or (book.status == 1 and bool(book.codes))


def divergence_summary(
    checker: dict[str, EpubcheckBook], veri: dict[str, EpubveriBook]
) -> list[str]:
    classes: Counter[str] = Counter()
    details: list[str] = []
    extra_books: Counter[tuple[str, str]] = Counter()
    extra_occurrences: Counter[tuple[str, str]] = Counter()
    for path in sorted(checker.keys() | veri.keys()):
        lhs, rhs = checker.get(path), veri.get(path)
        if lhs is None or rhs is None or not has_epubveri_result(rhs):
            classes["unavailable"] += 1
            details.append(f"{path} ||| unavailable")
            continue
        left_extra = lhs.codes.keys() - rhs.codes.keys()
        right_extra = rhs.codes.keys() - lhs.codes.keys()
        if left_extra and right_extra:
            label = "both-extra"
        elif left_extra:
            label = "epubcheck-extra"
        elif right_extra:
            label = "epubveri-extra"
        else:
            classes["agree" if lhs.codes else "both-clean"] += 1
            continue
        classes[label] += 1
        details.append(
            f"{path} ||| {label} ||| {','.join(sorted(left_extra))} ||| {','.join(sorted(right_extra))}"
        )
        for side, codes, extras in (
            ("epubcheck", lhs.codes, left_extra),
            ("epubveri", rhs.codes, right_extra),
        ):
            for code in extras:
                extra_books[side, code] += 1
                extra_occurrences[side, code] += codes[code]

    lines = ["\nValidator comparison (epubcheck vs epubveri):"]
    for label in (
        "both-clean",
        "agree",
        "epubveri-extra",
        "epubcheck-extra",
        "both-extra",
        "unavailable",
    ):
        lines.append(f"{label}: {classes[label]} book(s)")
    for (side, code), n in sorted(extra_occurrences.items()):
        lines.append(
            f"{side} {code}: {n} occurrence(s) in {extra_books[side, code]} book(s)"
        )
    return lines + details


def summarize(lines: list[str]) -> dict[str, Counter[str]]:
    """The per-code aggregation behind --summary: occurrences and distinct
    books per error code, over extract-mode output."""
    occurrences: Counter[str] = Counter()
    books: Counter[str] = Counter()
    for line in lines:
        if " ||| " not in line:
            continue
        _, codes = line.split(" ||| ", 1)
        valid = [code for code in codes.split(",") if code]
        books.update(set(valid))
        occurrences.update(valid)
    return {"occurrences": occurrences, "books": books}
