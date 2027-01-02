"""CLI-level safety tests: the gate must not be bypassed when epubcheck fails or when
the lossy strip leaves fatals behind, a corrupt book must not abort a library sweep,
the single-file repair must write the exact bytes the gate accepted (flags included)
and label partial output honestly, and candidate selection must refuse --only fatals
without an audit."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
import zlib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import _cli_workbench, _doctor, cli, epub, fastsweep
from bindery._reports import write_json
from bindery.cli import (
    _load_audit,
    _phase1_decisions,
    _phase1_status,
    build_parser,
    main,
    process_book,
)
from bindery.epub import RepairFlags, RepairReport
from bindery.validate import CheckResult, OracleTimeout
from tests.helpers import fake_repair, gate_verdict, write_zip

try:
    import html5lib  # noqa: F401

    HAVE_HTML5LIB = True
except ImportError:
    HAVE_HTML5LIB = False

# Unclosed <p> tags: only --reserialize can repair this document.
BROKEN_CONTENT = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
    "<p>one<p>two&nbsp;three</body></html>"
)


_ISOLATED_XDG_DIR: tempfile.TemporaryDirectory[str] | None = None
_XDG_PATCHER = None


def setUpModule() -> None:
    # Issue #249: isolate ambient ~/.config/bindery/config.ini so a host
    # configured with `oracle = epubveri` never leaks into CLI tests.
    global _ISOLATED_XDG_DIR, _XDG_PATCHER
    _ISOLATED_XDG_DIR = tempfile.TemporaryDirectory(prefix="bindery_test_xdg_")
    _XDG_PATCHER = mock.patch.dict(
        os.environ, {"XDG_CONFIG_HOME": _ISOLATED_XDG_DIR.name}
    )
    _XDG_PATCHER.start()


def tearDownModule() -> None:
    global _ISOLATED_XDG_DIR, _XDG_PATCHER
    if _XDG_PATCHER is not None:
        _XDG_PATCHER.stop()
        _XDG_PATCHER = None
    if _ISOLATED_XDG_DIR is not None:
        _ISOLATED_XDG_DIR.cleanup()
        _ISOLATED_XDG_DIR = None


def build(path: Path) -> None:
    write_zip(
        path,
        (
            ("mimetype", "application/epub+zip"),
            ("OEBPS/c1.xhtml", BROKEN_CONTENT),
        ),
        compression=zipfile.ZIP_DEFLATED,
    )


class TestEpubcheckFailureIsError(unittest.TestCase):
    def test_failed_epubcheck_is_error_not_unvalidated(self):
        # If epubcheck crashes or its output cannot be parsed, the gate has not
        # accepted anything, so the outcome must never look applicable.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            with mock.patch("bindery.cli.run_epubcheck", return_value=None):
                o = process_book(src, Path(td), validate=True)
        self.assertEqual(o.status, "error")

    def test_epubcheck_timeout_is_named_in_the_summary(self):
        # Issue #15: a double timeout raises the distinct exception; the
        # summary must separate the timing flake from real oracle failures.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            with mock.patch(
                "bindery.cli.run_epubcheck", side_effect=OracleTimeout("slow")
            ):
                o = process_book(src, Path(td), validate=True)
        self.assertEqual(o.status, "error")
        self.assertIn("(epubcheck timeout)", o.summary)
        self.assertNotIn("epubcheck failed", o.summary)


class TestStripPaginationGate(unittest.TestCase):
    def _strip_verdict(self, before, after):
        report = RepairReport(fixes={"stripped_pagination": 5})
        return gate_verdict(report, before, after, RepairFlags(strip_pagination=True))

    def test_still_fatal_book_is_partial_not_accept(self):
        # Regression: no_worse used to overwrite the gate's verdict outright, so a
        # book going 3 fatals -> 1 fatal was accepted, and library --apply replaced
        # a book that still does not open.
        o = self._strip_verdict(CheckResult(3, 0, 0), CheckResult(1, 0, 0))
        self.assertEqual(o.status, "partial")

    def test_no_measurable_gain_on_clean_book_still_accepts(self):
        o = self._strip_verdict(CheckResult(0, 0, 0), CheckResult(0, 0, 0))
        self.assertEqual(o.status, "accept")

    def test_regression_still_rejects(self):
        o = self._strip_verdict(CheckResult(0, 0, 0), CheckResult(0, 2, 0))
        self.assertEqual(o.status, "reject")


class TestStripWatermarkGate(unittest.TestCase):
    """--strip-watermarks' gated apply path: the analogue of the pagination
    gate test, asserted nowhere until now (reported 2026-09-08)."""

    def _strip_verdict(self, before, after):
        report = RepairReport(fixes={"stripped_watermarks": 2})
        return gate_verdict(report, before, after, RepairFlags(strip_watermarks=True))

    def test_identical_counts_accept_via_no_worse(self) -> None:
        # the strip's gain is invisible to epubcheck: identical counts pass
        o = self._strip_verdict(CheckResult(0, 0, 0), CheckResult(0, 0, 0))
        self.assertEqual(o.status, "accept")

    def test_still_fatal_book_is_partial_not_accept(self) -> None:
        o = self._strip_verdict(CheckResult(3, 0, 0), CheckResult(1, 0, 0))
        self.assertEqual(o.status, "partial")

    def test_regression_rejects(self) -> None:
        o = self._strip_verdict(CheckResult(0, 1, 0), CheckResult(0, 2, 0))
        self.assertEqual(o.status, "reject")


class TestLibrarySurvivesCorruptEpub(unittest.TestCase):
    def test_sweep_continues_past_a_bad_zip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "Author" / "Bad (1)" / "bad.epub"
            bad.parent.mkdir(parents=True)
            bad.write_bytes(b"not a zip")
            good = root / "Author" / "Book (2)" / "book.epub"
            good.parent.mkdir(parents=True)
            build(good)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["library", td, "--no-validate"])
        # the bad book is reported and counted, the good one is still processed,
        # and the exit code says the sweep saw trouble
        self.assertEqual(rc, 2)
        self.assertIn("unreadable", out.getvalue())
        self.assertIn("ACCEPT", out.getvalue())

    def test_repair_reports_a_bad_zip_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "bad.epub"
            src.write_bytes(b"not a zip")
            err = io.StringIO()
            with redirect_stderr(err):
                rc = main(["repair", str(src), "--no-validate"])
        self.assertEqual(rc, 1)
        self.assertIn("cannot read", err.getvalue())


class TestLibrarySurvivesUnexpectedCrash(unittest.TestCase):
    def test_sweep_converts_a_crashing_book_to_an_error_verdict(self):
        # v0.61.1's crash guard: an unexpected exception inside the per-book
        # repair used to escape as a run-killing traceback (the 2026-11-03
        # hex-ref href crash cost a whole-library --all sweep its report).
        # One book's bug is that book's error verdict, not the run's.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            crasher = root / "Author" / "Crash (1)" / "crash.epub"
            crasher.parent.mkdir(parents=True)
            build(crasher)
            good = root / "Author" / "Book (2)" / "book.epub"
            good.parent.mkdir(parents=True)
            build(good)
            real = process_book

            def flaky(src, *a, **k):
                if src.name == "crash.epub":
                    raise ValueError("int('x2013', 16)")
                return real(src, *a, **k)

            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.process_book", side_effect=flaky),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(["library", td, "--no-validate"])
        self.assertEqual(rc, 2)
        self.assertIn("crash (ValueError)", out.getvalue())
        self.assertIn("ACCEPT", out.getvalue())


class TestRepairPartialLabel(unittest.TestCase):
    def setUp(self):
        checker = mock.patch("bindery.cli.epubcheck_available", return_value=True)
        checker.start()
        self.addCleanup(checker.stop)

    def test_partial_output_is_labeled_not_repaired(self):
        # The file is worth writing (fewer fatals), but the old "repaired:" line read
        # as fixed when the book still had fatals.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            results = [CheckResult(3, 0, 0), CheckResult(1, 0, 0)]
            out = io.StringIO()
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
            ):
                rc = main(["repair", str(src), str(dst)])
            self.assertEqual(rc, 0)
            self.assertTrue(dst.exists())
        self.assertIn("PARTIAL", out.getvalue())
        self.assertNotIn("repaired:", out.getvalue())


class TestRepairSetupAndOutput(unittest.TestCase):
    def test_clean_book_still_requires_the_selected_validator(self):
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("bindery.cli.epubcheck_available", return_value=False),
            redirect_stderr(io.StringIO()) as errors,
        ):
            src = Path(td) / "clean.epub"
            _phase1_book(src, broken=False)
            self.assertEqual(main(["repair", str(src), "--oracle", "epubcheck"]), 1)
        self.assertIn("epubcheck not found", errors.getvalue())

    def test_bad_output_path_is_a_clean_failure(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            for dst in (Path(td), Path(td) / "missing" / "out.epub"):
                with self.subTest(dst=dst), redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(
                        main(
                            ["repair", str(src), str(dst), "--force", "--no-validate"]
                        ),
                        1,
                    )
                    self.assertIn("cannot write", errors.getvalue())

    def test_failed_before_measurement_skips_the_candidate_measurement(self):
        for failure in (None, OracleTimeout("slow")):
            with tempfile.TemporaryDirectory() as td:
                src = Path(td) / "in.epub"
                build(src)
                with mock.patch(
                    "bindery.cli.run_epubcheck", side_effect=[failure]
                ) as oracle:
                    outcome = process_book(src, Path(td), validate=True)
                self.assertEqual(outcome.status, "error")
                oracle.assert_called_once()

    def test_empty_audit_and_phase3_id_lists_are_usage_errors(self):
        for argv in (
            ["audit", "all", "--id", ""],
            ["audit", "all", ".", "--id", "1"],
            ["run", "phase3", "--ids", " , , "],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(main(argv), 2)
                self.assertIn("--id", errors.getvalue())


class TestRepairDiffEntries(unittest.TestCase):
    def test_diff_lists_archive_entry_changes_without_reading_binary_assets(self):
        container = (
            '<container><rootfiles><rootfile full-path="book.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>'
        )

        def make_archive(path, chapter, content, extra):
            opf = (
                '<package><manifest><item id="c" href="' + chapter + '" '
                'media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c"/></spine></package>'
            )
            write_zip(
                path,
                [
                    ("book.opf", opf),
                    (chapter, content),
                    ("unchanged.png", b"image"),
                    *extra,
                ],
            )

        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            make_archive(
                src,
                "old chapter",
                "Before",
                [("stub.xhtml", "Stub"), ("cover.raw", b"a")],
            )
            make_archive(
                dst,
                "old_chapter",
                "After",
                [("META-INF/container.xml", container), ("cover.png", b"a")],
            )
            source_read = zipfile.ZipFile.read

            def read_text(archive, name, *args, **kwargs):
                self.assertNotIn(name, {"unchanged.png", "cover.raw", "cover.png"})
                return source_read(archive, name, *args, **kwargs)

            with (
                mock.patch.object(zipfile.ZipFile, "read", read_text),
                redirect_stdout(io.StringIO()) as output,
            ):
                cli._print_repair_diff(
                    src,
                    dst,
                    renames={"old chapter": "old_chapter", "cover.raw": "cover.png"},
                )
        text = output.getvalue()
        self.assertIn("Renamed old chapter -> old_chapter", text)
        self.assertIn("--- a/old chapter\n+++ b/old_chapter", text)
        self.assertIn("-Before\n+After", text)
        self.assertIn("--- a/stub.xhtml\n+++ /dev/null", text)
        self.assertIn("--- /dev/null\n+++ b/META-INF/container.xml", text)
        self.assertIn("Renamed cover.raw -> cover.png", text)


class TestWorkflowSetupAndReports(unittest.TestCase):
    def test_failed_doctor_probe_is_listed_as_a_problem(self):
        aborted = _doctor.subprocess.CompletedProcess(
            ["epubcheck"], 1, "", "could not open jar"
        )
        with (
            mock.patch.object(_doctor, "epubcheck_available", return_value=True),
            mock.patch.object(_doctor.subprocess, "run", return_value=aborted),
            mock.patch.object(_doctor, "probe_epubveri", return_value=None),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(main(["doctor"]), 0)
        self.assertIn(
            "epubcheck is on PATH but its version probe failed.", out.getvalue()
        )

    def test_sweep_can_display_an_absolute_book_under_a_relative_root(self):
        path = Path("/tmp/scanned/book.epub")
        for sweep, kwargs in (
            (cli._sweep_select, {}),
            (cli._sweep_select_parallel, {"workers": 2}),
        ):
            with (
                self.subTest(sweep=sweep.__name__),
                mock.patch.object(cli, "_measure", return_value=CheckResult(0, 1, 0)),
                mock.patch.object(cli, "tqdm") as progress,
            ):
                candidates = sweep([path], "all", Path("."), {}, quiet=False, **kwargs)
                self.assertEqual(next(candidates), path)
                candidates.close()
                progress.write.assert_called()
                if kwargs:
                    progress.return_value.close.assert_called_once()

    def test_phase1_checks_setup_before_audit(self):
        with tempfile.TemporaryDirectory() as td:
            build(Path(td) / "fixture.epub")
            for options in ([], ["--apply-lossy", "--backup", f"{td}/backups"]):
                with (
                    self.subTest(options=options),
                    mock.patch.object(cli, "epubcheck_available", return_value=False),
                    mock.patch.object(cli, "_run_phase1_audit") as audit,
                    redirect_stderr(io.StringIO()) as errors,
                ):
                    self.assertEqual(
                        main(["run", "phase1", td, "--oracle", "epubcheck", *options]),
                        1,
                    )
                    audit.assert_not_called()
                    self.assertIn("error:", errors.getvalue())

    def test_failed_stage2_setup_does_not_emit_a_phase_summary(self):
        with tempfile.TemporaryDirectory() as td:
            book, report = Path(td) / "fixture.epub", Path(td) / "report.json"
            build(book)
            for phase, options in (("phase1", [td]), ("phase3", ["--ids", "1"])):
                with (
                    self.subTest(phase=phase),
                    mock.patch.object(
                        cli, "resolve_library_root", return_value=Path(td)
                    ),
                    mock.patch.object(cli, "_epubs_for_ids", return_value=[book]),
                    mock.patch.object(cli, "epubcheck_available", return_value=True),
                    mock.patch.object(cli, "_run_phase1_audit", return_value=([], 0)),
                    mock.patch.object(cli, "_repair_sweep", return_value=({}, 1)),
                    redirect_stdout(io.StringIO()) as out,
                ):
                    self.assertEqual(
                        main(["run", phase, *options, "--json", str(report)]), 1
                    )
                    self.assertNotIn("SUMMARY", out.getvalue())
                    self.assertFalse(report.exists())

    def test_phase_report_write_keeps_previous_bytes_when_serialization_fails(self):
        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "report.json"
            report.write_text('{"previous":true}\n')
            with self.assertRaises(TypeError):
                write_json(report, {"partial": 1, "invalid": object()})
            self.assertEqual(report.read_text(), '{"previous":true}\n')
            self.assertEqual(list(Path(td).iterdir()), [report])
            write_json(report, {"updated": True})
            self.assertEqual(json.loads(report.read_text()), {"updated": True})

    def test_audit_rejects_ids_outside_the_database_range(self):
        with (
            mock.patch.object(cli, "run_single") as scan,
            redirect_stderr(io.StringIO()) as errors,
        ):
            rc = main(["audit", "all", "--id", str(2**63)])
        self.assertEqual(rc, 2)
        self.assertIn("out of range", errors.getvalue())
        scan.assert_not_called()

    def test_corrupt_config_is_preserved_with_a_remediation_hint(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "bindery" / "config.ini"
            config.parent.mkdir()
            for original in (b"missing section header", b"\xff"):
                config.write_bytes(original)
                with (
                    self.subTest(original=original),
                    mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": td}),
                    redirect_stderr(io.StringIO()) as errors,
                ):
                    self.assertEqual(main(["config", "--oracle", "epubcheck"]), 1)
                    self.assertIn("Fix the file or move it aside", errors.getvalue())
                self.assertEqual(config.read_bytes(), original)

    def test_failed_epubveri_report_exposes_exit_status(self):
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(cli, "find_epubveri", return_value="epubveri"),
            mock.patch.object(
                cli.subprocess,
                "run",
                return_value=cli.subprocess.CompletedProcess(["epubveri"], 2, "", ""),
            ),
            redirect_stderr(io.StringIO()) as errors,
        ):
            book, report = Path(td) / "fixture.epub", Path(td) / "report.json"
            build(book)
            self.assertEqual(
                main(
                    ["repair", str(book), "--oracle", "epubveri", "--json", str(report)]
                ),
                1,
            )
            self.assertEqual(json.loads(report.read_text())["status"], "error")
            self.assertEqual(json.loads(report.read_text())["error"], "epubveri exit 2")
            self.assertIn("epubveri exit 2", errors.getvalue())


class TestRepairRefusesOverwrite(unittest.TestCase):
    def test_existing_output_needs_force(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            dst.write_bytes(b"precious")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["repair", str(src), str(dst), "--no-validate"])
                self.assertEqual(rc, 1)
                self.assertEqual(dst.read_bytes(), b"precious")
                rc = main(["repair", str(src), str(dst), "--no-validate", "--force"])
            self.assertEqual(rc, 0)
            self.assertNotEqual(dst.read_bytes(), b"precious")

    def test_json_report_refused_on_input(self):
        # Issue #193: the report writer resolves aliases, so a report pointed
        # at the source (directly or through a symlink) would replace the
        # input with its own JSON while the console said nothing was written.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            original = src.read_bytes()
            alias = Path(td) / "alias.epub"
            alias.symlink_to(src)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                for report in (src, alias):
                    with self.subTest(report=report):
                        rc = main(
                            [
                                "repair",
                                str(src),
                                "--no-validate",
                                "--json",
                                str(report),
                            ]
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(src.read_bytes(), original)
                errors = [
                    s for s in err.getvalue().splitlines() if s.startswith("error:")
                ]
            self.assertEqual(len(errors), 2)
            self.assertIn("input EPUB", errors[0])

    def test_json_report_refused_on_output(self):
        # The repaired output and the report are emitted independently, so a
        # shared path would let the report replace the freshly written EPUB
        # (issue #193). The refusal fires before either is written.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            original = src.read_bytes()
            dst = Path(td) / "out.epub"
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(
                    [
                        "repair",
                        str(src),
                        str(dst),
                        "--no-validate",
                        "--force",
                        "--json",
                        str(dst),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertFalse(dst.exists())
            self.assertEqual(src.read_bytes(), original)
            self.assertIn("output EPUB", err.getvalue())


class TestReportPreflight(unittest.TestCase):
    """Issue #250: a report that cannot be written stops the run before the
    sweep, and one failed report never costs the other."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "lib"
        self.root.mkdir()
        build(self.root / "book.epub")

    def _main(self, *argv):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            return main([str(a) for a in argv]), err.getvalue()

    def test_bad_destinations_stop_before_any_book(self):
        lib = ("library", self.root, "--no-validate", "--only", "all")
        sweep = ("fast-sweep", self.root)
        for flag, argv in (
            ("--json", lib),
            ("--manual-list", lib),
            ("--out", sweep),
            ("--oracle-out", (*sweep, "--epubveri")),
            ("--output", ("observe", self.root, "--no-preview")),
            ("--json", ("run", "phase1", self.root)),
        ):
            for bad in (self.base / "missing" / "r", self.base):
                with (
                    self.subTest(argv=argv[0], flag=flag, bad=bad.name),
                    mock.patch("bindery.cli.process_book") as repair,
                    mock.patch("bindery.fastsweep.run") as jvm,
                    mock.patch("bindery.observe.run_census") as census,
                    mock.patch("bindery.observe.shutil.which", return_value="java"),
                    mock.patch("bindery.cli._run_phase1_audit") as audit,
                    mock.patch("bindery.cli.epubcheck_available", return_value=True),
                ):
                    rc, err = self._main(*argv, flag, bad)
                    self.assertEqual(rc, 1)
                    self.assertIn(f"cannot write {flag}", err)
                    for work in (repair, jvm, census, audit):
                        work.assert_not_called()

    def test_failed_manual_list_still_writes_the_json(self):
        report, listing = self.base / "r.json", self.base / "manual.txt"

        def deny(path, text):
            raise PermissionError(13, "denied", str(path))

        with mock.patch("bindery.cli.write_text", side_effect=deny):
            rc, err = self._main(
                "library", self.root, "--no-validate", "--only", "all",
                "--json", report, "--manual-list", listing,
            )  # fmt: skip
        self.assertEqual(rc, 1)
        self.assertIn("cannot write --manual-list", err)
        self.assertEqual(len(json.loads(report.read_text())["books"]), 1)

    def test_text_reports_replace_whole_and_reach_devices(self):
        from bindery._reports import write_text

        target = self.base / "out.csv"
        target.write_text("previous")
        with (
            mock.patch("bindery._reports.os.replace", side_effect=OSError("disk")),
            self.assertRaises(OSError),
        ):
            write_text(target, "next")
        self.assertEqual(target.read_text(), "previous")
        self.assertEqual(
            sorted(p.name for p in self.base.iterdir()), ["lib", "out.csv"]
        )
        write_text(target, "next")
        self.assertEqual(target.read_text(), "next")
        write_text(Path(os.devnull), "ignored")
        self.assertFalse(Path(os.devnull).is_file())


class TestAuditOptionOrder(unittest.TestCase):
    """Issue #251: usage errors outrank the Calibre lock, ids run once."""

    def _audit(self, *argv, running=False):
        err = io.StringIO()
        with (
            mock.patch("bindery.cli._calibre_running", return_value=running) as lock,
            mock.patch("bindery.cli.run_single", return_value=0) as single,
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            rc = main(["audit", "all", *argv])
        return rc, [c.args[0] for c in single.call_args_list], lock, err.getvalue()

    def test_usage_errors_come_before_the_lock(self):
        for argv in (
            ("--min-chars", "50000", "--thin-chars", "1000"),
            (".", "--id", "1"),
            ("--id", ","),
            ("--id", "x"),
            ("--id", "1,2", "--json", "r.json"),
        ):
            with self.subTest(argv=argv):
                rc, audited, lock, _ = self._audit(*argv, "--tag", "F", running=True)
                self.assertEqual((rc, audited), (2, []))
                lock.assert_not_called()
        rc, audited, _, err = self._audit("--id", "1", "--tag", "F", running=True)
        self.assertEqual((rc, audited), (1, []))
        self.assertIn("audit --tag", err)

    def test_repeated_ids_audit_once_in_order(self):
        self.assertEqual(self._audit("--id", "3,1,3,01")[:2], (0, [3, 1]))
        self.assertEqual(self._audit("--id", "1,1", "--json", "r.json")[:2], (0, [1]))
        # A bad id is reported and the good ones still run, as before.
        self.assertEqual(self._audit("--id", "x,1")[:2], (2, [1]))


class TestValidatedBytesReachTheInstall(unittest.TestCase):
    """Issue #319: the run installs only the candidate the gate accepted, and
    only over the source bytes it measured. Swaps keep the file size, so only
    a digest can notice them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "lib"
        self.root.mkdir()
        self.book = self.root / "book.epub"
        build(self.book)
        self.original = self.book.read_bytes()
        self.swapped = self.original[:-1] + b"X"
        checker = mock.patch("bindery.cli.epubcheck_available", return_value=True)
        checker.start()
        self.addCleanup(checker.stop)

    def _library(self, oracle, *extra):
        report = self.base / "r.json"
        with (
            mock.patch("bindery.cli.run_epubcheck", side_effect=oracle) as check,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            rc = main(
                ["library", str(self.root), "--apply", "--json", str(report), *extra]
            )
        return rc, json.loads(report.read_text())["books"][0], check

    @staticmethod
    def _counts(path):
        return CheckResult(0, 0 if path.name == "repaired.epub" else 1, 0)

    def test_applied_record_names_both_digests(self):
        rc, record, _ = self._library(lambda path, **_: self._counts(path))
        self.assertEqual((rc, record["applied"]), (0, True))
        self.assertEqual(
            record["source_sha256"], hashlib.sha256(self.original).hexdigest()
        )
        self.assertEqual(
            record["candidate_sha256"],
            hashlib.sha256(self.book.read_bytes()).hexdigest(),
        )

    def test_swap_during_validation_is_never_overwritten_or_backed_up(self):
        def oracle(path, **_):
            if path.name == "repaired.epub":
                self.book.write_bytes(self.swapped)
            return self._counts(path)

        backups = self.base / "backups"
        for extra in ((), ("--backup", str(backups))):
            with self.subTest(extra=extra):
                self.book.write_bytes(self.original)
                rc, record, _ = self._library(oracle, *extra)
                self.assertEqual((rc, record["status"]), (2, "error"))
                self.assertFalse(record["applied"])
                self.assertIn("changed since it was validated", record["summary"])
                self.assertEqual(self.book.read_bytes(), self.swapped)
                self.assertEqual([p.name for p in self.root.iterdir()], ["book.epub"])
                self.assertEqual([p for p in backups.rglob("*") if p.is_file()], [])
                kept = Path(record["summary"].rpartition("kept at ")[2])
                self.addCleanup(shutil.rmtree, kept.parent)
                self.assertEqual(
                    record["candidate_sha256"],
                    hashlib.sha256(kept.read_bytes()).hexdigest(),
                )

    def test_candidate_altered_after_validation_is_refused(self):
        def oracle(path, **_):
            if path.name == "repaired.epub":
                path.write_bytes(b"not what was hashed")
            return self._counts(path)

        rc, record, _ = self._library(oracle)
        self.assertEqual((rc, record["status"]), (2, "error"))
        self.assertIn("the repaired candidate changed", record["summary"])
        kept = Path(record["summary"].rpartition("kept at ")[2])
        self.addCleanup(shutil.rmtree, kept.parent)
        self.assertEqual(self.book.read_bytes(), self.original)

    def test_swap_after_the_sweep_is_measured_again(self):
        def oracle(path, **_):
            if path == self.book:
                self.book.write_bytes(self.swapped)
                return CheckResult(5, 5, 5)
            return self._counts(path)

        # The sweep's counts describe bytes that are gone, so the gate reads
        # the snapshot of what is there now.
        _, record, check = self._library(oracle, "--sweep", "--only", "all")
        self.assertEqual(record["before"]["fatals"], 0)
        self.assertEqual(
            [call.args[0].name for call in check.call_args_list],
            ["book.epub", "source.epub", "repaired.epub"],
        )

    def test_stale_census_counts_never_reach_the_gate(self):
        # The CSV claims five fatals; the bytes on disk are clean and the
        # candidate regresses, which the stale counts would have accepted.
        census = self.base / "census.csv"
        census.write_text(f"5,5,0,{self.book.resolve()}\n")

        def oracle(path, **_):
            return CheckResult(1 if path.name == "repaired.epub" else 0, 0, 0)

        rc, record, _ = self._library(oracle, "--audit", str(census))
        self.assertEqual((rc, record["status"]), (2, "reject"))
        self.assertEqual(self.book.read_bytes(), self.original)


class TestRepairForceAtomicWrite(unittest.TestCase):
    """Issue #200: a forced replacement stages the accepted bytes beside the
    destination and installs them with a rename; a copy that dies mid-write
    must leave the previous file byte-identical (or a fresh destination
    absent) and no staging file behind."""

    _copyfile = staticmethod(shutil.copyfile)

    @classmethod
    def _explode(cls, new_file, tmp):
        if not tmp.name.endswith(".bindery.tmp"):
            return cls._copyfile(new_file, tmp)  # the source snapshot
        tmp.write_bytes(b"XXXXXXXX")
        raise OSError(28, "No space left on device")

    def test_failed_copy_leaves_existing_destination_intact(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            dst = Path(td) / "out.epub"
            dst.write_bytes(b"precious original bytes")
            with (
                mock.patch(
                    "bindery.library.shutil.copyfile", side_effect=self._explode
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
            ):
                rc = main(["repair", str(src), str(dst), "--no-validate", "--force"])
            self.assertEqual(rc, 1)
            self.assertEqual(dst.read_bytes(), b"precious original bytes")
            self.assertIn("cannot write", err.getvalue())
            self.assertEqual(
                sorted(p.name for p in Path(td).iterdir()), ["in.epub", "out.epub"]
            )

    def test_failed_copy_leaves_fresh_destination_absent(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            dst = Path(td) / "out.epub"
            with (
                mock.patch(
                    "bindery.library.shutil.copyfile", side_effect=self._explode
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc = main(["repair", str(src), str(dst), "--no-validate", "--force"])
            self.assertEqual(rc, 1)
            self.assertFalse(dst.exists())
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["in.epub"])

    def test_symlinked_destination_keeps_referent_semantics(self):
        # The replaced copyfile wrote through a symlinked destination
        # (referent updated, link preserved); the staged rename keeps that
        # contract by installing at the referent.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            real = Path(td) / "real.epub"
            real.write_bytes(b"precious")
            dst = Path(td) / "link.epub"
            dst.symlink_to(real)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["repair", str(src), str(dst), "--no-validate", "--force"])
            self.assertEqual(rc, 0)
            self.assertTrue(dst.is_symlink())
            self.assertNotEqual(real.read_bytes(), b"precious")
            self.assertEqual(dst.read_bytes(), real.read_bytes())
            self.assertEqual(
                sorted(p.name for p in Path(td).iterdir()),
                ["in.epub", "link.epub", "real.epub"],
            )


class TestReportDestinationCollisions(unittest.TestCase):
    """Issue #193 across the report-writing verbs: a report destination that
    resolves onto a book the verb reads (or onto the repair output) is a
    usage error refused before any work runs. The shared rule lives in
    _reports.report_collision, whose resolved-path comparison matches the
    writer's alias-following behavior."""

    def test_library_refuses_json_and_manual_list_on_scanned_book(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            original = book.read_bytes()
            for option in ("--json", "--manual-list"):
                with (
                    self.subTest(option=option),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()) as err,
                ):
                    rc = main(["library", td, "--no-validate", option, str(book)])
                    self.assertEqual(rc, 1)
                    self.assertEqual(book.read_bytes(), original)
                self.assertIn("scanned EPUB", err.getvalue())

    def test_phase1_refuses_json_on_scanned_book(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            original = book.read_bytes()
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["run", "phase1", td, "--json", str(book)])
            self.assertEqual(rc, 1)
            self.assertEqual(book.read_bytes(), original)
            self.assertIn("scanned EPUB", err.getvalue())

    def test_phase3_refuses_json_on_scoped_book(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            original = book.read_bytes()
            with (
                mock.patch("bindery.cli.resolve_library_root", return_value=Path(td)),
                mock.patch.object(cli, "_epubs_for_ids", return_value=[book]),
                mock.patch.object(cli, "_repair_sweep") as sweep,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
            ):
                rc = main(["run", "phase3", "--ids", "1", "--json", str(book)])
            self.assertEqual(rc, 1)
            self.assertEqual(book.read_bytes(), original)
            self.assertIn("scoped EPUB", err.getvalue())
            sweep.assert_not_called()

    def test_library_refuses_json_on_catalogue(self):
        # Issue #213: the catalogue itself is report-protected, with and
        # without --id; a report resolving onto metadata.db would replace
        # the database wholesale.
        from tests.test_library import make_library

        with tempfile.TemporaryDirectory() as td:
            root = make_library(Path(td))
            db = root / "metadata.db"
            db_bytes = db.read_bytes()
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["library", str(root), "--no-validate", "--json", str(db)])
            self.assertEqual(rc, 1)
            self.assertEqual(db.read_bytes(), db_bytes)
            self.assertIn("library catalogue", err.getvalue())

    def test_library_refuses_json_on_catalogue_alias(self):
        from tests.test_library import make_library

        with tempfile.TemporaryDirectory() as td:
            root = make_library(Path(td))
            db = root / "metadata.db"
            db_bytes = db.read_bytes()
            alias = Path(td) / "alias.db"
            alias.symlink_to(db)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["library", str(root), "--no-validate", "--json", str(alias)])
            self.assertEqual(rc, 1)
            self.assertEqual(db.read_bytes(), db_bytes)
            self.assertIn("library catalogue", err.getvalue())

    def test_library_refuses_json_on_catalogue_with_id(self):
        from tests.test_library import make_library

        with tempfile.TemporaryDirectory() as td:
            root = make_library(Path(td))
            db = root / "metadata.db"
            db_bytes = db.read_bytes()
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(
                    [
                        "library",
                        str(root),
                        "--id",
                        "1",
                        "--no-validate",
                        "--json",
                        str(db),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertEqual(db.read_bytes(), db_bytes)
            self.assertIn("library catalogue", err.getvalue())

    def test_phase3_refuses_json_on_catalogue(self):
        from tests.test_library import make_library

        with tempfile.TemporaryDirectory() as td:
            root = make_library(Path(td))
            db = root / "metadata.db"
            db_bytes = db.read_bytes()
            with (
                mock.patch("bindery.cli.resolve_library_root", return_value=root),
                mock.patch.object(
                    cli, "_epubs_for_ids", return_value=[root / "b.epub"]
                ),
                mock.patch.object(cli, "_repair_sweep") as sweep,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
            ):
                rc = main(["run", "phase3", "--ids", "1", "--json", str(db)])
            self.assertEqual(rc, 1)
            self.assertEqual(db.read_bytes(), db_bytes)
            self.assertIn("library catalogue", err.getvalue())
            sweep.assert_not_called()

    def test_library_refuses_manual_list_colliding_with_json(self):
        # Issue #215: the two report flags sharing one destination would
        # have the second write replace the first report wholesale.
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            target = Path(td) / "report.out"
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(
                    [
                        "library",
                        td,
                        "--no-validate",
                        "--json",
                        str(target),
                        "--manual-list",
                        str(target),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertFalse(target.exists())
            self.assertIn("--json report at the same path", err.getvalue())

    def test_repair_sweep_captures_in_memory(self):
        # Issue #227: the internal phase captures ride a sink, not a temp
        # report file; the payload matches the public library --json shape
        # and no report file appears in the tree.
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            payload, rc = cli._repair_sweep(["library", td, "--no-validate"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(payload.get("books", [])), 1)
            record = payload["books"][0]
            self.assertEqual(
                list(record),
                [
                    "path",
                    "status",
                    "before",
                    "after",
                    "summary",
                    "fixes",
                    "ncx_uid_synced",
                    "watermark_refusals",
                    "source_sha256",
                    "candidate_sha256",
                    "applied",
                ],
            )
            self.assertEqual([p.name for p in Path(td).iterdir()], ["in.epub"])

    def test_audit_directory_refuses_json_on_audited_book(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            original = book.read_bytes()
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["audit", "emptytext", td, "--json", str(book)])
            self.assertEqual(rc, 2)
            self.assertEqual(book.read_bytes(), original)
            self.assertIn("audited EPUB", err.getvalue())
            self.assertNotIn("ERROR", out.getvalue())

    def test_report_collision_compares_resolved_paths(self):
        from bindery._reports import report_collision

        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            book.write_bytes(b"x")
            alias = Path(td) / "alias.epub"
            alias.symlink_to(book)
            self.assertEqual(report_collision(str(alias), (book,)), book)
            self.assertIsNone(report_collision("./elsewhere.json", (book,)))

    def test_audit_library_refuses_json_on_audited_book(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            original = book.read_bytes()
            with (
                mock.patch("bindery.audit.resolve_library_root", return_value=Path(td)),
                mock.patch("cquarry.db.CalibreDB") as db_cls,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
            ):
                db = db_cls.return_value
                db.get_all_books.return_value = [
                    {
                        "id": 5,
                        "title": "T",
                        "tags": [],
                        "languages": [],
                        "formats": ["EPUB"],
                    }
                ]
                db.get_format_path.return_value = book
                rc = main(["audit", "all", "--json", str(book)])
            self.assertEqual(rc, 2)
            self.assertEqual(book.read_bytes(), original)
            self.assertIn("audited EPUB", err.getvalue())

    def test_audit_single_refuses_json_on_audited_book(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            original = book.read_bytes()
            with (
                mock.patch("bindery.audit.resolve_library_root", return_value=Path(td)),
                mock.patch("cquarry.db.CalibreDB") as db_cls,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
            ):
                db = db_cls.return_value
                db.get_book.return_value = {
                    "id": 5,
                    "title": "T",
                    "tags": [],
                    "languages": [],
                    "formats": ["EPUB"],
                }
                db.get_format_path.return_value = book
                rc = main(["audit", "all", "--id", "5", "--json", str(book)])
            self.assertEqual(rc, 2)
            self.assertEqual(book.read_bytes(), original)
            self.assertIn("audited EPUB", err.getvalue())

    def test_library_refuses_report_on_audit_csv(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            csv_path = Path(td) / "counts.csv"
            csv_path.write_text(f"fatals,errors,warnings,path\n0,1,0,{book}\n")
            original = csv_path.read_bytes()
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(
                    [
                        "library",
                        td,
                        "--no-validate",
                        "--audit",
                        str(csv_path),
                        "--json",
                        str(csv_path),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertEqual(csv_path.read_bytes(), original)
            self.assertIn("audit CSV", err.getvalue())

    def test_observe_refuses_output_on_against_baseline(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            build(root / "in.epub")
            baseline = Path(td) / "baseline.observe"
            baseline.write_text(json.dumps({"schema": "bindery-observe-v2"}))
            original = baseline.read_bytes()
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch(
                    "bindery.observe.shutil.which", return_value="/usr/bin/java"
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = cli.run_observe(
                    build_parser().parse_args(
                        [
                            "observe",
                            str(root),
                            "--output",
                            str(baseline),
                            "--against",
                            str(baseline),
                        ]
                    )
                )
            self.assertEqual(rc, 1)
            self.assertEqual(baseline.read_bytes(), original)
            self.assertIn("--against baseline", err.getvalue())


class TestRepairProbeForm(unittest.TestCase):
    """repair without an output path is a probe (issue #7): the gate runs,
    the record carries the projection, and nothing is written anywhere; the
    old implicit "(repaired).epub" sibling was import litter in a vetted
    tree."""

    def setUp(self):
        checker = mock.patch("bindery.cli.epubcheck_available", return_value=True)
        checker.start()
        self.addCleanup(checker.stop)

    def test_accept_probe_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            jout = Path(td) / "probe.json"
            results = [CheckResult(1, 0, 0), CheckResult(0, 0, 0)]
            out = io.StringIO()
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
            ):
                rc = main(["repair", str(src), "--json", str(jout)])
            data = json.loads(jout.read_text())
            leftovers = sorted(p.name for p in Path(td).iterdir())
        self.assertEqual(rc, 0)
        self.assertEqual(leftovers, ["in.epub", "probe.json"])
        self.assertEqual(data["status"], "accept")
        self.assertFalse(data["applied"])
        self.assertIsNone(data["output"])
        self.assertEqual(data["after"]["fatals"], 0)
        self.assertIn("accept:", out.getvalue())
        self.assertIn("probe: nothing written", out.getvalue())

    def test_equal_probe_reports_the_noop_and_writes_nothing(self):
        # 'equal' is the gate's noop verdict (accepted, no measurable gain);
        # the probe must carry that status, not dress it up as repairable.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            report = RepairReport(fixes={"fix_named_entities": 1})
            out = io.StringIO()
            with (
                mock.patch("bindery.cli.repair_epub", side_effect=fake_repair(report)),
                mock.patch(
                    "bindery.cli.run_epubcheck",
                    side_effect=[CheckResult(0, 0, 0), CheckResult(0, 0, 0)],
                ),
                redirect_stdout(out),
            ):
                rc = main(["repair", str(src)])
            leftovers = sorted(p.name for p in Path(td).iterdir())
        self.assertEqual(rc, 0)
        self.assertEqual(leftovers, ["in.epub"])
        self.assertIn("equal:", out.getvalue())
        self.assertIn("probe: nothing written", out.getvalue())

    def test_equal_dst_writes_nothing(self):
        # issue #42: a DST run whose gate result is equal wrote the output
        # anyway; the probe and the library sweep write nothing on equal,
        # and the explicit-destination form was the odd one out.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            report = RepairReport(fixes={"fix_named_entities": 1})
            out = io.StringIO()
            with (
                mock.patch("bindery.cli.repair_epub", side_effect=fake_repair(report)),
                mock.patch(
                    "bindery.cli.run_epubcheck",
                    side_effect=[CheckResult(0, 0, 0), CheckResult(0, 0, 0)],
                ),
                redirect_stdout(out),
            ):
                rc = main(["repair", str(src), str(dst)])
            leftovers = sorted(p.name for p in Path(td).iterdir())
        self.assertEqual(rc, 0)
        self.assertEqual(leftovers, ["in.epub"])
        self.assertIn("equal:", out.getvalue())
        self.assertIn("nothing written", out.getvalue())

    def test_partial_probe_reports_and_writes_nothing(self):
        # A probe that would be partial is still exit 0 (the verb's own
        # contract: partial is the record's status, not a failure); the
        # point here is that the "best output" is NOT written.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            results = [CheckResult(3, 0, 0), CheckResult(1, 0, 0)]
            out = io.StringIO()
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
            ):
                rc = main(["repair", str(src)])
            leftovers = sorted(p.name for p in Path(td).iterdir())
        self.assertEqual(rc, 0)
        self.assertEqual(leftovers, ["in.epub"])
        self.assertIn("PARTIAL", out.getvalue())
        self.assertIn("probe: nothing written", out.getvalue())


class TestRepairWritesGatedBytes(unittest.TestCase):
    @unittest.skipUnless(HAVE_HTML5LIB, "html5lib not installed")
    def test_opt_in_flags_reach_the_output_file(self):
        # Regression: run_repair used to re-repair src without the opt-in flags,
        # writing a file that differed from the one the gate had validated.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            rc = main(["repair", str(src), str(dst), "--no-validate", "--reserialize"])
            self.assertEqual(rc, 0)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/c1.xhtml").decode()
        ET.fromstring(out)  # reserialize ran: the document is now well-formed


class TestRetryRejectedRepair(unittest.TestCase):
    def _run(self, *, accepted_initially=False, bisect=True):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, output, report = (
                root / name for name in ("in.epub", "out.epub", "r.json")
            )
            write_zip(
                source,
                (
                    ("mimetype", "application/epub+zip"),
                    (
                        "chapter.xhtml",
                        "<html><head><title/></head><body></body></html>",
                    ),
                ),
            )

            def measure(candidate, *_args, **_kw):
                if candidate == source:
                    return CheckResult(0, 2, 0)
                with zipfile.ZipFile(candidate) as archive:
                    content = archive.read("chapter.xhtml")
                if not accepted_initially and b"&#160;" in content:
                    return CheckResult(0, 3, 0)
                if b"<title>Unknown</title>" in content:
                    return CheckResult(0, 1, 0)
                return CheckResult(0, 2, 0)

            args = [
                "repair",
                str(source),
                str(output),
                "--fix-empty-body",
                "--fix-missing-title",
                "--json",
                str(report),
            ]
            if bisect:
                args.append("--bisect-on-reject")
            with (
                mock.patch.object(cli, "epubcheck_available", return_value=True),
                mock.patch.object(cli, "_measure", side_effect=measure) as oracle,
                redirect_stdout(io.StringIO()),
            ):
                rc = cli.main(args)
            content = None
            if output.exists():
                with zipfile.ZipFile(output) as archive:
                    content = archive.read("chapter.xhtml")
            return (
                rc,
                json.loads(report.read_text()),
                content,
                oracle.call_args_list,
                source,
            )

    def test_retries_reuse_the_original_measurement_and_write_the_accepted_bytes(self):
        rc, record, content, calls, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(record["status"], "accept")
        self.assertEqual(record["reverted_flags"], ["--fix-empty-body"])
        self.assertEqual(record["fixes"], {"fix_missing_title": 1})
        self.assertIn(b"<title>Unknown</title>", content)
        self.assertIn(b"<body></body>", content)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sum(call.args[0].name == "source.epub" for call in calls), 1)

    def test_accepted_repairs_pay_no_extra_validation_cost(self):
        rc, record, _, calls, _ = self._run(accepted_initially=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("reverted_flags", record)
        self.assertEqual(len(calls), 2)

    def test_retry_is_opt_in(self):
        rc, record, content, calls, _ = self._run(bisect=False)
        self.assertEqual(
            (rc, record["status"], content, len(calls)), (1, "reject", None, 2)
        )
        self.assertNotIn("reverted_flags", record)

    def test_replay_cap_does_not_promote_failed_candidates(self):
        from bindery._repair_options import _REPAIRS

        flags = cli._flags_from_args(
            build_parser().parse_args(["repair", "in", "--all"])
        )
        fixes = {key: 1 for spec in _REPAIRS for key in spec.counters}
        rejected = cli.Outcome(
            Path("in.epub"),
            "reject",
            CheckResult(0, 2, 0),
            CheckResult(0, 3, 0),
            "",
            fixes=fixes,
        )
        partial = cli.Outcome(
            rejected.epub, "partial", rejected.before, rejected.after, ""
        )
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(cli, "process_book", return_value=partial) as replay,
        ):
            root = Path(td)
            candidate = root / "repaired.epub"
            candidate.write_bytes(b"original candidate")
            outcome, reverted = cli._retry_rejected_repair(rejected, root, flags, None)
            self.assertEqual(candidate.read_bytes(), b"original candidate")
        self.assertIs(outcome, rejected)
        self.assertIsNone(reverted)
        self.assertEqual(replay.call_count, 6)

    def test_retry_requires_validation(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "in.epub"
            source.touch()
            with redirect_stderr(io.StringIO()) as stderr:
                rc = cli.main(
                    ["repair", str(source), "--bisect-on-reject", "--no-validate"]
                )
        self.assertEqual(rc, 1)
        self.assertIn("--bisect-on-reject requires validation", stderr.getvalue())


class TestRepairJson(unittest.TestCase):
    """repair --json: the one machine-readable gap in the four-verb CLI. The
    record speaks the library --json per-book vocabulary (status, applied,
    before/after, summary, the structured fixes/ncx_uid_synced/
    watermark_refusals fields) and lands on every processing outcome,
    including the refusals."""

    def setUp(self):
        checker = mock.patch("bindery.cli.epubcheck_available", return_value=True)
        checker.start()
        self.addCleanup(checker.stop)

    def test_accepted_repair_writes_a_record(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            jout = Path(td) / "repair.json"
            results = [CheckResult(1, 0, 0), CheckResult(0, 0, 0)]
            out = io.StringIO()
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
            ):
                rc = main(["repair", str(src), str(dst), "--json", str(jout)])
            data = json.loads(jout.read_text())
            self.assertTrue(dst.exists())
        self.assertEqual(rc, 0)
        self.assertEqual(data["mode"], "repair")
        self.assertEqual(data["status"], "accept")
        self.assertTrue(data["applied"])
        self.assertEqual(data["before"]["fatals"], 1)
        self.assertEqual(data["after"]["fatals"], 0)

    def test_masked_partial_writes_with_dst(self):
        # Issue #22's reclassification at the verb level: a still-fatal
        # gate-noop book reads partial (not equal), and an explicit DST is
        # still written, labeled PARTIAL (rc 0: the file is a real change
        # worth keeping, the label says it is not fixed).
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            jout = Path(td) / "repair.json"
            results = [CheckResult(1, 1, 0), CheckResult(1, 1, 0)]
            out = io.StringIO()
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
            ):
                rc = main(["repair", str(src), str(dst), "--json", str(jout)])
            data = json.loads(jout.read_text())
            self.assertTrue(dst.exists())
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "partial")
        self.assertTrue(data["applied"])
        self.assertIn("PARTIAL", out.getvalue())

    def test_nochange_and_reject_records_are_written(self):
        with tempfile.TemporaryDirectory() as td:
            src2 = Path(td) / "in2.epub"
            dst = Path(td) / "out.epub"
            build(src2)
            j1 = Path(td) / "n1.json"
            j2 = Path(td) / "n2.json"
            # nochange: a book the default pass cannot improve never validates
            clean = Path(td) / "clean.epub"
            with zipfile.ZipFile(clean, "w") as z:
                z.writestr(
                    "mimetype",
                    "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED,
                )
                z.writestr(
                    "META-INF/container.xml",
                    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>',
                    compress_type=zipfile.ZIP_STORED,
                )
            with redirect_stdout(io.StringIO()):
                rc1 = main(
                    [
                        "repair",
                        str(clean),
                        str(dst),
                        "--json",
                        str(j1),
                        "--reserialize",
                    ]
                )
            # reject: the mocked candidate measurement regresses
            results = [CheckResult(0, 4, 0), CheckResult(1, 2, 0)]
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(io.StringIO()),
            ):
                rc2 = main(
                    ["repair", str(src2), str(dst), "--json", str(j2), "--reserialize"]
                )
            d1 = json.loads(j1.read_text())
            d2 = json.loads(j2.read_text())
            self.assertFalse(dst.exists())  # neither path wrote the output
        self.assertEqual(rc1, 0)
        self.assertEqual(d1["status"], "nochange")
        self.assertFalse(d1["applied"])
        self.assertEqual(rc2, 1)
        self.assertEqual(d2["status"], "reject")
        self.assertFalse(d2["applied"])

    def test_evidence_names_the_rejected_candidate_finding(self):
        # Issues #226, #236: the opt-in evidence field carries the oracle's
        # first FATAL or ERROR finding from the rejected candidate (`after`)
        # measurement, never the source (`before`) measurement.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            j = Path(td) / "r.json"
            finding = {
                "code": "RSC-016",
                "severity": "FATAL",
                "member": "OEBPS/c1.xhtml",
                "line": 12,
            }
            calls = []

            def fake_run(path, *a, **kw):
                calls.append((path.name, dict(kw)))
                if len(calls) == 1:
                    return CheckResult(0, 0, 0, finding=None)
                return CheckResult(
                    1, 0, 0, finding=finding if kw.get("evidence") else None
                )

            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=fake_run),
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                rc = main(
                    [
                        "repair",
                        str(src),
                        str(dst),
                        "--json",
                        str(j),
                        "--evidence",
                        "--reserialize",
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertFalse(dst.exists())
            self.assertNotIn("evidence", calls[0][1])
            self.assertTrue(calls[1][1].get("evidence"))
            record = json.loads(j.read_text())
            self.assertEqual(record["status"], "reject")
            self.assertEqual(record["evidence"], finding)

    def test_evidence_is_absent_on_non_reject_outcomes(self):
        # Issue #249: accepted and nochange records never carry `evidence`.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            j = Path(td) / "r.json"
            results = [CheckResult(1, 0, 0), CheckResult(0, 0, 0)]
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                rc = main(
                    [
                        "repair",
                        str(src),
                        str(dst),
                        "--json",
                        str(j),
                        "--evidence",
                        "--reserialize",
                    ]
                )
            self.assertEqual(rc, 0)
            record = json.loads(j.read_text())
            self.assertEqual(record["status"], "accept")
            self.assertNotIn("evidence", record)

    def test_evidence_comes_from_the_epubveri_report(self):
        # Issue #254: the finding rides the report the gate already read.
        def report(path, fatal, items):
            return json.dumps(
                {
                    "tool": "epubveri",
                    "convention": "0.7",
                    "status": "problems" if fatal else "ok",
                    "inputs": [
                        {
                            "path": path,
                            "status": "problems" if fatal else "ok",
                            "summary": {"fatal": fatal, "error": 0, "warning": 1},
                            "items": items,
                        }
                    ],
                }
            )

        found = {"type": "finding", "code": "RSC-016", "severity": "fatal"}
        warning = {"type": "finding", "code": "OPF-003", "severity": "warning"}
        note = {"type": "note", "code": "RSC-005", "severity": "error"}
        bare = {"code": "RSC-016", "severity": "FATAL", "member": None}
        for items, expected in (
            (
                [
                    warning,
                    note,
                    found | {"location": "a.xhtml", "position": {"line": 7}},
                    found | {"location": "b.xhtml"},
                ],
                bare | {"member": "a.xhtml", "line": 7},
            ),
            ([found], bare),
            (
                [found | {"location": "a.xhtml", "position": None}],
                bare | {"member": "a.xhtml"},
            ),
            ([warning], None),
            (None, None),
        ):
            with self.subTest(items=items), tempfile.TemporaryDirectory() as td:
                src = Path(td) / "in.epub"
                build(src)
                j = Path(td) / "r.json"
                runs = []

                def run(cmd, items=items, runs=runs, **_kw):
                    runs.append(cmd)
                    fatal = len(runs) - 1
                    text = report(cmd[2], fatal, items if fatal else [])
                    return subprocess.CompletedProcess(cmd, fatal, text, "")

                with (
                    mock.patch(
                        "bindery.cli.find_epubveri", return_value="/bin/epubveri"
                    ),
                    mock.patch("bindery.validate.subprocess.run", side_effect=run),
                    redirect_stdout(io.StringIO()),
                ):
                    args = ["--oracle", "epubveri", "--json", str(j), "--evidence"]
                    rc = main(["repair", str(src), *args, "--reserialize"])
                self.assertEqual((rc, len(runs)), (1, 2))
                record = json.loads(j.read_text())
                self.assertEqual(record["status"], "reject")
                self.assertEqual(record["evidence"], expected)

    def test_evidence_with_bisect_on_reject(self):
        # Issue #249: bisect replays do not discard evidence when all replays
        # reject, and omit evidence if a replay succeeds.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            j = Path(td) / "r.json"
            finding = {
                "code": "RSC-016",
                "severity": "FATAL",
                "member": "OEBPS/c1.xhtml",
                "line": 2,
            }

            def fake_run(path, *a, **kw):
                if kw.get("evidence"):
                    return CheckResult(1, 0, 0, finding=finding)
                return CheckResult(0, 1, 0)

            # Force 2 fired opt-ins so bisect attempts replays; all replays reject.
            fake_report = RepairReport(
                fixes={"reserialized": 1, "stripped_bad_attrs": 1}
            )
            with (
                mock.patch(
                    "bindery.cli.repair_epub", side_effect=fake_repair(fake_report)
                ),
                mock.patch("bindery.cli.run_epubcheck", side_effect=fake_run),
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                rc = main(
                    [
                        "repair",
                        str(src),
                        "--json",
                        str(j),
                        "--evidence",
                        "--bisect-on-reject",
                        "--reserialize",
                        "--strip-bad-attrs",
                    ]
                )
            self.assertEqual(rc, 1)
            record = json.loads(j.read_text())
            self.assertEqual(record["status"], "reject")
            self.assertEqual(record["evidence"], finding)

    def test_evidence_is_absent_without_the_flag(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            j = Path(td) / "r.json"
            results = [CheckResult(0, 4, 0), CheckResult(1, 2, 0)]
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                rc = main(
                    ["repair", str(src), str(dst), "--json", str(j), "--reserialize"]
                )
            self.assertEqual(rc, 1)
            record = json.loads(j.read_text())
            self.assertNotIn("evidence", record)

    def test_evidence_is_null_when_counts_only(self):
        # A measurement without a located finding (the summary-regex
        # fallback, or a JSON document without messages) answers null.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            build(src)
            j = Path(td) / "r.json"
            results = [CheckResult(0, 4, 0), CheckResult(1, 2, 0)]
            with (
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                rc = main(
                    [
                        "repair",
                        str(src),
                        str(dst),
                        "--json",
                        str(j),
                        "--evidence",
                        "--reserialize",
                    ]
                )
            self.assertEqual(rc, 1)
            record = json.loads(j.read_text())
            self.assertIsNone(record["evidence"])

    def test_evidence_requires_validation(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = main(["repair", str(src), "--no-validate", "--evidence"])
        self.assertEqual(rc, 1)
        self.assertIn("--evidence requires validation", err.getvalue())

    def test_phase1_decisions_ignores_rejected_equal_errored_watermarked_books(self):
        # Issue #245: read-only run phase1 must not emit apply_lossy when the
        # watermarked book was rejected, equal, or errored; manual_watermark_repair
        # still fires on watermark_refusals regardless of status.
        for status in ("reject", "equal", "error"):
            with self.subTest(status=status):
                books = [
                    {
                        "path": "/tmp/book.epub",
                        "audit": {"status": "clean"},
                        "repair": {
                            "status": status,
                            "fixes": {"stripped_watermarks": 1},
                            "watermark_refusals": 0,
                        },
                        "status": "problem",
                    }
                ]
                self.assertEqual(_phase1_decisions(books, apply=False), [])

        # Accepted watermarked book still emits apply_lossy with watermarked count 1,
        # and a rejected book with watermark_refusals still emits manual_watermark_repair.
        mixed = [
            {
                "path": "/tmp/good.epub",
                "audit": {"status": "clean"},
                "repair": {
                    "status": "accept",
                    "fixes": {"stripped_watermarks": 1},
                    "watermark_refusals": 0,
                },
                "status": "clean",
            },
            {
                "path": "/tmp/refused.epub",
                "audit": {"status": "clean"},
                "repair": {
                    "status": "reject",
                    "fixes": {"stripped_watermarks": 1},
                    "watermark_refusals": 2,
                },
                "status": "problem",
            },
        ]
        decisions = _phase1_decisions(mixed, apply=False)
        by_kind = {d["decision"]: d for d in decisions}
        self.assertIn("apply_lossy", by_kind)
        self.assertEqual(by_kind["apply_lossy"]["books"], ["/tmp/good.epub"])
        self.assertIn("(1 watermarked)", by_kind["apply_lossy"]["detail"])
        self.assertIn("manual_watermark_repair", by_kind)
        self.assertEqual(
            by_kind["manual_watermark_repair"]["books"], ["/tmp/refused.epub"]
        )

    def test_corrupted_deflate_streams_report_unreadable_without_traceback(self):
        # Issue #242: an intact ZIP central directory with a corrupted DEFLATE
        # payload raises zlib.error on read; repair, library, library --only ncx,
        # and spine_resolution must all handle it cleanly.
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="u"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="u">1</dc:identifier><dc:title>T</dc:title></metadata>'
            '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest>'
            '<spine toc="ncx"><itemref idref="c1"/></spine></package>'
        )

        def corrupt_member(raw: bytes, offset: int) -> bytes:
            buf = bytearray(raw)
            fn_len, ex_len = struct.unpack_from("<HH", buf, offset + 26)
            for idx in range(
                offset + 30 + fn_len + ex_len, offset + 36 + fn_len + ex_len
            ):
                buf[idx] ^= 0xFF
            return bytes(buf)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base.epub"
            with zipfile.ZipFile(base, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(
                    zipfile.ZipInfo("mimetype"),
                    "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED,
                )
                z.writestr(
                    "META-INF/container.xml",
                    '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>',
                )
                z.writestr("content.opf", opf)
                z.writestr(
                    "toc.ncx",
                    '<ncx><head><meta name="dtb:uid" content="2"/></head></ncx>',
                )
                z.writestr("ch1.xhtml", "Hello world! " * 100)
            with zipfile.ZipFile(base) as z:
                opf_off = z.getinfo("content.opf").header_offset
                ch_off = z.getinfo("ch1.xhtml").header_offset
            orig = base.read_bytes()

            bad_opf = Path(td) / "bad_opf.epub"
            bad_opf.write_bytes(corrupt_member(orig, opf_off))
            with zipfile.ZipFile(bad_opf) as z:
                with self.assertRaises(zlib.error):
                    z.read("content.opf")
            self.assertIsNone(epub.spine_resolution(bad_opf))
            self.assertFalse(epub.ncx_uid_mismatch(bad_opf))

            sub = Path(td) / "lib"
            sub.mkdir()
            bad_ch = sub / "bad_ch.epub"
            bad_ch.write_bytes(corrupt_member(orig, ch_off))
            with zipfile.ZipFile(bad_ch) as z:
                with self.assertRaises(zlib.error):
                    z.read("ch1.xhtml")

            # Single-file repair: exit 1, clean stderr, JSON error record.
            rep_json = Path(td) / "repair.json"
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc_rep = main(
                    ["repair", str(bad_ch), "--no-validate", "--json", str(rep_json)]
                )
            self.assertEqual(rc_rep, 1)
            self.assertIn("cannot read", err.getvalue())
            self.assertEqual(json.loads(rep_json.read_text())["status"], "error")

            # Library sweep: unreadable (corrupt_entry), not crash (error).
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc_lib = main(["library", str(sub), "--no-validate", "--quiet"])
            self.assertEqual(rc_lib, 2)
            text = out.getvalue()
            self.assertIn("unreadable (corrupt_entry)", text)
            self.assertIn("unreadable:      1", text)
            self.assertIn("epubcheck errors:0", text)

            # library --only ncx continues past a corrupt-OPF book cleanly.
            sub_ncx = Path(td) / "lib_ncx"
            sub_ncx.mkdir()
            (sub_ncx / "bad_opf.epub").write_bytes(bad_opf.read_bytes())
            out_ncx = io.StringIO()
            with redirect_stdout(out_ncx), redirect_stderr(io.StringIO()):
                rc_ncx = main(
                    [
                        "library",
                        str(sub_ncx),
                        "--only",
                        "ncx",
                        "--no-validate",
                        "--quiet",
                    ]
                )
            self.assertEqual(rc_ncx, 0)


class TestStructuredFixRecord(unittest.TestCase):
    """The per-book records carry the fix breakdown as data, not only the
    rendered summary string: the structured-fixes roadmap box (2026-09-18),
    so consumers like CalibreQuarry's lossy-consent mirror and run phase1's
    own decisions read fix classes instead of substring-matching prose."""

    def test_library_record_carries_fix_breakdown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _phase1_book(root / "a.epub", broken=False, real_fix=True)
            jout = root / "lib.json"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = cli.run_library(
                    build_parser().parse_args(
                        ["library", str(root), "--no-validate", "--json", str(jout)]
                    )
                )
            data = json.loads(jout.read_text())
        self.assertEqual(rc, 0)
        (rec,) = data["books"]
        self.assertEqual(rec["status"], "unvalidated")
        self.assertEqual(rec["fixes"], {"fix_ncx_playorder": 2})
        self.assertFalse(rec["ncx_uid_synced"])
        self.assertEqual(rec["watermark_refusals"], 0)
        # the rendered summary stays for human eyes
        self.assertIn("fix_ncx_playorder:2", rec["summary"])

    def test_repair_json_record_carries_fix_breakdown(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            _phase1_book(src, broken=False, real_fix=True)
            jout = Path(td) / "repair.json"
            with redirect_stdout(io.StringIO()):
                rc = main(
                    ["repair", str(src), str(dst), "--no-validate", "--json", str(jout)]
                )
            data = json.loads(jout.read_text())
        self.assertEqual(rc, 0)
        self.assertEqual(
            list(data),
            [
                "mode",
                "path",
                "output",
                "status",
                "applied",
                "before",
                "after",
                "summary",
                "fixes",
                "ncx_uid_synced",
                "watermark_refusals",
                "source_sha256",
                "candidate_sha256",
            ],
        )
        self.assertEqual((data["path"], data["output"]), (str(src), str(dst)))
        self.assertTrue(data["applied"])
        self.assertIsNone(data["before"])
        self.assertIsNone(data["after"])
        self.assertEqual(data["status"], "unvalidated")
        self.assertEqual(data["fixes"], {"fix_ncx_playorder": 2})
        self.assertFalse(data["ncx_uid_synced"])
        self.assertEqual(data["watermark_refusals"], 0)

    def test_nochange_record_carries_empty_fixes(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            _phase1_book(src, broken=False)
            jout = Path(td) / "repair.json"
            with redirect_stdout(io.StringIO()):
                rc = main(
                    ["repair", str(src), str(dst), "--no-validate", "--json", str(jout)]
                )
            data = json.loads(jout.read_text())
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "nochange")
        self.assertEqual(data["fixes"], {})
        self.assertFalse(data["ncx_uid_synced"])
        self.assertEqual(data["watermark_refusals"], 0)


class TestDoctor(unittest.TestCase):
    """bindery doctor: the stranded stranger's first command. It must always
    run, never traceback, and always exit 0; the findings ARE the output."""

    def test_reports_full_toolchain(self):
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"EPUBVERI_BIN": ""}),
            mock.patch("bindery._doctor.epubcheck_available", return_value=True),
            mock.patch("bindery._doctor.shutil.which", return_value="/usr/bin/java"),
            mock.patch(
                "bindery._doctor._probe_version",
                side_effect=lambda cmd: (
                    'openjdk version "21.0.1"'
                    if cmd[0] == "java"
                    else "epubcheck v5.2.1"
                ),
            ),
            mock.patch(
                "bindery.fastsweep.find_jar",
                return_value=Path("/opt/epubcheck/epubcheck.jar"),
            ),
            mock.patch(
                "bindery._doctor.resolve_library_root", return_value=Path("/lib")
            ),
            redirect_stdout(out),
        ):
            rc = main(["doctor"])
        text = out.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("bindery doctor", text)
        self.assertIn("epubcheck:   epubcheck v5.2.1", text)
        self.assertIn(
            "epubcheck jar: /opt/epubcheck/epubcheck.jar (batch verbs ready)", text
        )
        self.assertIn("no problems found", text)

    def test_undiscoverable_jar_is_a_batch_only_problem(self):
        # Issue #197: a launcher whose version probe succeeds but whose JAR
        # path static discovery cannot parse must not read as a healthy
        # setup; the diagnostic names the EPUBCHECK_JAR remedy and ordinary
        # repair stays unaffected.
        out = io.StringIO()
        with (
            mock.patch("bindery._doctor.epubcheck_available", return_value=True),
            mock.patch(
                "bindery._doctor._probe_version", return_value="epubcheck v5.4.0"
            ),
            mock.patch(
                "bindery.fastsweep.find_jar",
                side_effect=fastsweep.FastSweepError(
                    "could not find the JAR path in the launcher"
                ),
            ),
            mock.patch("bindery._doctor.resolve_library_root", return_value=None),
            redirect_stdout(out),
        ):
            rc = main(["doctor"])
        text = out.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("epubcheck:   epubcheck v5.4.0", text, "the executable half")
        self.assertIn("epubcheck jar: not discoverable", text)
        self.assertIn("EPUBCHECK_JAR", text)
        self.assertIn("Ordinary repair does not need it", text)
        self.assertIn("1 problem(s) found", text)

    def test_unreadable_launcher_is_a_clean_discovery_failure(self):
        # The launcher read itself can fail (permissions, non-UTF-8 bytes);
        # doctor must answer that with the problem line, never a traceback.
        out = io.StringIO()
        with (
            mock.patch("bindery._doctor.epubcheck_available", return_value=True),
            mock.patch(
                "bindery._doctor._probe_version", return_value="epubcheck v5.4.0"
            ),
            mock.patch(
                "bindery.fastsweep.find_jar",
                side_effect=PermissionError(13, "Permission denied"),
            ),
            mock.patch("bindery._doctor.resolve_library_root", return_value=None),
            redirect_stdout(out),
        ):
            rc = main(["doctor"])
        text = out.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("epubcheck jar: not discoverable", text)
        self.assertIn("EPUBCHECK_JAR", text)

    def test_missing_epubcheck_skips_the_jar_probe(self):
        out = io.StringIO()
        with (
            mock.patch("bindery._doctor.epubcheck_available", return_value=False),
            mock.patch("bindery._doctor.shutil.which", return_value=None),
            mock.patch("bindery._doctor.resolve_library_root", return_value=None),
            mock.patch.dict(os.environ, {"EPUBVERI_BIN": "", "EPUBCHECK_JAR": ""}),
            mock.patch(
                "bindery.fastsweep.find_jar",
                side_effect=AssertionError("no JAR probe without epubcheck"),
            ),
            redirect_stdout(out),
        ):
            rc = main(["doctor"])
        self.assertEqual(rc, 0)
        self.assertIn("NOT FOUND", out.getvalue())

    def test_missing_oracle_is_a_finding_not_a_failure(self):
        out = io.StringIO()
        with (
            mock.patch("bindery._doctor.epubcheck_available", return_value=False),
            mock.patch("bindery._doctor.shutil.which", return_value=None),
            mock.patch("bindery._doctor.resolve_library_root", return_value=None),
            mock.patch.dict(os.environ, {"EPUBVERI_BIN": ""}),
            redirect_stdout(out),
        ):
            rc = main(["doctor"])
        text = out.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("NOT FOUND", text)
        self.assertIn("epubveri:    not found (optional", text)
        self.assertIn("problem:", text)
        self.assertIn("1 problem(s) found", text)

    def test_reports_epubveri_from_explicit_install_path(self):
        with tempfile.TemporaryDirectory() as td:
            binary = Path(td) / "verifier"
            binary.write_text("#!/bin/sh\nprintf 'epubveri 0.55.0+test\\n'\n")
            binary.chmod(0o755)
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"EPUBVERI_BIN": str(binary)}),
                redirect_stdout(out),
            ):
                rc = main(["doctor"])
        self.assertEqual(rc, 0)
        self.assertIn(f"epubveri:    epubveri 0.55.0+test  [{binary}]", out.getvalue())

    def test_reports_unusable_optional_epubveri_without_failing(self):
        with tempfile.TemporaryDirectory() as td:
            binary = Path(td) / "verifier"
            binary.write_text("#!/bin/sh\nexit 3\n")
            binary.chmod(0o755)
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"EPUBVERI_BIN": str(binary)}),
                redirect_stdout(out),
            ):
                rc = main(["doctor"])
        self.assertEqual(rc, 0)
        self.assertIn("epubveri:    unavailable", out.getvalue())

    def test_stack_absence_never_raises(self):
        # the doctor audience is exactly the install where vir_tui/cquarry are
        # missing; on a 3.12/3.13 interpreter that is the documented stack-free
        # tier, not a problem line
        real_find = mock.patch(
            "bindery._doctor.importlib.util.find_spec", return_value=None
        )
        out = io.StringIO()
        with (
            real_find,
            mock.patch("bindery._doctor.epubcheck_available", return_value=True),
            mock.patch("bindery._doctor.shutil.which", return_value="/usr/bin/java"),
            mock.patch(
                "bindery.fastsweep.find_jar",
                return_value=Path("/opt/epubcheck/epubcheck.jar"),
            ),
            mock.patch.object(sys, "version", "3.12.10 (main) [MSC v.]"),
            redirect_stdout(out),
        ):
            rc = main(["doctor"])
        text = out.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("stack-free core", text)
        self.assertIn("directory library sweeps are available", text)
        self.assertIn("library --id", text)


class TestConfiguredOracle(unittest.TestCase):
    def test_saved_epubveri_gates_repair_and_cli_override_uses_epubcheck(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src, dst, report = root / "in.epub", root / "out.epub", root / "report.json"
            _phase1_book(src, broken=False, real_fix=True)
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}),
                mock.patch("bindery.cli.find_epubveri", return_value="epubveri-test"),
                mock.patch(
                    "bindery.cli.run_epubveri",
                    side_effect=[CheckResult(0, 1, 0), CheckResult(0, 0, 0)],
                ) as alternate,
                mock.patch(
                    "bindery.cli.run_epubcheck",
                    side_effect=[CheckResult(0, 1, 0), CheckResult(0, 0, 0)],
                ) as default,
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(main(["config", "--oracle", "epubveri"]), 0)
                self.assertEqual(
                    main(["repair", str(src), str(dst), "--json", str(report)]), 0
                )
                self.assertTrue(dst.is_file())
                self.assertEqual(json.loads(report.read_text())["oracle"], "epubveri")
                self.assertEqual(alternate.call_count, 2)
                default.assert_not_called()
                self.assertEqual(main(["repair", str(src), "--oracle", "epubcheck"]), 0)
                self.assertEqual(default.call_count, 2)

    def test_epubveri_refuses_epubcheck_audit_csv(self):
        with tempfile.TemporaryDirectory() as td, redirect_stderr(io.StringIO()) as err:
            rc = main(["library", td, "--oracle", "epubveri", "--audit", "counts.csv"])
        self.assertEqual(rc, 1)
        self.assertIn("--audit uses epubcheck counts", err.getvalue())

    def test_library_sweep_uses_epubveri_for_selection_and_gate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src, report = root / "in.epub", root / "report.json"
            _phase1_book(src, broken=False, real_fix=True)
            original = src.read_bytes()
            verdicts = [CheckResult(0, 1, 0), CheckResult(0, 0, 0)]
            with (
                mock.patch("bindery.cli.find_epubveri", return_value="epubveri-test"),
                mock.patch(
                    "bindery.cli.run_epubveri", side_effect=verdicts
                ) as alternate,
                mock.patch(
                    "bindery.cli.run_epubcheck",
                    side_effect=AssertionError("wrong oracle"),
                ),
                redirect_stdout(io.StringIO()),
            ):
                rc = main(
                    [
                        "library",
                        td,
                        "--sweep",
                        "--workers",
                        "2",
                        "--quiet",
                        "--oracle",
                        "epubveri",
                        "--json",
                        str(report),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(alternate.call_count, 2)
            self.assertEqual(alternate.call_args_list[0].args[0], src)
            self.assertEqual(json.loads(report.read_text())["oracle"], "epubveri")
            self.assertEqual(src.read_bytes(), original)

    def test_unavailable_selected_epubveri_refuses_to_write(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            _phase1_book(src, broken=False, real_fix=True)
            with (
                mock.patch("bindery.cli.find_epubveri", return_value=None),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(
                    main(["repair", str(src), str(dst), "--oracle", "epubveri"]), 1
                )
            self.assertIn("epubveri is selected but unavailable", err.getvalue())
            self.assertFalse(dst.exists())


class TestLibraryGuards(unittest.TestCase):
    def test_only_fatals_requires_audit(self):
        with tempfile.TemporaryDirectory() as td:
            rc = main(["library", td, "--only", "fatals", "--no-validate"])
        self.assertEqual(rc, 1)


class TestLoadAudit(unittest.TestCase):
    def test_header_blank_rows_and_headerless_files(self):
        # Paths are resolved on load, so build the keys from a symlink-free base
        # (on Fedora /lib resolves to /usr/lib, which would shift a literal path).
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            with_header = Path(td) / "a.csv"
            with_header.write_text(
                f"fatals,errors,warnings,path\n\n2,5,1,{base}/x.epub\n"
            )
            data, rejected = _load_audit(with_header)
            self.assertEqual(data, {f"{base}/x.epub": (2, 5, 1)})
            self.assertEqual(rejected, 0)  # the header and the blank line are not rows
            # A headerless CSV must not lose its first row.
            headerless = Path(td) / "b.csv"
            headerless.write_text(f"1,0,0,{base}/y.epub\n")
            data, rejected = _load_audit(headerless)
            self.assertEqual(data, {f"{base}/y.epub": (1, 0, 0)})
            self.assertEqual(rejected, 0)

    def test_quoted_rows_parse_back_to_four_fields(self):
        # Issue #194's consumer side: the producer quotes comma and quote
        # names, and csv.reader answers them; a quoted row is still one row.
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            census = Path(td) / "c.csv"
            census.write_text(
                "fatals,errors,warnings,path\n"
                f'1,2,3,"{base}/Book, Vol ""2"".epub"\n'
                f"0,0,0,{base}/Plain.epub\n",
                encoding="utf-8",
            )
            data, rejected = _load_audit(census)
            self.assertEqual(rejected, 0)
        self.assertEqual(data[f'{base}/Book, Vol "2".epub'], (1, 2, 3))
        self.assertEqual(data[f"{base}/Plain.epub"], (0, 0, 0))

    def test_unreadable_census_is_a_usage_error_before_any_book_runs(self):
        # Issue #195: a census that exists but cannot be decoded is a clean
        # invocation error at the load boundary, not a traceback from the
        # middle of a run; with --apply nothing has been touched either.
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            original = book.read_bytes()
            census = Path(td) / "census.csv"
            census.write_bytes(b"\xff")
            report = Path(td) / "r.json"
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(
                    [
                        "library",
                        td,
                        "--no-validate",
                        "--audit",
                        str(census),
                        "--only",
                        "fatals",
                        "--apply",
                        "--json",
                        str(report),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertEqual(book.read_bytes(), original)
            errors = [s for s in err.getvalue().splitlines() if s.startswith("error:")]
            self.assertEqual(len(errors), 1)
            self.assertIn("cannot read audit CSV", errors[0])
            self.assertIn(str(census), errors[0])
            self.assertFalse(report.exists())

    def test_oversized_field_is_a_usage_error(self):
        # The csv.Error arm of the load boundary: a quoted path field past
        # the reader's size limit is a census this tool cannot parse, so it
        # exits with the same clean one-line refusal.
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            census = Path(td) / "census.csv"
            census.write_text(f'1,0,0,"{"x" * (131073)}"\n', encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["library", td, "--no-validate", "--audit", str(census)])
            self.assertEqual(rc, 1)
            errors = [s for s in err.getvalue().splitlines() if s.startswith("error:")]
            self.assertEqual(len(errors), 1)
            self.assertIn("cannot read audit CSV", errors[0])


class TestAuditPathMatching(unittest.TestCase):
    def test_zero_overlap_warns(self):
        # An audit generated from a different mount point silently matched nothing
        # and read as "library is clean"; now it warns loudly.
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "book.epub"
            build(good)
            audit = Path(td) / "audit.csv"
            audit.write_text("1,0,0,/somewhere/else/book.epub\n")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                main(["library", td, "--audit", str(audit), "--no-validate"])
        self.assertIn("no scanned book matched", err.getvalue())

    def test_malformed_census_rows_warn(self):
        # Issue #214: a partially corrupt census warns with the rejected-row
        # count instead of silently excluding its damaged rows' books from
        # --only selection; the producer's header line is not a rejection.
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "book.epub"
            build(good)
            audit = Path(td) / "audit.csv"
            audit.write_text(
                "fatals,errors,warnings,path\n"
                f"0,1,0,{good.resolve()}\n"
                "1,2\n"  # wrong field count
                "a,b,c,d\n",  # non-integer counts
                encoding="utf-8",
            )
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["library", td, "--audit", str(audit), "--no-validate"])
            self.assertEqual(rc, 0)
            self.assertIn("skipped 2 malformed census row(s)", err.getvalue())
            self.assertNotIn("no scanned book matched", err.getvalue())

    def test_relative_scan_matches_absolute_audit(self):
        # Both sides are resolved before comparing, so a relative library path still
        # hits an absolute-path audit CSV.
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "book.epub"
            build(good)
            audit = Path(td) / "audit.csv"
            audit.write_text(f"1,0,0,{good.resolve()}\n")
            cwd = os.getcwd()
            os.chdir(Path(td).parent)
            try:
                rel = os.path.relpath(td)
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    main(
                        [
                            "library",
                            rel,
                            "--only",
                            "fatals",
                            "--audit",
                            str(audit),
                            "--no-validate",
                        ]
                    )
            finally:
                os.chdir(cwd)
        self.assertIn("1 candidate book(s)", out.getvalue())
        self.assertNotIn("no scanned book matched", err.getvalue())


class TestBackupNotices(unittest.TestCase):
    def test_backup_without_apply_notes_inert(self):
        with tempfile.TemporaryDirectory() as td:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                main(["library", td, "--backup-inplace", "--no-validate"])
        self.assertIn("do nothing without --apply", err.getvalue())

    def test_lossy_apply_without_backup_warns(self):
        with tempfile.TemporaryDirectory() as td:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                main(["library", td, "--apply", "--strip-pagination", "--no-validate"])
        self.assertIn("lossy", err.getvalue())


class TestLibraryExitCode(unittest.TestCase):
    def test_reject_makes_exit_code_nonzero(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "book.epub"
            build(book)
            results = [CheckResult(0, 0, 0), CheckResult(0, 5, 0)]  # errors rose
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(["library", td])
        self.assertEqual(rc, 2)
        self.assertIn("REJECT", out.getvalue())


class TestNoChangeMeasuredResiduals(unittest.TestCase):
    """issue #62: a sweep candidate whose findings no bindery fix targets
    used to report nochange with null before/after counts and a clean exit,
    telling the operator an unsupported finding was absent. The sweep's
    measurement rides the outcome now: counts in the JSON, a trouble exit,
    bytes untouched."""

    NOEDIT_DOC = (
        '<?xml version="1.0"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head>'
        '<body><p foo="bar">Text.</p></body></html>'
    )

    def _noedit_book(self, path: Path) -> bytes:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            # Issue #220 made a mimetype layout violation a counted repair;
            # these books must be conforming so only the residual rule is
            # under test.
            stored = zipfile.ZipInfo("mimetype", date_time=(2001, 2, 3, 4, 5, 6))
            stored.compress_type = zipfile.ZIP_STORED
            z.writestr(stored, "application/epub+zip")
            z.writestr(
                "META-INF/container.xml",
                '<container><rootfiles><rootfile full-path="content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>',
            )
            z.writestr(
                "content.opf",
                '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="id">u</dc:identifier></metadata>'
                '<manifest><item id="c1" href="c1.xhtml" '
                'media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c1"/></spine></package>',
            )
            z.writestr("c1.xhtml", self.NOEDIT_DOC)
        return path.read_bytes()

    def test_nochange_candidate_with_residuals_is_trouble(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "book.epub"
            original = self._noedit_book(book)
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck", return_value=CheckResult(0, 2, 1)
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    [
                        "library",
                        td,
                        "--sweep",
                        "--apply",
                        "--json",
                        str(Path(td) / "r.json"),
                    ]
                )
            self.assertEqual(rc, 2)
            payload = json.loads((Path(td) / "r.json").read_text())
            rec = payload["books"][0]
            self.assertEqual(rec["status"], "nochange")
            self.assertEqual(rec["before"], {"fatals": 0, "errors": 2, "warnings": 1})
            self.assertEqual(rec["after"], rec["before"])
            self.assertFalse(rec["applied"])
            # no-edit outcome: the bytes on disk are the sweep's input bytes
            self.assertEqual(book.read_bytes(), original)

    def test_phase1_names_a_measured_residual_problem(self):
        # phase1 drives the same sweep, so its vocabulary must agree with
        # the trouble exit: a clean-labeled batch that still exits 2 would
        # name nothing. A measured residual is problem; a warning-only or
        # countless nochange stays clean.
        rec = {
            "status": "nochange",
            "before": {"fatals": 0, "errors": 2, "warnings": 1},
        }
        self.assertEqual(_phase1_status(None, rec), "problem")
        warn_only = {
            "status": "nochange",
            "before": {"fatals": 0, "errors": 0, "warnings": 5},
        }
        self.assertEqual(_phase1_status(None, warn_only), "clean")
        unmeasured = {"status": "nochange", "before": None}
        self.assertEqual(_phase1_status(None, unmeasured), "clean")

    def test_audit_csv_counts_are_the_before_measurement(self):
        # issue #62's second half, found in the v1.3.2 bar-change dry run:
        # the --audit CSV rows filtered candidates but never reached
        # process_book, so every candidate re-measured its before live and a
        # no-change book carried null counts on this door too. The CSV is
        # the cached measurement now, and the no-change early return needs
        # no oracle at all. Only the gate re-measures (issue #319).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            book = root / "book.epub"
            original = self._noedit_book(book)
            csv_path = Path(td) / "census.csv"
            csv_path.write_text(
                f"fatals,errors,warnings,path\n0,2,1,{book.resolve()}\n"
            )
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck",
                    side_effect=AssertionError("the no-change path must not oracle"),
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    [
                        "library",
                        str(root),
                        "--audit",
                        str(csv_path),
                        "--apply",
                        "--json",
                        str(Path(td) / "r.json"),
                    ]
                )
            self.assertEqual(rc, 2)
            payload = json.loads((Path(td) / "r.json").read_text())
            rec = payload["books"][0]
            self.assertEqual(rec["status"], "nochange")
            self.assertEqual(rec["before"], {"fatals": 0, "errors": 2, "warnings": 1})
            self.assertEqual(rec["after"], rec["before"])
            self.assertFalse(rec["applied"])
            self.assertEqual(book.read_bytes(), original)

    def test_audit_counts_follow_relative_and_symlinked_library_roots(self):
        with tempfile.TemporaryDirectory() as td, contextlib.chdir(td):
            root = Path("lib")
            root.mkdir()
            unchanged = root / "unchanged.epub"
            changed = root / "changed.epub"
            self._noedit_book(unchanged)
            build(changed)
            Path("audit.csv").write_text(
                f"0,3,0,{unchanged.resolve()}\n1,2,0,{changed.resolve()}\n"
            )
            alias = Path(td) / "alias"
            alias.symlink_to(root.resolve(), target_is_directory=True)
            for scan in (root, alias):
                with (
                    self.subTest(scan=scan),
                    mock.patch("bindery.cli.epubcheck_available", return_value=True),
                    mock.patch(
                        "bindery.cli.run_epubcheck", return_value=CheckResult(0, 0, 0)
                    ) as check,
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()),
                ):
                    args = ["library", str(scan), "--audit", "audit.csv"]
                    rc = main([*args, "--json", "r.json"])
                    self.assertEqual(rc, 2)
                    records = json.loads(Path("r.json").read_text())["books"]
                    books = {Path(r["path"]).name: r for r in records}
                    rec = books[unchanged.name]
                    self.assertEqual(rec["status"], "nochange")
                    self.assertEqual(
                        rec["before"], {"fatals": 0, "errors": 3, "warnings": 0}
                    )
                    self.assertEqual(rec["after"], rec["before"])
                    self.assertEqual(books[changed.name]["before"]["fatals"], 0)
                    # The census row carries no digest, so the gate measures
                    # the changed book's source again beside its candidate.
                    self.assertEqual(
                        [call.args[0].name for call in check.call_args_list],
                        ["source.epub", "repaired.epub"],
                    )

    def test_clean_sweep_still_exits_zero(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "book.epub"
            self._noedit_book(book)
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck", return_value=CheckResult(0, 0, 0)
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    ["library", td, "--sweep", "--json", str(Path(td) / "r.json")]
                )
            self.assertEqual(rc, 0)
            payload = json.loads((Path(td) / "r.json").read_text())
            self.assertEqual(payload["books"], [])


class TestEqualMeasuredResiduals(unittest.TestCase):
    """issue #191: the equal lane of the #62 residual rule. A book whose
    sweep fired fixes but measured no oracle gain lands status equal; when
    its before measurement carried fatals or errors the phase-1 vocabulary
    must say problem and the trouble exit must fire, because a flagged book
    the fixes did not measurably improve is reported, never passed clean."""

    def _equal_book(self, path: Path) -> bytes:
        # A named entity: the always-on entity rewrite fires on the
        # candidate, so the run reaches the gate with fired fixes, while the
        # mocked oracle keeps the counts identical and the gate answers
        # noop -> equal.
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr(
                "META-INF/container.xml",
                '<container><rootfiles><rootfile full-path="content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>',
            )
            z.writestr(
                "content.opf",
                '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="id">u</dc:identifier></metadata>'
                '<manifest><item id="c1" href="c1.xhtml" '
                'media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c1"/></spine></package>',
            )
            z.writestr(
                "c1.xhtml",
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
                "</head><body><p>Text&nbsp;here.</p></body></html>",
            )
        return path.read_bytes()

    def test_phase1_names_an_equal_residual_problem(self):
        rec = {
            "status": "equal",
            "before": {"fatals": 0, "errors": 2, "warnings": 1},
        }
        self.assertEqual(_phase1_status(None, rec), "problem")
        warn_only = {
            "status": "equal",
            "before": {"fatals": 0, "errors": 0, "warnings": 5},
        }
        self.assertEqual(_phase1_status(None, warn_only), "clean")
        clean = {
            "status": "equal",
            "before": {"fatals": 0, "errors": 0, "warnings": 0},
        }
        self.assertEqual(_phase1_status(None, clean), "clean")
        unmeasured = {"status": "equal", "before": None}
        self.assertEqual(_phase1_status(None, unmeasured), "clean")

    def test_equal_candidate_with_residuals_is_trouble(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "book.epub"
            original = self._equal_book(book)
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck", return_value=CheckResult(0, 2, 1)
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    [
                        "library",
                        td,
                        "--sweep",
                        "--apply",
                        "--json",
                        str(Path(td) / "r.json"),
                    ]
                )
            self.assertEqual(rc, 2)
            payload = json.loads((Path(td) / "r.json").read_text())
            rec = payload["books"][0]
            self.assertEqual(rec["status"], "equal")
            self.assertEqual(rec["before"], {"fatals": 0, "errors": 2, "warnings": 1})
            self.assertEqual(rec["after"], rec["before"])
            self.assertFalse(rec["applied"])
            # equal never writes: the bytes on disk are the sweep's input bytes
            self.assertEqual(book.read_bytes(), original)

    def test_warning_only_equal_stays_clean_exit_zero(self):
        # The #62 contract's warnings carve-out holds on the equal lane too:
        # fixes fired, no errors or fatals measured, nothing to escalate.
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "book.epub"
            self._equal_book(book)
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck", return_value=CheckResult(0, 0, 5)
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    [
                        "library",
                        td,
                        "--sweep",
                        "--apply",
                        "--json",
                        str(Path(td) / "r.json"),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads((Path(td) / "r.json").read_text())
            rec = payload["books"][0]
            self.assertEqual(rec["status"], "equal")
            self.assertFalse(rec["applied"])


class TestMeasuredResidualPredicate(unittest.TestCase):
    """Issue #201: one production predicate owns the status-and-counts rule;
    the library runner and the phase reports adapt their own representations
    to it, so the next status the rule grows onto is a one-line change there
    (#191 had to fix two copies)."""

    def test_nochange_and_equal_with_measured_counts_fire(self):
        from bindery._reports import measured_residual

        self.assertTrue(measured_residual("nochange", 0, 2))
        self.assertTrue(measured_residual("equal", 1, 0))
        self.assertTrue(measured_residual("equal", None, 1))

    def test_clean_measurements_and_absent_measurement_stay_clear(self):
        from bindery._reports import measured_residual

        self.assertFalse(measured_residual("nochange", 0, 0))
        self.assertFalse(measured_residual("equal", 0, 0))
        self.assertFalse(measured_residual("nochange", None, None))
        self.assertFalse(measured_residual("equal", None, None))

    def test_other_statuses_never_fire(self):
        from bindery._reports import measured_residual

        for status in ("accept", "partial", "reject", "error", "unreadable", ""):
            self.assertFalse(measured_residual(status, 1, 1))

    def test_phase_report_wrapper_delegates_the_rule(self):
        from bindery._phase_reports import _measured_residual

        self.assertTrue(
            _measured_residual(
                {"status": "equal", "before": {"fatals": 0, "errors": 3}}
            )
        )
        self.assertTrue(
            _measured_residual(
                {"status": "nochange", "before": {"fatals": 1, "errors": 0}}
            )
        )
        # an absent or non-dict measurement never fires, matching the
        # standalone probe's null-count nochange
        self.assertFalse(_measured_residual({"status": "equal"}))
        self.assertFalse(_measured_residual({"status": "nochange", "before": None}))


class TestLimitIsLazy(unittest.TestCase):
    def test_limit_stops_the_scan_not_just_the_work(self):
        # --only ncx probes each archive during selection; with --limit 2 the scan
        # must stop probing after the second candidate instead of opening all five.
        with tempfile.TemporaryDirectory() as td:
            for i in range(5):
                build(Path(td) / f"book{i}.epub")
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.ncx_uid_mismatch", return_value=True) as probe,
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    ["library", td, "--only", "ncx", "--limit", "2", "--no-validate"]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(probe.call_count, 2)
        self.assertIn("candidates:      2", out.getvalue())


class TestJsonAndManualList(unittest.TestCase):
    def test_unwritable_report_is_an_invocation_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            book = root / "in.epub"
            build(book)
            for argv, option in (
                (["repair", str(book), "--no-validate"], "--json"),
                (["library", td, "--no-validate"], "--json"),
                (["library", td, "--no-validate"], "--manual-list"),
            ):
                with (
                    self.subTest(argv=argv, option=option),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()) as err,
                ):
                    self.assertEqual(main([*argv, option, td]), 1)
                    errors = [
                        s for s in err.getvalue().splitlines() if s.startswith("error:")
                    ]
                    self.assertEqual(len(errors), 1)
                    self.assertIn(option, errors[0])

    def test_library_all_warns_before_lossy_apply_without_backup(self):
        with (
            tempfile.TemporaryDirectory() as td,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(
                main(["library", td, "--apply", "--all", "--no-validate"]), 0
            )
        self.assertIn("WARNING: the --strip-* modes are lossy", err.getvalue())

    def test_json_report_and_manual_list(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            good = root / "good.epub"
            build(good)
            bad = root / "bad.epub"
            bad.write_bytes(b"not a zip")
            jout = Path(td) / "report.json"
            mout = Path(td) / "manual.txt"
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(
                    [
                        "library",
                        str(root),
                        "--no-validate",
                        "--json",
                        str(jout),
                        "--manual-list",
                        str(mout),
                    ]
                )
            self.assertEqual(rc, 2)
            data = json.loads(jout.read_text())
            self.assertEqual(data["summary"]["unreadable"], 1)
            self.assertEqual(data["summary"]["unvalidated"], 1)
            statuses = {b["path"]: b["status"] for b in data["books"]}
            for record in data["books"]:
                self.assertEqual(
                    list(record),
                    [
                        "path",
                        "status",
                        "before",
                        "after",
                        "summary",
                        "fixes",
                        "ncx_uid_synced",
                        "watermark_refusals",
                        "source_sha256",
                        "candidate_sha256",
                        "applied",
                    ],
                )
                self.assertFalse(record["applied"])
            self.assertEqual(statuses[str(bad)], "unreadable")
            self.assertEqual(statuses[str(good)], "unvalidated")
            # the unreadable book needs manual work; the unvalidated one does not
            self.assertEqual(mout.read_text().splitlines(), [str(bad)])


class TestSweepSelection(unittest.TestCase):
    def test_sweep_selects_fatals_and_reuses_before(self):
        with tempfile.TemporaryDirectory() as td:
            build(Path(td) / "a.epub")
            build(Path(td) / "b.epub")
            results = [
                CheckResult(1, 0, 0),  # sweep a: fatal, selected
                CheckResult(0, 0, 0),  # sweep b: clean, skipped
                CheckResult(0, 0, 0),  # 'after' for a (its 'before' is the sweep hit)
            ]
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch("bindery.cli.run_epubcheck", side_effect=results) as oracle,
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(["library", td, "--only", "fatals", "--sweep"])
        self.assertEqual(rc, 0)
        self.assertEqual(oracle.call_count, 3)  # not 4: the sweep result was reused
        self.assertIn("ACCEPT", out.getvalue())

    def test_sweep_flag_conflicts(self):
        with tempfile.TemporaryDirectory() as td:
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(main(["library", td, "--sweep", "--no-validate"]), 1)
                self.assertEqual(
                    main(["library", td, "--sweep", "--audit", "x.csv"]), 1
                )
                self.assertEqual(main(["library", td, "--sweep", "--only", "ncx"]), 1)


class TestOptInFlagWiring(unittest.TestCase):
    """Every structural repair must exist as a real flag on both subcommands,
    default off, and --all must turn each of them on."""

    NEW_FLAGS = (
        "fix_empty_body",
        "fix_missing_title",
        "fix_id_colons",
        "unwrap_block_in_inline",
        "strip_invalid_value",
        "unwrap_illegal_tags",
        "prune_missing_resources",
        "strip_broken_anchors",
        "encode_url_spaces",
        "fix_comment_double_hyphen",
    )

    def setUp(self):
        checker = mock.patch("bindery.cli.epubcheck_available", return_value=True)
        checker.start()
        self.addCleanup(checker.stop)

    def test_flags_default_off_on_both_subcommands(self):
        parser = build_parser()
        for argv in (["repair", "x.epub"], ["library", "/tmp"]):
            args = parser.parse_args(argv)
            for flag in self.NEW_FLAGS:
                self.assertFalse(getattr(args, flag), f"{argv} {flag}")

    def test_all_enables_every_new_flag_at_the_call_site(self):
        # --all ORs into each RepairFlags field via _flags_from_args (the same
        # wiring the pre-existing opt-ins use); argparse itself stays a plain
        # store_true, so assert on the flags object repair_epub receives.
        FLAG_KWARGS = (
            "empty_body",
            "missing_title",
            "id_colons",
            "block_in_inline",
            "invalid_value",
            "illegal_tags",
            "prune_missing",
            "strip_anchors",
            "url_spaces",
            "comment_double_hyphens",
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/c1.xhtml", "<html><body><p>x</p></body></html>")
            report = RepairReport(fixes={"self_close_void": 1})
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch(
                    "bindery.cli.repair_epub", side_effect=fake_repair(report)
                ) as repair,
                mock.patch("bindery.cli.run_epubcheck", return_value=None),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                main(["repair", str(src), "--all"])
            flags = repair.call_args.kwargs["flags"]
            for kw in FLAG_KWARGS:
                self.assertTrue(getattr(flags, kw), kw)


class TestAuditTagWiring(unittest.TestCase):
    """The audit --tag flag must exist on the subparser and reach
    run_audit_library. v0.18.0 documented --tag and shipped _apply_audit_tag,
    but the CLI never registered the flag, so the write path was unreachable
    from the command line."""

    def setUp(self):
        # Whether Calibre is open on this machine must not decide a test.
        closed = mock.patch("bindery.cli._calibre_running", return_value=False)
        closed.start()
        self.addCleanup(closed.stop)

    def test_flag_parses_and_defaults_off(self):
        parser = build_parser()
        self.assertIsNone(parser.parse_args(["audit", "content"]).tag)
        args = parser.parse_args(["audit", "content", "--tag", "Flagged"])
        self.assertEqual(args.tag, "Flagged")

    def test_tag_reaches_run_audit_library(self):
        with mock.patch("bindery.cli.run_audit_library", return_value=0) as run:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                main(["audit", "content", "--tag", "Flagged"])
        self.assertEqual(run.call_args.kwargs.get("tag"), "Flagged")

    def test_no_tag_keeps_write_path_dormant(self):
        # Without --tag the audit stays strictly read-only: tag must be None,
        # never an empty string that could sneak past `if audit_tag:`.
        with mock.patch("bindery.cli.run_audit_library", return_value=0) as run:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                main(["audit", "content"])
        self.assertIsNone(run.call_args.kwargs.get("tag"))


class TestAuditChoices(unittest.TestCase):
    def test_mode_choices_match_the_analyzer_inventory(self):
        parser = build_parser()
        verbs = next(action for action in parser._actions if action.dest == "cmd")
        mode = next(
            action
            for action in verbs.choices["audit"]._actions
            if action.dest == "mode"
        )
        self.assertEqual(tuple(mode.choices), (*cli.ALL, "all", "quality"))


class TestQualityCLI(unittest.TestCase):
    def _run(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(["audit", "quality", *args])
        return rc, out.getvalue(), err.getvalue()

    def test_sweep_skips_caltrash_and_includes_uppercase_suffixes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            build(root / "first.EPUB")
            (root / ".caltrash").mkdir()
            build(root / ".caltrash" / "deleted.epub")
            rc, out, err = self._run(td)
        self.assertEqual(rc, 0, err)
        self.assertIn("first.EPUB: grade", out)
        self.assertNotIn("deleted.epub", out)

    def test_quality_rejects_library_ids_instead_of_grading_a_different_book(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "book.epub"
            build(book)
            for args in ([], [str(book)]):
                with self.subTest(args=args):
                    rc, out, err = self._run(*args, "--id", "42")
                    self.assertEqual(rc, 2)
                    self.assertEqual(out, "")
                    self.assertIn("--id", err)

    def test_quality_refuses_one_validator_report_for_a_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            build(root / "one.epub")
            build(root / "two.epub")
            report = root / "report.json"
            report.write_text('{"fatal": 0, "errors": 0, "warnings": 0}')
            rc, out, err = self._run(td, "--validator-report", str(report))
            self.assertEqual(rc, 2)
            self.assertEqual(out, "")
            self.assertIn("--validator-report", err)

    def test_bad_record_is_a_usage_error_without_a_partial_grade(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "book.epub"
            report = Path(td) / "report.json"
            build(book)
            report.write_text('{"messages": [null]}')
            rc, out, err = self._run(str(book), "--validator-report", str(report))
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("validator", err)
        self.assertEqual(len(err.splitlines()), 1)


class TestAuditIdWiring(unittest.TestCase):
    """The audit --id flag must exist on the console-script subparser and reach
    run_single. v0.19.0 documented --id and shipped run_single, but only the
    module's own argparse main (`python -m bindery.audit`) registered it; the
    `bindery` entry point silently lacked the flag."""

    def test_flag_parses_and_defaults_off(self):
        parser = build_parser()
        self.assertIsNone(parser.parse_args(["audit", "content"]).id)
        args = parser.parse_args(["audit", "content", "--id", "1234"])
        self.assertEqual(args.id, "1234")

    def test_id_reaches_run_single(self):
        with mock.patch("bindery.cli.run_single", return_value=0) as run:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                main(["audit", "all", "--id", "1234"])
        self.assertEqual(run.call_args.args[0], 1234)
        self.assertIsNone(run.call_args.kwargs.get("tag"))

    def test_id_rejects_a_directory_argument(self):
        with mock.patch("bindery.cli.run_single", return_value=0) as run:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["audit", "content", "--id", "1234", "/tmp/epubs"])
        self.assertEqual(rc, 2)
        run.assert_not_called()


class TestUnreadableReasons(unittest.TestCase):
    """The sweep's `unreadable` bucket splits by disease: a CRC-broken
    download (re-source) must be distinguishable from a DRM'd or truncated
    one without leaving the sweep, and zipfile's message already names the
    broken entry."""

    def test_crc_damage_is_corrupt_entry(self):
        e = zipfile.BadZipFile("Bad CRC-32 for file 'ch01.xhtml'")
        self.assertEqual(cli._unreadable_reason(e), "corrupt_entry")

    def test_not_a_zip(self):
        e = zipfile.BadZipFile("File is not a zip file")
        self.assertEqual(cli._unreadable_reason(e), "not_a_zip")

    def test_truncated(self):
        self.assertEqual(
            cli._unreadable_reason(zipfile.BadZipFile("Truncated file")), "truncated"
        )
        self.assertEqual(
            cli._unreadable_reason(EOFError("ran out of input")), "truncated"
        )

    def test_encrypted(self):
        e = RuntimeError("File ch01.xhtml is encrypted, password required")
        self.assertEqual(cli._unreadable_reason(e), "encrypted")


class TestApplyFailureIsolation(unittest.TestCase):
    """An OSError during the apply (backup, replace, install) must be recorded
    as an error Outcome and the sweep must reach its summary and JSON, not
    abort raw (reported 2026-09-08: an ENOSPC partway through a multi-hour
    run lost the whole report and every applied book's record)."""

    def test_apply_oserror_is_recorded_and_run_continues(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _phase1_book(root / "a.epub", broken=False, real_fix=True)
            _phase1_book(root / "b.epub", broken=False, real_fix=True)
            jout = root / "lib.json"
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch(
                    "bindery.cli.make_backup",
                    side_effect=OSError(28, "No space left on device"),
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = cli.run_library(
                    build_parser().parse_args(
                        [
                            "library",
                            str(root),
                            "--apply",
                            "--no-validate",
                            "--backup-inplace",
                            "--json",
                            str(jout),
                        ]
                    )
                )
            data = json.loads(jout.read_text())
        self.assertEqual(data["summary"]["errors"], 2)
        self.assertEqual(data["summary"]["applied"], 0)
        self.assertEqual(rc, 2)
        self.assertIn("apply failed", out.getvalue())
        self.assertIn("No space left on device", out.getvalue())

    def test_apply_failure_is_not_counted_accepted_and_json_has_one_record_per_path(
        self,
    ):
        # the audit's L2.5 finding: the accepted outcome was appended and
        # `accepted` incremented BEFORE the apply attempt, so a failure left
        # the book in `accepted` and TWO JSON records on one path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _phase1_book(root / "a.epub", broken=False, real_fix=True)
            jout = root / "lib.json"
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch(
                    "bindery.cli.make_backup",
                    side_effect=OSError(28, "No space left on device"),
                ),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = cli.run_library(
                    build_parser().parse_args(
                        [
                            "library",
                            str(root),
                            "--apply",
                            "--no-validate",
                            "--backup-inplace",
                            "--json",
                            str(jout),
                        ]
                    )
                )
            data = json.loads(jout.read_text())
        self.assertEqual(data["summary"]["accepted"], 0)
        self.assertEqual(data["summary"]["applied"], 0)
        self.assertEqual(data["summary"]["errors"], 1)
        paths = [b["path"] for b in data["books"]]
        self.assertEqual(len(paths), len(set(paths)))  # one record per path
        statuses = [b["status"] for b in data["books"]]
        self.assertEqual(statuses, ["error"])
        # the repair itself happened; its fixes are facts about the candidate
        # and must survive the apply failure (the record contract promises
        # the structured fields on every outcome)
        (rec,) = data["books"]
        self.assertEqual(rec["fixes"], {"fix_ncx_playorder": 2})
        self.assertEqual(rc, 2)

    def test_install_failure_keeps_the_repaired_output_for_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            book = root / "input.epub"
            _phase1_book(book, broken=False, real_fix=True)
            original = book.read_bytes()
            output = io.StringIO()
            with (
                mock.patch(
                    "bindery.cli.install_format",
                    side_effect=cli.FormatInstallError("commit refused"),
                ),
                mock.patch("bindery.cli._require_closed_calibre", return_value=0),
                redirect_stdout(output),
                redirect_stderr(io.StringIO()),
            ):
                rc = cli.main(
                    [
                        "library",
                        str(root),
                        "--apply",
                        "--no-validate",
                        "--install-to-calibre",
                    ]
                )
            self.assertEqual(book.read_bytes(), original)
        self.assertEqual(rc, 2)
        path = (
            output.getvalue()
            .split("Repaired EPUB kept at ", 1)[1]
            .split("; not applied", 1)[0]
        )
        candidate = Path(path)
        self.addCleanup(candidate.parent.rmdir)
        self.addCleanup(candidate.unlink, missing_ok=True)
        self.assertNotEqual(candidate.read_bytes(), original)
        self.assertTrue(zipfile.is_zipfile(candidate))

    def test_backup_dir_inside_library_root_is_refused(self):
        # reported 2026-09-08: a --backup dir inside the library root gets its
        # .epub-named copies swept as candidates on the next run
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _phase1_book(root / "a.epub", broken=False)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = cli.run_library(
                    build_parser().parse_args(
                        [
                            "library",
                            str(root),
                            "--backup",
                            str(root / "backups"),
                        ]
                    )
                )
        self.assertEqual(rc, 1)
        self.assertIn("inside the library root", err.getvalue())

    def test_limit_below_one_is_a_usage_error(self):
        # reported 2026-09-08: --limit -1 used to raise a raw traceback
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _phase1_book(root / "a.epub", broken=False)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = cli.run_library(
                    build_parser().parse_args(
                        ["library", str(root), "--limit", "-1", "--no-validate"]
                    )
                )
        self.assertEqual(rc, 1)
        self.assertIn("must be >= 1", err.getvalue())

    def test_missing_audit_file_is_a_usage_error(self):
        # reported 2026-09-08: a missing --audit CSV used to raise a raw
        # FileNotFoundError traceback instead of a usage error
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _phase1_book(root / "a.epub", broken=False)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = cli.run_library(
                    build_parser().parse_args(
                        [
                            "library",
                            str(root),
                            "--audit",
                            str(root / "nope.csv"),
                            "--no-validate",
                        ]
                    )
                )
        self.assertEqual(rc, 1)
        self.assertIn("no such audit file", err.getvalue())


class TestLibraryIdScoping(unittest.TestCase):
    """library --id: comma-separated book-id scoping (phase 8). The sweep
    processes only the resolved EPUBs, one wrong id warns without sinking
    the batch."""

    def _library(self, root):
        import sqlite3
        import zipfile

        root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(root / "metadata.db")
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, has_cover INT,
                last_modified TEXT, series_index REAL DEFAULT 1.0, path TEXT, uuid TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, link TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT, link TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT, link TEXT DEFAULT '');
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT,
                name TEXT, uncompressed_size INT);
            CREATE TABLE identifiers (book INT, type TEXT, val TEXT);
            """
        )
        container = (
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>'
        )
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="c1" href="t.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>'
        )
        for bid, title in [(1, "One"), (2, "Two")]:
            conn.execute(
                "INSERT INTO books (id,title,sort,path) VALUES (?,?,?,?)",
                (bid, title, title, f"A/{title} ({bid})"),
            )
            conn.execute("INSERT INTO authors (id,name) VALUES (?,?)", (bid, "Author"))
            conn.execute(
                "INSERT INTO books_authors_link (book,author) VALUES (?,1)", (bid,)
            )
            conn.execute(
                "INSERT INTO data (book,format,name) VALUES (?, 'EPUB', ?)",
                (bid, f"{title} - Author"),
            )
            book_dir = root / "A" / f"{title} ({bid})"
            book_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(book_dir / f"{title} - Author.epub", "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("META-INF/container.xml", container)
                z.writestr("content.opf", opf)
                z.writestr(
                    "t.xhtml", "<html><body><p>prose prose prose</p></body></html>"
                )
        conn.commit()
        conn.close()
        return root

    def test_id_scopes_the_sweep(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            buf, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "bindery",
                        "library",
                        str(root),
                        "--id",
                        "1",
                        "--no-validate",
                    ],
                ),
                contextlib.redirect_stdout(buf),
                contextlib.redirect_stderr(err),
            ):
                cli.run_library(
                    build_parser().parse_args(
                        [
                            "library",
                            str(root),
                            "--id",
                            "1",
                            "--no-validate",
                        ]
                    )
                )
            out = buf.getvalue()
            everything = out + err.getvalue()
            # Without --id this tree yields 2 candidates; scoped, exactly 1 —
            # and the other book's files were never opened.
            self.assertIn("candidates:      1", out)
            self.assertIn("no change:       1", out)
            self.assertNotIn("Two - Author", everything)

    def test_unknown_id_warns_and_skips(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            build_parser().parse_args(
                [
                    "library",
                    str(root),
                    "--id",
                    "1,99",
                    "--no-validate",
                ]
            )
            scoped = cli._epubs_for_ids(root, "1,99")
        self.assertEqual(len(scoped), 1)

    def test_id_and_audit_are_mutually_exclusive(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            err = io.StringIO()
            with (
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "bindery",
                        "library",
                        str(root),
                        "--id",
                        "1",
                        "--audit",
                        "x.csv",
                        "--no-validate",
                    ],
                ),
                contextlib.redirect_stderr(err),
            ):
                rc = cli.run_library(
                    build_parser().parse_args(
                        [
                            "library",
                            str(root),
                            "--id",
                            "1",
                            "--audit",
                            "x.csv",
                            "--no-validate",
                        ]
                    )
                )
        self.assertEqual(rc, 1)

    def _run_with_id(self, raw_id: str) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            out, err = io.StringIO(), io.StringIO()
            argv = ["library", str(root), "--id", raw_id, "--no-validate"]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.run_library(build_parser().parse_args(argv))
            return rc, out.getvalue(), err.getvalue()

    def test_out_of_range_id_warns_and_skips(self):
        # issue #65: SQLite binds signed 64-bit integers; Python's int()
        # accepts wider decimals, and the binding's OverflowError used to
        # abort the whole scoped sweep with a traceback instead of the
        # skip-and-warn policy every other bad id gets.
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                scoped = cli._epubs_for_ids(root, "9223372036854775808")
        self.assertEqual(scoped, [])
        self.assertIn("out of range", err.getvalue())

    def test_out_of_range_id_in_a_mixed_list_skips_only_itself(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                scoped = cli._epubs_for_ids(
                    root, "9223372036854775808,-9223372036854775809,1"
                )
        self.assertEqual(len(scoped), 1)
        self.assertIn("out of range", err.getvalue())

    def test_explicitly_empty_id_is_a_usage_error(self):
        # issue #64: --id defaulted to "", so an explicitly empty value was
        # indistinguishable from an omitted one and the scoped --apply
        # silently expanded into the unscoped tree walk. Omission is the
        # sentinel now; an explicit empty value exits before any candidate
        # is measured, and the fixture's two books were never opened.
        rc, out, err = self._run_with_id("")
        self.assertEqual(rc, 1)
        self.assertIn("--id names no book", err)
        self.assertNotIn("candidates:", out)

    def test_whitespace_only_id_is_a_usage_error(self):
        rc, out, err = self._run_with_id("   ")
        self.assertEqual(rc, 1)
        self.assertIn("--id names no book", err)
        self.assertNotIn("candidates:", out)

    def test_comma_only_id_is_a_usage_error(self):
        rc, out, err = self._run_with_id(",,,")
        self.assertEqual(rc, 1)
        self.assertIn("--id names no book", err)
        self.assertNotIn("candidates:", out)

    def test_empty_id_with_audit_still_conflicts(self):
        # The empty value also bypassed the old truthiness conflict check.
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            err = io.StringIO()
            argv = [
                "library",
                str(root),
                "--id",
                "",
                "--audit",
                "x.csv",
                "--no-validate",
            ]
            with contextlib.redirect_stderr(err):
                rc = cli.run_library(build_parser().parse_args(argv))
        self.assertEqual(rc, 1)
        self.assertIn("mutually exclusive", err.getvalue())


class TestAuditIdCommaLists(unittest.TestCase):
    """audit --id 1,2 audits both books (phase 8: the audit and library
    modes share the comma-separated form)."""

    def _library(self, root):
        return TestLibraryIdScoping._library(self, root)

    def test_comma_list_audits_both(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            buf = io.StringIO()
            old = os.getcwd()
            os.chdir(root)
            try:
                with (
                    mock.patch.object(
                        sys,
                        "argv",
                        [
                            "bindery",
                            "audit",
                            "all",
                            "--id",
                            "1,2",
                            "--no-validate",
                        ],
                    ),
                    contextlib.redirect_stdout(buf),
                    contextlib.redirect_stderr(buf),
                ):
                    rc = main(["audit", "content", "--id", "1,2"])
            finally:
                os.chdir(old)
            out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("#1", out)
        self.assertIn("#2", out)


class TestAuditJsonWiring(unittest.TestCase):
    """The audit --json flag must exist on the console-script subparser and
    reach the audit runners. Same bug class as the v0.19.2 --id gap: a
    documented flag the `bindery` entry point never registered."""

    def test_flag_parses_and_defaults_off(self):
        parser = build_parser()
        self.assertIsNone(parser.parse_args(["audit", "content"]).json)
        args = parser.parse_args(["audit", "content", "--json", "out.json"])
        self.assertEqual(args.json, "out.json")

    def test_json_reaches_run_directory(self):
        # end to end: one clean book, the report lands and parses
        import zipfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with zipfile.ZipFile(root / "t.epub", "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "META-INF/container.xml",
                    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>',
                )
                z.writestr(
                    "content.opf",
                    '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
                    '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>'
                    '</manifest><spine><itemref idref="c1"/></spine></package>',
                )
                z.writestr(
                    "text.xhtml",
                    "<html><body><p>" + "prose here. " * 300 + "</p></body></html>",
                )
            out = root / "report.json"
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                rc = main(["audit", "emptytext", td, "--json", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text())
        self.assertEqual(data["mode"], "audit")
        self.assertEqual(len(data["books"]), 1)

    def test_json_reaches_run_audit_library(self):
        with mock.patch("bindery.cli.run_audit_library", return_value=0) as run:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                main(["audit", "content", "--json", "report.json"])
        self.assertEqual(run.call_args.kwargs.get("json_path"), "report.json")

    def test_json_reaches_run_single(self):
        with mock.patch("bindery.cli.run_single", return_value=0) as run:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                main(["audit", "all", "--id", "1234", "--json", "report.json"])
        self.assertEqual(run.call_args.kwargs.get("json_path"), "report.json")

    def test_json_with_multiple_ids_is_refused(self):
        # Each run_single writes the report wholesale; two ids would silently
        # leave only the second book's file behind.
        with mock.patch("bindery.cli.run_single", return_value=0) as run:
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = main(["audit", "all", "--id", "1,2", "--json", "report.json"])
        self.assertEqual(rc, 2)
        self.assertIn("exactly one", err.getvalue())
        run.assert_not_called()


def _phase1_book(path: Path, broken: bool, real_fix: bool = False) -> None:
    """A realistic loose EPUB: proper container/OPF/NCX, >2000 chars of body
    text so the audit battery stays silent on it. `broken` leaves an unclosed
    <p> that only --reserialize can repair (epubcheck fatal, audit-clean).
    `real_fix` writes a genuinely unordered NCX playOrder so the default pass
    reports a real fix (the 2026-09-12 playOrder counter fix made a clean
    book a true noop, so tests exercising the apply path need this). Under
    the v0.62.0 base-free contract a singleton at any value is clean, so the
    real fix is two distinct targets sharing one value -- the distinctness
    clause epubcheck actually polices."""
    container = (
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>T</dc:title><dc:language>en</dc:language>"
        '<dc:identifier id="id">x</dc:identifier></metadata>'
        '<manifest><item id="c1" href="t.xhtml" '
        'media-type="application/xhtml+xml"/>'
        '<item id="ncx" href="t.ncx" media-type="application/x-dtbncx+xml"/>'
        '</manifest><spine toc="ncx"><itemref idref="c1"/></spine></package>'
    )
    playorder_attr = 'playOrder="7"' if real_fix else 'playOrder="1"'
    navpoints = (
        f'<navPoint id="n1" {playorder_attr}><navLabel><text>C1</text></navLabel>'
        '<content src="t.xhtml"/></navPoint>'
    )
    if real_fix:
        # two distinct targets sharing one value: the distinctness violation
        # the tightened contract (and epubcheck) still police
        navpoints += (
            '<navPoint id="n2" playOrder="7"><navLabel><text>C2</text></navLabel>'
            '<content src="t2.xhtml"/></navPoint>'
        )
    ncx = (
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        '<head><meta name="dtb:uid" content="x"/></head>'
        "<docTitle><text>T</text></docTitle><navMap>"
        f"{navpoints}</navMap></ncx>"
    )
    if broken:
        body = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title>'
            "</head><body><p>"
            + ("First paragraph continues here. " * 50)
            + "<p>"
            + ("Second paragraph continues here. " * 50)
            + "</body></html>"
        )
    else:
        body = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title>'
            "</head><body><p>"
            + ("A clean prose sentence stands here. " * 90)
            + "</p></body></html>"
        )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", container)
        z.writestr("content.opf", opf)
        z.writestr("t.ncx", ncx)
        z.writestr("t.xhtml", body)


class TestRunPhase1(unittest.TestCase):
    """run phase1: the pre-import vetting slice. Read-only without
    --apply-lossy; the lossy-strip consent is that flag and nothing else;
    consent questions surface as decisions_needed, never as prompts."""

    def test_accepted_cover_fix_still_reports_validation_errors(self):
        # A cover repair may pass the no-worse gate with unchanged error counts.
        def repair(src, dst, **kwargs):
            _phase1_book(dst, broken=False)
            return RepairReport(fixes={"cover_nook_reordered": 1})

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book.epub"
            _phase1_book(src, broken=False, real_fix=True)
            original = src.read_bytes()
            report = Path(td) / "phase1.json"
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck",
                    side_effect=[
                        CheckResult(0, 3, 0, "OPF-001"),
                        CheckResult(0, 3, 0, "RSC-005 in 'OPS/nav.xhtml' line 10"),
                    ],
                ),
                mock.patch("bindery.cli.repair_epub", side_effect=repair),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()),
            ):
                rc = main(["run", "phase1", td, "--json", str(report)])
            self.assertEqual(rc, 2)
            self.assertEqual(src.read_bytes(), original)
            data = json.loads(report.read_text())
        (book,) = data["books"]
        self.assertEqual(book["status"], "problem")
        self.assertEqual(book["repair"]["status"], "accept")
        self.assertFalse(book["repair"]["applied"])
        (decision,) = data["decisions_needed"]
        self.assertEqual(decision["decision"], "apply")
        self.assertIn("3 validation errors", decision["detail"])
        self.assertIn("3 validation errors", out.getvalue())
        self.assertIn("RSC-005 in 'OPS/nav.xhtml' line 10", decision["detail"])
        self.assertEqual(
            book["repair"]["first_error"], "RSC-005 in 'OPS/nav.xhtml' line 10"
        )
        self.assertNotIn("OPF-001", decision["detail"])

    def test_occurrence_counts_ride_the_phase1_records_and_envelope(self):
        # #188: the aggregated 1e is one unique message; its four sites ride
        # beside it as errors_occurrences, and the payload states both scales
        # in a counting block so a direct epubcheck run reconciles by
        # inspection.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book.epub"
            _phase1_book(src, broken=False)
            report = Path(td) / "phase1.json"
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck",
                    side_effect=[
                        CheckResult(0, 1, 0, None, 0, 4, 0),
                        CheckResult(0, 1, 0, None, 0, 4, 0),
                    ],
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc = main(["run", "phase1", td, "--json", str(report)])
            data = json.loads(report.read_text())
        (book,) = data["books"]
        self.assertEqual(book["repair"]["before"]["errors"], 1)
        self.assertEqual(book["repair"]["before"]["errors_occurrences"], 4)
        self.assertEqual(book["repair"]["after"]["errors_occurrences"], 4)
        self.assertIn(
            "aggregated unique epubcheck JSON messages",
            data["counting"]["fatals_errors_warnings"],
        )
        self.assertIn("text summary", data["counting"]["occurrences"])
        # The fired container/uid fixes measure no gain, so the record is
        # equal with a measured error: trouble since the #191 residual rule
        # reached the equal lane (the rc-0 this test once pinned was the
        # loophole #191 closes).
        self.assertEqual(rc, 2)

    def test_leading_dash_directory_and_backup_round_trip(self):
        with tempfile.TemporaryDirectory() as td, contextlib.chdir(td):
            root = Path("-incoming")
            root.mkdir()
            src = root / "broken.epub"
            _phase1_book(src, broken=True)
            original = src.read_bytes()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck",
                    side_effect=[CheckResult(2, 0, 0), CheckResult(0, 0, 0)],
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc = main(
                    [
                        "run",
                        "phase1",
                        "--apply-lossy",
                        "--backup=-backup",
                        "--",
                        "-incoming",
                    ]
                )
            self.assertEqual(rc, 0)
            (saved,) = Path("-backup").rglob(src.name)
            self.assertEqual(saved.read_bytes(), original)
            self.assertNotEqual(src.read_bytes(), original)

    def test_unwritable_phase1_json(self):
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("bindery.cli.epubcheck_available", return_value=True),
            mock.patch("bindery.cli.run_epubcheck", return_value=CheckResult(0, 0, 0)),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as err,
        ):
            _phase1_book(Path(td) / "clean.epub", broken=False)
            self.assertEqual(main(["run", "phase1", td, "--json", td]), 1)
            self.assertIn("error: cannot write --json", err.getvalue())

    def test_readonly_run_decides_but_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _phase1_book(root / "broken.epub", broken=True)
            _phase1_book(root / "clean.epub", broken=False)
            jout = root / "phase1.json"
            results = [
                CheckResult(2, 0, 0),  # sweep broken: fatal, selected
                CheckResult(0, 0, 0),  # sweep clean: skipped
                CheckResult(0, 0, 0),  # 'after' for broken (before reused)
            ]
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    [
                        "run",
                        "phase1",
                        td,
                        "--json",
                        str(jout),
                        "--non-interactive",
                    ]
                )
            data = json.loads(jout.read_text())
        self.assertEqual(rc, 0)
        self.assertEqual(data["mode"], "phase1")
        self.assertFalse(data["apply_lossy"])
        # the runner (not just the parser) carries the flag into the payload
        self.assertTrue(data["non_interactive"])
        # a consent question is not a defect: both books read clean, but the
        # repairable one is held in decisions_needed for the caller
        statuses = {b["path"]: b["status"] for b in data["books"]}
        self.assertEqual(set(statuses.values()), {"clean"})
        (decision,) = data["decisions_needed"]
        # issue #44: the queued repair fires no lossy strip, so the decision
        # is the plain apply with the exact follow-up command, not the
        # lossy-consent label
        self.assertEqual(decision["decision"], "apply")
        self.assertIn("broken.epub", " ".join(decision["books"]))
        self.assertIn("--only all --all --apply", decision["detail"])
        self.assertIn("decisions needed", out.getvalue())

    def test_apply_lossy_is_the_consent_and_applies_with_backup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # backups must live outside the vetted directory (phase1's own
            # contract, now enforced by run_library's in-tree rejection)
            vet = root / "vetted"
            vet.mkdir()
            _phase1_book(vet / "broken.epub", broken=True)
            _phase1_book(vet / "clean.epub", broken=False)
            bdir = root / "backups"
            jout = root / "phase1.json"
            results = [
                CheckResult(2, 0, 0),
                CheckResult(0, 0, 0),
                CheckResult(0, 0, 0),
            ]
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    [
                        "run",
                        "phase1",
                        str(vet),
                        "--apply-lossy",
                        "--backup",
                        str(bdir),
                        "--json",
                        str(jout),
                    ]
                )
            data = json.loads(jout.read_text())
            # the consent applied the repair and the backup captured the
            # original; read the files before the tmp context deletes them
            backup_names = [p.name for p in bdir.rglob("*.epub")]
            with zipfile.ZipFile(next(p for p in bdir.rglob("broken.epub"))) as z:
                self.assertIn(b"<p>", z.read("t.xhtml"))
            with zipfile.ZipFile(vet / "broken.epub") as z:
                repaired = z.read("t.xhtml").decode()
        self.assertEqual(rc, 0)
        self.assertTrue(data["apply_lossy"])
        self.assertEqual(data["decisions_needed"], [])
        self.assertEqual(data["summary"]["repair"]["applied"], 1)
        self.assertEqual(backup_names, ["broken.epub"])
        self.assertEqual(repaired.count("<p>"), repaired.count("</p>"))

    def test_usage_errors(self):
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "empty"
            empty.mkdir()
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                self.assertEqual(main(["run", "phase1", str(empty)]), 1)
                self.assertEqual(main(["run", "phase1", str(Path(td) / "nope")]), 1)
        self.assertIn("no .epub", err.getvalue())

    def test_non_interactive_flag_wiring(self):
        args = build_parser().parse_args(["run", "phase1", "/tmp", "--non-interactive"])
        self.assertTrue(args.non_interactive)
        self.assertFalse(args.apply_lossy)
        p3 = build_parser().parse_args(
            ["run", "phase3", "--ids", "1", "--non-interactive"]
        )
        self.assertTrue(p3.non_interactive)


class TestPhase1AcceptedResiduals(unittest.TestCase):
    @staticmethod
    def _book(folder, errors, *, lossy=False, applied=False):
        fix = "stub_docs_dropped" if lossy else "cover_nook_reordered"
        return {
            "path": f"{folder}/book.epub",
            "repair": {
                "status": "accept",
                "applied": applied,
                "fixes": {fix: 1},
                "before": {"fatals": 0, "errors": 7, "warnings": 0},
                "after": {"fatals": 0, "errors": errors, "warnings": 1},
            },
        }

    def test_clean_audit_uses_the_candidate_error_count(self):
        audit = {"status": "clean"}
        self.assertEqual(_phase1_status(audit, self._book("a", 3)["repair"]), "problem")
        self.assertEqual(_phase1_status(audit, self._book("b", 0)["repair"]), "clean")

    def test_preview_keeps_each_residual_with_its_own_decision(self):
        plain = self._book("plain", 3)
        lossy = self._book("lossy", 1, lossy=True)
        clean = self._book("clean", 0)
        decisions = _phase1_decisions([plain, lossy, clean], apply=False)
        by_kind = {d["decision"]: d for d in decisions}
        self.assertCountEqual(by_kind, ["apply", "apply_lossy"])
        self.assertCountEqual(by_kind["apply"]["books"], [plain["path"], clean["path"]])
        self.assertEqual(by_kind["apply_lossy"]["books"], [lossy["path"]])
        for kind, book, other, count in (
            ("apply", plain, lossy, 3),
            ("apply_lossy", lossy, plain, 1),
        ):
            detail = by_kind[kind]["detail"]
            self.assertIn(book["path"], detail)
            self.assertIn(f"{count} validation error", detail)
            self.assertNotIn(other["path"], detail)
            self.assertNotIn(clean["path"], detail)

    def test_applied_residual_needs_manual_repair_without_another_apply(self):
        book = self._book("plain", 3, applied=True)
        clean = self._book("clean", 0, applied=True)
        (decision,) = _phase1_decisions([book, clean], apply=True)
        self.assertEqual(decision["decision"], "manual_repair")
        self.assertEqual(decision["books"], [book["path"]])
        self.assertIn("3 validation errors", decision["detail"])


class TestWatermarkRefusalDecision(unittest.TestCase):
    """A watermark the strip refused to remove (an unclosed stamp anchor whose
    match swallowed prose) is a manual-repair question: it must surface as a
    decision on the read-only path AND under --apply-lossy, never vanish."""

    def _refusal_book(self):
        return {
            "path": "/tmp/x/stranded.epub",
            "audit": None,
            "repair": {
                "status": "equal",
                "summary": "watermark_refusals:1 (no measurable gain)",
                "fixes": {},
                "ncx_uid_synced": False,
                "watermark_refusals": 1,
            },
        }

    def test_lossy_marker_book_reads_apply_lossy(self):
        for marker in ("stub_docs_dropped", "dead_font_faces_stripped"):
            with self.subTest(marker=marker):
                book = self._refusal_book()
                book["repair"] = {
                    "status": "accept",
                    "summary": f"{marker}:3",
                    "fixes": {marker: 3},
                    "ncx_uid_synced": False,
                    "watermark_refusals": 0,
                }
                decisions = _phase1_decisions([book], apply=False)
                (d,) = [d for d in decisions if d["decision"] == "apply_lossy"]
                self.assertIn("stranded.epub", " ".join(d["books"]))

    def test_polish_only_book_reads_plain_apply(self):
        book = self._refusal_book()
        book["repair"] = {
            "status": "accept",
            "summary": "img_alt_added:2, media_types_normalized:1",
            "fixes": {"img_alt_added": 2, "media_types_normalized": 1},
            "ncx_uid_synced": False,
            "watermark_refusals": 0,
        }
        decisions = _phase1_decisions([book], apply=False)
        (d,) = decisions
        self.assertEqual(d["decision"], "apply")
        self.assertIn("--only all --all --apply", d["detail"])

    def test_refusal_surfaces_readonly(self):
        decisions = _phase1_decisions([self._refusal_book()], apply=False)
        (d,) = [d for d in decisions if d["decision"] == "manual_watermark_repair"]
        self.assertIn("stranded.epub", " ".join(d["books"]))
        self.assertIn("by hand", d["detail"])

    def test_refusal_surfaces_under_apply_lossy(self):
        book = self._refusal_book()
        book["repair"] = {
            "status": "accept",
            "summary": "stripped_watermarks:1, watermark_refusals:1",
            "fixes": {"stripped_watermarks": 1},
            "ncx_uid_synced": False,
            "watermark_refusals": 1,
        }
        decisions = _phase1_decisions([book], apply=True)
        (d,) = decisions  # apply recorded: only the manual-repair question remains
        self.assertEqual(d["decision"], "manual_watermark_repair")
        self.assertIn("stranded.epub", " ".join(d["books"]))


class TestPrePostOccurrenceTotals(unittest.TestCase):
    """_pre_post_summary's occurrence aggregation (#188): totals ride beside
    the aggregated fields when every swept record reported the scale; a run
    with mixed coverage states no occurrence total at all, because a sum over
    only the contributors would read as whole, and a partial total is exactly
    the mis-tally class #188 closes."""

    def test_occurrence_totals_sum_when_every_record_reports_the_scale(self):
        books = [
            {
                "applied": True,
                "status": "accept",
                "before": {
                    "fatals": 1,
                    "errors": 2,
                    "warnings": 0,
                    "fatals_occurrences": 1,
                    "errors_occurrences": 5,
                    "warnings_occurrences": 0,
                },
                "after": {
                    "fatals": 0,
                    "errors": 1,
                    "warnings": 0,
                    "fatals_occurrences": 0,
                    "errors_occurrences": 2,
                    "warnings_occurrences": 0,
                },
            },
            {
                "applied": False,
                "status": "nochange",
                "before": {
                    "fatals": 0,
                    "errors": 3,
                    "warnings": 1,
                    "fatals_occurrences": 0,
                    "errors_occurrences": 4,
                    "warnings_occurrences": 1,
                },
                "after": {
                    "fatals": 0,
                    "errors": 3,
                    "warnings": 1,
                    "fatals_occurrences": 0,
                    "errors_occurrences": 4,
                    "warnings_occurrences": 1,
                },
            },
        ]
        before, after, projected = cli._pre_post_summary(books)
        self.assertEqual(
            before,
            {
                "fatals": 1,
                "errors": 5,
                "warnings": 1,
                "fatals_occurrences": 1,
                "errors_occurrences": 9,
                "warnings_occurrences": 1,
            },
        )
        # the unapplied book contributes its before counts to the after total
        self.assertEqual(
            after,
            {
                "fatals": 0,
                "errors": 4,
                "warnings": 1,
                "fatals_occurrences": 0,
                "errors_occurrences": 6,
                "warnings_occurrences": 1,
            },
        )
        self.assertEqual(projected, {"fatals": 0, "errors": 0, "warnings": 0})

    def test_mixed_coverage_states_no_occurrence_total(self):
        # one book measured by the summary-line fallback: a total over only
        # the reporting book would read as whole, so the scale stays unstated
        books = [
            {
                "applied": True,
                "status": "accept",
                "before": {
                    "fatals": 1,
                    "errors": 2,
                    "warnings": 0,
                    "fatals_occurrences": 1,
                    "errors_occurrences": 5,
                    "warnings_occurrences": 0,
                },
                "after": {
                    "fatals": 0,
                    "errors": 1,
                    "warnings": 0,
                    "fatals_occurrences": 0,
                    "errors_occurrences": 2,
                    "warnings_occurrences": 0,
                },
            },
            {
                "applied": False,
                "status": "nochange",
                "before": {"fatals": 0, "errors": 3, "warnings": 1},
                "after": {"fatals": 0, "errors": 3, "warnings": 1},
            },
        ]
        before, after, projected = cli._pre_post_summary(books)
        for total in (before, after, projected):
            self.assertEqual(set(total), {"fatals", "errors", "warnings"})
        self.assertEqual((before["errors"], after["errors"]), (5, 4))

    def test_a_run_without_reported_occurrences_has_no_occurrence_keys(self):
        books = [
            {
                "applied": False,
                "status": "nochange",
                "before": {"fatals": 0, "errors": 2, "warnings": 0},
                "after": {"fatals": 0, "errors": 2, "warnings": 0},
            }
        ]
        before, after, projected = cli._pre_post_summary(books)
        for total in (before, after, projected):
            self.assertEqual(set(total), {"fatals", "errors", "warnings"})


class TestRunPhase3(unittest.TestCase):
    """run phase3: the post-import scoped repair sweep. The phase-3 skill's
    step-10 scope warning is mechanized: no --ids, no sweep, exit 2."""

    def setUp(self):
        # Whether Calibre is open on this machine must not decide a test.
        closed = mock.patch("bindery.cli._calibre_running", return_value=False)
        closed.start()
        self.addCleanup(closed.stop)

    def _library(self, root):
        return TestLibraryIdScoping._library(self, root)

    def test_unwritable_phase3_json(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            with (
                contextlib.chdir(root),
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch(
                    "bindery.cli.run_epubcheck", return_value=CheckResult(0, 0, 0)
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(main(["run", "phase3", "--ids", "1", "--json", td]), 1)
                self.assertIn("error: cannot write --json", err.getvalue())

    def test_unscoped_sweep_is_refused_with_exit_2(self):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(main(["run", "phase3"]), 2)
            self.assertEqual(main(["run", "phase3", "--ids", ","]), 2)
        self.assertIn("refused", err.getvalue())

    def test_missing_library_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "nowhere"
            empty.mkdir()
            old = os.getcwd()
            os.chdir(empty)
            try:
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    rc = main(["run", "phase3", "--ids", "1"])
            finally:
                os.chdir(old)
        self.assertEqual(rc, 1)
        self.assertIn("metadata.db", err.getvalue())

    def test_scoped_run_applies_into_the_library(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            # book 1 must give the repair engine something to fix: an unclosed
            # <p> that only --reserialize repairs (a nochange book never
            # reaches validation, so it would never apply)
            broken = root / "A" / "One (1)" / "One - Author.epub"
            with zipfile.ZipFile(broken, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "META-INF/container.xml",
                    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>',
                )
                z.writestr(
                    "content.opf",
                    '<package xmlns="http://www.idpf.org/2007/opf">'
                    '<manifest><item id="c1" href="t.xhtml" '
                    'media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="c1"/></spine></package>',
                )
                z.writestr(
                    "t.xhtml",
                    "<html><body><p>"
                    + ("prose prose prose " * 20)
                    + "<p>more</body></html>",
                )
            jout = root / "phase3.json"
            results = [
                CheckResult(1, 0, 0),  # sweep book 1: fatal, selected
                CheckResult(0, 0, 0),  # 'after' (before reused)
            ]
            out, err = io.StringIO(), io.StringIO()
            old = os.getcwd()
            os.chdir(root)
            try:
                with (
                    mock.patch("bindery.cli.epubcheck_available", return_value=True),
                    mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    rc = main(["run", "phase3", "--ids", "1", "--json", str(jout)])
            finally:
                os.chdir(old)
            data = json.loads(jout.read_text())
        self.assertEqual(rc, 0)
        self.assertEqual(data["mode"], "phase3")
        self.assertEqual(data["summary"]["scoped"], 1)
        self.assertEqual(data["summary"]["before"]["fatals"], 1)
        self.assertEqual(data["summary"]["after"]["fatals"], 0)
        self.assertEqual(data["summary"]["repair"]["applied"], 1)
        self.assertEqual(data["decisions_needed"], [])
        self.assertIn("PHASE 3 SUMMARY", out.getvalue())

    def test_rejected_projection_is_not_summed_into_the_totals(self):
        # the 2026-09-13 OMW incident (the Ghost Brigades shape): a clean
        # applied repair plus one REGRESSION reject printed before
        # 0f/51e -> after 1f/27e, because the rejected candidate's projected
        # after-state was summed into the totals and a mid-run stop was spent
        # verifying no damage. The after total must read real post-run
        # states only; the projection belongs on its own labeled line.
        with tempfile.TemporaryDirectory() as td:
            root = self._library(Path(td))
            # book 1: an unclosed <p> only --reserialize repairs (0f/4e ->
            # 0f/3e, applied)
            broken = root / "A" / "One (1)" / "One - Author.epub"
            with zipfile.ZipFile(broken, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "META-INF/container.xml",
                    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>',
                )
                z.writestr(
                    "content.opf",
                    '<package xmlns="http://www.idpf.org/2007/opf">'
                    '<manifest><item id="c1" href="t.xhtml" '
                    'media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="c1"/></spine></package>',
                )
                z.writestr(
                    "t.xhtml",
                    "<html><body><p>"
                    + ("prose prose prose " * 20)
                    + "<p>more</body></html>",
                )
            # book 2 (the Ghost Brigades stand-in): a headless <title> gives
            # --fix-missing-title a fix to attempt, and the mocked candidate
            # measurement REGRESSES (0f/47e -> 1f/24e), so the gate rejects
            # and nothing is applied
            titleless = root / "A" / "Two (2)" / "Two - Author.epub"
            with zipfile.ZipFile(titleless, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "META-INF/container.xml",
                    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>',
                )
                z.writestr(
                    "content.opf",
                    '<package xmlns="http://www.idpf.org/2007/opf">'
                    '<manifest><item id="c1" href="t.xhtml" '
                    'media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="c1"/></spine></package>',
                )
                z.writestr(
                    "t.xhtml",
                    "<html><head></head><body><p>prose prose prose</p></body></html>",
                )
            jout = root / "phase3.json"
            results = [
                CheckResult(0, 4, 0),  # sweep book 1 (0f/4e): candidate
                CheckResult(0, 47, 0),  # sweep book 2 (0f/47e): candidate
                CheckResult(0, 3, 0),  # book 1 candidate: accept, applied
                CheckResult(1, 24, 0),  # book 2 candidate: REGRESSION, reject
            ]
            out, err = io.StringIO(), io.StringIO()
            old = os.getcwd()
            os.chdir(root)
            try:
                with (
                    mock.patch("bindery.cli.epubcheck_available", return_value=True),
                    mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    rc = main(["run", "phase3", "--ids", "1,2", "--json", str(jout)])
            finally:
                os.chdir(old)
            data = json.loads(jout.read_text())
        self.assertEqual(rc, 2)  # the reject is trouble
        summary = data["summary"]
        self.assertEqual(summary["before"], {"fatals": 0, "errors": 51, "warnings": 0})
        # after sums real states only: applied 0f/3e + untouched 0f/47e
        self.assertEqual(summary["after"], {"fatals": 0, "errors": 50, "warnings": 0})
        self.assertEqual(
            summary["rejected_projection"],
            {"fatals": 1, "errors": 24, "warnings": 0},
        )
        self.assertIn("rejected projections (not applied): 1f/24e", out.getvalue())
        # the phase3 payload states both oracle scales in its counting block
        self.assertIn(
            "aggregated unique epubcheck JSON messages",
            data["counting"]["fatals_errors_warnings"],
        )
        statuses = {b["path"].split("/")[-1]: b["status"] for b in data["books"]}
        self.assertEqual(statuses["One - Author.epub"], "accept")
        self.assertEqual(statuses["Two - Author.epub"], "reject")


class TestSweepWorkers(unittest.TestCase):
    """--workers N: concurrent epubcheck workers over the --sweep candidate
    pass (Phase 8 stretch). Default 1 is the serial sweep; N > 1 must select
    the same candidates in the same order, reuse the sweep result as the
    book's before-measurement, and keep --limit lazy within one window of
    overshoot."""

    def test_flag_defaults_to_one(self):
        parser = build_parser()
        self.assertEqual(parser.parse_args(["library", "/tmp"]).workers, 1)
        self.assertEqual(
            parser.parse_args(["library", "/tmp", "--workers", "4"]).workers, 4
        )

    def test_invalid_worker_count_is_a_usage_error(self):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = main(["library", "/tmp", "--workers", "0", "--no-validate"])
        self.assertEqual(rc, 1)
        self.assertIn("--workers", err.getvalue())

    def test_parallel_sweep_selects_like_the_serial_one(self):
        # a path-keyed oracle: threads complete in any order, but every
        # book's result is pinned to the book, so determinism survives
        # entry_count rides every call now (#66): the real oracle accepts
        # the keyword, so the fake must too
        def oracle(path, entry_count=None):
            return (
                CheckResult(1, 0, 0) if path.name == "a.epub" else CheckResult(0, 0, 0)
            )

        with tempfile.TemporaryDirectory() as td:
            for name in ("a", "b", "c"):
                build(Path(td) / f"{name}.epub")
            jout = Path(td) / "report.json"
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch("bindery.cli.run_epubcheck", side_effect=oracle),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    [
                        "library",
                        td,
                        "--sweep",
                        "--only",
                        "fatals",
                        "--workers",
                        "3",
                        "--json",
                        str(jout),
                    ]
                )
            data = json.loads(jout.read_text())
        self.assertEqual(rc, 0)
        statuses = {Path(b["path"]).name: b["status"] for b in data["books"]}
        self.assertEqual(list(statuses), ["a.epub"])
        # the sweep result was reused as the before-measurement and the gate
        # accepted the no-op-fix candidate exactly as the serial sweep would
        self.assertEqual(statuses["a.epub"], "accept")
        self.assertEqual(data["summary"]["accepted"], 1)

    def test_limit_stays_lazy_within_one_window(self):
        checked: list[str] = []

        # entry_count rides every call now (#66): the real oracle accepts
        # the keyword, so the fake must too
        def oracle(path, entry_count=None):
            checked.append(path.name)
            # Error-flat, never fatal: a fatal-flat book with a fired core
            # fix reads partial since the masked-axis rule (issue #22), and
            # partial books are trouble (exit 2). An error-flat one reads
            # equal, which the #191 residual rule also reports as trouble;
            # the limit/window mechanic under test is independent of the
            # exit code either way.
            return CheckResult(0, 1, 0)

        with tempfile.TemporaryDirectory() as td:
            for name in ("a", "b", "c", "d", "e"):
                build(Path(td) / f"{name}.epub")
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch("bindery.cli.run_epubcheck", side_effect=oracle),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(
                    [
                        "library",
                        td,
                        "--sweep",
                        "--only",
                        "all",
                        "--limit",
                        "1",
                        "--workers",
                        "2",
                    ]
                )
        self.assertEqual(rc, 2)
        # the first window (a, b) is checked; the keeper limit of 1 stops the
        # sweep there: at most one window of overshoot, never the whole tree.
        # (2 sweep calls + 1 after-validation on the candidate: the fixture's
        # &nbsp; always gives the core pass a fix, so the candidate validates.)
        self.assertEqual(len(checked), 3)

    def test_serial_limit_checks_exactly_the_limit(self):
        checked: list[str] = []

        # entry_count rides every call now (#66): the real oracle accepts
        # the keyword, so the fake must too
        def oracle(path, entry_count=None):
            checked.append(path.name)
            # Error-flat, never fatal: see test_limit_stays_lazy_within_one_window.
            return CheckResult(0, 1, 0)

        with tempfile.TemporaryDirectory() as td:
            for name in ("a", "b", "c", "d", "e"):
                build(Path(td) / f"{name}.epub")
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch("bindery.cli.run_epubcheck", side_effect=oracle),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = main(["library", td, "--sweep", "--only", "all", "--limit", "1"])
        # equal with a measured error is trouble since #191 reached the lane
        self.assertEqual(rc, 2)
        # 1 sweep call + 1 after-validation on the single candidate
        self.assertEqual(len(checked), 2)


class TestPartialBooksAreTrouble(unittest.TestCase):
    """Brandon's option-A call (2026-09-10): a partial book (improved but
    still unable to open) is trouble -- library and phase3 exit 2 on it,
    agreeing with phase1's existing mapping."""

    def test_library_exits_2_on_a_partial_book(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _phase1_book(root / "a.epub", broken=True)
            jout = root / "lib.json"
            results = [
                CheckResult(3, 0, 0),  # the sweep's before-measurement
                CheckResult(1, 0, 0),  # after: fewer fatals, still fatal
            ]
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli.epubcheck_available", return_value=True),
                mock.patch("bindery.cli.run_epubcheck", side_effect=results),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = cli.run_library(
                    build_parser().parse_args(
                        [
                            "library",
                            str(root),
                            "--sweep",
                            "--only",
                            "all",
                            "--all",
                            "--apply",
                            "--json",
                            str(jout),
                        ]
                    )
                )
            data = json.loads(jout.read_text())
        self.assertEqual(rc, 2)
        self.assertEqual(data["summary"]["partial"], 1)
        # a partial book is never auto-applied
        self.assertEqual(data["summary"]["applied"], 0)


class TestCoverGate(unittest.TestCase):
    """--fix-cover's apply path: the cover wiring is invisible to epubcheck
    (a dangling meta is no schema finding), so a cover-only repair answers
    'equal' from the improvement gate; it is accepted under the same
    no_worse bar the lossy strips use, with the partial rule intact."""

    def _cover_verdict(self, before, after):
        report = RepairReport(fixes={"cover_meta_repointed": 1})
        return gate_verdict(report, before, after, RepairFlags(fix_cover=True))

    def test_identical_counts_accept_via_no_worse(self):
        o = self._cover_verdict(CheckResult(0, 0, 0), CheckResult(0, 0, 0))
        self.assertEqual(o.status, "accept")

    def test_still_fatal_book_is_partial_not_accept(self):
        o = self._cover_verdict(CheckResult(3, 0, 0), CheckResult(1, 0, 0))
        self.assertEqual(o.status, "partial")

    def test_regression_rejects(self):
        o = self._cover_verdict(CheckResult(0, 0, 0), CheckResult(0, 1, 0))
        self.assertEqual(o.status, "reject")


class TestStackFreeFloorGuard(unittest.TestCase):
    """Since the v0.40.0 floor drop the VirInvictus stack (vir-tui, cquarry)
    is marker-gated out of 3.12/3.13 installs; the audit/library surfaces
    must say so cleanly (trouble exit, one stderr line) instead of dying
    with a traceback. Poisoning sys.modules stands in for the absent
    library whatever the dev machine has installed."""

    def test_missing_stack_is_a_clean_trouble_exit(self):
        with tempfile.TemporaryDirectory() as td:
            # any .epub name reaches the audit scan's first ui render, which
            # is the first point the gated library would load
            (Path(td) / "x.epub").write_bytes(b"not a zip")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(sys.modules, {"vir_tui": None}):
                with redirect_stdout(out), redirect_stderr(err):
                    rc = main(["audit", "content", td])
            self.assertEqual(rc, 2)
            self.assertIn("installs only on Python 3.14+", err.getvalue())
            self.assertIn("vir_tui", err.getvalue())


class TestStripStubDocsGate(unittest.TestCase):
    """--strip-stub-docs rides the no_worse bar like the other lossy strips:
    identical counts accept, a still-fatal book stays partial (never
    auto-applied), a regression rejects."""

    def _strip_verdict(self, before, after):
        report = RepairReport(fixes={"stub_docs_dropped": 3})
        return gate_verdict(report, before, after, RepairFlags(strip_stub_docs=True))

    def test_identical_counts_accept_via_no_worse(self) -> None:
        o = self._strip_verdict(CheckResult(0, 0, 0), CheckResult(0, 0, 0))
        self.assertEqual(o.status, "accept")

    def test_still_fatal_book_is_partial_not_accept(self) -> None:
        o = self._strip_verdict(CheckResult(3, 0, 0), CheckResult(1, 0, 0))
        self.assertEqual(o.status, "partial")

    def test_regression_rejects(self) -> None:
        o = self._strip_verdict(CheckResult(0, 1, 0), CheckResult(0, 2, 0))
        self.assertEqual(o.status, "reject")


class TestMaskedFatalGain(unittest.TestCase):
    """The gate's masked axis. Issue #9 named it for the NCX uid sync; issue
    #22 generalized it to every fired fix: a still-fatal package keeps
    epubcheck's per-file halt, so real work below the halt — a sync, a
    cleared error axis, a second latent fatal unmasked by the fix that
    cleared the first — measures as no gain, and the verdict must not call
    it gainless. Noop + fatals on both sides reclassifies to partial: real
    work the oracle could not see, still-fatal rules intact."""

    def _verdict(self, before, after, report):
        return gate_verdict(report, before, after)

    def test_masked_sync_is_partial_not_equal(self):
        report = RepairReport(ncx_uid_synced=True)
        o = self._verdict(CheckResult(2, 1, 0), CheckResult(2, 1, 0), report)
        self.assertEqual(o.status, "partial")
        self.assertNotIn("no measurable gain", o.summary)
        self.assertIn("ncx_uid_synced", o.summary)

    def test_sync_without_fatals_stays_gate_measured(self):
        # A parseable package lets epubcheck see the NCX axis; a noop there
        # means the sync bought nothing epubcheck measures.
        report = RepairReport(ncx_uid_synced=True)
        o = self._verdict(CheckResult(0, 0, 0), CheckResult(0, 0, 0), report)
        self.assertEqual(o.status, "equal")
        self.assertIn("no measurable gain", o.summary)

    def test_masked_sync_fatals_reduced_stays_partial(self):
        # The gate itself answers partial when fatals merely dropped; the
        # reclassification must not downgrade a better verdict.
        report = RepairReport(ncx_uid_synced=True)
        o = self._verdict(CheckResult(2, 1, 0), CheckResult(1, 1, 0), report)
        self.assertEqual(o.status, "partial")

    def test_reject_never_reclassified(self):
        report = RepairReport(ncx_uid_synced=True)
        o = self._verdict(CheckResult(1, 0, 0), CheckResult(2, 0, 0), report)
        self.assertEqual(o.status, "reject")

    def test_fired_fix_still_fatal_is_partial_not_equal(self):
        # Issue #22's exact shape (the Hackers dc:date scar): the fix fired,
        # cleared one fatal, and unmasked a latent second (1f/1e -> 1f/0e):
        # fatals read 1 -> 1, the gate says noop, and equal would hide a
        # book that still will not open.
        report = RepairReport(fixes={"unbound_prefixes_bound": 1})
        o = self._verdict(CheckResult(1, 1, 0), CheckResult(1, 0, 0), report)
        self.assertEqual(o.status, "partial")
        self.assertNotIn("no measurable gain", o.summary)
        self.assertIn("unbound_prefixes_bound", o.summary)

    def test_unrelated_fix_on_still_fatal_book_is_partial(self):
        # Any fired fix under a still-fatal package sits on a masked axis:
        # the per-file halt hides whatever the fix cleared below it.
        report = RepairReport(fixes={"fix_manifest_ids": 1})
        o = self._verdict(CheckResult(2, 0, 0), CheckResult(2, 0, 0), report)
        self.assertEqual(o.status, "partial")

    def test_clean_book_noop_stays_equal(self):
        # No fatals, no unmasking: a noop is a noop, and a clean book must
        # not land on the manual list.
        report = RepairReport(fixes={"fix_manifest_ids": 1})
        o = self._verdict(CheckResult(0, 1, 0), CheckResult(0, 1, 0), report)
        self.assertEqual(o.status, "equal")
        self.assertIn("no measurable gain", o.summary)


class TestHelpLayout(unittest.TestCase):
    """The two-level help contract (the 2026-10-06 restructure): the compact
    --help is grouped with one-line flags and a short usage line, and
    --help-repairs prints the full reference carrying every flag's long
    description. The flag surface itself is pinned by test_flags_wiring; this
    module pins the presentation."""

    def _subparser(self, name):
        parser = build_parser()
        for a in parser._actions:
            if isinstance(a, argparse._SubParsersAction):
                return a.choices[name]
        self.fail("no subparsers on build_parser()")

    def _format(self, name):
        return self._subparser(name).format_help()

    def test_usage_line_is_short(self):
        for verb, tail_ in (
            ("repair", "[options] path [output]"),
            ("library", "[options] path"),
        ):
            usage = self._format(verb).splitlines()[0]
            self.assertEqual(usage, f"usage: bindery {verb} {tail_}", verb)

    def test_compact_help_groups_every_flag_once(self):
        from bindery.cli import _REPAIR_FLAG_TABLE

        for verb in ("repair", "library"):
            text = self._format(verb)
            self.assertIn(
                "lossy strips (these delete converter-injected content; "
                "accepted on a no-worse bar)",
                text,
                verb,
            )
            for rows in _REPAIR_FLAG_TABLE.values():
                for dest, _short, _long in rows:
                    option = "--" + dest.replace("_", "-")
                    self.assertIn(option, text, f"{verb}: {option}")

    def test_lossy_flags_carry_the_prefix(self):
        from bindery.cli import _REPAIR_FLAG_TABLE

        text = self._format("repair")
        for dest, short, _long in _REPAIR_FLAG_TABLE[
            "lossy strips (these delete converter-injected content; "
            "accepted on a no-worse bar)"
        ]:
            self.assertTrue(short.startswith("LOSSY:"), dest)
            # the one-liner must survive into the rendered help intact
            self.assertIn(short.split(":")[0] + ":", text)

    def test_help_repairs_prints_the_full_reference(self):
        from bindery.cli import _REPAIR_FLAG_TABLE

        for verb in ("repair", "library"):
            buf = io.StringIO()
            with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(buf):
                main([verb, "--help-repairs"])
            self.assertEqual(cm.exception.code, 0, verb)
            text = buf.getvalue()
            for rows in _REPAIR_FLAG_TABLE.values():
                for dest, _short, _long in rows:
                    self.assertIn(
                        "--" + dest.replace("_", "-"), text, f"{verb}: {dest}"
                    )
            # long-text sentinels from two different groups
            self.assertIn("XML NameChar set", text, verb)
            self.assertIn("no-worse", text, verb)

    def test_help_repairs_theme_codes_when_colored(self):
        from bindery import cli

        text = cli._repair_flag_reference(color=True)
        # the exact CPython 3.14 argparse theme: heading blue, prog magenta,
        # long-option cyan
        self.assertIn("\x1b[1;34m", text)
        self.assertIn("\x1b[35mbindery\x1b[0m", text)
        self.assertIn("\x1b[1;36m--fix-ids\x1b[0m", text)
        self.assertIn("\x1b[1;34mlossy strips", text)

    def test_help_repairs_strip_invariant(self):
        # colored, codes stripped == plain, byte for byte: one layout path
        # serves both faces (the lattice-music invariant)
        import re

        from bindery import cli

        colored = cli._repair_flag_reference(color=True)
        plain = cli._repair_flag_reference(color=False)
        self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", colored), plain)

    def test_help_repairs_piped_output_is_plain(self):
        # a pipe (tests, README embedding) never carries codes
        for verb in ("repair", "library"):
            buf = io.StringIO()
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(buf):
                main([verb, "--help-repairs"])
            self.assertNotIn("\x1b[", buf.getvalue(), verb)

    def test_help_gate_tracks_argparse(self):
        # the gate IS argparse's own detection on 3.14+ (so -h and
        # --help-repairs can never disagree); plain False below, where
        # argparse has no colorization
        import os

        from bindery import cli

        if sys.version_info < (3, 14):
            self.assertFalse(cli._can_color_help())
            return
        from _colorize import can_colorize

        self.assertEqual(cli._can_color_help(), can_colorize())
        # NO_COLOR suppresses on every interpreter
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertFalse(cli._can_color_help())

    def test_help_repairs_is_not_a_selection_flag(self):
        # _HelpRepairsAction is deliberately not a store_true: the wiring
        # test counts store_true dests as repair selections
        from argparse import _StoreTrueAction

        p = self._subparser("repair")
        dests = {a.dest for a in p._actions if isinstance(a, _StoreTrueAction)}
        self.assertNotIn("help_repairs", dests)


class TestFastSweepVerb(unittest.TestCase):
    """The folded sweep's CLI surface (#67): invocation trouble is exit 1
    with one stderr line, and --summary is extract-only."""

    def test_summary_requires_extract_mode(self):
        args = build_parser().parse_args(["fast-sweep", "--summary", "/tmp"])
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli.run_fast_sweep(args)
        self.assertEqual(rc, 1)
        self.assertIn("--summary works with --mode=extract", err.getvalue())

    def test_missing_root_exits_one(self):
        args = build_parser().parse_args(["fast-sweep", "/nonexistent/root"])
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli.run_fast_sweep(args)
        self.assertEqual(rc, 1)
        self.assertIn("not a directory", err.getvalue())

    def test_theme_flag_parses_and_rejects_unknown(self):
        args = build_parser().parse_args(["--theme", "hacker", "repair", "x.epub"])
        self.assertEqual(args.theme, "hacker")
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["--theme", "bogus", "repair", "x.epub"])

    def test_fallback_names_the_skipped_oracle_sidecar(self):
        # Issue #225: the epubcheck-only fallback cannot write the epubveri
        # sidecar a requested --oracle-out names; say so instead of silence.
        with tempfile.TemporaryDirectory() as td:
            oracle_out = Path(td) / "epubveri.txt"
            args = build_parser().parse_args(
                ["fast-sweep", td, "--epubveri", "--oracle-out", str(oracle_out)]
            )
            err = io.StringIO()
            with (
                mock.patch.object(fastsweep, "find_jar", return_value=Path("x.jar")),
                mock.patch.object(fastsweep, "find_epubveri", return_value=None),
                mock.patch.object(
                    fastsweep, "run", return_value=["fatals,errors,warnings,path"]
                ),
                redirect_stderr(err),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli.run_fast_sweep(args)
            self.assertEqual(rc, 0)
            self.assertIn("skipped", err.getvalue())
            self.assertIn(str(oracle_out), err.getvalue())
            self.assertFalse(oracle_out.exists())


class TestDiffPreview(unittest.TestCase):
    """--diff (issue #70 item 6): a unified diff of every text entry the
    candidate changed, display material only, never part of the gate."""

    def test_diff_prints_the_changed_entry(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "OEBPS/content.opf",
                    '<?xml version="1.0"?><package '
                    'xmlns="http://www.idpf.org/2007/opf" version="2.0" '
                    'unique-identifier="uid"><metadata '
                    'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    "<dc:title>t</dc:title><dc:language>en</dc:language>"
                    '<dc:identifier id="uid" opf:scheme="isbn">9780000000000'
                    "</dc:identifier></metadata>"
                    '<manifest><item id="c1" href="c1.xhtml" '
                    'media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="c1"/></spine></package>',
                )
                z.writestr(
                    "OEBPS/c1.xhtml",
                    '<?xml version="1.0"?><html '
                    'xmlns="http://www.w3.org/1999/xhtml"><head><title>t'
                    "</title></head><body>"
                    '<span><div class="c">block</div></span></body></html>',
                )
            out = io.StringIO()
            with redirect_stdout(out):
                rc = main(
                    [
                        "repair",
                        str(src),
                        "--unwrap-block-in-inline",
                        "--no-validate",
                        "--diff",
                    ]
                )
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("--- a/OEBPS/c1.xhtml", text)
            self.assertIn("+++ b/OEBPS/c1.xhtml", text)
            self.assertIn("block", text)


class TestReceiptsDestination(unittest.TestCase):
    """Issue #369: `--receipts` appends to its destination, so it gets the
    same preflight as the reports, plus hard links."""

    def _refused(self, root, destination, *extra):
        err = io.StringIO()
        with (
            mock.patch.object(cli, "process_book") as work,
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            rc = main(
                [
                    "library",
                    str(root),
                    "--no-validate",
                    "--install-to-calibre",
                    "--receipts",
                    str(destination),
                    *extra,
                ]
            )
        self.assertEqual(rc, 1, err.getvalue())
        work.assert_not_called()
        self.assertNotIn("Traceback", err.getvalue())
        return err.getvalue()

    def test_inputs_and_aliases_are_refused_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            book, db = root / "in.epub", root / "metadata.db"
            build(book)
            db.write_bytes(b"catalogue")
            before = book.read_bytes()
            soft, hard = Path(td) / "soft.jsonl", Path(td) / "hard.jsonl"
            soft.symlink_to(db)
            hard.hardlink_to(db)
            for destination in (db, soft, hard):
                self.assertIn("library catalogue", self._refused(root, destination))
            self.assertIn("scanned EPUB", self._refused(root, book))
            self.assertEqual(db.read_bytes(), b"catalogue")
            self.assertEqual(book.read_bytes(), before)

    def test_other_reports_and_bad_paths_are_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            build(root / "in.epub")
            out = Path(td) / "out"
            for flag in ("--json", "--manual-list"):
                self.assertIn(
                    f"{flag} report", self._refused(root, out, flag, str(out))
                )
            self.assertIn("is a directory", self._refused(root, td))
            self.assertIn(
                "no such directory", self._refused(root, Path(td) / "no" / "r.jsonl")
            )
            self.assertFalse(out.exists())


class TestWorkbenchReportDestinations(unittest.TestCase):
    """Issue #369: every workbench verb preflights `--json` against what it
    reads and writes, before any work, and writes it atomically."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.book = self.root / "in.epub"
        self.other = self.root / "candidate.epub"
        build(self.book)
        build(self.other)
        self.before = self.root / "before.json"
        self.after = self.root / "after.json"
        self.plan = self.root / "plan.json"
        for path in (self.before, self.after):
            path.write_text('{"messages": []}')
        self.plan.write_text("{}")
        self.catalog = self.root / "metadata.db"
        self.catalog.write_bytes(b"catalogue")

    def _verbs(self):
        """(argv without --json, files the report must not replace)."""
        book, other = str(self.book), str(self.other)
        return {
            "quality": (["audit", "quality", book], [self.book]),
            "quality-record": (
                ["audit", "quality", book, "--validator-report", str(self.before)],
                [self.before],
            ),
            "search": (["search", "One", book], [self.book]),
            "listings": (["listings", book], [self.book]),
            "deltas": (
                ["deltas", str(self.before), str(self.after)],
                [self.before, self.after],
            ),
            "repair-plan": (
                ["repair-plan", book, "--flags", "fix_ids", "--consent", "fix_ids=B"]
                + ["--oracle-version", "5.4.0"],
                [self.book],
            ),
            "repair-plan draft": (
                ["repair-plan", book, "--from-validator", str(self.before)],
                [self.book, self.before],
            ),
            "plan draft": (["plan", "draft", book, "--doc", "c1.xhtml"], [self.book]),
            "split": (
                ["split", "--plan", str(self.plan), book]
                + ["--output", str(self.root / "new.epub")],
                [self.book, self.plan, self.root / "new.epub"],
            ),
            "recover": (
                ["recover", book, "--output", str(self.root / "new.epub")],
                [self.book, self.root / "new.epub"],
            ),
            "plan structure": (["plan", "structure", book], [self.book]),
            "restructure": (
                ["restructure", "--plan", str(self.plan), book]
                + ["--output", str(self.root / "new.epub")],
                [self.book, self.plan, self.root / "new.epub"],
            ),
            "verify": (["verify", book, other], [self.book, self.other]),
        }

    def _run(self, argv, destination):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = main([*argv, "--json", str(destination)])
        self.assertNotIn("Traceback", err.getvalue())
        return rc, err.getvalue()

    def test_inputs_outputs_and_catalogue_survive(self):
        alias = self.root / "alias.json"
        for verb, (argv, protected) in self._verbs().items():
            for path in (*protected, self.catalog):
                original = path.read_bytes() if path.exists() else None
                for destination in (path, alias):
                    alias.unlink(missing_ok=True)
                    alias.symlink_to(path)
                    with self.subTest(verb=verb, path=path.name, to=destination.name):
                        rc, err = self._run(argv, destination)
                        self.assertEqual(rc, 2, err)
                        self.assertIn("would overwrite", err)
                        now = path.read_bytes() if path.exists() else None
                        self.assertEqual(now, original)
        self.assertFalse((self.root / "new.epub").exists())

    def test_unwritable_destinations_are_one_clean_line(self):
        blocked = self.root / "file" / "r.json"
        blocked.parent.write_text("not a directory")
        for verb, (argv, _protected) in self._verbs().items():
            for destination in (self.root, blocked):
                with self.subTest(verb=verb, destination=destination.name):
                    rc, err = self._run(argv, destination)
                    self.assertEqual(rc, 2)
                    self.assertEqual(len(err.strip().splitlines()), 1, err)
                    self.assertIn("cannot write --json", err)

    def test_missing_report_directory_is_still_created(self):
        destination = self.root / "a" / "b" / "r.json"
        rc, err = self._run(["search", "One", str(self.book)], destination)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(destination.read_text())["tool"], "bindery")

    def test_failed_write_keeps_the_previous_report(self):
        report = self.root / "r.json"
        report.write_text("previous")
        with mock.patch("bindery._reports.os.replace", side_effect=OSError("full")):
            rc, err = self._run(["search", "One", str(self.book)], report)
        self.assertEqual(rc, 1)
        self.assertIn("cannot write --json", err)
        self.assertEqual(report.read_text(), "previous")

    def test_quality_directory_refuses_json(self):
        rc, err = self._run(["audit", "quality", str(self.root)], self.root / "r.json")
        self.assertEqual(rc, 2)
        self.assertIn("reports one EPUB", err)

    def test_split_output_refuses_a_dangling_symlink(self):
        output = self.root / "new.epub"
        output.symlink_to(self.root / "elsewhere.epub")
        err = io.StringIO()
        with redirect_stderr(err):
            rc = main(
                ["split", "--plan", str(self.plan), str(self.book)]
                + ["--output", str(output)]
            )
        self.assertEqual(rc, 2)
        self.assertIn("already exists", err.getvalue())

    def test_repair_json_refuses_the_plan(self):
        rc, err = self._run(
            ["repair", str(self.book), "--no-validate", "--plan", str(self.plan)],
            self.plan,
        )
        self.assertEqual(rc, 1)
        self.assertIn("repair plan", err)
        self.assertEqual(self.plan.read_text(), "{}")


class TestUnreadableWorkbenchInputs(unittest.TestCase):
    """Issue #377: a file a verb cannot read is one stderr line and that
    verb's exit code, never a traceback."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.book = self.root / "book.epub"
        build(self.book)
        self.junk = self.root / "junk.epub"
        self.junk.write_bytes(b"PK\x03\x04 not really a zip")
        self.plan = self.root / "plan.json"
        self.plan.write_text('{"plan_version": 1, "splits": []}')

    def _one_line(self, argv, code):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main([str(arg) for arg in argv])
        self.assertEqual(rc, code, err.getvalue())
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1, err.getvalue())
        return err.getvalue()

    def _book_verbs(self, book):
        report = self.root / "r.json"
        return (
            ["inspect", book],
            ["capabilities", book],
            ["search", "x", book],
            ["listings", book, "--json", report],
            ["audit", "quality", book],
            ["plan", "draft", book, "--doc", "c.xhtml", "--reviewer", "R"]
            + ["--json", report],
            ["plan", "check", self.plan, book],
            ["split", "--plan", self.plan, book, "--output", self.root / "o.epub"],
            ["plan", "structure", book, "--json", report],
            ["restructure", "--plan", self.plan, book]
            + ["--output", self.root / "o.epub"],
        )

    def test_corrupt_books(self):
        for argv in self._book_verbs(self.junk):
            with self.subTest(verb=argv[:2]):
                self.assertIn("BadZipFile", self._one_line(argv, 1))

    def test_books_without_read_permission(self):
        denied = PermissionError(13, "Permission denied")
        for argv in self._book_verbs(self.book):
            with (
                self.subTest(verb=argv[:2]),
                mock.patch.object(
                    _cli_workbench, "file_sha256_and_size", side_effect=denied
                ),
            ):
                self.assertIn("Permission denied", self._one_line(argv, 1))

    def test_one_unreadable_book_does_not_end_a_directory_grade(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(["audit", "quality", str(self.root)])
        self.assertEqual(rc, 1)
        self.assertIn("book.epub: grade", out.getvalue())
        self.assertIn("cannot grade junk.epub", err.getvalue())

    def test_unreadable_split_plans(self):
        for content in (b"{", b"\xff\xfe\x00", b"[]", b"null", b"[" * 200_000):
            self.plan.write_bytes(content)
            for argv in self._book_verbs(self.book)[-2:]:
                with self.subTest(content=content[:8], verb=argv[:2]):
                    self._one_line(argv, 1)
        with mock.patch.object(
            Path, "read_text", side_effect=PermissionError(13, "no")
        ):
            self._one_line(self._book_verbs(self.book)[-1], 1)

    def test_malformed_validator_records(self):
        good = self.root / "good.json"
        good.write_text('{"messages": []}')
        bad = self.root / "bad.json"
        for content in (
            b"{",
            b"\xff\xfe\x00",
            b"[]",
            b"null",
            b"[" * 200_000,
            b'{"messages": ["RSC-005"]}',
            b'{"messages": [{"ID": "RSC-005", "locations": 3}]}',
        ):
            bad.write_bytes(content)
            for label, pair in (("before", (bad, good)), ("after", (good, bad))):
                with self.subTest(content=content[:30], label=label):
                    err = self._one_line(["deltas", *pair], 2)
                    self.assertIn(f"{label} record is unreadable", err)

    def test_repair_plan_rejects_unknown_empty_and_unreadable(self):
        base = ["repair-plan", self.book, "--oracle-version", "5.4.0"]
        base += ["--json", self.plan]
        before = self.plan.read_text()
        for flags, consent, extra, needle in (
            ("", "fix_ids=R", [], "names no repair"),
            (" , ", "fix_ids=R", [], "names no repair"),
            ("bogus", "bogus=R", [], "unknown repair(s) bogus"),
            ("fix-ids", "fix-ids=R", [], "unknown repair(s) fix-ids"),
            ("fix_ids", "fix_ids=R", ["--expected", "typo=RSC-005"], "typo"),
        ):
            with self.subTest(flags=flags):
                argv = [*base, "--flags", flags, "--consent", consent, *extra]
                self.assertIn(needle, self._one_line(argv, 2))
        argv = [*base, "--flags", "fix_ids", "--consent", "fix_ids=R"]
        with mock.patch(
            "bindery._deltas.file_sha256", side_effect=PermissionError(13, "no")
        ):
            self.assertIn("cannot read book.epub", self._one_line(argv, 1))
        self.assertEqual(self.plan.read_text(), before)

    def test_verify_rejects_a_negative_row_limit(self):
        argv = ["verify", self.book, self.book, "--max-rows"]
        self.assertIn("negative", self._one_line([*argv, "-1"], 2))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(a) for a in [*argv, "0"]]), 0)


class TestLibraryRecoveryMode(unittest.TestCase):
    """The catalog-write recovery surface's CLI guards (#350/#352): usage
    problems are clean stderr lines, the mode dispatches before the walk,
    and the dry run answers over a real fixture library."""

    def _run(self, *argv):
        args = cli.build_parser().parse_args(["library", *argv])
        return args, cli.run_library(args)

    def test_blank_acknowledge_never_reaches_the_sweep(self):
        # Issue #370: `--acknowledge-held "$TX"` with TX unset was falsy, so
        # the dispatch fell through into a full-library repair sweep.
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "in.epub"
            build(book)
            original = book.read_bytes()
            for value in ("", "  "):
                for extra in ([], ["--apply"], ["--recover"]):
                    argv = [td, "--acknowledge-held", value, "--no-validate", *extra]
                    err = io.StringIO()
                    with (
                        self.subTest(value=value, extra=extra),
                        mock.patch.object(cli, "iter_epubs") as walk,
                        redirect_stderr(err),
                    ):
                        _args, rc = self._run(*argv)
                        self.assertEqual(rc, 2)
                        self.assertIn("names no transaction", err.getvalue())
                        walk.assert_not_called()
                        self.assertEqual(book.read_bytes(), original)

    def test_acknowledge_requires_apply(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            _args, rc = self._run("/tmp/no-such-library", "--acknowledge-held", "abc")
        self.assertEqual(rc, 2)
        self.assertIn("--acknowledge-held needs --apply", buf.getvalue())

    def test_recover_and_acknowledge_are_exclusive(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            _args, rc = self._run(
                "/tmp/no-such-library", "--recover", "--acknowledge-held", "abc"
            )
        self.assertEqual(rc, 2)
        self.assertIn("mutually exclusive", buf.getvalue())

    def test_json_is_refused_in_recovery_mode(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            _args, rc = self._run(
                "/tmp/no-such-library", "--recover", "--json", "o.json"
            )
        self.assertEqual(rc, 2)
        self.assertIn("--json cannot be combined", buf.getvalue())

    def test_repair_options_are_refused_in_recovery_mode(self):
        # Issue #377: each of these was silently ignored, scope included.
        for extra in (
            ["--id", "12"],
            ["--id", ""],
            ["--sweep"],
            ["--audit", "a.csv"],
            ["--only", "ncx"],
            ["--limit", "0"],
            ["--iterative"],
            ["--backup", "b"],
            ["--backup-inplace"],
            ["--backup-keep", "2"],
            ["--manual-list", "m"],
            ["--install-to-calibre"],
        ):
            for mode in (["--recover"], ["--acknowledge-held", "t", "--apply"]):
                err = io.StringIO()
                with self.subTest(extra=extra, mode=mode), redirect_stderr(err):
                    _args, rc = self._run("/tmp/no-such-library", *mode, *extra)
                    self.assertEqual(rc, 2)
                    self.assertIn(f"{extra[0]} cannot be combined", err.getvalue())

    def test_recovery_needs_metadata_db(self):
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with redirect_stderr(buf):
                _args, rc = self._run(td, "--recover")
            self.assertEqual(rc, 1)
            self.assertIn("needs metadata.db", buf.getvalue())

    def test_dry_run_over_a_clean_library_is_exit_zero(self):
        from test_library import make_library

        with tempfile.TemporaryDirectory() as td:
            root = make_library(Path(td))
            buf = io.StringIO()
            with redirect_stdout(buf):
                _args, rc = self._run(str(root), "--recover")
            self.assertEqual(rc, 0)
            self.assertIn("no interrupted catalog-write journals", buf.getvalue())

    def test_apply_labels_replayed_and_held_journals(self):
        # recover_interrupted's verdict is the OUTCOME: only "recovered"
        # was replayed; a held report is labeled "not replayed" and the
        # leftovers listing carries it (exit 2).
        from types import SimpleNamespace

        from test_library import make_library

        with tempfile.TemporaryDirectory() as td:
            root = make_library(Path(td))
            reports = [
                SimpleNamespace(tx_id="a", verdict="recovered", ops=(1, 2)),
                SimpleNamespace(tx_id="b", verdict="held", ops=()),
            ]
            plan = [{"tx_id": "b", "verdict": "held", "reasons": ["no marker"]}]
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch("bindery.cli._calibre_running", return_value=False),
                mock.patch("bindery.library.recover_interrupted", return_value=reports),
                mock.patch("bindery.library.recovery_plan", return_value=plan),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                _args, rc = self._run(str(root), "--recover", "--apply")
            self.assertEqual(rc, 2)
            self.assertIn("replayed tx a (2 op(s))", out.getvalue())
            self.assertIn("not replayed: tx b held (0 op(s))", out.getvalue())
            self.assertIn("1 unresolved journal(s) remain", err.getvalue())

    def test_parser_accepts_the_new_flags(self):
        args = cli.build_parser().parse_args(
            [
                "library",
                "/tmp/l",
                "--receipts",
                "/tmp/r.jsonl",
                "--install-to-calibre",
                "--apply",
            ]
        )
        self.assertEqual(args.receipts, "/tmp/r.jsonl")
        self.assertFalse(args.recover)
        self.assertIsNone(args.acknowledge_held)

    def test_receipts_requires_install_to_calibre(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            _args, rc = self._run("/tmp/no-such-library", "--receipts", "/tmp/r.jsonl")
        self.assertEqual(rc, 2)
        self.assertIn("--receipts records catalog installs", buf.getvalue())
