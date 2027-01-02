"""epubcheck wrapper and the two acceptance bars.

epubcheck is the external oracle. The `gate` demands measured improvement
(fewer fatals, or fewer errors on a clean book) and `no_worse` accepts the
lossy strips (including stub-document strips), the cover wiring repairs, and
the space-entry renames when nothing regressed. There is no degrade
path: if epubcheck is not installed, callers refuse (exit 1, "epubcheck not
found") unless the user explicitly passes --no-validate, which skips the gate
and trusts the RepairReport alone.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from ._checks import CheckResult as CheckResult
from ._checks import counts_from_json as _counts_from_json
from ._checks import (
    epubveri_summary_counts,
    first_epubveri_finding,
    first_error,
    first_finding,
)
from ._checks import no_worse as no_worse
from ._oracle_launcher import JAVA_REPORT_FIELDS, classpath, find_epubcheck_jar
from ._repair_options import DELIMITER_COUNTER, NO_WORSE_COUNTERS

if TYPE_CHECKING:
    from .epub import SpineResolution

_SUMMARY_RE = re.compile(
    r"Messages:\s*(\d+)\s+fatals?\s*/\s*(\d+)\s+errors?\s*/\s*(\d+)\s+warnings?"
)


class OracleTimeout(RuntimeError):
    """Every oracle attempt timed out (issue #15).

    Raised only after the size-scaled budget and the one retry are spent,
    so a caller seeing it knows the book is slow, not broken: the summary
    says "epubcheck timeout" instead of burying the flake under
    "epubcheck failed" with crashes and unparsable output.
    """


def oracle_timeout_for(
    path: Path, base: int = 300, entry_count: int | None = None
) -> int:
    """The epubcheck budget for one book: the base, plus a minute per
    started 10 MB above 10 MB, plus a minute per started 500 archive
    entries above 1,000, capped at 30 minutes (issues #15, #24).

    `entry_count` supplies the archive's entry total for the entry term
    when the caller already holds it (#66): the gate runs the budget twice
    per book (before and after), and the old shape opened each archive
    once per call just to count names. None (the default) counts the
    archive as before, and a count of 0 (an unreadable archive) means no
    entry term, exactly as the failed open always did.

    The 2026-10-24 whole-library runs hit a 300s ceiling on the Summa
    Theologica (10.4 MB, 3,795-playOrder NCX): it timed out in one run and
    passed the identical gate in another, so the fixed budget misfiled a
    timing flake as a repair error. Bigger books simply get more time;
    the historical 300s base itself never changes.

    The size term alone still misfiled the Summa twice (issue #24). First
    the units: 10,440,245 bytes is 9.96 MiB, just under the binary 10 MiB
    threshold, so the book the docs call 10.4 MB computed the flat 300s
    base with no size chunk at all; the term now counts decimal MB,
    matching how book sizes are actually reported. Second the shape:
    measured at 384s on the source and 445s on the candidate, the book is
    entry-count-bound (3,831 archive entries, 3,808 spine documents), not
    bytes-bound. The entry term mirrors the size term's started-chunk
    shape at finer granularity: a minute per started 500 entries above
    the first 1,000 (an exact 500-multiple earns its chunk, like the
    size term's exact-10-MB multiples), so ordinary books keep their
    historical budget exactly. A path that does not open as a zip (the
    budget is computed before the book is judged) falls back to the size
    term alone.
    """
    try:
        size_mb = path.stat().st_size / 10**6
    except OSError:
        return base
    timeout = base
    if size_mb > 10:
        chunks = int((size_mb - 10) // 10) + 1
        timeout += 60 * chunks
    if entry_count is not None:
        entries = entry_count
    else:
        try:
            with zipfile.ZipFile(path) as zf:
                entries = len(zf.namelist())
        except (OSError, zipfile.BadZipFile):
            entries = 0
    if entries > 1000:
        entry_chunks = ((entries - 1000) // 500) + 1
        timeout += 60 * entry_chunks
    return min(timeout, 1800)


def epubcheck_available() -> bool:
    return shutil.which("epubcheck") is not None


class OracleFailure(RuntimeError):
    """The oracle answered without a completed, usable validation report."""


def _parse_epubveri_report(
    stdout: str, path: str, status: int
) -> tuple[CheckResult, dict] | None:
    """Read the convention 0.7 JSON report for exactly the requested EPUB."""
    if status not in (0, 1):
        return None
    verdict = "ok" if status == 0 else "problems"
    try:
        report = json.loads(stdout)
        if (report["tool"], report["convention"], report["status"]) != (
            "epubveri",
            "0.7",
            verdict,
        ):
            return None
        inputs = report["inputs"]
        if not isinstance(inputs, list) or len(inputs) != 1:
            return None
        entry = inputs[0]
        if (entry["path"], entry["status"]) != (path, verdict):
            return None
        counts = epubveri_summary_counts(entry["summary"])
        if counts is None or bool(counts[0] or counts[1]) != bool(status):
            return None
        return CheckResult(*counts), entry
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def run_epubveri_report(
    path: Path,
    *,
    binary: str,
    entry_count: int | None = None,
    report_failure: bool = False,
) -> tuple[CheckResult, dict] | None:
    """Validate through the external CLI, with the same per-book timeout budget."""
    path_str = str(path.absolute())
    timeout = oracle_timeout_for(path, entry_count=entry_count)
    for _attempt in range(2):
        try:
            result = subprocess.run(
                [binary, "-i", path_str, "--format", "json"],
                capture_output=True,
                encoding="utf-8",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            continue
        except (OSError, UnicodeError) as exc:
            if report_failure:
                raise OracleFailure(
                    f"epubveri could not return a report ({type(exc).__name__})"
                ) from exc
            return None
        report = _parse_epubveri_report(result.stdout, path_str, result.returncode)
        if report is None and report_failure:
            detail = (
                f"epubveri exit {result.returncode}"
                if result.returncode not in (0, 1)
                else "epubveri report did not match the expected schema"
            )
            raise OracleFailure(detail)
        return report
    raise OracleTimeout(f"epubveri timed out twice at {timeout}s on {path}")


def run_epubveri(
    path: Path,
    *,
    binary: str,
    entry_count: int | None = None,
    report_failure: bool = False,
    evidence: bool = False,
) -> CheckResult | None:
    report = run_epubveri_report(
        path, binary=binary, entry_count=entry_count, report_failure=report_failure
    )
    if report is None:
        return None
    counts, entry = report
    if evidence:
        return replace(counts, finding=first_epubveri_finding(entry.get("items")))
    return counts


def _english_locale_env() -> dict[str, str]:
    """The subprocess env with the JVM pinned to English (roadmap 5.2).

    epubcheck localizes its human-readable summary, which broke the regex
    fallback on non-English locales. Appended rather than assigned so a
    user's existing JAVA_TOOL_OPTIONS (heap flags etc.) survive.
    """
    env = dict(os.environ)
    opts = env.get("JAVA_TOOL_OPTIONS", "")
    env["JAVA_TOOL_OPTIONS"] = f"{opts} -Duser.language=en -Duser.country=US".strip()
    return env


_DAEMON_JAVA = (
    """
import java.io.File;
import java.io.StringWriter;
import java.io.PrintWriter;
import java.util.Scanner;
import com.adobe.epubcheck.api.EpubCheck;
import com.adobe.epubcheck.reporting.CheckingReport;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

public class FastDaemon {
    // Answers with the counts from the checker block of the JSON document
    // that CheckingReport.generate() itself serializes: the exact JSON the
    // epubcheck CLI's --json mode carries. Counting must match the
    // subprocess oracle by construction, never by imitation: the human
    // summary counts message occurrences while the JSON checker block
    // counts aggregated messages, and the gate is calibrated on the latter.
    // The trailing occurrence fields (#188) ride the same document: per-site
    // sums for display and triage only, never a gate input.
"""
    + JAVA_REPORT_FIELDS
    + """
    // Use the same bundled Jackson reader as ObserveSweep. A diagnostic
    // must never replace a good measurement or send the book's text.
    static String firstSample(JsonNode messages, boolean includeFatal) {
        try {
            for (var msg : messages) {
                String severity = msg.path("severity").asText("");
                if (includeFatal
                        ? (!"FATAL".equals(severity) && !"ERROR".equals(severity))
                        : !"ERROR".equals(severity)) {
                    continue;
                }
                String code = msg.path("ID").asText("");
                if (!code.matches("[A-Z]{3}-[0-9]{3}")) continue;
                var sample = REPORT_JSON.createObjectNode();
                sample.put("severity", severity).put("ID", code);
                for (var loc : msg.path("locations")) {
                    if (!loc.path("path").isTextual() || loc.path("path").asText().isEmpty()) continue;
                    var place = sample.putArray("locations").addObject();
                    place.set("path", loc.path("path"));
                    place.set("line", loc.get("line"));
                    break;
                }
                return sample.toString();
            }
        } catch (Exception ignored) {}
        return "";
    }

    public static void main(String[] args) throws Exception {
        Scanner scanner = new Scanner(System.in, "UTF-8");
        while (scanner.hasNextLine()) {
            String path = scanner.nextLine();
            int tabs = 0;
            while (tabs < 3 && tabs < path.length() && path.charAt(tabs) == '\\t') {
                tabs++;
            }
            if (tabs > 0) path = path.substring(tabs);
            boolean diagnostic = (tabs == 1 || tabs == 3);
            boolean evidence = (tabs == 2 || tabs == 3);
            if (path.trim().isEmpty()) continue;
            File epub = new File(path);
            if (!epub.exists()) {
                System.out.println("-1,-1,-1,-1,-1,-1");
                continue;
            }
            try {
                StringWriter json = new StringWriter();
                CheckingReport report = new CheckingReport(new PrintWriter(json),
                        epub.getName());
                report.initialize();
                new EpubCheck(epub, report).doValidate();
                report.generate();
                JsonNode document = REPORT_JSON.readTree(json.toString());
                JsonNode checker = document.path("checker");
                int f = countField(checker, "nFatal");
                int e = countField(checker, "nError");
                int w = countField(checker, "nWarning");
                if (f < 0 || e < 0 || w < 0) {
                    System.out.println("-1,-1,-1,-1,-1,-1");
                } else {
                    int fo = 0, eo = 0, wo = 0;
                    for (var msg : document.path("messages")) {
                        String severity = msg.path("severity").asText("");
                        if (severity.equals("FATAL")) fo += messageOccurrences(msg);
                        else if (severity.equals("ERROR")) eo += messageOccurrences(msg);
                        else if (severity.equals("WARNING")) wo += messageOccurrences(msg);
                    }
                    String out = f + "," + e + "," + w + "," + fo + "," + eo + "," + wo;
                    JsonNode messages = document.path("messages");
                    if (diagnostic && evidence) {
                        String errSample = e > 0 ? firstSample(messages, false) : "";
                        String evSample = (f > 0 || e > 0) ? firstSample(messages, true) : "";
                        if (!errSample.isEmpty() || !evSample.isEmpty()) {
                            out += "\\t" + errSample + "\\t" + evSample;
                        }
                    } else if (diagnostic) {
                        if (e > 0) {
                            String errSample = firstSample(messages, false);
                            if (!errSample.isEmpty()) out += "\\t" + errSample;
                        }
                    } else if (evidence) {
                        if (f > 0 || e > 0) {
                            String evSample = firstSample(messages, true);
                            if (!evSample.isEmpty()) out += "\\t" + evSample;
                        }
                    }
                    System.out.println(out);
                }
            } catch (Exception e) {
                System.out.println("-1,-1,-1,-1,-1,-1");
            }
        }
    }
}
"""
)

_DAEMON_FAILURE = "-1,-1,-1,-1,-1,-1"


def _parse_daemon_answer(
    res: str, *, diagnostic: bool = False, evidence: bool = False
) -> CheckResult | None:
    """One FastDaemon answer line: `f,e,w,fo,eo,wo` with optional tab-
    separated diagnostic/evidence samples. Both sides of the protocol ship
    from the same release (the daemon source is written fresh at start), so
    the six-field shape is exact; anything else is protocol drift, not data.
    The occurrence fields ride for display and triage (#188); the aggregated
    f/e/w remain the only numbers any gate or bar reads."""
    parts = res.split("\t", 2)
    counts = parts[0]
    fields = counts.split(",")
    if len(fields) != 6:
        return None
    try:
        f, e, w, fo, eo, wo = map(int, fields)
    except ValueError:
        return None
    if min(f, e, w, fo, eo, wo) < 0:
        return None
    detail = None
    finding = None
    if evidence and diagnostic:
        err_sample = parts[1] if len(parts) > 1 else ""
        ev_sample = parts[2] if len(parts) > 2 else ""
        if e and err_sample:
            try:
                detail = first_error([json.loads(err_sample)])
            except json.JSONDecodeError:
                pass
        if (f or e) and ev_sample:
            try:
                finding = first_finding([json.loads(ev_sample)])
            except json.JSONDecodeError:
                pass
    elif evidence:
        ev_sample = parts[1] if len(parts) > 1 else ""
        if (f or e) and ev_sample:
            try:
                finding = first_finding([json.loads(ev_sample)])
            except json.JSONDecodeError:
                pass
    else:
        err_sample = parts[1] if len(parts) > 1 else ""
        if e and err_sample:
            try:
                detail = first_error([json.loads(err_sample)])
            except json.JSONDecodeError:
                pass
    return CheckResult(f, e, w, detail, fo, eo, wo, finding)


def _sweep_stale_daemon_dirs(max_age_s: int = 24 * 3600) -> None:
    """Best-effort removal of bindery-daemon-* tempdirs older than a day.

    The daemon removes its workdir in stop()/atexit, but a hard kill (power
    loss, kill -9) leaks one; the sweep on the next daemon start bounds the
    damage. Never raises: a cleanup failure must not break a daemon start.
    """
    import glob
    import time

    try:
        cutoff = time.time() - max_age_s
        for d in glob.glob(os.path.join(tempfile.gettempdir(), "bindery-daemon-*")):
            try:
                if os.path.getmtime(d) < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                continue
    except Exception:
        pass


class _EpubcheckDaemon:
    """One warm epubcheck JVM driven over a stdin/stdout pipe.

    Any failure (a dead process, a wedged roundtrip, a timeout) tears the
    daemon down so a later call can start a fresh one; a failed start is
    remembered and never retried, so a broken toolchain cannot cost one
    javac compile per book. The caller falls back to the subprocess oracle
    whenever `check` returns None.
    """

    def __init__(self):
        self._proc = None
        self._lock = threading.Lock()
        self._failed = False
        self.succeeded = False
        # Set when this daemon's own roundtrip timed out: a slow BOOK, not a
        # broken toolchain. The pool reads it to leave itself armed (issue
        # #63: one huge first book used to disable warm daemons for the rest
        # of the sweep), and run_epubcheck reads it to count the daemon's
        # spent budget as the first attempt.
        self.timed_out = False
        self.workdir = None

    def _start(self):
        _sweep_stale_daemon_dirs()
        try:
            jar = find_epubcheck_jar()
            self.workdir = tempfile.mkdtemp(prefix="bindery-daemon-")
            java_file = os.path.join(self.workdir, "FastDaemon.java")
            with open(java_file, "w") as f:
                f.write(_DAEMON_JAVA)

            self._proc = subprocess.Popen(
                # JEP 330 single-file source launcher: the JVM compiles the
                # daemon in memory with its own compiler, so there is no
                # javac step and no javac/java version skew (which kept the
                # daemon dead on machines where javac is newer than java).
                [
                    "java",
                    "-Dfile.encoding=UTF-8",
                    "-cp",
                    os.pathsep.join((".", classpath(jar))),
                    java_file,
                ],
                cwd=self.workdir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            atexit.register(self.stop)
            return True
        except BaseException as exc:
            # Leave nothing behind: a failed or interrupted start must not
            # leak the tempdir or the JVM, and a failure is final for this
            # instance. atexit does not know about either yet.
            self.stop()
            if not isinstance(exc, Exception):
                raise
            return False

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def check(
        self,
        path: Path,
        timeout: int = 300,
        *,
        diagnostic: bool = False,
        evidence: bool = False,
    ) -> CheckResult | None:
        if self._failed:
            return None
        with self._lock:
            if self._proc is None and not self._start():
                self._failed = True
                return None
            try:
                # An absolute path never starts with a tab. Plain requests
                # keep the count-only protocol; one tab asks for diagnostic,
                # two for evidence, and three for both.
                if diagnostic and evidence:
                    prefix = b"\t\t\t"
                elif evidence:
                    prefix = b"\t\t"
                elif diagnostic:
                    prefix = b"\t"
                else:
                    prefix = b""
                self._proc.stdin.write(
                    prefix + str(path.resolve()).encode("utf-8") + b"\n"
                )
                self._proc.stdin.flush()
                res = _readline_timeout(self._proc.stdout, timeout)
                if not res:
                    # EOF: the daemon is gone. Tear down so the failure is
                    # clean, and mark it final: a daemon that died before it
                    # ever answered will only die again, and restarting it
                    # would cost one JVM spawn per book.
                    self.stop()
                    self._failed = True
                    return None
                if res == _DAEMON_FAILURE:
                    # The daemon's per-book error sentinel: counts unparseable
                    # for this book only; the daemon itself is fine.
                    return None
                parsed = _parse_daemon_answer(
                    res, diagnostic=diagnostic, evidence=evidence
                )
                if parsed is None:
                    # A non-sentinel unparseable answer is protocol drift
                    # between the written daemon source and this parser; the
                    # except clause tears the JVM down and the caller falls
                    # back to the subprocess oracle.
                    raise ValueError(f"unparseable daemon answer: {res!r}")
                self.succeeded = True
                return parsed
            except TimeoutError:
                # One slow BOOK wedged the roundtrip: tear this JVM down
                # (its pipe state is unknown) and say so, but the toolchain
                # itself is fine -- the pool re-arms and the next book gets
                # a fresh warm daemon (issue #63; a first-book timeout used
                # to exhaust the pool for the whole sweep).
                self.stop()
                self.timed_out = True
                self._failed = True
                return None
            except Exception:
                # Wedged or dead: tear down and mark it final rather than
                # failing (or respawning) for the life of the process. The
                # caller falls back to the subprocess oracle, which is
                # slower but never wrong.
                self.stop()
                self._failed = True
                return None

    def stop(self):
        proc, self._proc = self._proc, None
        atexit.unregister(self.stop)
        try:
            if proc is not None:
                try:
                    if proc.stdin is not None:
                        with suppress(OSError):
                            proc.stdin.close()
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                finally:
                    if proc.stdout is not None:
                        with suppress(OSError):
                            proc.stdout.close()
        finally:
            if self.workdir is not None:
                shutil.rmtree(self.workdir, ignore_errors=True)
                self.workdir = None


def _readline_timeout(fh, timeout: int) -> str:
    """One line from a binary pipe, or TimeoutError after `timeout` seconds.

    A blocking readline on the daemon pipe is what made a JVM hang hang the
    whole sweep forever; select bounds every wait.
    """
    deadline = time.monotonic() + timeout
    fd = fh.fileno()
    buf = b""
    while b"\n" not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"daemon roundtrip exceeded {timeout}s")
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise TimeoutError(f"daemon roundtrip exceeded {timeout}s")
        chunk = os.read(fd, 4096)
        if not chunk:
            raise RuntimeError("daemon closed its stdout")
        buf += chunk
    return buf.decode("utf-8", errors="replace").strip()


class _DaemonPool:
    """A bounded pool of warm daemons.

    Serial runs use one daemon (byte-for-byte the old behavior); with
    `--workers N`, checks run on up to N warm JVMs, so parallelism survives
    the oracle instead of serializing behind a single pipe. A worker that
    finds the pool busy falls back to the subprocess oracle, which is
    slower but never wrong.
    """

    def __init__(self, max_size: int = 1):
        self._max = max(0, max_size)
        self._idle: queue.Queue[_EpubcheckDaemon] = queue.Queue()
        self._live = 0
        self._exhausted = False
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()

    def set_size(self, max_size: int) -> None:
        # 0 disables the daemon oracle entirely (every check falls back to
        # the subprocess path); also re-arms a pool that had exhausted
        # itself against a missing toolchain.
        self._max = max(0, max_size)
        self._exhausted = False

    def check(
        self,
        path: Path,
        timeout: int = 300,
        *,
        diagnostic: bool = False,
        evidence: bool = False,
    ) -> tuple[CheckResult | None, bool]:
        """Return the result and whether this request used a timeout budget."""
        if self._exhausted:
            return None, False
        daemon = self._checkout()
        if daemon is None:
            return None, False
        try:
            result = daemon.check(
                path, timeout, diagnostic=diagnostic, evidence=evidence
            )
            return result, daemon.timed_out
        finally:
            if daemon.alive():
                self._idle.put(daemon)
            else:
                with self._lock:
                    self._live -= 1
                    # An exhausted toolchain would restart for every book.
                    # A live toolchain that timed out on this book can retry later.
                    if not daemon.succeeded and not daemon.timed_out:
                        self._exhausted = True

    def _checkout(self) -> _EpubcheckDaemon | None:
        if self._max == 0:
            return None
        try:
            return self._idle.get_nowait()
        except queue.Empty:
            pass
        with self._lock:
            if self._live < self._max:
                self._live += 1
            else:
                return None  # pool busy: caller falls back to subprocesses
        # Only one daemon may be starting at a time: N workers hitting a cold
        # pool must not stampede into N concurrent javac compiles. Whoever
        # finds a start already in flight falls back to subprocesses for this
        # one book.
        if not self._start_lock.acquire(blocking=False):
            with self._lock:
                self._live -= 1
            return None
        try:
            daemon = _EpubcheckDaemon()
            if daemon._proc is None and not daemon._start():
                with self._lock:
                    self._live -= 1
                    self._exhausted = True  # no toolchain: stop trying per book
                return None
            return daemon
        finally:
            self._start_lock.release()


_daemon_pool = _DaemonPool()


def set_daemon_pool_size(n: int) -> None:
    """Bound the daemon pool to the sweep's worker count (default 1: exactly
    the historical single-daemon behavior)."""
    _daemon_pool.set_size(n)


def run_epubcheck(
    path: Path,
    timeout: int | None = None,
    entry_count: int | None = None,
    *,
    diagnostic: bool = False,
    evidence: bool = False,
) -> CheckResult | None:
    """Run epubcheck and return parsed counts, or None if it could not be parsed.

    Counts come from `--json -` (locale-independent) first; the English summary-line
    regex stays as the fallback for epubchecks too old for `--json`, kept meaningful
    by the JVM locale pin in the env. A warm daemon answers first when one is
    available (the pool grows to the sweep's worker count, bounded by
    set_daemon_pool_size); the roundtrip itself is bounded by `timeout`, and None
    anywhere means the caller falls back to (or reports) failure.

    Timeout handling (issue #15): an explicit `timeout` is used exactly as given;
    the default budget is `oracle_timeout_for(path)`. One subprocess retry follows
    a timed-out subprocess attempt (the daemon path already gets its subprocess
    fallback, which is that attempt). If every attempt timed out, OracleTimeout
    raises instead of returning None: the gate reports "epubcheck timeout" and the
    book is never misapplied, but the summary separates the flake from real
    oracle failures.
    """
    if timeout is None:
        timeout = oracle_timeout_for(path, entry_count=entry_count)
    res, timed_out = _daemon_pool.check(
        path, timeout, diagnostic=diagnostic, evidence=evidence
    )
    if res is not None:
        return res
    # A daemon timeout has already spent one full budget on this book, so it
    # counts as the first attempt: the subprocess oracle gets one try, and a
    # second subprocess timeout raises OracleTimeout (issue #63; the old flow
    # spent daemon + two subprocess attempts, three budgets on one stuck
    # book). Any other daemon dead-answer leaves both subprocess attempts.
    attempts: tuple[int, ...] = (1,) if timed_out else (1, 2)
    for _attempt in attempts:
        try:
            out = subprocess.run(
                ["epubcheck", str(path.absolute()), "--json", "-"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=_english_locale_env(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            timed_out = True
            continue
        except (OSError, UnicodeError):
            return None
        timed_out = False
        result = _counts_from_json(out.stdout, diagnostic=diagnostic, evidence=evidence)
        if result is not None:
            return result
        m = _SUMMARY_RE.search(out.stdout + out.stderr)
        if m:
            return CheckResult(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return None
    if timed_out:
        raise OracleTimeout(f"epubcheck timed out twice at {timeout}s on {path}")
    return None


def epubcheck_record(path: Path) -> tuple[CheckResult, dict]:
    """The counts and EPUBCheck's whole JSON report, for a reader of its codes.
    Raises OracleFailure or OracleTimeout; there is no fallback to counts alone."""
    timeout = oracle_timeout_for(path)
    for _attempt in range(2):
        try:
            out = subprocess.run(
                ["epubcheck", str(path.absolute()), "--json", "-"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=_english_locale_env(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            continue
        except (OSError, UnicodeError) as e:
            raise OracleFailure(f"epubcheck did not run ({type(e).__name__})") from e
        counts = _counts_from_json(out.stdout)
        if counts is None or not isinstance(
            (record := json.loads(out.stdout)).get("messages"), list
        ):
            raise OracleFailure("epubcheck gave no usable JSON report")
        return counts, record
    raise OracleTimeout(f"epubcheck timed out twice at {timeout}s on {path}")


def gate(before: CheckResult, after: CheckResult) -> str:
    """Classify a repair: 'accept', 'partial', 'reject', or 'noop'.

    The metric depends on whether the book started with fatals, because a fatal parse
    error halts epubcheck on that file and hides every downstream schema error. So:

    - Started WITH fatals: success is fewer fatals. A rising error count is just those
      latent errors becoming visible once the file parses (the book now opens), not a
      regression. 'accept' if all fatals cleared, 'partial' if merely reduced.
    - Started with NO fatals (pure error/NCX-001 cleanup): nothing was masking errors,
      so an error increase is a real regression. Require a strict error decrease.

    Introducing net-new fatals is always a 'reject'.
    """
    if after.fatals > before.fatals:
        return "reject"
    if before.fatals > 0:
        if after.fatals == 0:
            return "accept"
        return "partial" if after.fatals < before.fatals else "noop"
    if after.errors > before.errors:
        return "reject"
    return "accept" if after.errors < before.errors else "noop"


class RepairVerdict(NamedTuple):
    status: str
    spine_collapse: bool
    spine_halved: bool


def repair_verdict(
    before: CheckResult,
    after: CheckResult,
    fixes: dict[str, int],
    res_before: SpineResolution | None,
    res_after: SpineResolution | None,
) -> RepairVerdict:
    """Apply the acceptance bars and both spine vetoes to one measured candidate."""
    verdict = gate(before, after)
    if verdict == "noop" and before.fatals > 0:
        # The masked-axis rule. v0.51.0 (issue #9) named it for the NCX uid
        # sync; v0.57.0 (issue #22) generalizes it to every fired fix. A
        # still-fatal package keeps epubcheck's per-file halt, so any gain
        # living below the halt — the dtb:uid comparison, a cleared error
        # axis, a second latent fatal unmasked by the fix that cleared the
        # first (the Hackers dc:date scar: unbound_prefixes_bound fired,
        # 1f/1e -> 1f/0e, fatals read 1 -> 1) — measures as no gain. The
        # honest verdict for real, unmeasurable work on a book that still
        # will not open is partial, never equal: partial lands the book on
        # the manual list (the sweep's still_fatal set) instead of vanishing
        # into a silent skip. Application behavior is unchanged: still-fatal
        # books are never auto-applied, and the gate's own partial/reject
        # answers (fatals reduced, or a regression) never enter this branch
        # (gate noop with fatals before implies fatals after).
        verdict = "partial"
    # A no-worse rejection stays in force if a delimiter repair also fired.
    no_worse_rejected = False
    if any(fixes.get(counter) for counter in NO_WORSE_COUNTERS):
        if not no_worse(before, after):
            verdict = "reject"
            no_worse_rejected = True
        elif after.fatals > 0:
            verdict = "partial"
        else:
            verdict = "accept"
    if fixes.get(DELIMITER_COUNTER):
        # The missing-file mask (issue #26, the Elminster shape). A manifest
        # item whose file the archive lacks is never parsed by epubcheck, so
        # that document's own schema errors stay invisible -- the fatal
        # branch's masking, one class over: a fatal halts its file's
        # remaining checks, a missing file skips the file entirely. The
        # error-cleanup branch demands a strict error decrease, and here the
        # encode LOSES that comparison (0f/3e -> 0f/6e: the RSC-001 mass
        # clears while the newly parsed documents surface their latent
        # damage) while the spine-amputating prune wins it (0f/3e -> 0f/1e
        # by deleting the documents). The encode's own gates bound the risk:
        # it only rewrites references whose encoded spelling provably
        # matches an archive entry and never touches a reference that
        # already resolves, so it cannot damage a resolving reference --
        # the rise is the mask lifting, not new damage. Bar: the fatal
        # branch's, one class over -- net-new fatals still reject, a
        # still-fatal candidate stays partial (never auto-applied), a
        # fatal-free candidate accepts whatever the unmasking did to the
        # error count. The spine veto below still overrides everything.
        if after.fatals > before.fatals:
            verdict = "reject"
        elif no_worse_rejected:
            # A fired no_worse bar's rejection stands; see the flag above.
            pass
        elif after.fatals > 0:
            verdict = "partial"
        else:
            verdict = "accept"
    # The spine-resolution veto (issue #10). The epubcheck count is not
    # spine-aware: a repair that orphans live itemrefs (manifest items pruned
    # whose files the archive still carries, idrefs rewritten to forms that
    # match nothing) removes the broken documents' errors from the
    # measurement, so a destroyed book can read as an error reduction. A
    # spine that resolved before the repair and dangles after it is a
    # regression no message count can buy back: reject, regardless of the
    # counts or the bar any fix class promotes under. The probe runs on both
    # real files; a probe failure (unreadable package, no locatable OPF)
    # carries no evidence and vetoes nothing.
    spine_collapse = (
        res_before is not None
        and res_after is not None
        and res_after.dangles > res_before.dangles
    )
    if spine_collapse:
        verdict = "reject"
    # The half-spine veto (issue #35, the Flux specimen). The dangle-count
    # veto above is blind to a prune: pruning removes the dangling
    # declarations along with the rest, so an amputation can LOWER the
    # dangle count to zero while epubcheck measures an error win on the
    # smaller book (Flux measured 0f/38e/31w -> 0f/30e/0w with 31 of 32
    # spine documents pruned). The prune's contract says it drops only
    # never-resolving positions, so its candidate's resolved-spine count
    # cannot be lower than the source's: a drop is the census having
    # disagreed with the rename/rewrite passes about the same items. A
    # dead_spine_items_pruned candidate whose spine resolves to less than
    # half of what resolved before the repair is an amputation no message
    # count can buy back: reject, regardless of the counts or the
    # promotion that produced it. The comparison counts documents that
    # RESOLVE on both sides, so the genuine shell keeps its v0.64.0
    # contract (the Wandering Inn prune drops only never-resolving
    # positions: the same documents resolve before and after, no veto);
    # only orphaned live documents fire this.
    spine_halved = (
        fixes.get("dead_spine_items_pruned", 0) > 0
        and res_before is not None
        and res_after is not None
        and res_after.resolved * 2 < res_before.resolved
    )
    if spine_halved:
        verdict = "reject"
    return RepairVerdict(verdict, spine_collapse, spine_halved)
