"""The read-only whole-library census: one versioned .observe artifact per run.

`bindery observe` validates every EPUB under a tree with the selected oracle,
collects severity counts and finding codes, tabulates the census (severity
histogram, dominant error-code classes, worst offenders), optionally composes
the gated repair preview (what `bindery library --apply` would write: a
dry-run over the default flag set), and writes one self-describing artifact
for trend diffing with `--against`. Strictly read-only: the only file it
writes is the artifact itself, and the writer refuses to land it inside the
scanned root (the keep-root-clean ruling; Calibre scans the library root and
stray files there are a session regression).

The census harness embeds its Java like validate.py's FastDaemon does (JEP
330 single-file launcher, no javac, compiled in memory at start): the wheel
ships the package, not scripts/, and scripts/fast_sweep.py is a benchmarking
tool outside the repair contract. Counting matches the subprocess oracle by construction,
never by imitation: the live report getters count message occurrences while
the JSON document generate() serializes (what epubcheck --json emits and what
the gate is calibrated on) counts aggregated messages, so the harness scans
that same document, exactly as FastSweep and FastDaemon do.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path

from . import __version__, fastsweep
from ._config import configured_oracle
from ._oracle_launcher import JAVA_COUNT_FIELD, jar_from_launcher
from ._reports import write_json
from .validate import OracleTimeout, run_epubveri_report

SCHEMA = "bindery-observe-v2"
SCHEMA_V1 = "bindery-observe-v1"

# The per-book output line: counts, then the error-code profile, then the
# canonical path. The sentinel counts (-1,-1,-1) mark a book the JVM could
# not read: a census must never lose a book the way the scripts/ audit and
# extract modes' silence would (their omission is why fast_sweep.py prints a
# missing-rows warning; the observe harness closes that gap instead).
OBSERVE_SENTINEL = "-1,-1,-1"

_OBSERVE_JAVA = (
    """\
import java.io.File;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Scanner;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import com.adobe.epubcheck.api.EpubCheck;
import com.adobe.epubcheck.reporting.CheckingReport;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

public class ObserveSweep {
    private static final Pattern CODE = Pattern.compile("([A-Z]{3}-\\\\d{3})");

"""
    + JAVA_COUNT_FIELD
    + """

    // Schema v2 (issue #13): the code token carries both scales, per code as
    // CODE:messages:occurrences — messages = aggregated JSON entries (one per
    // distinct defect text; the scale the repair gate measures), occurrences
    // = summed locations arrays (the per-site scale the epubcheck text
    // summary reports). Primary path parses the generated document with
    // Jackson (already on the epubcheck classpath); the legacy whole-document
    // regex scan stays as the fallback, emitting bare codes whose
    // occurrences are unknown.
    static String codesToken(String json) {
        try {
            JsonNode msgs = new ObjectMapper().readTree(json).path("messages");
            if (msgs.isArray()) {
                Map<String, int[]> agg = new LinkedHashMap<>();
                for (JsonNode m : msgs) {
                    String id = m.path("ID").asText("");
                    if (!id.matches("[A-Z]{3}-\\\\d{3}")) continue;
                    int[] c = agg.computeIfAbsent(id, k -> new int[2]);
                    c[0]++;
                    JsonNode locs = m.get("locations");
                    c[1] += locs == null ? 0 : locs.size();
                }
                StringBuilder sb = new StringBuilder();
                for (Map.Entry<String, int[]> e : agg.entrySet()) {
                    if (sb.length() > 0) sb.append(',');
                    sb.append(e.getKey()).append(':').append(e.getValue()[0])
                      .append(':').append(e.getValue()[1]);
                }
                return sb.toString();
            }
        } catch (Exception unparsable) {
            // fall through to the regex scan
        }
        StringBuilder sb = new StringBuilder();
        Matcher m = CODE.matcher(json);
        while (m.find()) {
            if (sb.length() > 0) sb.append(',');
            sb.append(m.group(1));
        }
        return sb.toString();
    }

    public static void main(String[] args) throws Exception {
        List<String> paths = new ArrayList<>();
        try (Scanner scanner = new Scanner(System.in)) {
            while (scanner.hasNextLine()) {
                String p = scanner.nextLine().trim();
                if (!p.isEmpty()) paths.add(p);
            }
        }
        paths.parallelStream().forEach(path -> {
            File epub = new File(path);
            String line;
            if (!epub.exists()) {
                line = "-1,-1,-1 ||| ||| " + epub.getAbsolutePath();
            } else {
                try {
                    StringWriter sw = new StringWriter();
                    CheckingReport report = new CheckingReport(new PrintWriter(sw),
                            epub.getName());
                    report.initialize();
                    // epubcheck 5.4.0 caps serialized message entries at 25 per
                    // ID-and-text combination by default (--maxOfEachMessage).
                    // The census counts entries and summed locations, so the
                    // cap would silently shrink repetitive-code books and
                    // poison --against trend diffs against 5.3.0-era
                    // artifacts (which had no cap). Pin the uncapped scale --
                    // via REFLECTION, deliberately: the harness compiles
                    // against the resolved jar's classpath, and a direct call
                    // to the 5.4-only setter fails compilation outright on a
                    // pre-5.4 classpath, killing the whole census JVM (every
                    // book died as "unreadable"; live-replicated against the
                    // 5.3.0 jar). Reflection compiles everywhere and resolves
                    // at run time: found on 5.4+, NoSuchMethodException (a
                    // no-op) on older oracles, which are uncapped by nature.
                    try {
                        report.getClass()
                              .getMethod("setMaxOfEachMessage", int.class)
                              .invoke(report, Integer.MAX_VALUE);
                    } catch (Throwable t) {
                        // pre-5.4 oracle: uncapped by nature
                    }
                    new EpubCheck(epub, report).doValidate();
                    report.generate();
                    String json = sw.toString();
                    int f = field(json, "nFatal");
                    int e = field(json, "nError");
                    int w = field(json, "nWarning");
                    if (f < 0 || e < 0 || w < 0) {
                        line = "-1,-1,-1 ||| ||| " + epub.getCanonicalPath();
                    } else {
                        line = f + "," + e + "," + w + " ||| "
                                + codesToken(json) + " ||| "
                                + epub.getCanonicalPath();
                    }
                } catch (Exception ex) {
                    line = "-1,-1,-1 ||| ||| " + epub.getAbsolutePath();
                }
            }
            synchronized (System.out) {
                System.out.println(line);
            }
        });
    }
}
"""
)

# Same shape fast_sweep.py uses: the epubcheck launcher is a shell script
# whose java line names the real jar.


@dataclass(frozen=True)
class CensusRecord:
    path: str
    fatals: int
    errors: int
    warnings: int
    codes: tuple[str, ...]
    unreadable: bool
    # (code, occurrences) pairs from the v2 harness line; empty when the
    # harness fell back to the legacy regex scan (occurrences unknown).
    code_occurrences: tuple[tuple[str, int], ...] = ()


def _find_epubcheck_jar() -> Path | None:
    if env := os.environ.get("EPUBCHECK_JAR"):
        jar = Path(env).expanduser()
        return jar if jar.is_file() else None
    launcher = shutil.which("epubcheck")
    if not launcher:
        return None
    jar_path = jar_from_launcher(Path(launcher).read_text())
    if jar_path is None:
        return None
    jar = Path(jar_path).expanduser()
    return jar if jar.is_file() else None


def parse_census_line(line: str) -> CensusRecord | None:
    """One harness output line into a record, or None on a shape it cannot own.

    `f,e,w ||| CODE:messages:occurrences,... ||| path` (schema v2); the
    sentinel counts mark unreadable. Bare `CODE` tokens (the v1 harness
    shape) count one aggregated message each with unknown occurrences.
    maxsplit keeps a path that itself contains the separator intact (the
    scripts/ harness carries the same assumption; here the cost of being
    wrong is a None the caller reports, not a lost book).
    """
    parts = line.split(" ||| ", 2)
    if len(parts) != 3:
        return None
    counts, codes_text, path = parts
    f, e, w = (int(x) for x in counts.split(","))
    unreadable = (f, e, w) == (-1, -1, -1)
    codes: list[str] = []
    occs: list[tuple[str, int]] = []
    for token in codes_text.split(","):
        if not token:
            continue
        code, sep, rest = token.partition(":")
        if not sep:
            codes.append(code)
            continue
        msg_text, sep2, occ_text = rest.partition(":")
        try:
            n = int(msg_text)
        except ValueError:
            continue  # a malformed token must not lose the book
        codes.extend([code] * n)
        if sep2:
            try:
                occs.append((code, int(occ_text)))
            except ValueError:
                pass
    return CensusRecord(
        path=path,
        fatals=max(f, 0),
        errors=max(e, 0),
        warnings=max(w, 0),
        codes=tuple(codes),
        code_occurrences=tuple(occs),
        unreadable=unreadable,
    )


class CensusHarnessError(RuntimeError):
    """The validator failed to produce a complete census."""


def run_census(paths: list[str], timeout_s: int = 3600) -> list[CensusRecord]:
    """One warm JVM, one validation per book, counts and codes in one pass.

    The JVM writes its harness to a tempdir and compiles it in memory (JEP
    330, the FastDaemon shape), so there is no javac step and no javac/java
    version skew. Every input path must come back as a line: a book the JVM
    cannot read arrives as the sentinel record, and a book that produced no
    line at all is reported after the fact rather than dropped. A JVM that
    exits nonzero raises CensusHarnessError instead of backfilling: the
    missing answers would read as a whole library of unreadable books
    (issue #53). `timeout_s` bounds the whole census, streaming included, so
    a hung JVM cannot outwait it.
    """
    jar = _find_epubcheck_jar()
    if jar is None:
        raise RuntimeError("cannot locate the epubcheck jar")
    records: list[CensusRecord] = []
    with tempfile.TemporaryDirectory(prefix="bindery-observe-") as td:
        java_file = Path(td) / "ObserveSweep.java"
        java_file.write_text(_OBSERVE_JAVA)
        cp = f".:{jar}:{jar.parent / 'lib' / '*'}"
        # stderr goes to a temp file (a PIPE would deadlock on a chatty JVM)
        # so a harness failure can carry the JVM's own diagnostic tail.
        with tempfile.TemporaryFile(mode="w+", suffix=".stderr") as errf:
            proc = subprocess.Popen(
                ["java", "-cp", cp, str(java_file)],
                cwd=td,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errf,
                text=True,
            )
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write("\n".join(paths) + "\n")
            proc.stdin.close()
            timed_out: list[bool] = []

            def _kill_on_budget() -> None:
                timed_out.append(True)
                proc.kill()

            watchdog = threading.Timer(timeout_s, _kill_on_budget)
            watchdog.daemon = True
            watchdog.start()
            try:
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    rec = parse_census_line(line)
                    if rec is not None:
                        records.append(rec)
            finally:
                watchdog.cancel()
                proc.stdout.close()
                try:
                    proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if proc.returncode != 0:
                errf.seek(0)
                tail = [ln.strip() for ln in errf if ln.strip()]
                detail = tail[-1] if tail else "no diagnostic output"
                if timed_out:
                    raise CensusHarnessError(
                        f"the census harness exceeded its {timeout_s}s budget "
                        f"(last diagnostic: {detail})"
                    )
                raise CensusHarnessError(
                    f"the census harness exited {proc.returncode} mid-run ({detail})"
                )
    answered = {r.path for r in records}
    missing = [
        p for p in paths if p not in answered and str(Path(p).resolve()) not in answered
    ]
    for p in missing:
        records.append(
            CensusRecord(
                path=str(Path(p).resolve()),
                fatals=0,
                errors=0,
                warnings=0,
                codes=(),
                unreadable=True,
            )
        )
    return records


def _epubveri_record(path: str, binary: str) -> CensusRecord:
    try:
        report = run_epubveri_report(Path(path), binary=binary)
    except OracleTimeout as exc:
        raise CensusHarnessError(str(exc)) from exc
    if report is None:
        raise CensusHarnessError(
            f"epubveri did not return a completed report for {path}"
        )
    counts, entry = report
    items = entry.get("items")
    if not isinstance(items, list):
        raise CensusHarnessError(f"epubveri returned invalid findings for {path}")
    codes: list[str] = []
    severities: Counter[str] = Counter()
    for item in items:
        if (
            not isinstance(item, dict)
            or item.get("type") != "finding"
            or not isinstance(code := item.get("code"), str)
            or not code
            or (severity := item.get("severity"))
            not in ("fatal", "error", "warning", "info", "usage")
        ):
            raise CensusHarnessError(f"epubveri returned invalid findings for {path}")
        codes.append(code)
        severities[severity] += 1
    if (severities["fatal"], severities["error"], severities["warning"]) != (
        counts.fatals,
        counts.errors,
        counts.warnings,
    ):
        raise CensusHarnessError(
            f"epubveri findings disagree with the summary for {path}"
        )
    return CensusRecord(
        path,
        counts.fatals,
        counts.errors,
        counts.warnings,
        tuple(codes),
        False,
        tuple(Counter(codes).items()),
    )


def run_epubveri_census(
    paths: list[str], binary: str, workers: int
) -> list[CensusRecord]:
    if workers <= 1:
        return [_epubveri_record(path, binary) for path in paths]
    records = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for batch in batched(paths, workers):
            records.extend(
                executor.map(lambda path: _epubveri_record(path, binary), batch)
            )
    return records


def _severity_bucket(errors: int) -> str:
    """The error-count bucket for the severity histogram."""
    if errors <= 2:
        return str(errors)
    if errors <= 5:
        return "3-5"
    if errors <= 20:
        return "6-20"
    if errors <= 100:
        return "21-100"
    return ">100"


def tabulate(records: list[CensusRecord], root: Path) -> dict:
    """The census aggregates: totals, severity histogram, code profile,
    worst offenders. Paths are reported relative to the root so an artifact
    stays portable across a library move."""
    total = len(records)
    unreadable = [r for r in records if r.unreadable]
    clean = [
        r
        for r in records
        if not r.unreadable and not (r.fatals or r.errors or r.warnings)
    ]
    with_findings = [
        r for r in records if not r.unreadable and (r.fatals or r.errors or r.warnings)
    ]

    severity: dict[str, int] = {
        "fatal_books": sum(1 for r in with_findings if r.fatals > 0),
        "warnings_only": sum(
            1 for r in with_findings if r.fatals == 0 and r.errors == 0
        ),
        "unreadable": len(unreadable),
        "error_mass": sum(r.errors for r in records),
    }
    buckets: Counter[str] = Counter()
    for r in with_findings:
        if r.errors > 0:
            buckets[_severity_bucket(r.errors)] += 1
    severity["error_books_by_count"] = dict(
        sorted(
            buckets.items(),
            key=lambda kv: (len(kv[0]) > 3, kv[0]),  # numeric 0-2 first, then text
        )
    )

    messages: Counter[str] = Counter()
    occurrences: Counter[str] = Counter()
    books: Counter[str] = Counter()
    for r in records:
        for c in set(r.codes):
            books[c] += 1
        messages.update(r.codes)
        for code, n in r.code_occurrences:
            occurrences[code] += n
    # Schema v2 (issue #13): `messages` is the aggregated-entries scale the
    # gate measures (one entry per distinct defect text); `occurrences` is
    # the true per-site scale (summed locations), present only where the
    # harness parsed the document rather than falling back to the regex scan.
    codes = {
        "messages": dict(messages.most_common()),
        "occurrences": dict(occurrences.most_common()),
        "books": {code: books[code] for code, _ in messages.most_common()},
    }

    worst = [
        {
            "path": os.path.relpath(r.path, root),
            "fatals": r.fatals,
            "errors": r.errors,
            "warnings": r.warnings,
            "codes": sorted(set(r.codes)),
        }
        for r in sorted(
            with_findings,
            key=lambda r: (r.errors + r.fatals, r.path),
            reverse=True,
        )[:25]
    ]

    return {
        "library": {
            "epubs_total": total,
            "clean": len(clean),
            "with_findings": len(with_findings),
            "unreadable": len(unreadable),
        },
        "severity": severity,
        "codes": codes,
        "worst": worst,
    }


def build_trend(previous: dict, current: dict) -> dict:
    """The delta block for --against: library totals, then per-code changes.

    Both sides must carry the same schema (the caller checks): a trend block
    across schema versions would compare vocabularies that no longer agree.
    """
    plib, clib = previous["library"], current["library"]
    delta: dict = {
        "against": {
            "generated": previous.get("generated"),
            "root": previous.get("root"),
        },
        "epubs_total_delta": clib["epubs_total"] - plib["epubs_total"],
        "clean_delta": clib["clean"] - plib["clean"],
        "with_findings_delta": clib["with_findings"] - plib["with_findings"],
        "unreadable_delta": clib["unreadable"] - plib["unreadable"],
        "error_mass_delta": (
            current["severity"]["error_mass"] - previous["severity"]["error_mass"]
        ),
    }
    pbooks = previous["codes"]["books"]
    cbooks = current["codes"]["books"]
    changes: dict[str, dict] = {}
    for code in sorted(set(pbooks) | set(cbooks)):
        before, after = pbooks.get(code, 0), cbooks.get(code, 0)
        if before == after:
            continue
        changes[code] = {"books_before": before, "books_after": after}
    delta["code_changes"] = changes
    delta["new_codes"] = sorted(c for c, v in changes.items() if v["books_before"] == 0)
    delta["resolved_codes"] = sorted(
        c for c, v in changes.items() if v["books_after"] == 0
    )
    return delta


def build_comparison(previous: dict, current: dict) -> dict:
    """Compare finding IDs on matched books and preserve each counting scale."""
    comparison: dict = {}
    for label, artifact in (("previous", previous), ("current", current)):
        oracle = artifact.get("oracle", "epubcheck")
        comparison[label] = {
            "oracle": oracle,
            "version": artifact.get("tool", {}).get(oracle),
            "library": artifact["library"],
            "error_mass": artifact["severity"]["error_mass"],
            "counting": artifact.get("counting"),
            "codes_by_book": artifact["codes"]["books"],
        }

    # v1 has aggregate counts but no book rows.
    old_rows, new_rows = previous.get("books"), current.get("books")
    if old_rows is None or new_rows is None:
        comparison["books"] = None
        return comparison

    old = {book["path"]: book for book in old_rows}
    new = {book["path"]: book for book in new_rows}
    matched = sorted(old.keys() & new.keys())
    unavailable = []
    differences = []
    for path in matched:
        before, after = old[path], new[path]
        if before["unreadable"] or after["unreadable"]:
            unavailable.append(path)
            continue
        prior_codes, current_codes = set(before["codes"]), set(after["codes"])
        if prior_codes != current_codes:
            differences.append(
                {
                    "path": path,
                    "previous_only": sorted(prior_codes - current_codes),
                    "current_only": sorted(current_codes - prior_codes),
                }
            )
    comparison["books"] = {
        "compared": len(matched) - len(unavailable),
        "unavailable": unavailable,
        "only_previous": sorted(old.keys() - new.keys()),
        "only_current": sorted(new.keys() - old.keys()),
        "differences": differences,
    }
    return comparison


def _epubcheck_version() -> str | None:
    jar = _find_epubcheck_jar()
    if jar is None:
        return None
    try:
        out = subprocess.run(
            ["java", "-jar", str(jar), "--version"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (out.stdout + out.stderr).strip().splitlines()
    return text[0].strip() if out.returncode == 0 and text else None


def _preview_payload(
    root: Path, workers: int, limit: int | None = None, *, oracle: str = "epubcheck"
) -> tuple[dict, int]:
    """The gated repair preview: the shipped library runner, dry-run, default
    flag set, in-process (the run phase1 pattern). No --apply, no backup, no
    --install-to-calibre: the preview measures, it never writes. A census
    `--limit` samples the preview the same way (issue #53)."""
    from .cli import _repair_sweep

    argv = [
        "library",
        str(root),
        "--sweep",
        "--quiet",
        f"--workers={workers}",
        "--oracle",
        oracle,
    ]
    if limit:
        argv.append(f"--limit={limit}")
    return _repair_sweep(argv)


def _resolve_output_path(root: Path, output: str | None) -> Path:
    """The artifact destination: explicit --output, or a timestamped default
    in the current directory. The keep-root-clean guard refuses to land the
    artifact inside the scanned root: Calibre scans that root, and a stray
    file there is exactly the litter the library rules exist to prevent."""
    if output:
        out = Path(output).expanduser()
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        out = Path.cwd() / f"observe-{stamp}.observe"
    out = Path(os.path.abspath(out))
    if os.path.commonpath([str(out), str(root)]) == str(root) and str(out) != str(root):
        raise ValueError(
            f"refusing to write the .observe artifact inside the scanned "
            f"root ({root}); pass --output pointing outside it"
        )
    return out


def run_observe(args) -> int:
    root = Path(args.path).expanduser().resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 1
    paths = sorted(
        str(p)
        for p in root.rglob("*.epub", case_sensitive=False)
        if p.is_file() and ".caltrash" not in p.parts
    )
    if not paths:
        print(f"error: no .epub files under {root}", file=sys.stderr)
        return 1
    if args.limit:
        paths = paths[: args.limit]

    oracle = getattr(args, "oracle", None) or configured_oracle()
    workers = getattr(args, "workers", 1) or 1
    binary = version = None
    if oracle == "epubveri":
        try:
            install = fastsweep.probe_epubveri()
        except fastsweep.FastSweepError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if install is None:
            print(
                "error: epubveri is selected but unavailable; install it or pass "
                "--oracle epubcheck",
                file=sys.stderr,
            )
            return 1
        binary, version = install
    elif shutil.which("java") is None:
        print("error: java not found (the census harness needs a JVM)", file=sys.stderr)
        return 1

    try:
        output = _resolve_output_path(root, args.output)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    previous = None
    if args.against:
        try:
            previous = json.loads(Path(args.against).expanduser().read_text())
        except (OSError, json.JSONDecodeError) as e:
            print(
                f"error: cannot read --against artifact {args.against}: {e}",
                file=sys.stderr,
            )
            return 1
        if not isinstance(previous, dict) or previous.get("schema") not in (
            SCHEMA,
            SCHEMA_V1,
        ):
            print(
                f"error: --against artifact {args.against} is not a "
                f"{SCHEMA} (or {SCHEMA_V1}) document",
                file=sys.stderr,
            )
            return 1

    started = time.monotonic()
    print(
        f"[observe] {oracle} census: {len(paths)} book(s) under {root}", file=sys.stderr
    )
    try:
        records = (
            run_epubveri_census(paths, binary, workers) if binary else run_census(paths)
        )
    except CensusHarnessError as e:
        # The harness-failure exit contract: the census is refused rather
        # than written as an all-unreadable artifact (issue #53).
        print(f"error: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    census_s = time.monotonic() - started
    answered = len(records)
    if answered < len(paths):
        # The harness answers for every input path; anything short is a
        # harness failure and the artifact would understate the library.
        print(
            f"error: the census harness returned {answered} line(s) for "
            f"{len(paths)} book(s); refusing to write a partial census",
            file=sys.stderr,
        )
        return 2

    tab = tabulate(records, root)
    if oracle == "epubveri":
        counting = {
            "messages": "epubveri JSON finding items: one per reported finding",
            "occurrences": "one occurrence per epubveri finding item",
        }
    else:
        version = _epubcheck_version()
        counting = {
            "messages": (
                "aggregated epubcheck JSON message entries: one per distinct "
                "defect text; the scale the repair gate measures"
            ),
            "occurrences": (
                "summed per-message locations arrays: every site the "
                "epubcheck text summary counts; absent where the census "
                "harness fell back to the legacy code scan"
            ),
        }
    artifact: dict = {
        "schema": SCHEMA,
        "generated": datetime.now(UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "oracle": oracle,
        "tool": {"bindery": __version__, oracle: version},
        "counting": counting,
        "root": str(root),
        "census_seconds": round(census_s, 1),
        **tab,
        # The per-book census rows: the artifact answers later questions
        # without re-validating, so every book lands here, clean or not.
        "books": [
            {
                "path": os.path.relpath(r.path, root),
                "fatals": r.fatals,
                "errors": r.errors,
                "warnings": r.warnings,
                "codes": list(r.codes),
                "unreadable": r.unreadable,
            }
            for r in records
        ],
    }

    if not getattr(args, "no_preview", False):
        print(
            "[observe] repair preview: dry-run sweep over the default flag set",
            file=sys.stderr,
        )
        payload, _rc = _preview_payload(
            root, workers, getattr(args, "limit", None), oracle=oracle
        )
        artifact["preview"] = {
            "mode": payload.get("mode"),
            "candidates": payload.get("candidates"),
            "summary": payload.get("summary"),
            "books": [
                {
                    "path": os.path.relpath(b["path"], root),
                    "status": b["status"],
                    "before": b.get("before"),
                    "after": b.get("after"),
                    "fixes": b.get("fixes"),
                }
                for b in payload.get("books", [])
            ],
        }

    if previous is not None:
        if previous.get("oracle", "epubcheck") == oracle:
            artifact["trend"] = build_trend(previous, artifact)
        else:
            artifact["comparison"] = build_comparison(previous, artifact)

    write_json(output, artifact)

    lib = artifact["library"]
    print(
        f"\nbooks: {lib['epubs_total']}  clean: {lib['clean']}  "
        f"with findings: {lib['with_findings']}  unreadable: {lib['unreadable']}"
    )
    top = list(artifact["codes"]["messages"].items())[:10]
    if top:
        occ = artifact["codes"]["occurrences"]
        print("top error codes:")
        for code, n in top:
            o = occ.get(code)
            scale = f" / {o} occurrence(s)" if o else ""
            print(
                f"  {code}: {n} message(s){scale} in "
                f"{artifact['codes']['books'][code]} book(s)"
            )
    if comparison := artifact.get("comparison"):
        before, after = comparison["previous"], comparison["current"]
        print(
            f"validator comparison: {before['oracle']} ({before['error_mass']} errors) / "
            f"{after['oracle']} ({after['error_mass']} errors)"
        )
        if books := comparison["books"]:
            print(
                f"  finding IDs differ on {len(books['differences'])} of {books['compared']} compared books"
            )
    print(f"artifact: {output}")
    return 0
