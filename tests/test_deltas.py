"""The per-code finding deltas and source-bound repair plans (#315
slice 1): classification, unmasking, staleness refusals, consent."""

import io
import json
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import cli
from bindery._archive import file_sha256_and_size
from bindery._deltas import (
    PlanError,
    export_plan,
    finding_delta,
    findings_from_record,
    replay_plan,
)
from tests.helpers import build_epub

XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def _epub(path: Path) -> Path:
    return build_epub(
        path,
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        'version="3.0" unique-identifier="id"><metadata/><manifest>'
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="c1"/></spine></package>',
        {
            "c1.xhtml": f"<html {XHTML_NS}><head><title>t</title></head><body><p>x</p></body></html>"
        },
    )


def _record(*messages: dict) -> dict:
    return {"messages": list(messages)}


class TestFindingDelta(unittest.TestCase):
    def test_resolved_new_persisting_classification(self):
        before = _record(
            {
                "ID": "OPF-001",
                "severity": "error",
                "message": "a",
                "locations": [{"path": "c1.xhtml", "line": 1}],
            },
            {
                "ID": "HTM-003",
                "severity": "warning",
                "message": "b",
                "locations": [{"path": "c1.xhtml", "line": 2}],
            },
        )
        after = _record(
            {
                "ID": "HTM-003",
                "severity": "warning",
                "message": "b",
                "locations": [{"path": "c1.xhtml", "line": 2}],
            },
            {
                "ID": "CSS-008",
                "severity": "error",
                "message": "c",
                "locations": [{"path": "styles.css"}],
            },
        )
        delta = finding_delta(before, after)
        statuses = {row["code"]: row["status"] for row in delta["rows"]}
        self.assertEqual(statuses["OPF-001"], "RESOLVED")
        self.assertEqual(statuses["HTM-003"], "PERSISTING")
        self.assertEqual(statuses["CSS-008"], "NEW")
        self.assertEqual(
            delta["counts"],
            {"resolved": 1, "new": 1, "new_unmasked": 0, "persisting": 1},
        )

    def test_fatal_masking_marks_the_new_error_unmasked(self):
        before = _record(
            {
                "ID": "RSC-001",
                "severity": "fatal",
                "message": "missing resource",
                "locations": [{"path": "book.opf"}],
            },
        )
        after = _record(
            {
                "ID": "RSC-007",
                "severity": "error",
                "message": "ref to nothing",
                "locations": [{"path": "c1.xhtml"}],
            },
        )
        delta = finding_delta(before, after)
        row = next(r for r in delta["rows"] if r["code"] == "RSC-007")
        self.assertEqual(row["status"], "NEW-UNMASKED")
        self.assertEqual(delta["counts"]["new"], 0)
        self.assertEqual(delta["counts"]["new_unmasked"], 1)

    def _statuses(self, before, after):
        rows = finding_delta(_record(*before), _record(*after))["rows"]
        return {row["code"]: row["status"] for row in rows}

    def test_a_persisting_fatal_unmasks_nothing(self):
        # Issue #366: while a fatal of the family remains, a new error is new.
        fatal = {"ID": "RSC-016", "severity": "FATAL", "message": "x"}
        error = {"ID": "RSC-005", "severity": "ERROR", "message": "y"}
        self.assertEqual(
            self._statuses([fatal], [fatal, error]),
            {"RSC-005": "NEW", "RSC-016": "PERSISTING"},
        )
        moved = {**fatal, "ID": "RSC-001"}
        self.assertEqual(self._statuses([fatal], [moved, error])["RSC-005"], "NEW")
        self.assertEqual(self._statuses([fatal], [error])["RSC-005"], "NEW-UNMASKED")

    def test_families_are_code_prefixes_not_first_letters(self):
        fatal = {"ID": "NCX-001", "severity": "fatal", "message": "x"}
        for code, status in (("NAV-001", "NEW"), ("NCX-004", "NEW-UNMASKED")):
            error = {"ID": code, "severity": "error", "message": "y"}
            self.assertEqual(self._statuses([fatal], [error])[code], status)

    def test_every_message_counts_past_the_row_cap(self):
        many = [
            {"ID": "HTM-003", "severity": "error", "message": str(i)}
            for i in range(500)
        ]
        late = {"ID": "RSC-016", "severity": "fatal", "message": "last"}
        findings = findings_from_record(_record(*many, late))
        self.assertEqual(findings["HTM-003"].occurrences, 500)
        self.assertIn("RSC-016", findings)

    def test_identical_records_delta_to_all_persisting_zero(self):
        record = _record(
            {
                "ID": "HTM-003",
                "severity": "warning",
                "message": "b",
                "locations": [{"path": "c1.xhtml"}],
            },
        )
        delta = finding_delta(record, record)
        self.assertEqual(delta["counts"]["persisting"], 1)
        self.assertEqual(delta["counts"]["new"], 0)

    def test_empty_records_are_known_not_unknown(self):
        delta = finding_delta(_record(), _record())
        self.assertEqual(delta["rows"], [])
        self.assertEqual(delta["total_codes"], 0)


class TestFindingsFromRecord(unittest.TestCase):
    def test_sweep_summary_shape_yields_no_codes(self):
        self.assertEqual(
            findings_from_record({"fatal": 1, "errors": 2, "warnings": 3}), {}
        )

    def test_occurrence_aggregation(self):
        record = _record(
            {
                "ID": "HTM-003",
                "severity": "warning",
                "message": "b",
                "locations": [
                    {"path": "a.xhtml"},
                    {"path": "b.xhtml"},
                    {"path": "c.xhtml"},
                ],
            }
        )
        finding = findings_from_record(record)["HTM-003"]
        self.assertEqual(finding.occurrences, 3)


class TestRepairPlans(unittest.TestCase):
    def test_export_binds_the_source_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            path = _epub(Path(td) / "a.epub")
            plan = export_plan(
                source_path=path,
                oracle="epubcheck",
                oracle_version="5.4.0",
                flags={"fix_ids": True},
                expected_codes={"fix_ids": "RSC-005"},
                consent={"fix_ids": "tester"},
            )
            import hashlib

            self.assertEqual(
                plan["source_sha256"], hashlib.sha256(path.read_bytes()).hexdigest()
            )

    def test_plans_hash_the_book_without_holding_it_in_memory(self):
        with tempfile.TemporaryDirectory() as td:
            path = _epub(Path(td) / "a.epub")
            size = path.stat().st_size
            flags = {"fix_ids": True}
            with mock.patch.object(Path, "read_bytes", side_effect=AssertionError):
                plan = export_plan(
                    source_path=path,
                    oracle="epubcheck",
                    oracle_version="5.4.0",
                    flags=flags,
                    expected_codes={},
                    consent={"fix_ids": "tester"},
                )
                report = replay_plan(
                    plan,
                    source_path=path,
                    oracle="epubcheck",
                    oracle_version="5.4.0",
                    enabled_flags=flags,
                )
                digest = file_sha256_and_size(path)
            self.assertEqual(digest, (plan["source_sha256"], size))
            self.assertEqual(report["source_sha256"], plan["source_sha256"])

    def test_replay_refuses_stale_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            path = _epub(Path(td) / "a.epub")
            plan = export_plan(
                source_path=path,
                oracle="epubcheck",
                oracle_version="5.4.0",
                flags={"fix_ids": True},
                expected_codes={},
                consent={"fix_ids": "tester"},
            )
            path.write_bytes(path.read_bytes() + b"trailing junk")
            with self.assertRaises(PlanError):
                replay_plan(
                    plan,
                    source_path=path,
                    oracle="epubcheck",
                    oracle_version="5.4.0",
                    enabled_flags={"fix_ids": True},
                )

    def test_replay_refuses_toolchain_change(self):
        with tempfile.TemporaryDirectory() as td:
            path = _epub(Path(td) / "a.epub")
            plan = export_plan(
                source_path=path,
                oracle="epubcheck",
                oracle_version="5.4.0",
                flags={"fix_ids": True},
                expected_codes={},
                consent={"fix_ids": "tester"},
            )
            with self.assertRaises(PlanError):
                replay_plan(
                    plan,
                    source_path=path,
                    oracle="epubcheck",
                    oracle_version="5.5.0",
                    enabled_flags={"fix_ids": True},
                )

    def test_replay_refuses_unconsented_and_unknown_flags(self):
        with tempfile.TemporaryDirectory() as td:
            path = _epub(Path(td) / "a.epub")
            plan = export_plan(
                source_path=path,
                oracle="epubcheck",
                oracle_version="5.4.0",
                flags={"fix_ids": True},
                expected_codes={},
                consent={},
            )
            with self.assertRaises(PlanError):
                replay_plan(
                    plan,
                    source_path=path,
                    oracle="epubcheck",
                    oracle_version="5.4.0",
                    enabled_flags={"fix_ids": True},
                )
            with self.assertRaises(PlanError):
                replay_plan(
                    plan,
                    source_path=path,
                    oracle="epubcheck",
                    oracle_version="5.4.0",
                    enabled_flags={"strip_watermarks": True},
                )

    def test_clean_replay_reports_what_it_will_run(self):
        with tempfile.TemporaryDirectory() as td:
            path = _epub(Path(td) / "a.epub")
            plan = export_plan(
                source_path=path,
                oracle="epubcheck",
                oracle_version="5.4.0",
                flags={"fix_ids": True},
                expected_codes={"fix_ids": "RSC-005"},
                consent={"fix_ids": "tester"},
            )
            report = replay_plan(
                plan,
                source_path=path,
                oracle="epubcheck",
                oracle_version="5.4.0",
                enabled_flags={"fix_ids": True},
            )
        self.assertEqual(report["flags_replayed"], ["fix_ids"])
        self.assertEqual(report["expected"]["fix_ids"], "RSC-005")


class TestPlanFileRoundtrip(unittest.TestCase):
    def test_plan_json_roundtrip_preserves_digest(self):

        from bindery._reports import plan_digest

        with tempfile.TemporaryDirectory() as td:
            path = _epub(Path(td) / "a.epub")
            plan = export_plan(
                source_path=path,
                oracle="epubcheck",
                oracle_version="5.4.0",
                flags={"fix_ids": True},
                expected_codes={},
                consent={"fix_ids": "tester"},
            )
            file_path = Path(td) / "plan.json"
            file_path.write_text(json.dumps(plan, indent=1), encoding="utf-8")
            loaded = json.loads(file_path.read_text(encoding="utf-8"))
            self.assertEqual(plan_digest(plan), plan_digest(loaded))


if __name__ == "__main__":
    unittest.main()


class TestReplayShapes(unittest.TestCase):
    """Issue #366: what replay accepts and refuses about the plan itself."""

    def _replay(self, enabled=None, version="5.4.0", **changes):
        with tempfile.TemporaryDirectory() as td:
            source = _epub(Path(td) / "a.epub")
            plan = export_plan(
                source_path=source,
                oracle="epubcheck",
                oracle_version="5.4.0",
                flags={"fix_ids": True, "fix_cover": False},
                expected_codes={},
                consent={"fix_ids": "alice"},
            )
            return replay_plan(
                {**plan, **changes},
                source_path=source,
                oracle="epubcheck",
                oracle_version=version,
                enabled_flags=enabled or {"fix_ids": True, "fix_cover": False},
            )

    def test_disabled_plan_entries_are_not_part_of_the_selection(self):
        self.assertEqual(self._replay()["flags_replayed"], ["fix_ids"])
        with self.assertRaisesRegex(PlanError, "fix_cover.*not in the plan"):
            self._replay(enabled={"fix_ids": True, "fix_cover": True})

    def test_malformed_fields_and_blank_consent_are_refused(self):
        for changes in (
            {"flags": ["fix_ids"]},
            {"flags": None},
            {"consent": "alice"},
            {"expected": [1]},
            {"consent": {"fix_ids": "  "}},
            {"consent": {"fix_ids": True}},
            {"consent": {}},
        ):
            with self.subTest(changes=changes), self.assertRaises(PlanError):
                self._replay(**changes)
        with self.assertRaises(PlanError):
            replay_plan(
                [],
                source_path=Path("unread"),
                oracle="epubcheck",
                oracle_version="5.4.0",
                enabled_flags={},
            )

    def test_one_release_has_many_spellings(self):
        for spelling in ("EPUBCheck v5.4.0", " 5.4.0 ", "epubcheck 5.4.0+abc"):
            self._replay(version=spelling)
        for other in ("5.4.1", "5.4.0-beta", ""):
            with self.subTest(other=other), self.assertRaises(PlanError):
                self._replay(version=other)


class TestRepairPlanGate(unittest.TestCase):
    """The `repair --plan` gate: a validated plan admits the run; a
    stale plan or an unplanned flag refuses before any transform."""

    def _plan(self, path: Path, flags: dict, consent: dict) -> dict:
        from bindery._deltas import export_plan

        return export_plan(
            source_path=path,
            oracle="epubcheck",
            oracle_version="5.4.0",
            flags=flags,
            expected_codes={},
            consent=consent,
        )

    def test_gate_admits_the_reviewed_selection(self):
        with tempfile.TemporaryDirectory() as td:
            source = _epub(Path(td) / "a.epub")
            plan = self._plan(source, {"fix_ids": True}, {"fix_ids": "tester"})
            plan_file = Path(td) / "plan.json"
            plan_file.write_text(json.dumps(plan), encoding="utf-8")
            output = Path(td) / "out.epub"
            argv = [
                "bindery",
                "repair",
                "--plan",
                str(plan_file),
                "--oracle-version",
                "5.4.0",
                "--fix-ids",
                "--no-validate",
                str(source),
                str(output),
            ]
            old_argv = sys.argv
            sys.argv = argv
            try:
                rc = cli.main()
            finally:
                sys.argv = old_argv
        # rc 0 means the gate admitted the run; the fixture has nothing
        # for --fix-ids to do, so bindery writes no candidate and says so.
        self.assertEqual(rc, 0)

    def test_gate_refuses_an_unplanned_flag(self):
        with tempfile.TemporaryDirectory() as td:
            source = _epub(Path(td) / "a.epub")
            plan = self._plan(source, {"fix_ids": True}, {"fix_ids": "tester"})
            plan_file = Path(td) / "plan.json"
            plan_file.write_text(json.dumps(plan), encoding="utf-8")
            output = Path(td) / "out.epub"
            argv = [
                "bindery",
                "repair",
                "--plan",
                str(plan_file),
                "--oracle-version",
                "5.4.0",
                "--fix-ids",
                "--strip-watermarks",
                "--no-validate",
                str(source),
                str(output),
            ]
            old_argv = sys.argv
            sys.argv = argv
            try:
                rc = cli.main()
            finally:
                sys.argv = old_argv
        self.assertEqual(rc, 1)
        self.assertFalse(output.exists())

    def test_gate_refuses_stale_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            source = _epub(Path(td) / "a.epub")
            plan = self._plan(source, {"fix_ids": True}, {"fix_ids": "tester"})
            source.write_bytes(source.read_bytes() + b"junk")
            plan_file = Path(td) / "plan.json"
            plan_file.write_text(json.dumps(plan), encoding="utf-8")
            output = Path(td) / "out.epub"
            argv = [
                "bindery",
                "repair",
                "--plan",
                str(plan_file),
                "--oracle-version",
                "5.4.0",
                "--fix-ids",
                "--no-validate",
                str(source),
                str(output),
            ]
            old_argv = sys.argv
            sys.argv = argv
            try:
                rc = cli.main()
            finally:
                sys.argv = old_argv
        self.assertEqual(rc, 1)
        self.assertFalse(output.exists())


class TestRepairPlanCommand(unittest.TestCase):
    """`bindery repair --plan` through the real parser (issue #366)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = _epub(self.root / "a.epub")
        self.output = self.root / "out.epub"
        self.plan = self.root / "plan.json"

    def _write_plan(self, version="5.4.0"):
        plan = export_plan(
            source_path=self.source,
            oracle="epubcheck",
            oracle_version=version,
            flags={"fix_ids": True},
            expected_codes={},
            consent={"fix_ids": "tester"},
        )
        self.plan.write_text(json.dumps(plan), encoding="utf-8")

    def _repair(self, *extra):
        err = io.StringIO()
        argv = ["repair", str(self.source), str(self.output), "--fix-ids"]
        with (
            mock.patch.object(cli, "process_book", wraps=cli.process_book) as work,
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            rc = cli.main(
                [*argv, "--oracle", "epubcheck", "--plan", str(self.plan), *extra]
            )
        self.assertNotIn("Traceback", err.getvalue())
        return rc, err.getvalue(), work.called

    def test_all_cannot_widen_a_reviewed_selection(self):
        self._write_plan()
        rc, err, ran = self._repair(
            "--no-validate", "--oracle-version", "5.4.0", "--all"
        )
        self.assertEqual((rc, ran), (1, False))
        self.assertIn("strip_watermarks", err)
        self.assertIn("not in the plan", err)
        self.assertFalse(self.output.exists())

    def test_retry_modes_cannot_leave_the_reviewed_selection(self):
        # Issue #377: both retries run flag sets nobody reviewed.
        self._write_plan()
        for mode in ("--iterative", "--bisect-on-reject"):
            with self.subTest(mode=mode):
                rc, err, ran = self._repair(mode)
                self.assertEqual((rc, ran), (1, False))
                self.assertIn(mode, err)
                self.assertEqual(len(err.strip().splitlines()), 1, err)

    def test_an_empty_plan_value_never_runs_unreviewed(self):
        for value in ("", str(self.root / "gone.json")):
            with (
                self.subTest(value=value),
                mock.patch.object(cli, "process_book") as work,
                redirect_stderr(io.StringIO()) as err,
            ):
                rc = cli.main(
                    ["repair", str(self.source), "--fix-ids", "--no-validate"]
                    + ["--plan", value]
                )
                self.assertEqual(rc, 1)
                self.assertIn("plan unreadable", err.getvalue())
                work.assert_not_called()

    def test_unreadable_plans_are_one_clean_line(self):
        missing = "missing"
        for content in (
            missing,
            b"{not json",
            b"\xff\xfe\x00",
            b"[]",
            b"null",
            b"[" * 200_000,
        ):
            self.plan.unlink(missing_ok=True)
            if content is not missing:
                self.plan.write_bytes(content)
            with self.subTest(content=content):
                rc, err, ran = self._repair("--no-validate")
                self.assertEqual((rc, ran), (1, False))
                self.assertEqual(len(err.strip().splitlines()), 1, err)

    def test_a_validating_run_is_held_to_the_installed_oracle(self):
        for planned, installed, stated, admitted in (
            ("5.4.0", "EPUBCheck v5.4.0", None, True),
            ("5.4.0", "EPUBCheck v5.4.0", "5.4.0", True),
            ("5.4.0", "EPUBCheck v5.5.0", None, False),
            ("5.4.0", "EPUBCheck v5.5.0", "5.4.0", False),
            ("5.4.0", None, "5.4.0", False),
        ):
            self._write_plan(planned)
            with (
                self.subTest(installed=installed, stated=stated),
                mock.patch.object(cli, "epubcheck_available", return_value=True),
                mock.patch.object(cli, "_probe_version", return_value=installed),
                mock.patch.object(cli, "process_book", side_effect=OSError("ran")),
                redirect_stderr(io.StringIO()) as err,
            ):
                extra = ["--oracle-version", stated] if stated else []
                rc = cli.main(
                    ["repair", str(self.source), "--fix-ids", "--oracle", "epubcheck"]
                    + ["--plan", str(self.plan), *extra]
                )
                self.assertEqual(rc, 1)
                self.assertEqual("repair plan refused" in err.getvalue(), not admitted)

    @unittest.skipUnless(shutil.which("epubcheck"), "epubcheck not on PATH")
    def test_real_epubcheck_version_admits_a_matching_plan(self):
        installed = cli._probe_version(["epubcheck", "--version"], timeout=60)
        self._write_plan(installed)
        _rc, err, ran = self._repair()
        self.assertTrue(ran, err)
        self.assertNotIn("refused", err)

    def test_export_refuses_blank_consent(self):
        with redirect_stderr(io.StringIO()) as err:
            rc = cli.main(
                ["repair-plan", str(self.source), "--flags", "fix_ids"]
                + ["--consent", "fix_ids= ", "--oracle-version", "5.4.0"]
                + ["--json", str(self.plan)]
            )
        self.assertEqual(rc, 2)
        self.assertIn("--consent", err.getvalue())
        self.assertFalse(self.plan.exists())


class TestDraftFromReport(unittest.TestCase):
    """`repair-plan --from-validator` (#383): a report in, an unapproved plan out."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.plan = self.root / "plan.json"
        self.book = self._book()

    def _book(self, name="b.epub", item="", extra=None):
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
            f'<item id="c" href="c.xhtml" media-type="application/xhtml+xml"{item}/>'
            '</manifest><spine><itemref idref="c"/></spine></package>'
        )
        page = "<html><body><p>Some prose.</p></body></html>"
        return build_epub(self.root / name, opf, {"c.xhtml": page, **(extra or {})})

    def _epubcheck(self, *codes, file="b.epub", version="5.4.0"):
        return {
            "checker": {"checkerVersion": version, "filename": file},
            "messages": [
                {"ID": code, "severity": "ERROR", "message": f"about {code}"}
                for code in codes
            ],
        }

    def _epubveri(self, *codes, **changes):
        items = [
            {"type": "finding", "code": code, "severity": "error"}
            | {"location": "c.xhtml", "message": f"about {code}"}
            for code in codes
        ]
        entry = {"path": "/books/b.epub", "status": "problems", "items": items}
        return {
            "tool": "epubveri",
            "tool_version": "0.63.0",
            "inputs": [entry],
        } | changes

    def _draft(self, report, *extra, book=None):
        path = self.root / "report.json"
        path.write_text(report if isinstance(report, str) else json.dumps(report))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(
                ["repair-plan", str(book or self.book), "--from-validator", str(path)]
                + ["--json", str(self.plan), *extra]
            )
        plan = json.loads(self.plan.read_text()) if self.plan.exists() else None
        return rc, out.getvalue(), err.getvalue(), plan

    def test_only_a_code_one_repair_clears_selects_it(self):
        # OPF-002 belongs to fix_container alone; RSC-005 and OPF-030 are shared.
        for make, oracle in (
            (self._epubcheck, ("epubcheck", "5.4.0")),
            (self._epubveri, ("epubveri", "0.63.0")),
        ):
            with self.subTest(oracle=oracle[0]):
                codes = ("OPF-002", "RSC-005", "OPF-030", "ZZZ-999")
                rc, out, err, plan = self._draft(make(*codes))
                self.assertEqual((rc, err), (0, ""))
                self.assertEqual((plan["oracle"], plan["oracle_version"]), oracle)
                self.assertEqual(plan["flags"], {"fix_container": True})
                self.assertEqual(plan["expected"], {"fix_container": "OPF-002"})
                self.assertEqual(plan["consent"], {})
                candidates = {
                    r["flag"]: r["codes"] for r in plan["draft"]["candidates"]
                }
                self.assertEqual(candidates["fix_ids"], ["RSC-005"])
                self.assertEqual(candidates["rewire_package_uid"], ["OPF-030"])
                self.assertNotIn("fix_container", candidates)
                repairs = {r["code"]: r["repairs"] for r in plan["draft"]["findings"]}
                self.assertEqual((repairs["OPF-002"], repairs["ZZZ-999"]), (1, 0))
                self.assertIn(
                    "ZZZ-999 (error, 1) [no opt-in repair clears this]: about ZZZ-999",
                    out,
                )
                self.assertIn("Nothing is approved yet", out)

    def test_every_repair_follows_the_selection_rule(self):
        from bindery._repair_options import _REPAIRS

        shared = Counter(code for spec in _REPAIRS for code in spec.codes)
        _rc, _out, _err, plan = self._draft(self._epubcheck(*shared))
        draft = plan["draft"]
        self.assertEqual(draft["held"], [])
        self.assertEqual(
            {row["flag"] for row in draft["selected"]},
            {
                spec.dest
                for spec in _REPAIRS
                if not spec.lossy and any(shared[code] == 1 for code in spec.codes)
            },
        )
        self.assertEqual(
            {row["flag"] for row in draft["selected"] + draft["candidates"]},
            {spec.dest for spec in _REPAIRS if spec.codes},
        )
        for flag, codes in plan["expected"].items():
            self.assertTrue(codes, flag)
            self.assertTrue(all(shared[code] == 1 for code in codes.split()), flag)

    def test_a_held_repair_is_listed_but_never_selected(self):
        scripted = self._book("s.epub", item=' properties="scripted"')
        report = self._epubcheck("HTM-004", "OPF-002", file="s.epub")
        _rc, out, _err, plan = self._draft(report, book=scripted)
        self.assertEqual(plan["flags"], {"fix_container": True})
        self.assertEqual([r["flag"] for r in plan["draft"]["held"]], ["fix_doctype"])
        self.assertTrue(plan["draft"]["profile_holds"])
        self.assertIn("held back by this book's profile", out)
        _rc, _out, _err, plan = self._draft(self._epubcheck("HTM-004", "OPF-002"))
        self.assertEqual(plan["flags"], {"fix_doctype": True, "fix_container": True})

    def test_a_draft_is_refused_at_replay_until_someone_approves(self):
        _rc, _out, _err, plan = self._draft(self._epubcheck("OPF-002"))

        def replay():
            return replay_plan(
                plan,
                source_path=self.book,
                oracle="epubcheck",
                oracle_version="5.4.0",
                enabled_flags={"fix_container": True},
            )

        with self.assertRaisesRegex(PlanError, "no recorded consent"):
            replay()
        plan["consent"]["fix_container"] = "Reviewer"
        self.assertEqual(replay()["flags_replayed"], ["fix_container"])

    def test_a_report_for_another_file_is_drafted_with_a_warning(self):
        rc, _out, err, plan = self._draft(self._epubcheck("OPF-002", file="other.epub"))
        self.assertEqual(rc, 0)
        self.assertIn("the report measured other.epub, not b.epub", err)
        self.assertEqual(plan["draft"]["report_file"], "other.epub")

    def test_a_clean_report_drafts_an_empty_plan(self):
        rc, out, _err, plan = self._draft(self._epubcheck())
        self.assertEqual((rc, plan["flags"], plan["draft"]["candidates"]), (0, {}, []))
        self.assertNotIn("next:", out)

    def test_an_unusable_report_is_one_line_and_writes_nothing(self):
        two = self._epubveri("OPF-002")["inputs"] * 2
        for report in (
            "not json",
            "[]",
            {},
            {"fatal": 1, "errors": 2, "warnings": 0},
            {"messages": []},
            {"checker": {"checkerVersion": "5.4.0"}, "messages": ["x"]},
            self._epubcheck("OPF-002", version=None),
            self._epubveri("OPF-002", inputs=[]),
            self._epubveri("OPF-002", inputs=two),
            self._epubveri("OPF-002", inputs=["x"]),
            self._epubveri("OPF-002", inputs=[{"path": "b.epub"}]),
            self._epubveri("OPF-002", inputs=[{"path": "b.epub", "items": ["x"]}]),
            self._epubveri("OPF-002", tool_version=""),
        ):
            with self.subTest(report=str(report)[:60]):
                rc, _out, err, plan = self._draft(report)
                self.assertEqual((rc, plan), (2, None), err)
                self.assertIn("cannot use the validator report", err)
                self.assertEqual(len(err.strip().splitlines()), 1, err)

    def test_the_report_replaces_the_hand_written_arguments(self):
        for extra in (
            ["--flags", "fix_ids"],
            ["--expected", "fix_ids=RSC-005"],
            ["--consent", "fix_ids=R"],
            ["--oracle", "epubcheck"],
            ["--oracle-version", "5.4.0"],
        ):
            with self.subTest(extra=extra):
                rc, _out, err, plan = self._draft(self._epubcheck("OPF-002"), *extra)
                self.assertEqual((rc, plan), (2, None))
                self.assertIn(f"drop {extra[0]}", err)

    def test_without_a_report_the_reviewed_arguments_are_still_required(self):
        with redirect_stderr(io.StringIO()) as err:
            rc = cli.main(
                ["repair-plan", str(self.book), "--flags", "fix_ids"]
                + ["--json", str(self.plan)]
            )
        self.assertEqual((rc, self.plan.exists()), (2, False))
        self.assertIn("needs --consent, --oracle-version, or", err.getvalue())

    def test_an_unreadable_book_is_exit_one(self):
        broken = self.root / "b.epub"
        broken.write_bytes(b"not a zip")
        rc, _out, err, plan = self._draft(self._epubcheck("OPF-002"))
        self.assertEqual((rc, plan), (1, None))
        self.assertIn("cannot draft a plan for b.epub", err)
