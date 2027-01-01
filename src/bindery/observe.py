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
ships one validation runner for observe and fast-sweep.
Counting matches the subprocess oracle by construction,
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

from . import __version__
from ._config import configured_oracle
from ._oracle_launcher import (
    JAVA_PARALLEL_REPORT,
    JAVA_REPORT_FIELDS,
    OracleSetupError,
    classpath,
    find_epubcheck_jar,
    probe_epubveri,
)
from ._reports import destination_problem, report_collision, write_json
from .library import iter_epubs
from .validate import OracleTimeout, epubcheck_available, run_epubveri_report

SCHEMA = "bindery-observe-v2"
SCHEMA_V1 = "bindery-observe-v1"

# The per-book output line: counts, then the error-code profile, then the
# canonical path. The sentinel counts (-1,-1,-1) mark a book the JVM could
# not read. The sentinel keeps the book visible in the census artifact.
# fast-sweep reports the count of missing rows separately.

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
import com.adobe.epubcheck.api.EpubCheck;
import com.adobe.epubcheck.reporting.CheckingReport;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

public class ObserveSweep {

"""
    + JAVA_REPORT_FIELDS
    + JAVA_PARALLEL_REPORT
    + """

    // Keep message counts separate from their summed occurrences in schema v2.
    static String codesToken(JsonNode messages) {
        Map<String, int[]> counts = new LinkedHashMap<>();
        for (JsonNode message : messages) {
            String id = messageID(message);
            if (id.isEmpty()) continue;
            int[] count = counts.computeIfAbsent(id, key -> new int[2]);
            count[0]++;
            count[1] += messageOccurrences(message);
        }
        StringBuilder result = new StringBuilder();
        for (Map.Entry<String, int[]> entry : counts.entrySet()) {
            if (result.length() > 0) result.append(',');
            result.append(entry.getKey()).append(':').append(entry.getValue()[0])
                  .append(':').append(entry.getValue()[1]);
        }
        return result.toString();
    }

    public static void main(String[] args) throws Exception {
        List<String> paths = readPaths();
        paths.parallelStream().forEach(path -> {
            File epub = new File(path);
            String line;
            if (!epub.exists()) {
                line = "-1,-1,-1 |||  ||| " + epub.getAbsolutePath();
            } else {
                try {
                    JsonNode reportJson = validateBook(epub, true);
                    JsonNode checker = reportJson.path("checker");
                    int f = countField(checker, "nFatal");
                    int e = countField(checker, "nError");
                    int w = countField(checker, "nWarning");
                    if (f < 0 || e < 0 || w < 0) {
                        line = "-1,-1,-1 |||  ||| " + epub.getAbsolutePath();
                    } else {
                        line = f + "," + e + "," + w + " ||| "
                                + codesToken(reportJson.path("messages")) + " ||| "
                                + epub.getAbsolutePath();
                    }
                } catch (Exception ex) {
                    line = "-1,-1,-1 |||  ||| " + epub.getAbsolutePath();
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


@dataclass(frozen=True)
class CensusRecord:
    path: str
    fatals: int
    errors: int
    warnings: int
    codes: tuple[str, ...]
    unreadable: bool
    # (code, occurrences) pairs from a v2 line. Older lines omit occurrences.
    code_occurrences: tuple[tuple[str, int], ...] = ()


def _find_epubcheck_jar() -> Path | None:
    try:
        return find_epubcheck_jar()
    except (OracleSetupError, OSError, UnicodeError):
        return None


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
    try:
        f, e, w = (int(x) for x in counts.split(","))
    except ValueError:
        return None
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
        cp = os.pathsep.join((".", classpath(jar)))
        # stderr goes to a temp file (a PIPE would deadlock on a chatty JVM)
        # so a harness failure can carry the JVM's own diagnostic tail.
        with tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace", suffix=".stderr"
        ) as errf:
            proc = subprocess.Popen(
                ["java", "-Dfile.encoding=UTF-8", "-cp", cp, str(java_file)],
                cwd=td,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errf,
                encoding="utf-8",
                errors="replace",
            )
            assert proc.stdin is not None and proc.stdout is not None
            timed_out: list[bool] = []

            def _kill_on_budget() -> None:
                timed_out.append(True)
                proc.kill()

            watchdog = threading.Timer(timeout_s, _kill_on_budget)
            watchdog.daemon = True
            watchdog.start()
            pipe_closed = False
            try:
                with proc.stdin:
                    proc.stdin.write("\n".join(paths) + "\n")
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    rec = parse_census_line(line)
                    if rec is not None:
                        records.append(rec)
            except BrokenPipeError:
                pipe_closed = True
            except BaseException:
                # Ctrl-C, or a failure here: nothing will read the rest, so
                # do not wait for the JVM to finish the library.
                proc.kill()
                raise
            finally:
                watchdog.cancel()
                proc.stdout.close()
                try:
                    proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if proc.returncode != 0 or pipe_closed or timed_out:
                errf.seek(0)
                tail = [ln.strip() for ln in errf if ln.strip()]
                detail = tail[-1] if tail else "no diagnostic output"
                if timed_out:
                    raise CensusHarnessError(
                        f"the census harness exceeded its {timeout_s}s budget "
                        f"(last diagnostic: {detail})"
                    )
                if pipe_closed:
                    raise CensusHarnessError(
                        f"the census harness closed stdin early (last diagnostic: {detail})"
                    )
                raise CensusHarnessError(
                    f"the census harness exited {proc.returncode} mid-run ({detail})"
                )
    answered = {r.path for r in records}
    for path in map(Path, paths):
        absolute = str(path.absolute())
        if absolute not in answered:
            records.append(CensusRecord(absolute, 0, 0, 0, (), True))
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


def _baseline_field_problem(artifact: dict) -> str | None:
    """The first consumed-field defect in an --against artifact, or None.

    build_trend and build_comparison index `library`, `severity.error_mass`,
    and `codes.books` directly (plus `books` rows and `tool` on the
    cross-engine path), so a truncated or hand-edited baseline must be
    refused here rather than raised from the middle of the run (issue #219).
    """
    for key in ("library", "severity", "codes"):
        if not isinstance(artifact.get(key), dict):
            return f"{key} is missing or not an object"
    for key in ("epubs_total", "clean", "with_findings", "unreadable"):
        if not isinstance(artifact["library"].get(key), int):
            return f"library.{key} is missing or not an integer"
    if not isinstance(artifact["severity"].get("error_mass"), (int, float)):
        return "severity.error_mass is missing or not a number"
    if not isinstance(artifact["codes"].get("books"), dict):
        return "codes.books is missing or not an object"
    if "tool" in artifact and not isinstance(artifact["tool"], dict):
        return "tool is not an object"
    books = artifact.get("books")
    if books is not None:
        if not isinstance(books, list):
            return "books is not a list"
        for row in books:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("path"), str)
                or "unreadable" not in row
                or "codes" not in row
            ):
                return "a books row is missing path, unreadable, or codes"
    return None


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
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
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
    out = out.resolve()
    if out.is_relative_to(root):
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
    workers = getattr(args, "workers", 1)
    limit = args.limit
    for option, value in (("--limit", limit), ("--workers", workers)):
        if value is not None and value < 1:
            print(f"error: {option} must be at least 1", file=sys.stderr)
            return 1
    paths = [str(path) for path in iter_epubs(root)]
    if not paths:
        print(f"error: no .epub files under {root}", file=sys.stderr)
        return 1
    if limit is not None:
        paths = paths[:limit]

    oracle = getattr(args, "oracle", None) or configured_oracle()
    workers = workers or 1
    binary = version = None
    if oracle == "epubveri":
        try:
            install = probe_epubveri()
        except OracleSetupError as exc:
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
    elif not getattr(args, "no_preview", False) and not epubcheck_available():
        # EPUBCHECK_JAR alone runs the census, but the preview needs the command.
        print(
            "error: epubcheck not found; the repair preview needs it. "
            "Install it or pass --no-preview.",
            file=sys.stderr,
        )
        return 1

    try:
        output = _resolve_output_path(root, args.output)
    except (ValueError, OSError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if problem := destination_problem(output):
        print(f"error: cannot write --output {output}: {problem}", file=sys.stderr)
        return 1

    previous = None
    if args.against:
        try:
            previous = json.loads(
                Path(args.against).expanduser().read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as e:
            # ValueError covers both JSONDecodeError and the UTF-8
            # UnicodeDecodeError an unencoded read raised mid-run (issue #219).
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
        # Issue #193: the census reads the baseline at the start and would
        # replace it wholesale with the new artifact at the end.
        hit = report_collision(output, (Path(args.against),))
        if hit is not None:
            print(
                f"error: refusing --output {output}: it would overwrite "
                f"the --against baseline {hit}",
                file=sys.stderr,
            )
            return 1
        problem = _baseline_field_problem(previous)
        if problem is not None:
            print(
                f"error: --against artifact {args.against} is damaged: {problem}",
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
                "sum of locations and additionalLocations, at least one per message"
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
        payload, rc = _preview_payload(root, workers, limit, oracle=oracle)
        if rc not in (0, 2):
            print("error: the repair preview could not run", file=sys.stderr)
            return rc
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

    try:
        write_json(output, artifact)
    except OSError as e:
        print(f"error: could not write {output}: {e}", file=sys.stderr)
        return 1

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
