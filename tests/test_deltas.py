"""The per-code finding deltas and source-bound repair plans (#315
slice 1): classification, unmasking, staleness refusals, consent."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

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

        from bindery._deltas import plan_digest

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
        from bindery import cli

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
        from bindery import cli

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
        from bindery import cli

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
