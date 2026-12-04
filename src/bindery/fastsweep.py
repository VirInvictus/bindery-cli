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

from bindery.library import iter_epubs


class FastSweepError(RuntimeError):
    """A clean one-line condition: no epubcheck jar, no java, bad root."""


class EpubcheckBook(NamedTuple):
    counts: tuple[int, int, int]
    codes: dict[str, int]


class EpubveriBook(NamedTuple):
    status: int | None
    codes: dict[str, int]


# The epubcheck launcher is a shell script whose java line names the real
# jar; the env var and the explicit path override it. Same shape validate's
# daemon uses to find the same jar.
_JAR_RE = re.compile(r"""java\s+(?:-[^ ]+\s+)*-jar\s+["'\\]*([^\s"'\\]+\.jar)""")

_FASTSWEEP_JAVA = r"""
import java.io.File;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.util.Scanner;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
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
    private static final Pattern CODE = Pattern.compile("([A-Z]{3}-\\d{3})");
    private static final ObjectMapper JSON = new ObjectMapper();

    private static String comparisonRow(String path, String json) throws Exception {
        JsonNode report = JSON.readTree(json);
        JsonNode checker = report.path("checker");
        JsonNode messages = report.path("messages");
        int f = checker.path("nFatal").asInt(-1);
        int e = checker.path("nError").asInt(-1);
        int w = checker.path("nWarning").asInt(-1);
        if (f < 0 || e < 0 || w < 0 || !messages.isArray()) return null;
        Map<String, Integer> codes = new TreeMap<>();
        for (JsonNode message : messages) {
            String id = message.path("ID").asText("");
            if (id.isEmpty()) return null;
            int locations = message.path("locations").size();
            int additional = message.path("additionalLocations").asInt(0);
            codes.merge(id, Math.max(1, locations + additional), Integer::sum);
        }
        return JSON.writeValueAsString(List.of(path, List.of(f, e, w), codes));
    }

    // Counts must match the subprocess oracle by construction, never by
    // imitation: the live report getters count message occurrences while the
    // JSON checker block that generate() serializes (what epubcheck --json
    // emits and what bindery's gate is calibrated on) counts aggregated
    // messages. Same scan shape the embedded FastDaemon uses (validate.py).
    private static int field(String json, String name) {
        int i = json.indexOf(name);
        while (i != -1) {
            int j = i + name.length();
            while (j < json.length() && (json.charAt(j) == ' '
                    || json.charAt(j) == ':' || json.charAt(j) == '"')) {
                j++;
            }
            if (j < json.length() && Character.isDigit(json.charAt(j))) {
                int k = j;
                while (k < json.length() && Character.isDigit(json.charAt(k))) {
                    k++;
                }
                return Integer.parseInt(json.substring(j, k));
            }
            i = json.indexOf(name, i + 1);
        }
        return -1;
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

        List<String> paths = new ArrayList<>();
        try (Scanner scanner = new Scanner(System.in)) {
            while (scanner.hasNextLine()) {
                String path = scanner.nextLine().trim();
                if (!path.isEmpty()) paths.add(path);
            }
        }
        if (mode.equals("audit")) {
            System.out.println("fatals,errors,warnings,path");
        }

        paths.parallelStream().forEach(path -> {
            File epub = new File(path);
            if (!epub.exists()) return;
            try {
                StringWriter sw = new StringWriter();
                PrintWriter out = new PrintWriter(sw);
                CheckingReport report = new CheckingReport(out, epub.getName());
                // The CLI's own lifecycle (EpubChecker): initialize before
                // validation, generate after. Without initialize, generate()
                // NPEs on the unset start date; without generate, the report
                // buffers its messages and the writer stays empty -- the failure
                // the original prototype shipped with (every code list came
                // back empty).
                report.initialize();
                EpubCheck check = new EpubCheck(epub, report);
                check.doValidate();
                if (compare) {
                    report.generate();
                    out.flush();
                    String row = comparisonRow(epub.getCanonicalPath(), sw.toString());
                    if (row != null) {
                        synchronized (System.out) { System.out.println(row); }
                    }
                } else if (extract) {
                    report.generate();
                    out.flush();
                    if (report.getErrorCount() == 0 && report.getFatalErrorCount() == 0
                            && report.getWarningCount() == 0) {
                        return;
                    }
                    List<String> codes = new ArrayList<>();
                    Matcher m = CODE.matcher(sw.toString());
                    while (m.find()) {
                        codes.add(m.group(1));
                    }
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
                    report.generate();
                    out.flush();
                    String json = sw.toString();
                    int f = field(json, "nFatal");
                    int e = field(json, "nError");
                    int w = field(json, "nWarning");
                    if (f < 0 || e < 0 || w < 0) {
                        return;
                    }
                    String res = f + "," + e + "," + w + ","
                            + epub.getCanonicalPath();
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


def find_jar(explicit: str | None = None) -> Path:
    """Locate epubcheck.jar: the explicit path, EPUBCHECK_JAR, or the epubcheck
    launcher's own java line. Raises FastSweepError with the one-line reason."""
    jar: Path
    if explicit:
        jar = Path(explicit).expanduser()
    elif env := os.environ.get("EPUBCHECK_JAR"):
        jar = Path(env).expanduser()
    elif launcher := shutil.which("epubcheck"):
        m = _JAR_RE.search(Path(launcher).read_text())
        if not m:
            raise FastSweepError(
                f"cannot find a jar path in the epubcheck launcher {launcher}"
            )
        jar = Path(os.path.expandvars(m.group(1))).expanduser()
    else:
        raise FastSweepError("epubcheck not found; install it or pass --jar")
    if not jar.is_file():
        raise FastSweepError(f"no such epubcheck jar: {jar}")
    return jar


def classpath(jar: Path) -> str:
    """epubcheck.jar resolves its own lib/ dependencies when launched via -jar,
    but a straight classpath invocation needs them spelled out."""
    lib = jar.parent / "lib" / "*"
    return os.pathsep.join((str(jar), str(lib)))


def collect_paths(root: Path | None, from_file: str | None) -> list[str]:
    """The EPUB paths to sweep: --from-file (a file or '-', stdin) or
    iter_epubs over the root, so .caltrash stays excluded (#67)."""
    if from_file:
        if from_file == "-":
            return [p.strip() for p in sys.stdin if p.strip()]
        text = Path(from_file).read_text()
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
    workdir = tempfile.mkdtemp(prefix="bindery-fastsweep-")
    try:
        java_file = Path(workdir) / "FastSweep.java"
        java_file.write_text(_FASTSWEEP_JAVA)
        cmd = [
            "java",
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
            text=True,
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


def find_epubveri() -> str | None:
    """Probe an optional installed executable before starting the sweep."""
    configured = os.environ.get("EPUBVERI_BIN")
    binary = shutil.which(configured or "epubveri")
    if binary is None and configured and Path(configured).exists():
        binary = str(Path(configured).absolute())
    if binary is None:
        return None
    try:
        probe = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise FastSweepError("epubveri --version could not run") from exc
    if probe.returncode != 0 or not re.fullmatch(
        r"epubveri\s+\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.+-]+)?", probe.stdout.strip()
    ):
        raise FastSweepError(
            "epubveri --version failed or returned an unrecognized version"
        )
    return binary


def _epubveri_book(binary: str, path: str) -> EpubveriBook:
    try:
        result = subprocess.run(
            [binary, "-i", path, "--format", "ids"],
            capture_output=True,
            text=True,
            timeout=300,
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
    paths = sorted({os.path.realpath(path) for path in paths})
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
        return ["fatals,errors,warnings,path"] + [
            f"{f},{e},{w},{path}" for path, ((f, e, w), _) in sorted(checker.items())
        ]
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
        for code in set(codes.split(",")):
            books[code] += 1
        occurrences.update(c for c in codes.split(",") if c)
    return {"occurrences": occurrences, "books": books}
