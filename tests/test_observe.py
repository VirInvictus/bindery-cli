"""The observe census: census-line parsing, tabulation, trend deltas, the
artifact build with its keep-root-clean output guard, and (toolchain-gated)
the embedded census harness. Read-only by contract: nothing here touches a
scanned tree."""

import io
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
import zipfile
from argparse import Namespace
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from bindery.cli import main
from bindery.observe import (
    SCHEMA,
    CensusHarnessError,
    CensusRecord,
    _resolve_output_path,
    build_trend,
    parse_census_line,
    run_census,
    run_epubveri_census,
    run_observe,
    tabulate,
)
from bindery.validate import CheckResult
from tests.test_fastsweep import _java_toolchain_available


def _rec(path, f=0, e=0, w=0, codes=(), unreadable=False, occs=()):
    return CensusRecord(
        path=path,
        fatals=f,
        errors=e,
        warnings=w,
        codes=tuple(codes),
        unreadable=unreadable,
        code_occurrences=tuple(occs),
    )


class TestParseCensusLine(unittest.TestCase):
    def test_flagged_book_with_codes(self):
        r = parse_census_line("1,3,0 ||| RSC-005,RSC-005,NCX-001 ||| /lib/a.epub")
        self.assertEqual((r.fatals, r.errors, r.warnings), (1, 3, 0))
        self.assertEqual(r.codes, ("RSC-005", "RSC-005", "NCX-001"))
        self.assertFalse(r.unreadable)

    def test_v2_tokens_carry_both_scales(self):
        # Schema v2 (issue #13): CODE:messages:occurrences; the codes tuple
        # stays one entry per aggregated message for the per-book rows.
        r = parse_census_line("0,4,0 ||| RSC-005:3:104,RSC-012:1:1 ||| /lib/a.epub")
        self.assertEqual((r.fatals, r.errors, r.warnings), (0, 4, 0))
        self.assertEqual(r.codes, ("RSC-005", "RSC-005", "RSC-005", "RSC-012"))
        self.assertEqual(r.code_occurrences, (("RSC-005", 104), ("RSC-012", 1)))

    def test_legacy_bare_tokens_are_one_message_each(self):
        r = parse_census_line("0,2,0 ||| RSC-005,NCX-001 ||| /lib/a.epub")
        self.assertEqual(r.codes, ("RSC-005", "NCX-001"))
        self.assertEqual(r.code_occurrences, ())

    def test_malformed_message_count_is_skipped(self):
        r = parse_census_line("0,1,0 ||| RSC-005:x:1,NCX-001:1:2 ||| /lib/a.epub")
        self.assertEqual(r.codes, ("NCX-001",))
        self.assertEqual(r.code_occurrences, (("NCX-001", 2),))

    def test_clean_book_has_empty_codes(self):
        r = parse_census_line("0,0,0 |||  ||| /lib/clean.epub")
        self.assertEqual(r.codes, ())
        self.assertFalse(r.unreadable)

    def test_sentinel_is_unreadable(self):
        r = parse_census_line("-1,-1,-1 |||  ||| /lib/broken.epub")
        self.assertTrue(r.unreadable)
        self.assertEqual((r.fatals, r.errors, r.warnings), (0, 0, 0))

    def test_path_carrying_the_separator_survives(self):
        r = parse_census_line("0,0,0 |||  ||| /od d/X ||| Y.epub")
        self.assertEqual(r.path, "/od d/X ||| Y.epub")

    def test_garbage_is_none(self):
        self.assertIsNone(parse_census_line("not a census line"))
        self.assertIsNone(parse_census_line("bad,0,0 |||  ||| book.epub"))


class TestEpubveriCensus(unittest.TestCase):
    def test_counts_each_finding_and_preserves_path_order(self):
        finding = {"type": "finding", "code": "RSC-005", "severity": "error"}
        with mock.patch(
            "bindery.observe.run_epubveri_report",
            return_value=(CheckResult(0, 2, 0), {"items": [finding, finding]}),
        ):
            records = run_epubveri_census(["/lib/b.epub", "/lib/a.epub"], "veri", 2)
        self.assertEqual(
            [record.path for record in records], ["/lib/b.epub", "/lib/a.epub"]
        )
        self.assertEqual(records[0].errors, 2)
        self.assertEqual(records[0].codes, ("RSC-005", "RSC-005"))
        self.assertEqual(records[0].code_occurrences, (("RSC-005", 2),))

    def test_refuses_inconsistent_findings(self):
        with (
            mock.patch(
                "bindery.observe.run_epubveri_report",
                return_value=(CheckResult(0, 1, 0), {"items": []}),
            ),
            self.assertRaisesRegex(CensusHarnessError, "findings disagree"),
        ):
            run_epubveri_census(["/lib/a.epub"], "veri", 1)


class TestTabulate(unittest.TestCase):
    def test_totals_severity_and_codes(self):
        records = [
            _rec("/root/a.epub"),
            _rec("/root/b.epub", e=1, codes=("NCX-001",)),
            _rec(
                "/root/c.epub",
                e=3,
                codes=("RSC-005", "RSC-005"),
                occs=(("RSC-005", 57),),
            ),
            _rec("/root/d.epub", f=1, e=200, codes=("RSC-016",)),
            _rec("/root/e.epub", w=2),
            _rec("/root/f.epub", unreadable=True),
        ]
        tab = tabulate(records, Path("/root"))
        lib = tab["library"]
        self.assertEqual(lib["epubs_total"], 6)
        self.assertEqual(lib["clean"], 1)
        self.assertEqual(lib["with_findings"], 4)
        self.assertEqual(lib["unreadable"], 1)
        sev = tab["severity"]
        self.assertEqual(sev["fatal_books"], 1)
        self.assertEqual(sev["warnings_only"], 1)
        self.assertEqual(sev["unreadable"], 1)
        self.assertEqual(sev["error_mass"], 204)
        # schema v2 (issue #13): messages counts aggregated entries,
        # occurrences sums the harness's per-code location counts
        self.assertEqual(tab["codes"]["messages"]["RSC-005"], 2)
        self.assertEqual(tab["codes"]["occurrences"]["RSC-005"], 57)
        self.assertEqual(tab["codes"]["books"]["RSC-005"], 1)
        # worst is ordered by error mass, paths relative to the root
        self.assertEqual(tab["worst"][0]["path"], "d.epub")
        self.assertEqual(tab["worst"][0]["codes"], ["RSC-016"])

    def test_empty_census(self):
        tab = tabulate([], Path("/root"))
        self.assertEqual(tab["library"]["epubs_total"], 0)
        self.assertEqual(tab["codes"]["messages"], {})
        self.assertEqual(tab["codes"]["occurrences"], {})
        self.assertEqual(tab["worst"], [])


class TestBuildTrend(unittest.TestCase):
    def _artifact(self, clean, findings, code_books, mass):
        return {
            "schema": SCHEMA,
            "generated": "2026-10-24T00:00:00Z",
            "root": "/root",
            "library": {
                "epubs_total": clean + findings,
                "clean": clean,
                "with_findings": findings,
                "unreadable": 0,
            },
            "severity": {"error_mass": mass},
            "codes": {"books": code_books},
        }

    def test_deltas_and_code_changes(self):
        prev = self._artifact(10, 5, {"RSC-005": 4, "NCX-001": 2}, 100)
        cur = self._artifact(12, 3, {"RSC-005": 2, "PKG-010": 1}, 40)
        trend = build_trend(prev, cur)
        self.assertEqual(trend["clean_delta"], 2)
        self.assertEqual(trend["with_findings_delta"], -2)
        self.assertEqual(trend["error_mass_delta"], -60)
        self.assertEqual(
            trend["code_changes"]["RSC-005"], {"books_before": 4, "books_after": 2}
        )
        self.assertEqual(trend["new_codes"], ["PKG-010"])
        self.assertEqual(trend["resolved_codes"], ["NCX-001"])

    def test_unchanged_codes_are_absent(self):
        prev = self._artifact(1, 1, {"RSC-005": 1}, 1)
        cur = self._artifact(1, 1, {"RSC-005": 1}, 1)
        trend = build_trend(prev, cur)
        self.assertEqual(trend["code_changes"], {})
        self.assertEqual(trend["new_codes"], [])
        self.assertEqual(trend["resolved_codes"], [])


class TestOutputGuard(unittest.TestCase):
    def test_explicit_output_outside_root_is_taken(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            out = _resolve_output_path(root, str(Path(td) / "base.observe"))
            self.assertEqual(out.name, "base.observe")

    def test_output_inside_root_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            with self.assertRaises(ValueError):
                _resolve_output_path(root, str(root / "base.observe"))

    def test_default_output_lands_in_cwd_not_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            cwd = Path(td) / "elsewhere"
            root.mkdir()
            cwd.mkdir()
            old = Path.cwd()
            try:
                import os

                os.chdir(cwd)
                out = _resolve_output_path(root, None)
            finally:
                os.chdir(old)
            self.assertTrue(str(out).startswith(str(cwd)))
            self.assertEqual(out.suffix, ".observe")


def _preview_payload_stub(root, workers, limit=None, *, oracle="epubcheck"):
    return {
        "mode": "dry-run",
        "candidates": 2,
        "summary": {"accepted": 1, "applied": 0},
        "books": [
            {
                "path": str(root / "a.epub"),
                "status": "accept",
                "before": {"fatals": 0, "errors": 2, "warnings": 0},
                "after": {"fatals": 0, "errors": 0, "warnings": 0},
                "fixes": {"fix_ncx_playorder": 4},
            },
            {
                "path": str(root / "b.epub"),
                "status": "nochange",
                "before": None,
                "after": None,
                "fixes": {},
            },
        ],
    }, 0


class TestRunObserve(unittest.TestCase):
    """The orchestration with the census and preview stubbed: the artifact
    carries what the contract promises and the tree is never written to."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name})
        config.start()
        self.addCleanup(config.stop)
        self.root = Path(self.tmp.name) / "lib"
        self.root.mkdir()
        (self.root / "a.epub").write_bytes(b"x")
        (self.root / "b.epub").write_bytes(b"x")
        self.out = Path(self.tmp.name) / "base.observe"
        self.records = [
            _rec(str(self.root / "a.epub"), e=2, codes=("RSC-005",)),
            _rec(str(self.root / "b.epub")),
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, **kw):
        opts = dict(
            path=str(self.root),
            output=str(self.out),
            against=None,
            workers=1,
            limit=None,
            no_preview=False,
            oracle=None,
        )
        opts.update(kw)
        args = Namespace(**opts)
        with (
            mock.patch("bindery.observe.run_census", return_value=list(self.records)),
            mock.patch(
                "bindery.observe._preview_payload", side_effect=_preview_payload_stub
            ),
            mock.patch("bindery.observe._epubcheck_version", return_value="5.3.0-test"),
            mock.patch("bindery.observe.epubcheck_available", return_value=True),
        ):
            rc = run_observe(args)
        return rc

    def test_output_directory_alias_and_root_are_rejected(self):
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        for output in (self.root, alias / "report.observe"):
            with self.subTest(output=output), self.assertRaises(ValueError):
                _resolve_output_path(self.root, str(output))

    def test_nonpositive_run_options_are_rejected_before_census(self):
        for option, value in (
            ("limit", 0),
            ("limit", -1),
            ("workers", 0),
            ("workers", -2),
        ):
            with self.subTest(option=option, value=value):
                self.assertEqual(self._run(**{option: value}), 1)
                self.assertFalse(self.out.exists())

    def test_report_directory_fails_cleanly(self):
        self.out.mkdir()
        self.assertEqual(self._run(no_preview=True), 1)

    def test_failed_preview_does_not_write_a_partial_artifact(self):
        with (
            mock.patch("bindery.observe.run_census", return_value=self.records),
            mock.patch("bindery.cli._repair_sweep", return_value=({}, 1)),
        ):
            rc = main(["observe", str(self.root), "--output", str(self.out)])
        self.assertEqual(rc, 1)
        self.assertFalse(self.out.exists())

    def test_saved_oracle_and_against_compare_per_book(self):
        self.assertEqual(self._run(no_preview=True), 0)
        target = self.out.with_name("veri.observe")
        records = [
            _rec(str(self.root / "a.epub"), e=3, codes=("RSC-032",) * 3),
            _rec(str(self.root / "b.epub"), unreadable=True),
        ]
        self.assertEqual(main(["config", "--oracle", "epubveri"]), 0)
        with (
            mock.patch(
                "bindery.observe.probe_epubveri",
                return_value=("veri", "epubveri 0.55.0"),
            ),
            mock.patch("bindery.observe.run_epubveri_census", return_value=records),
            mock.patch(
                "bindery.observe._preview_payload", side_effect=_preview_payload_stub
            ) as preview,
        ):
            rc = main(
                [
                    "observe",
                    str(self.root),
                    "-o",
                    str(target),
                    "--against",
                    str(self.out),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(preview.call_args.kwargs["oracle"], "epubveri")
        report = json.loads(target.read_text())
        self.assertEqual(report["oracle"], "epubveri")
        self.assertEqual(report["tool"]["epubveri"], "epubveri 0.55.0")
        self.assertNotIn("trend", report)
        comparison = report["comparison"]
        self.assertEqual(comparison["previous"]["error_mass"], 2)
        self.assertEqual(comparison["current"]["error_mass"], 3)
        self.assertEqual(comparison["books"]["unavailable"], ["b.epub"])
        self.assertEqual(
            comparison["books"]["differences"],
            [
                {
                    "path": "a.epub",
                    "previous_only": ["RSC-005"],
                    "current_only": ["RSC-032"],
                }
            ],
        )

    def test_explicit_epubcheck_overrides_saved_epubveri(self):
        self.assertEqual(main(["config", "--oracle", "epubveri"]), 0)
        self.assertEqual(self._run(oracle="epubcheck", no_preview=True), 0)
        self.assertEqual(json.loads(self.out.read_text())["oracle"], "epubcheck")

    def test_artifact_written_and_read_only(self):
        before = sorted((p, p.stat().st_mtime) for p in self.root.iterdir())
        rc = self._run()
        after = sorted((p, p.stat().st_mtime) for p in self.root.iterdir())
        self.assertEqual(rc, 0)
        self.assertEqual(before, after)  # the tree is untouched
        art = json.loads(self.out.read_text())
        self.assertEqual(art["schema"], SCHEMA)
        self.assertEqual(art["library"]["epubs_total"], 2)
        self.assertEqual(art["preview"]["summary"]["accepted"], 1)
        self.assertEqual(art["preview"]["books"][0]["path"], "a.epub")
        self.assertEqual(art["codes"]["messages"]["RSC-005"], 1)
        # the counting scales are stated in the artifact (issue #13)
        self.assertIn("aggregated", art["counting"]["messages"])
        self.assertIn("locations", art["counting"]["occurrences"])
        self.assertNotIn("trend", art)
        # the per-book census rows: every book lands here, clean or not
        rows = {b["path"]: b for b in art["books"]}
        self.assertEqual(set(rows), {"a.epub", "b.epub"})
        self.assertEqual(rows["a.epub"]["errors"], 2)
        self.assertEqual(rows["a.epub"]["codes"], ["RSC-005"])
        self.assertEqual(rows["b.epub"]["codes"], [])
        self.assertFalse(rows["b.epub"]["unreadable"])

    def test_no_preview_omits_the_block(self):
        rc = self._run(no_preview=True)
        self.assertEqual(rc, 0)
        art = json.loads(self.out.read_text())
        self.assertNotIn("preview", art)

    def test_against_accepts_a_v1_artifact(self):
        # Issue #13: build_trend reads library/codes.books/severity, all
        # present in both schemas, so the v0.53.1 baseline stays a valid
        # --against target for the v2 trend.
        v1 = Path(self.tmp.name) / "v1.observe"
        v1.write_text(
            json.dumps(
                {
                    "schema": "bindery-observe-v1",
                    "generated": "2026-10-24T00:00:00Z",
                    "root": str(self.root),
                    "library": {
                        "epubs_total": 2,
                        "clean": 0,
                        "with_findings": 2,
                        "unreadable": 0,
                    },
                    "severity": {"error_mass": 2},
                    "codes": {"books": {"RSC-005": 1}},
                }
            )
        )
        rc = self._run(against=str(v1), no_preview=True)
        self.assertEqual(rc, 0)
        art = json.loads(self.out.read_text())
        self.assertEqual(art["trend"]["clean_delta"], 1)

    def test_against_refuses_a_foreign_schema(self):
        v0 = Path(self.tmp.name) / "v0.observe"
        v0.write_text(json.dumps({"schema": "bindery-observe-v0", "library": {}}))
        rc = self._run(against=str(v0), no_preview=True)
        self.assertEqual(rc, 1)
        self.assertFalse(self.out.exists())

    def test_against_refuses_damaged_baseline_fields(self):
        # Issue #219: the trend and comparison consumers index library,
        # severity, and codes.books directly, so a truncated or hand-edited
        # baseline is refused with a clean line before the census runs.
        for payload, _needle in (
            ({"schema": "bindery-observe-v2", "library": None}, "library is missing"),
            ({"schema": "bindery-observe-v2", "library": {}}, "library.epubs_total"),
        ):
            with self.subTest(payload=payload):
                bad = Path(self.tmp.name) / "damaged.observe"
                bad.write_text(json.dumps(payload))
                rc = self._run(against=str(bad), no_preview=True)
                self.assertEqual(rc, 1)
                self.assertFalse(self.out.exists())

    def test_against_refuses_undecodable_baseline(self):
        # Issue #219: an unencoded read raised UnicodeDecodeError from the
        # middle of the run; the UTF-8 read refuses with a clean line.
        bad = Path(self.tmp.name) / "undecodable.observe"
        bad.write_bytes(b'{"schema": "bindery-observe-v2\xff\xfe')
        rc = self._run(against=str(bad), no_preview=True)
        self.assertEqual(rc, 1)
        self.assertFalse(self.out.exists())

    def test_trend_block_composed_from_against(self):
        self._run()
        json.loads(
            self.out.read_text()
        )  # the artifact exists; the trend reads it in run_observe
        second = Path(self.tmp.name) / "next.observe"
        # The tree keeps both files but the second census measures the flagged
        # book clean (the repair that stage 2 would write): clean 1 -> 2.
        repaired = [
            _rec(str(self.root / "a.epub")),
            _rec(str(self.root / "b.epub")),
        ]
        args = Namespace(
            path=str(self.root),
            output=str(second),
            against=str(self.out),
            workers=1,
            limit=None,
            no_preview=True,
        )
        with (
            mock.patch("bindery.observe.run_census", return_value=repaired),
            mock.patch("bindery.observe._epubcheck_version", return_value="5.3.0-test"),
        ):
            rc = run_observe(args)
        self.assertEqual(rc, 0)
        art = json.loads(second.read_text())
        self.assertIn("trend", art)
        self.assertEqual(art["trend"]["clean_delta"], 1)

    def test_no_epubs_is_usage_error(self):
        (self.root / "a.epub").unlink()
        (self.root / "b.epub").unlink()
        rc = self._run()
        self.assertEqual(rc, 1)

    def test_harness_failure_is_exit_2_and_writes_no_artifact(self):
        # issue #53: a crashed census JVM used to surface as exit 0 with an
        # all-unreadable artifact; the harness-failure contract is exit 2
        # and no artifact.
        args = Namespace(
            path=str(self.root),
            output=str(self.out),
            against=None,
            workers=1,
            limit=None,
            no_preview=True,
        )
        with (
            mock.patch(
                "bindery.observe.run_census",
                side_effect=CensusHarnessError(
                    "the census harness exited 1 mid-run (boom)"
                ),
            ),
            mock.patch("bindery.observe._epubcheck_version", return_value="5.3.0-test"),
        ):
            rc = run_observe(args)
        self.assertEqual(rc, 2)
        self.assertFalse(self.out.exists())

    def test_preview_passes_the_limit_through(self):
        # issue #53: --limit bounded the census but the preview swept the
        # whole library; a sampled observe must sample both passes.
        seen = {}

        def _fake_sweep(argv):
            seen["argv"] = argv
            return {"mode": "sweep", "candidates": [], "summary": {}, "books": []}, 0

        args = Namespace(
            path=str(self.root),
            output=str(self.out),
            against=None,
            workers=1,
            limit=2,
            no_preview=False,
        )
        with (
            mock.patch("bindery.observe.run_census", return_value=list(self.records)),
            mock.patch("bindery.cli._repair_sweep", side_effect=_fake_sweep),
            mock.patch("bindery.observe.epubcheck_available", return_value=True),
            mock.patch("bindery.observe._epubcheck_version", return_value="5.3.0-test"),
        ):
            rc = run_observe(args)
        self.assertEqual(rc, 0)
        self.assertIn("--limit=2", seen["argv"])

    def test_output_inside_root_is_refused(self):
        rc = self._run(output=str(self.root / "x.observe"))
        self.assertEqual(rc, 1)
        self.assertFalse((self.root / "x.observe").exists())


class TestPreviewPreflight(unittest.TestCase):
    """Issue #250: a preview that cannot run is refused before the census."""

    def test_missing_epubcheck_refuses_unless_the_preview_is_off(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            (root / "a.epub").write_bytes(b"x")
            for no_preview in (False, True):
                args = Namespace(
                    path=str(root),
                    output=str(Path(td) / "o.observe"),
                    against=None,
                    limit=None,
                    oracle="epubcheck",
                    no_preview=no_preview,
                )
                with (
                    self.subTest(no_preview=no_preview),
                    mock.patch("bindery.observe.shutil.which", return_value="java"),
                    mock.patch(
                        "bindery.observe.epubcheck_available", return_value=False
                    ),
                    mock.patch("bindery.observe.run_census", return_value=[]) as census,
                    redirect_stderr(io.StringIO()) as err,
                ):
                    rc = run_observe(args)
                self.assertEqual(census.called, no_preview)
                if not no_preview:
                    self.assertEqual(rc, 1)
                    self.assertIn("--no-preview", err.getvalue())


class TestCensusHarnessFailure(unittest.TestCase):
    """Issue #53, at the run_census level: a nonzero JVM exit must raise
    instead of backfilling every missing book as unreadable; a zero exit
    with short answers keeps the after-the-fact report."""

    @staticmethod
    def _fake_proc(returncode, lines):
        class _FakeProc:
            def __init__(self):
                self.stdin = io.StringIO()
                self.stdout = io.StringIO("\n".join(lines) + "\n")
                self.returncode = returncode

            def kill(self):
                pass

            def wait(self, timeout=None):
                return self.returncode

        return _FakeProc()

    def _run_census(self, returncode, lines, paths):
        with (
            mock.patch(
                "bindery.observe._find_epubcheck_jar", return_value=Path("x.jar")
            ),
            mock.patch(
                "bindery.observe.subprocess.Popen",
                return_value=self._fake_proc(returncode, lines),
            ),
        ):
            return run_census(paths)

    def test_nonzero_exit_raises_instead_of_backfilling(self):
        line = "1,0,0 ||| RSC-005 ||| /lib/a.epub"
        with self.assertRaises(CensusHarnessError):
            self._run_census(1, [line], ["/lib/a.epub", "/lib/b.epub"])

    def test_closed_stdin_cleans_up_the_harness(self):
        proc = self._fake_proc(1, [])
        proc.stdin = mock.MagicMock()
        proc.stdin.__enter__.return_value = proc.stdin
        proc.stdin.write.side_effect = BrokenPipeError
        with (
            mock.patch(
                "bindery.observe._find_epubcheck_jar", return_value=Path("x.jar")
            ),
            mock.patch("bindery.observe.subprocess.Popen", return_value=proc),
            mock.patch.object(proc, "wait", wraps=proc.wait) as wait,
            self.assertRaisesRegex(CensusHarnessError, "closed stdin"),
        ):
            run_census(["/tmp/book.epub"])
        wait.assert_called_once()
        self.assertTrue(proc.stdout.closed)

    def test_interrupt_kills_the_harness_instead_of_waiting(self):
        # Issue #377: Ctrl-C used to wait up to 60 seconds for the JVM.
        started = []
        real_popen = subprocess.Popen

        def sleeper(_cmd, **kwargs):
            started.append(real_popen(["sh", "-c", "echo x; exec sleep 50"], **kwargs))
            return started[-1]

        with (
            mock.patch(
                "bindery.observe._find_epubcheck_jar", return_value=Path("x.jar")
            ),
            mock.patch("bindery.observe.subprocess.Popen", side_effect=sleeper),
            mock.patch(
                "bindery.observe.parse_census_line", side_effect=KeyboardInterrupt
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            t0 = time.monotonic()
            run_census(["/lib/a.epub"])
        self.assertLess(time.monotonic() - t0, 20)
        self.assertEqual(started[0].returncode, -signal.SIGKILL)

    def test_timeout_budget_raises_like_any_harness_failure(self):
        # a watchdog kill surfaces as a nonzero exit, not a valid census
        line = "0,0,0 |||  ||| /lib/a.epub"
        with self.assertRaises(CensusHarnessError):
            self._run_census(-9, [line], ["/lib/a.epub", "/lib/b.epub"])

    def test_zero_exit_backfills_only_the_missing(self):
        line = "1,0,0 ||| RSC-005 ||| /lib/a.epub"
        records = self._run_census(0, [line], ["/lib/a.epub", "/lib/b.epub"])
        self.assertEqual(len(records), 2)
        answered = {r.path: r for r in records}
        ghost = next(r for p, r in answered.items() if p.endswith("b.epub"))
        self.assertTrue(ghost.unreadable)

    def test_run_census_forces_utf8_subprocess_encoding(self):
        # Issue #247: non-ASCII EPUB paths must encode cleanly even under LC_ALL=C.
        proc = mock.MagicMock()
        proc.stdin = io.StringIO()
        proc.stdout = io.StringIO("0,0,0 |||  ||| /lib/café.epub\n")
        proc.returncode = 0
        with (
            mock.patch(
                "bindery.observe._find_epubcheck_jar", return_value=Path("/x.jar")
            ),
            mock.patch("bindery.observe.subprocess.Popen", return_value=proc) as popen,
        ):
            records = run_census(["/lib/café.epub"])
        self.assertEqual(len(records), 1)
        self.assertIn("-Dfile.encoding=UTF-8", popen.call_args.args[0])
        self.assertEqual(popen.call_args.kwargs.get("encoding"), "utf-8")
        self.assertEqual(popen.call_args.kwargs.get("errors"), "replace")


@unittest.skipUnless(
    _java_toolchain_available(),
    "java or discoverable epubcheck jar not installed",
)
class TestCensusHarness(unittest.TestCase):
    def test_real_book_answers_one_line(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            opf = (
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
                'unique-identifier="id">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>t</dc:title><dc:language>en</dc:language>"
                '<dc:identifier id="id">u</dc:identifier>'
                '<meta property="dcterms:modified">2016-01-01T00:00:00Z</meta>'
                "</metadata>"
                "<manifest>"
                '<item id="nav" href="nav.xhtml" '
                'media-type="application/xhtml+xml" properties="nav"/>'
                '<item id="c1" href="text.xhtml" '
                'media-type="application/xhtml+xml"/>'
                "</manifest>"
                '<spine><itemref idref="c1"/></spine></package>'
            )
            doc = (
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml">'
                "<head><title>t</title></head><body><p>prose</p></body></html>"
            )
            nav = (
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops">'
                "<head><title>t</title></head><body>"
                '<nav epub:type="toc"><ol><li><a href="text.xhtml">c</a></li>'
                "</ol></nav></body></html>"
            )
            book = root / "t.epub"
            with zipfile.ZipFile(book, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "META-INF/container.xml",
                    '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles>'
                    "</container>",
                )
                z.writestr("content.opf", opf)
                z.writestr("nav.xhtml", nav)
                z.writestr("text.xhtml", doc)
            missing = root / "gone.epub"
            alias = root / "alias.epub"
            alias.symlink_to(book)
            records = run_census([str(book), str(alias), str(missing)])
        self.assertEqual(len(records), 3)
        self.assertFalse(
            next(record for record in records if record.path == str(alias)).unreadable
        )
        got = {r.path: r for r in records}
        real = next(r for p, r in got.items() if p.endswith("t.epub"))
        ghost = next(r for p, r in got.items() if p.endswith("gone.epub"))
        self.assertFalse(real.unreadable)
        self.assertEqual((real.fatals, real.errors, real.warnings), (0, 0, 0))
        self.assertTrue(ghost.unreadable)


if __name__ == "__main__":
    unittest.main()
