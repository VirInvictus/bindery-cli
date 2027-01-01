"""Locale hardening for the epubcheck wrapper (roadmap 5.2).

epubcheck (Java) localizes its human-readable summary line, so the English-only
`_SUMMARY_RE` parsed every book as None on a non-English locale and the CLI
reported it as `error`. The hardened wrapper asks for epubcheck's
locale-independent JSON output and pins the JVM to English so the regex
fallback stays meaningful on epubchecks too old for `--json`.

These tests mock `subprocess.run` itself (unlike test_cli.py, which mocks
`run_epubcheck`) because the parsing internals are exactly what is under test.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from bindery.validate import (
    CheckResult,
    OracleTimeout,
    _counts_from_json,
    _DaemonPool,
    _english_locale_env,
    _EpubcheckDaemon,
    _parse_daemon_answer,
    _readline_timeout,
    gate,
    no_worse,
    oracle_timeout_for,
    run_epubcheck,
    run_epubveri,
    set_daemon_pool_size,
)

_BOOK = Path("/tmp/anything.epub")


class TestEpubveriOracle(unittest.TestCase):
    def test_accepts_only_complete_matching_reports(self):
        report = {
            "tool": "epubveri",
            "convention": "0.7",
            "status": "problems",
            "inputs": [
                {
                    "path": str(_BOOK.absolute()),
                    "status": "problems",
                    "summary": {
                        "fatal": 0,
                        "error": 3,
                        "warning": 1,
                        "suppressed": ["usage"],
                    },
                }
            ],
        }
        with mock.patch("bindery.validate.subprocess.run") as subprocess_run:
            result = subprocess_run.return_value
            result.returncode = 1
            result.stdout = json.dumps(report)
            self.assertEqual(
                run_epubveri(_BOOK, binary="epubveri"), CheckResult(0, 3, 1)
            )
            for status, fields in (
                (2, {}),
                (0, {}),
                (1, {"convention": "0.8"}),
                (1, {"inputs": []}),
            ):
                with self.subTest(status=status, fields=fields):
                    result.returncode = status
                    result.stdout = json.dumps({**report, **fields})
                    self.assertIsNone(run_epubveri(_BOOK, binary="epubveri"))
            result.returncode = 1
            report["inputs"][0]["summary"]["suppressed"] = ["error"]
            result.stdout = json.dumps(report)
            self.assertIsNone(run_epubveri(_BOOK, binary="epubveri"))

    def test_timeout_retries_the_same_engine(self):
        with mock.patch(
            "bindery.validate.subprocess.run",
            side_effect=subprocess.TimeoutExpired("epubveri", 1),
        ) as subprocess_run:
            with self.assertRaises(OracleTimeout):
                run_epubveri(_BOOK, binary="epubveri")
        self.assertEqual(subprocess_run.call_count, 2)
        self.assertTrue(
            all(call.args[0][0] == "epubveri" for call in subprocess_run.call_args_list)
        )


def setUpModule() -> None:
    # The pool compiles a JVM helper and launches a JVM; none of the parsing
    # tests exercise it (they mock the subprocess oracle), and CI has no
    # epubcheck at all. Daemon tests re-enable it locally.
    set_daemon_pool_size(0)


def _daemon_toolchain_available() -> bool:
    import shutil

    from tests.test_fastsweep import _java_toolchain_available

    return shutil.which("epubcheck") is not None and _java_toolchain_available()


def _fixture_epub(dirpath: Path, name: str) -> Path:
    """A minimal (not-schema-valid) EPUB: enough for a real epubcheck run
    with real counts."""
    path = dirpath / name
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("t.xhtml", "<html><body><p>x</p></body></html>")
    return path


def _completed(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["epubcheck"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _json_output(fatals: int, errors: int, warnings: int) -> str:
    # The shape epubcheck 5.3.0 actually emits for `--json -` (verified
    # against the installed jar): counts live under "checker".
    return json.dumps(
        {
            "messages": [],
            "checker": {
                "path": str(_BOOK),
                "filename": _BOOK.name,
                "checkerVersion": "5.3.0",
                "nFatal": fatals,
                "nError": errors,
                "nWarning": warnings,
                "nUsage": 0,
            },
        }
    )


class JsonParsing(unittest.TestCase):
    def test_sample_preserves_message_count_and_uses_first_error_location(self):
        report = json.loads(_json_output(0, 1, 1))
        report["messages"] = [
            {"ID": "OPF-001", "severity": "WARNING"},
            {
                "ID": "RSC-005",
                "severity": "ERROR",
                "locations": [{}]
                + [{"path": "OPS/nav.xhtml", "line": n} for n in (10, 27, 360)],
            },
        ]
        self.assertIsNone(_counts_from_json(json.dumps(report)).first_error)
        result = _counts_from_json(json.dumps(report), diagnostic=True)
        self.assertEqual(result, CheckResult(0, 1, 1))
        self.assertEqual(result.first_error, "RSC-005 in 'OPS/nav.xhtml' line 10")

    def test_incomplete_diagnostics_do_not_discard_the_counts(self):
        report = json.loads(_json_output(0, 3, 0))
        for messages in (None, [None], [{"severity": "ERROR", "ID": "bad\ncode"}]):
            with self.subTest(messages=messages):
                report["messages"] = messages
                result = _counts_from_json(json.dumps(report), diagnostic=True)
                self.assertEqual(result, CheckResult(0, 3, 0))
                self.assertIsNone(result.first_error)

    def test_occurrence_counts_are_parsed_beside_the_aggregated_counts(self):
        # #188: each JSON message entry is one unique message, so the checker
        # counts are aggregated while the sites live in locations. The
        # cricket-batch shape: two distinct RSC-005 texts carry three sites.
        report = json.loads(_json_output(0, 2, 1))
        report["messages"] = [
            {
                "ID": "RSC-005",
                "severity": "ERROR",
                "locations": [{"path": "OPS/nav.xhtml", "line": 9}],
            },
            {
                "ID": "RSC-005",
                "severity": "ERROR",
                "locations": [
                    {"path": "OPS/nav.xhtml", "line": 41},
                    {"path": "OPS/nav.xhtml", "line": 56},
                ],
            },
            {
                "ID": "OPF-001",
                "severity": "WARNING",
                "locations": [{"path": "content.opf"}],
            },
            # an untracked severity (INFO/USAGE) never enters the totals
            {"ID": "CSS-001", "severity": "INFO", "locations": [{}, {}, {}]},
        ]
        result = _counts_from_json(json.dumps(report))
        self.assertEqual((result.fatals, result.errors, result.warnings), (0, 2, 1))
        self.assertEqual(
            (
                result.fatals_occurrences,
                result.errors_occurrences,
                result.warnings_occurrences,
            ),
            (0, 3, 1),
        )

    def test_cap_overflow_rides_additional_locations(self):
        # epubcheck 5.4 caps the locations array per message; the overflow is
        # reported as additionalLocations, and the true occurrence count sums
        # both (the same rule the daemon's messageOccurrences() helper and
        # the observe census use).
        report = json.loads(_json_output(1, 1, 0))
        report["messages"] = [
            {
                "ID": "RSC-001",
                "severity": "FATAL",
                "locations": [{"path": "missing.xhtml"}] * 5,
                "additionalLocations": 3,
            },
            {"ID": "RSC-005", "severity": "ERROR", "locations": [{"path": "a.xhtml"}]},
        ]
        result = _counts_from_json(json.dumps(report))
        self.assertEqual(result.fatals_occurrences, 8)
        self.assertEqual(result.errors_occurrences, 1)

    def test_occurrences_are_unknown_without_a_messages_array(self):
        # A checker block without a messages array leaves the occurrence
        # scale unknown, not zero; the aggregated counts still parse.
        report = json.loads(_json_output(0, 4, 0))
        del report["messages"]
        result = _counts_from_json(json.dumps(report))
        self.assertEqual((result.fatals, result.errors, result.warnings), (0, 4, 0))
        self.assertIsNone(result.errors_occurrences)
        self.assertIsNone(result.fatals_occurrences)
        self.assertIsNone(result.warnings_occurrences)

    def test_json_counts_are_parsed(self) -> None:
        with mock.patch(
            "bindery.validate.subprocess.run",
            return_value=_completed(_json_output(1, 2, 3)),
        ):
            self.assertEqual(run_epubcheck(_BOOK), CheckResult(1, 2, 3))

    def test_json_wins_even_with_noise_on_stderr(self) -> None:
        # JAVA_TOOL_OPTIONS makes the JVM print a pickup notice on stderr.
        with mock.patch(
            "bindery.validate.subprocess.run",
            return_value=_completed(
                _json_output(0, 0, 0),
                stderr="Picked up JAVA_TOOL_OPTIONS: -Duser.language=en\n",
            ),
        ):
            self.assertEqual(run_epubcheck(_BOOK), CheckResult(0, 0, 0))

    def test_relative_book_is_passed_as_an_absolute_path(self):
        with mock.patch(
            "bindery.validate.subprocess.run",
            return_value=_completed(stdout=_json_output(0, 0, 0)),
        ) as run:
            run_epubcheck(Path("fiction.epub"), timeout=1)
        self.assertEqual(run.call_args.args[0][1], str(Path("fiction.epub").absolute()))

    def test_invocation_asks_for_json_and_pins_the_jvm_locale(self) -> None:
        with mock.patch(
            "bindery.validate.subprocess.run",
            return_value=_completed(_json_output(0, 0, 0)),
        ) as run:
            run_epubcheck(_BOOK)
        args, kwargs = run.call_args
        self.assertIn("--json", args[0])
        env = kwargs.get("env")
        self.assertIsNotNone(env, "subprocess must get an explicit env")
        self.assertIn("-Duser.language=en", env.get("JAVA_TOOL_OPTIONS", ""))

    def test_existing_java_tool_options_are_preserved(self) -> None:
        with (
            mock.patch.dict("os.environ", {"JAVA_TOOL_OPTIONS": "-Xmx512m"}),
            mock.patch(
                "bindery.validate.subprocess.run",
                return_value=_completed(_json_output(0, 0, 0)),
            ) as run,
        ):
            run_epubcheck(_BOOK)
        env = run.call_args.kwargs["env"]
        self.assertIn("-Xmx512m", env["JAVA_TOOL_OPTIONS"])
        self.assertIn("-Duser.language=en", env["JAVA_TOOL_OPTIONS"])


class RegexFallback(unittest.TestCase):
    def test_english_summary_still_parses_without_json(self) -> None:
        # An epubcheck too old for --json prints usage noise plus the
        # classic summary line; the regex fallback must keep working.
        with mock.patch(
            "bindery.validate.subprocess.run",
            return_value=_completed(
                stdout="Check finished with errors\nMessages: 1 fatals / 2 errors / 3 warnings\n",
                returncode=1,
            ),
        ):
            self.assertEqual(run_epubcheck(_BOOK), CheckResult(1, 2, 3))

    def test_localized_summary_without_json_is_unparseable(self) -> None:
        # The residual limit this hardening documents: a pre-JSON
        # epubcheck on a German locale still parses as None (reported
        # as error by the CLI), never as fake counts.
        with mock.patch(
            "bindery.validate.subprocess.run",
            return_value=_completed(
                stdout="Meldungen: 1 schwerwiegende Fehler / 2 Fehler / 3 Warnungen\n",
                returncode=1,
            ),
        ):
            self.assertIsNone(run_epubcheck(_BOOK))

    def test_malformed_json_falls_back_to_regex(self) -> None:
        with mock.patch(
            "bindery.validate.subprocess.run",
            return_value=_completed(
                stdout='{"checker": truncated\nMessages: 0 fatals / 1 errors / 0 warnings\n'
            ),
        ):
            self.assertEqual(run_epubcheck(_BOOK), CheckResult(0, 1, 0))


class FailureModes(unittest.TestCase):
    def test_missing_binary_is_none(self) -> None:
        with mock.patch(
            "bindery.validate.subprocess.run", side_effect=FileNotFoundError
        ):
            self.assertIsNone(run_epubcheck(_BOOK))

    def test_timeout_retries_once_then_raises(self) -> None:
        # Issue #15: one timeout is retried before the failure is final, and
        # only a double timeout raises the distinct exception (a bare None
        # would bury the flake under the crash/unparsable bucket).
        with mock.patch(
            "bindery.validate.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="epubcheck", timeout=1),
        ) as run:
            with self.assertRaises(OracleTimeout):
                run_epubcheck(_BOOK)
        self.assertEqual(run.call_count, 2)

    def test_timeout_retry_succeeds(self) -> None:
        # The dry-run flake shape (issue #15): first attempt exceeds the
        # budget, the identical second attempt passes.
        with mock.patch(
            "bindery.validate.subprocess.run",
            side_effect=[
                subprocess.TimeoutExpired(cmd="epubcheck", timeout=1),
                _completed(stdout=_json_output(0, 1, 0)),
            ],
        ):
            self.assertEqual(run_epubcheck(_BOOK), CheckResult(0, 1, 0))

    def test_explicit_timeout_is_used_verbatim(self) -> None:
        with mock.patch(
            "bindery.validate.subprocess.run",
            return_value=_completed(stdout=_json_output(0, 0, 0)),
        ) as run:
            run_epubcheck(_BOOK, timeout=42)
        self.assertEqual(run.call_args.kwargs["timeout"], 42)

    def test_daemon_timeout_spent_budget_leaves_one_subprocess_attempt(self) -> None:
        # issue #63: daemon roundtrip (one full budget) + two subprocess
        # attempts used to cost three budgets on one stuck book. The daemon
        # timeout counts as the first attempt; the subprocess oracle runs
        # once, and its timeout is final.
        with mock.patch("bindery.validate._daemon_pool") as pool:
            pool.check.return_value = (None, True)
            with mock.patch(
                "bindery.validate.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="epubcheck", timeout=1),
            ) as run:
                with self.assertRaises(OracleTimeout):
                    run_epubcheck(_BOOK)
            self.assertEqual(run.call_count, 1)

    def test_daemon_dead_answer_keeps_both_subprocess_attempts(self) -> None:
        # a plain daemon dead-answer (start failure, EOF, unparsable) never
        # spent the book's budget: the subprocess oracle keeps its retry
        with mock.patch("bindery.validate._daemon_pool") as pool:
            pool.check.return_value = (None, False)
            with mock.patch(
                "bindery.validate.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="epubcheck", timeout=1),
            ) as run:
                with self.assertRaises(OracleTimeout):
                    run_epubcheck(_BOOK)
            self.assertEqual(run.call_count, 2)


class ScaledTimeout(unittest.TestCase):
    """The size- and entry-scaled default budget (issues #15, #24): the
    Summa Theologica flaked at the fixed 300s (issue #15), then outgrew
    the size term itself -- 384s source and 445s candidate against the
    flat 300s its bytes computed (9.96 binary MiB never earned a chunk) --
    because epubcheck's cost on it is entry-count-bound (3,831 entries,
    3,808 spine docs). Books over 10 decimal MB get a minute per started
    10 MB; books over 1,000 entries get a minute per started 500 entries;
    capped at 30 minutes."""

    def test_at_or_under_ten_mb_keeps_the_base(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            small = Path(td) / "small.epub"
            small.write_bytes(b"x" * 9_500_000)
            self.assertEqual(oracle_timeout_for(small), 300)
            empty = Path(td) / "missing.epub"
            self.assertEqual(oracle_timeout_for(empty), 300)

    def test_over_ten_mb_scales_per_started_chunk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "summa.epub"
            book.write_bytes(b"x" * 10_400_000)
            self.assertEqual(oracle_timeout_for(book), 360)
            big = Path(td) / "big.epub"
            big.write_bytes(b"x" * 55_000_000)
            self.assertEqual(oracle_timeout_for(big), 600)

    def test_binary_mib_trap_earns_its_decimal_chunk(self) -> None:
        """The Summa trap (issue #24): exactly 10 MiB is 10.49 decimal MB,
        so the size term fires where the old binary divisor read it as
        at-threshold and gave the flat 300s."""
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "exactly-10mib.epub"
            book.write_bytes(b"x" * (10 * 2**20))
            self.assertEqual(oracle_timeout_for(book), 360)

    def test_entry_count_supplied_skips_the_zip_open(self) -> None:
        """The supplied count (#66) drives the entry term directly: the gate
        holds both totals from the repair's own archives, so the budget
        computation never reopens either file to count names. The same
        small non-zip file answers 300 without the count and 480 with a
        2001-entry count (3 started half-thousands: 1001 over the bar is
        two full chunks plus the partial one, the size term's exact
        started-chunk shape)."""
        with tempfile.TemporaryDirectory() as td:
            plain = Path(td) / "not-a-zip.epub"
            plain.write_bytes(b"x" * 1000)
            self.assertEqual(oracle_timeout_for(plain), 300)
            self.assertEqual(oracle_timeout_for(plain, entry_count=2001), 480)
            # 0 entries (an unreadable archive's count) earns no term,
            # exactly as the failed open always did
            self.assertEqual(oracle_timeout_for(plain, entry_count=0), 300)

    def test_entry_heavy_book_scales_per_started_half_thousand(self) -> None:
        """The Summa entry shape (issue #24): 3,831 tiny entries at
        <= 10 decimal MB compute 300 + 6 x 60 = 660s; the entry term
        mirrors the size term's started-chunk shape at 500-entry
        granularity."""
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "summa-shape.epub"
            with zipfile.ZipFile(book, "w") as zf:
                for i in range(3831):
                    zf.writestr(f"OEBPS/Text/c{i}.xhtml", "<html/>")
            self.assertEqual(oracle_timeout_for(book), 660)

    def test_entry_term_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exactly = Path(td) / "exactly-1000.epub"
            with zipfile.ZipFile(exactly, "w") as zf:
                for i in range(1000):
                    zf.writestr(f"c{i}.xhtml", "<html/>")
            self.assertEqual(oracle_timeout_for(exactly), 300)
            over = Path(td) / "1001.epub"
            with zipfile.ZipFile(over, "w") as zf:
                for i in range(1001):
                    zf.writestr(f"c{i}.xhtml", "<html/>")
            self.assertEqual(oracle_timeout_for(over), 360)
            wide = Path(td) / "2500.epub"
            with zipfile.ZipFile(wide, "w") as zf:
                for i in range(2500):
                    zf.writestr(f"c{i}.xhtml", "<html/>")
            self.assertEqual(oracle_timeout_for(wide), 540)

    def test_the_real_summa_shape(self) -> None:
        """The actual book (issue #24): 10,440,245 bytes (10.44 decimal
        MB, one size chunk) plus 3,831 entries (six entry chunks) compute
        300 + 60 + 360 = 720s against its measured 384s source / 445s
        candidate."""
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "summa-real.epub"
            payload = b"x" * 10_200_000
            with zipfile.ZipFile(book, "w") as zf:
                zf.writestr("OEBPS/big.xhtml", payload)
                for i in range(3830):
                    zf.writestr(f"OEBPS/Text/c{i}.xhtml", "<html/>")
            self.assertEqual(oracle_timeout_for(book), 720)

    def test_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            huge = Path(td) / "huge.epub"
            huge.write_bytes(b"x" * (500 * 2**20))
            self.assertEqual(oracle_timeout_for(huge), 1800)


class ReadlineTimeout(unittest.TestCase):
    """The daemon roundtrip is bounded: a wedged JVM can no longer hang the
    whole sweep forever (reported 2026-09-08; needs no JVM to test)."""

    def test_ready_line_is_read(self) -> None:
        r, w = os.pipe()
        os.write(w, b"0,1,2\n")
        os.close(w)
        with os.fdopen(r, "rb") as fh:
            self.assertEqual(_readline_timeout(fh, 5), "0,1,2")

    def test_silent_pipe_times_out(self) -> None:
        r, w = os.pipe()
        os.close(w)
        with os.fdopen(r, "rb") as fh:
            with self.assertRaises(TimeoutError):
                _readline_timeout(fh, 0)

    def test_closed_pipe_raises_not_blocks(self) -> None:
        r, w = os.pipe()
        os.close(w)
        with os.fdopen(r, "rb") as fh:
            with self.assertRaises(RuntimeError):
                _readline_timeout(fh, 5)


@unittest.skipUnless(_daemon_toolchain_available(), "epubcheck not installed")
class DaemonMatchesJsonOracle(unittest.TestCase):
    """The counting-parity contract, pinned on real books: the daemon must
    answer with the SAME numbers the subprocess --json oracle produces,
    because the gate is calibrated on those numbers. FastDaemon v2 extracts
    them from the JSON document CheckingReport.generate() itself serializes,
    so the match holds by construction; this test holds it empirically,
    including on a book engineered with repeated identical defects (the
    exact shape where the old occurrence-counting daemon diverged)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        # A clean book carrying exactly two distinct defects, one of them
        # repeated three times: the JSON oracle deduplicates the repeats, so
        # the true count is 2 errors from 4 occurrences. The old
        # occurrence-counting daemon answered 4 here; by-construction
        # counting must answer 2.
        path = Path(self.tmp.name) / "dedup.epub"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr(
                "META-INF/container.xml",
                '<container version="1.0" '
                'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles>'
                "</container>",
            )
            z.writestr(
                "content.opf",
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
                'unique-identifier="bid"><metadata '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>t</dc:title><dc:language>en</dc:language>"
                '<dc:identifier id="bid">pub-id</dc:identifier></metadata>'
                "<manifest>"
                '<item id="c1" href="d.xhtml" '
                'media-type="application/xhtml+xml"/>'
                '<item id="ncx" href="toc.ncx" '
                'media-type="application/x-dtbncx+xml"/></manifest>'
                '<spine toc="ncx"><itemref idref="c1"/></spine></package>',
            )
            z.writestr(
                "toc.ncx",
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" '
                'version="2005-1"><head>'
                '<meta name="dtb:uid" content="pub-id"/>'
                '<meta name="dtb:depth" content="1"/>'
                '<meta name="dtb:totalPageCount" content="0"/>'
                '<meta name="dtb:maxPageNumber" content="0"/></head>'
                "<docTitle><text>t</text></docTitle><navMap>"
                '<navPoint id="n1" playOrder="1"><navLabel><text>c</text>'
                "</navLabel>"
                '<content src="d.xhtml"/></navPoint></navMap></ncx>',
            )
            z.writestr(
                "d.xhtml",
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t'
                "</title></head><body>"
                '<p id="1:x">a</p><p id="2:x">b</p><p id="3:x">c</p>'
                "<bogus>x</bogus>"
                "</body></html>",
            )
        self.book = path

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_daemon_counts_match_the_subprocess_json_oracle(self) -> None:
        import subprocess

        d = _EpubcheckDaemon()
        try:
            daemon = d.check(self.book, timeout=180, diagnostic=True)
            self.assertIsInstance(daemon, CheckResult)
            out = subprocess.run(
                ["epubcheck", str(self.book), "--json", "-"],
                capture_output=True,
                text=True,
                timeout=180,
                env=_english_locale_env(),
                check=False,
            )
            oracle = _counts_from_json(out.stdout, diagnostic=True)
            self.assertEqual(
                (daemon.fatals, daemon.errors, daemon.warnings),
                (oracle.fatals, oracle.errors, oracle.warnings),
            )
            # the dedup pin: three identical id defects plus one different
            # error are 4 occurrences but 2 aggregated messages, and the
            # daemon reports the aggregated count, not the occurrences
            self.assertEqual(daemon.errors, 2)
            # the occurrence scale (#188) rides beside it and must agree with
            # the subprocess oracle's messages-array sum: 4 sites, 2 messages
            self.assertEqual(daemon.errors_occurrences, 4)
            self.assertEqual(daemon.errors_occurrences, oracle.errors_occurrences)
            self.assertIsNotNone(daemon.first_error)
            self.assertEqual(daemon.first_error, oracle.first_error)
        finally:
            d.stop()


class DaemonPoolLogic(unittest.TestCase):
    """The pool's degrade-to-subprocess logic, hermetic (no JVM needed).

    The oracle must measure every book the same way, so a daemon that cannot
    serve counts must fall back to the subprocess oracle permanently, never
    respawn a JVM per book, and never serve counts from a different
    measurement method than the gate was calibrated against."""

    def test_size_zero_disables_the_daemon_path(self) -> None:
        with mock.patch("bindery.validate._EpubcheckDaemon") as daemon_cls:
            pool = _DaemonPool(max_size=0)
            self.assertEqual(pool.check(_BOOK), (None, False))
            daemon_cls.assert_not_called()

    def test_broken_toolchain_exhausts_after_one_attempt(self) -> None:
        # reported 2026-09-08: a failed daemon start re-ran javac per book
        with mock.patch("bindery.validate._EpubcheckDaemon") as daemon_cls:
            inst = daemon_cls.return_value
            inst.alive.return_value = False
            inst._start.return_value = False
            inst._proc = None
            pool = _DaemonPool(max_size=2)
            self.assertEqual(pool.check(_BOOK), (None, False))
            self.assertEqual(pool.check(_BOOK), (None, False))
            self.assertTrue(pool._exhausted)
            self.assertEqual(inst._start.call_count, 1)  # one attempt, not one per book

    def test_busy_pool_falls_back_to_subprocess(self) -> None:
        pool = _DaemonPool(max_size=1)
        pool._live = 1  # the one slot is busy checking another book
        with mock.patch("bindery.validate._EpubcheckDaemon") as daemon_cls:
            self.assertEqual(pool.check(_BOOK), (None, False))
            daemon_cls.assert_not_called()

    def test_dead_daemon_without_a_success_exhausts_the_pool(self) -> None:
        with mock.patch("bindery.validate._EpubcheckDaemon") as daemon_cls:
            inst = daemon_cls.return_value
            inst.alive.return_value = False  # died on its first check
            inst._start.return_value = True
            inst._proc = None
            inst.check.return_value = None
            inst.succeeded = False
            inst.timed_out = False
            pool = _DaemonPool(max_size=1)
            self.assertEqual(pool.check(_BOOK), (None, False))
            self.assertTrue(pool._exhausted)
            self.assertEqual(pool.check(_BOOK), (None, False))

    def test_first_book_timeout_does_not_exhaust_the_pool(self) -> None:
        # issue #63: a slow BOOK wedged the first daemon roundtrip; the pool
        # used to flip _exhausted and cold-subprocess every later book in the
        # sweep. A timeout names the book, not the toolchain: the pool stays
        # armed and the next check spawns a fresh warm daemon.
        with mock.patch("bindery.validate._EpubcheckDaemon") as daemon_cls:
            inst = daemon_cls.return_value
            inst.alive.return_value = False  # torn down after the timeout
            inst._start.return_value = True
            inst._proc = None
            inst.check.return_value = None
            inst.succeeded = False
            inst.timed_out = True
            pool = _DaemonPool(max_size=1)
            self.assertEqual(pool.check(_BOOK), (None, True))
            self.assertFalse(pool._exhausted)
            self.assertEqual(pool.check(_BOOK), (None, True))
            self.assertEqual(inst._start.call_count, 2)  # a fresh daemon, not a give-up

    def test_alive_daemon_returns_to_the_idle_pool(self) -> None:
        with mock.patch("bindery.validate._EpubcheckDaemon") as daemon_cls:
            inst = daemon_cls.return_value
            inst.alive.return_value = True
            inst._start.return_value = True
            inst.check.return_value = CheckResult(0, 0, 0)
            inst.succeeded = True
            pool = _DaemonPool(max_size=1)
            inst.timed_out = False
            self.assertEqual(pool.check(_BOOK), (CheckResult(0, 0, 0), False))
            self.assertEqual(pool._idle.qsize(), 1)  # reusable, not discarded


class TestDaemonCleanupAndIsolation(unittest.TestCase):
    def test_daemon_timeout_does_not_change_another_books_retry_count(self):
        pool = _DaemonPool(max_size=2)
        after_daemon = threading.Barrier(2)
        worker = threading.local()
        check = pool.check

        def check_together(*args, **kwargs):
            result = check(*args, **kwargs)
            after_daemon.wait(timeout=10)
            return result

        def validate_book(daemon_timed_out):
            worker.daemon = mock.Mock(timed_out=daemon_timed_out)
            worker.daemon.check.return_value = None
            with self.assertRaises(OracleTimeout):
                run_epubcheck(Path(f"{daemon_timed_out}.epub"), timeout=1)

        with (
            mock.patch.object(pool, "check", side_effect=check_together),
            mock.patch.object(pool, "_checkout", side_effect=lambda: worker.daemon),
            mock.patch("bindery.validate._daemon_pool", pool),
            mock.patch(
                "bindery.validate.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="epubcheck", timeout=1),
            ) as run,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            list(workers.map(validate_book, (True, False)))
        names = [Path(call.args[0][1]).name for call in run.call_args_list]
        self.assertEqual(names.count("True.epub"), 1)
        self.assertEqual(names.count("False.epub"), 2)

    def test_interrupted_start_leaves_no_process_or_directory(self):
        # Issue #377: atexit does not know about the daemon yet at this point.
        real_popen = subprocess.Popen
        started = []

        def sleeper(_cmd, **kwargs):
            started.append(real_popen(["sleep", "50"], **kwargs))
            return started[-1]

        for stage in ("subprocess.Popen", "atexit.register"):
            started.clear()
            with (
                self.subTest(stage=stage),
                tempfile.TemporaryDirectory() as td,
                mock.patch.object(tempfile, "tempdir", td),
                mock.patch(
                    "bindery.validate.find_epubcheck_jar", return_value=Path("x.jar")
                ),
                mock.patch("bindery.validate.subprocess.Popen", side_effect=sleeper),
                mock.patch(f"bindery.validate.{stage}", side_effect=KeyboardInterrupt),
            ):
                daemon = _EpubcheckDaemon()
                with self.assertRaises(KeyboardInterrupt):
                    daemon._start()
                self.assertEqual(os.listdir(td), [])
                self.assertFalse(daemon.alive())
                self.assertEqual(len(started), int(stage == "atexit.register"))
                for proc in started:
                    self.assertIsNotNone(proc.poll())

    def test_stop_closes_pipes_reaps_the_process_and_unregisters_the_callback(self):
        daemon = _EpubcheckDaemon()
        proc = daemon._proc = mock.Mock()
        proc.wait.side_effect = [subprocess.TimeoutExpired("java", 2), 0]
        with mock.patch("bindery.validate.atexit.unregister") as unregister:
            daemon.stop()
            unregister.assert_called_once_with(daemon.stop)
        proc.stdin.close.assert_called_once_with()
        proc.stdout.close.assert_called_once_with()
        self.assertEqual(proc.wait.call_args_list, [mock.call(timeout=2), mock.call()])
        proc.kill.assert_called_once_with()
        self.assertIsNone(daemon._proc)


class TestGateDirect(unittest.TestCase):
    """gate() and no_worse() had zero direct tests; the subtle fatal-fixing
    error-unmasking branch was asserted nowhere."""

    def test_fatal_fixing_accepts_unmasked_errors(self) -> None:
        # fatals were masking five errors; clearing the fatal surfaces them.
        # That is success, not regression.
        self.assertEqual(gate(CheckResult(1, 0, 0), CheckResult(0, 5, 0)), "accept")

    def test_fatal_reduction_without_clearance_is_partial(self) -> None:
        self.assertEqual(gate(CheckResult(2, 9, 0), CheckResult(1, 9, 0)), "partial")

    def test_unchanged_fatals_is_noop(self) -> None:
        self.assertEqual(gate(CheckResult(1, 0, 0), CheckResult(1, 0, 0)), "noop")

    def test_net_new_fatal_is_reject_even_from_fatal(self) -> None:
        self.assertEqual(gate(CheckResult(1, 9, 0), CheckResult(2, 9, 0)), "reject")

    def test_clean_book_error_rise_is_reject(self) -> None:
        self.assertEqual(gate(CheckResult(0, 1, 0), CheckResult(0, 2, 0)), "reject")

    def test_clean_book_error_drop_is_accept(self) -> None:
        self.assertEqual(gate(CheckResult(0, 3, 0), CheckResult(0, 1, 0)), "accept")

    def test_no_worse_forbids_fatal_rise(self) -> None:
        self.assertFalse(no_worse(CheckResult(0, 2, 0), CheckResult(1, 2, 0)))

    def test_no_worse_forbids_error_rise_on_a_clean_book(self) -> None:
        self.assertFalse(no_worse(CheckResult(0, 2, 0), CheckResult(0, 3, 0)))

    def test_no_worse_tolerates_error_unmasking_under_fatals(self) -> None:
        self.assertTrue(no_worse(CheckResult(1, 0, 0), CheckResult(0, 9, 0)))

    def test_no_worse_allows_identical_counts(self) -> None:
        self.assertTrue(no_worse(CheckResult(0, 2, 5), CheckResult(0, 2, 5)))

    def test_gate_and_no_worse_ignore_occurrence_counts(self) -> None:
        # #188: the occurrence fields ride for triage and display; both bars
        # keep reading the aggregated scale, and dataclass equality ignores
        # them, so every existing verdict and assertion shape is unchanged.
        before = CheckResult(0, 3, 0)
        after = CheckResult(0, 1, 0)
        loud = CheckResult(0, 3, 0, None, 9, 900, 0)
        quiet = CheckResult(0, 1, 0, None, 9, 90, 0)
        self.assertEqual(gate(before, after), gate(loud, quiet))
        self.assertEqual(no_worse(before, after), no_worse(loud, quiet))
        self.assertEqual(before, loud)


class DaemonAnswerParsing(unittest.TestCase):
    """The six-field answer protocol (#188), hermetic: the sentinel stays a
    clean per-book failure, a real answer carries both scales, and protocol
    drift never parses into data."""

    def test_full_answer_with_diagnostic_sample(self) -> None:
        sample = json.dumps(
            {
                "severity": "ERROR",
                "ID": "RSC-005",
                "locations": [{"path": "OPS/c.xhtml", "line": 7}],
            }
        )
        result = _parse_daemon_answer(f"0,2,1,3,7,2\t{sample}")
        self.assertEqual(
            result,
            CheckResult(0, 2, 1, "RSC-005 in 'OPS/c.xhtml' line 7", 3, 7, 2),
        )

    def test_count_only_answer_carries_both_scales(self) -> None:
        result = _parse_daemon_answer("1,0,0,1,0,0")
        self.assertEqual(
            (
                result.fatals,
                result.errors,
                result.warnings,
                result.fatals_occurrences,
                result.errors_occurrences,
                result.warnings_occurrences,
            ),
            (1, 0, 0, 1, 0, 0),
        )
        self.assertIsNone(result.first_error)

    def test_sentinel_is_not_data(self) -> None:
        self.assertIsNone(_parse_daemon_answer("-1,-1,-1,-1,-1,-1"))

    def test_protocol_drift_does_not_parse(self) -> None:
        for res in ("-1,-1,-1", "0,2", "a,b,c,d,e,f", "", "0,2,1,3,7"):
            with self.subTest(res=res):
                self.assertIsNone(_parse_daemon_answer(res))

    def test_bad_diagnostic_sample_keeps_the_counts(self) -> None:
        # A broken diagnostic sample never discards a good measurement
        # (the same rule the daemon comment states for firstError).
        result = _parse_daemon_answer("0,2,1,3,7,2\t{broken")
        self.assertEqual(result, CheckResult(0, 2, 1, None, 3, 7, 2))

    def test_evidence_answer_populates_finding(self) -> None:
        # Issue #236: warm daemon returns the first FATAL or ERROR finding
        # when asked for evidence.
        sample = json.dumps(
            {
                "severity": "FATAL",
                "ID": "RSC-016",
                "locations": [{"path": "OPS/ch1.xhtml", "line": 4}],
            }
        )
        result = _parse_daemon_answer(f"1,0,0,1,0,0\t{sample}", evidence=True)
        assert result is not None
        self.assertEqual(
            result.finding,
            {
                "code": "RSC-016",
                "severity": "FATAL",
                "member": "OPS/ch1.xhtml",
                "line": 4,
            },
        )
        self.assertIsNone(result.first_error)

    def test_combined_diagnostic_and_evidence_answer(self) -> None:
        err_sample = json.dumps(
            {
                "severity": "ERROR",
                "ID": "RSC-005",
                "locations": [{"path": "OPS/c2.xhtml", "line": 9}],
            }
        )
        ev_sample = json.dumps(
            {
                "severity": "FATAL",
                "ID": "RSC-016",
                "locations": [{"path": "OPS/c1.xhtml", "line": 2}],
            }
        )
        result = _parse_daemon_answer(
            f"1,2,0,1,2,0\t{err_sample}\t{ev_sample}",
            diagnostic=True,
            evidence=True,
        )
        assert result is not None
        self.assertEqual(result.first_error, "RSC-005 in 'OPS/c2.xhtml' line 9")
        self.assertEqual(
            result.finding,
            {
                "code": "RSC-016",
                "severity": "FATAL",
                "member": "OPS/c1.xhtml",
                "line": 2,
            },
        )

    def test_run_epubcheck_passes_evidence_to_daemon_pool(self) -> None:
        finding = {
            "code": "RSC-016",
            "severity": "FATAL",
            "member": "ch1.xhtml",
            "line": 3,
        }
        expected = CheckResult(1, 0, 0, finding=finding)
        with mock.patch("bindery.validate._daemon_pool") as pool:
            pool.check.return_value = (expected, False)
            res = run_epubcheck(_BOOK, evidence=True)
        self.assertIs(res, expected)
        self.assertEqual(pool.check.call_args.kwargs.get("evidence"), True)

    def test_run_epubcheck_handles_subprocess_unicode_error(self) -> None:
        # Issue #247: non-UTF-8 output or UnicodeDecodeError must return None
        # instead of crashing run_repair with a traceback.
        with mock.patch("bindery.validate._daemon_pool") as pool:
            pool.check.return_value = (None, False)
            with mock.patch(
                "bindery.validate.subprocess.run",
                side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
            ):
                self.assertIsNone(run_epubcheck(_BOOK))


class TestFirstFinding(unittest.TestCase):
    """Direct unit coverage for _checks.first_finding and counts_from_json
    with evidence=True (issue #249)."""

    def test_first_fatal_or_error_with_location_and_line(self) -> None:
        from bindery._checks import counts_from_json, first_finding

        messages = [
            {
                "severity": "WARNING",
                "ID": "RSC-017",
                "locations": [{"path": "a.xhtml", "line": 1}],
            },
            {
                "severity": "FATAL",
                "ID": "RSC-016",
                "locations": [{"path": "OEBPS/ch1.xhtml", "line": 14}],
            },
            {
                "severity": "ERROR",
                "ID": "RSC-005",
                "locations": [{"path": "OEBPS/ch2.xhtml", "line": 8}],
            },
        ]
        expected = {
            "code": "RSC-016",
            "severity": "FATAL",
            "member": "OEBPS/ch1.xhtml",
            "line": 14,
        }
        self.assertEqual(first_finding(messages), expected)
        raw = json.dumps(
            {
                "checker": {"nFatal": 1, "nError": 1, "nWarning": 1},
                "messages": messages,
            }
        )
        res = counts_from_json(raw, evidence=True)
        assert res is not None
        self.assertEqual(res.finding, expected)
        self.assertIsNone(counts_from_json(raw, evidence=False).finding)

    def test_unlocated_and_non_positive_or_bool_lines(self) -> None:
        from bindery._checks import first_finding

        self.assertEqual(
            first_finding([{"severity": "ERROR", "ID": "OPF-030", "locations": []}]),
            {"code": "OPF-030", "severity": "ERROR", "member": None},
        )
        self.assertEqual(
            first_finding(
                [
                    {
                        "severity": "ERROR",
                        "ID": "RSC-005",
                        "locations": [{"path": "c1.xhtml", "line": 0}],
                    }
                ]
            ),
            {"code": "RSC-005", "severity": "ERROR", "member": "c1.xhtml"},
        )
        self.assertEqual(
            first_finding(
                [
                    {
                        "severity": "ERROR",
                        "ID": "RSC-005",
                        "locations": [{"path": "c1.xhtml", "line": True}],
                    }
                ]
            ),
            {"code": "RSC-005", "severity": "ERROR", "member": "c1.xhtml"},
        )

    def test_invalid_ids_and_warnings_only_return_none(self) -> None:
        from bindery._checks import first_finding

        self.assertIsNone(first_finding("not-a-list"))
        self.assertIsNone(
            first_finding([{"severity": "WARNING", "ID": "RSC-017", "locations": []}])
        )
        self.assertIsNone(
            first_finding([{"severity": "ERROR", "ID": "bad-id", "locations": []}])
        )
        self.assertEqual(
            first_finding(
                [
                    {"severity": "ERROR", "ID": "bad", "locations": []},
                    {
                        "severity": "ERROR",
                        "ID": "RSC-007",
                        "locations": [{"path": "x.xhtml"}],
                    },
                ]
            ),
            {"code": "RSC-007", "severity": "ERROR", "member": "x.xhtml"},
        )


if __name__ == "__main__":
    unittest.main()
