"""Machine doctor contract; works without the optional Calibre stack."""

import io
import json
import os
import sys
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import __version__, _doctor, cli, fastsweep
from bindery._config import ConfigError
from bindery._oracle_launcher import OracleSetupError


class TestDoctorJson(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.env = stack.enter_context(
            mock.patch.dict(os.environ, {"EPUBCHECK_JAR": ""})
        )
        self.oracle = stack.enter_context(
            mock.patch("bindery._doctor.configured_oracle", return_value="epubcheck")
        )
        self.spec = stack.enter_context(
            mock.patch(
                "bindery._doctor.importlib.util.find_spec", return_value=object()
            )
        )
        self.check = stack.enter_context(
            mock.patch("bindery._doctor.epubcheck_available", return_value=True)
        )
        self.which = stack.enter_context(
            mock.patch(
                "bindery._doctor.shutil.which", side_effect=lambda name: f"/bin/{name}"
            )
        )
        self.version = stack.enter_context(
            mock.patch(
                "bindery._doctor._probe_version",
                side_effect=lambda cmd: (
                    'openjdk version "21.0.1"'
                    if cmd[0] == "java"
                    else f"{cmd[0]} version"
                ),
            )
        )
        self.jar = stack.enter_context(
            mock.patch(
                "bindery.fastsweep.find_jar", return_value=Path("/opt/epubcheck.jar")
            )
        )
        self.veri = stack.enter_context(
            mock.patch(
                "bindery._doctor.probe_epubveri",
                return_value=("/bin/epubveri", "epubveri 0.55.0"),
            )
        )
        self.library = stack.enter_context(
            mock.patch(
                "bindery._doctor.resolve_library_root",
                return_value=Path("/synthetic/library"),
            )
        )

    def run_json(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(["doctor", "--json"]), 0)
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    def test_full_environment_and_single_discovery(self):
        report = self.run_json()
        self.assertEqual(report["schema"], "bindery.doctor.v1")
        self.assertEqual(report["version"], __version__)
        self.assertEqual(report["stack"]["tier"], "full")
        self.assertEqual(
            report["repair_oracle"],
            {"name": "epubcheck", "available": True, "version": "epubcheck version"},
        )
        self.assertEqual(report["tools"]["epubcheck"]["path"], "/bin/epubcheck")
        self.assertEqual(report["tools"]["epubcheck_jar"]["path"], "/opt/epubcheck.jar")
        self.assertEqual(
            report["library"], {"found": True, "root": "/synthetic/library"}
        )
        self.assertEqual(report["problems"], [])
        self.assertTrue(all(c["ready"] for c in report["capabilities"].values()))
        self.oracle.assert_called_once()
        self.check.assert_called_once()
        self.jar.assert_called_once_with(None)
        self.veri.assert_called_once_with()
        self.library.assert_called_once_with()
        self.assertEqual(self.version.call_count, 2)

    def test_missing_tool_core_tier_and_unmeasured_jar(self):
        self.spec.return_value = None
        self.check.return_value = False
        self.which.side_effect = None
        self.which.return_value = None
        self.veri.return_value = None
        self.library.return_value = None
        with mock.patch.object(sys, "version", "3.12.10"):
            report = self.run_json()
        self.assertEqual(report["stack"]["tier"], "core")
        self.assertEqual(report["stack"]["missing"], ["vir_tui", "cquarry"])
        self.assertFalse(report["repair_oracle"]["available"])
        self.assertIsNone(report["repair_oracle"]["version"])
        self.assertEqual(
            report["tools"]["epubcheck_jar"],
            {"checked": False, "available": None, "path": None, "problem": None},
        )
        self.assertEqual(report["library"], {"found": False, "root": None})
        self.assertFalse(report["capabilities"]["repair"]["ready"])
        self.assertFalse(report["capabilities"]["audit"]["ready"])
        self.assertEqual(len(report["problems"]), 1)
        self.jar.assert_not_called()

    def test_missing_stack_on_full_python(self):
        self.spec.return_value = None
        with mock.patch.object(sys, "version", "3.14.0"):
            report = self.run_json()
        self.assertEqual(report["stack"]["tier"], "incomplete")
        self.assertTrue(report["capabilities"]["repair"]["ready"])
        self.assertFalse(report["capabilities"]["calibre_install"]["ready"])
        self.assertFalse(report["capabilities"]["reserialize"]["ready"])
        self.assertIn("Missing vir_tui, cquarry", report["problems"][0])

    def test_epubveri_does_not_need_java_or_epubcheck(self):
        self.oracle.return_value = "epubveri"
        self.check.return_value = False
        self.which.side_effect = None
        self.which.return_value = None
        report = self.run_json()
        self.assertTrue(report["capabilities"]["repair"]["ready"])
        self.assertTrue(report["capabilities"]["observe"]["ready"])
        self.assertFalse(report["capabilities"]["fast_sweep"]["ready"])
        self.assertTrue(report["repair_oracle"]["available"])
        self.assertEqual(report["repair_oracle"]["version"], "epubveri 0.55.0")

    def test_failed_version_and_jar_are_distinct(self):
        self.version.side_effect = lambda cmd: (
            None if cmd[0] == "epubcheck" else "Java version"
        )
        self.jar.side_effect = fastsweep.FastSweepError("unreadable launcher")
        report = self.run_json()
        self.assertTrue(report["tools"]["epubcheck"]["found"])
        self.assertFalse(report["tools"]["epubcheck"]["available"])
        self.assertTrue(report["tools"]["epubcheck_jar"]["checked"])
        self.assertFalse(report["tools"]["epubcheck_jar"]["available"])
        self.assertEqual(
            report["tools"]["epubcheck_jar"]["problem"], "unreadable launcher"
        )
        self.assertEqual(len(report["problems"]), 2)

    def test_batch_only_failure_leaves_loose_repair_ready(self):
        self.jar.side_effect = fastsweep.FastSweepError("missing JAR")
        report = self.run_json()
        self.assertTrue(report["capabilities"]["repair"]["ready"])
        self.assertTrue(report["capabilities"]["directory_library_sweep"]["ready"])
        self.assertFalse(report["capabilities"]["fast_sweep"]["ready"])
        self.assertFalse(report["capabilities"]["observe"]["ready"])

    def test_explicit_jar_without_launcher(self):
        self.env["EPUBCHECK_JAR"] = "/opt/epubcheck.jar"
        self.check.return_value = False
        report = self.run_json()
        self.assertTrue(report["tools"]["epubcheck_jar"]["available"])
        self.assertTrue(report["capabilities"]["fast_sweep"]["ready"])
        # Issue #379: the JAR runs the census, but the default preview needs
        # the epubcheck command.
        self.assertTrue(report["capabilities"]["observe_no_preview"]["ready"])
        self.assertFalse(report["capabilities"]["observe"]["ready"])
        self.assertFalse(report["capabilities"]["repair"]["ready"])
        self.jar.assert_called_once()

    def test_text_jar_discovered_but_java_missing_is_not_ready(self):
        self.which.side_effect = lambda name: None if name == "java" else f"/bin/{name}"
        report = self.run_json()
        self.assertFalse(report["capabilities"]["fast_sweep"]["ready"])
        with redirect_stdout(io.StringIO()) as out:
            _doctor._print_doctor(report)
        self.assertNotIn("batch verbs ready", out.getvalue())
        self.assertIn("batch prerequisites incomplete", out.getvalue())

    def test_java_eight_cannot_run_the_warm_source_launcher(self):
        self.version.side_effect = lambda cmd: (
            'java version "1.8.0_392"' if cmd[0] == "java" else "epubcheck version"
        )
        report = self.run_json()
        self.assertEqual(report["tools"]["java"]["major"], 8)
        self.assertFalse(report["tools"]["java"]["source_launcher"])
        self.assertTrue(report["capabilities"]["repair"]["ready"])
        self.assertFalse(report["capabilities"]["fast_sweep"]["ready"])

    def test_unknown_java_version_does_not_claim_source_launcher(self):
        self.version.side_effect = lambda cmd: (
            "unknown Java build" if cmd[0] == "java" else "epubcheck version"
        )
        report = self.run_json()
        self.assertIsNone(report["tools"]["java"]["major"])
        self.assertIsNone(report["tools"]["java"]["source_launcher"])
        self.assertFalse(report["capabilities"]["warm_epubcheck"]["ready"])

    def test_unsupported_epubveri_version(self):
        self.oracle.return_value = "epubveri"
        self.veri.side_effect = OracleSetupError("epubveri 0.55.0 or newer is required")
        report = self.run_json()
        self.assertTrue(report["tools"]["epubveri"]["found"])
        self.assertFalse(report["repair_oracle"]["available"])
        self.assertIsNone(report["tools"]["epubveri"]["version"])
        self.assertIn("0.55.0", report["problems"][0])
        self.assertFalse(report["capabilities"]["observe"]["ready"])

    def test_review_verbs_need_only_python(self):
        self.check.return_value = False
        self.which.side_effect = lambda name: None
        self.spec.side_effect = lambda name: None
        capabilities = self.run_json()["capabilities"]
        for name in _doctor._REVIEW_VERBS:
            self.assertEqual(capabilities[name], {"ready": True, "reasons": []}, name)
        verbs = {
            action.dest
            for group in cli.build_parser()._subparsers._group_actions
            for action in group._choices_actions
        }
        # doctor and config always run; the other names predate this contract.
        renamed = {"library": "directory_library_sweep", "run": "run_phase1"}
        for verb in verbs - {"doctor", "config"}:
            key = renamed.get(verb, verb).replace("-", "_")
            self.assertIn(key, capabilities, verb)

    def test_invalid_configuration(self):
        self.oracle.side_effect = ConfigError("invalid oracle configuration")
        report = self.run_json()
        self.assertIsNone(report["repair_oracle"]["name"])
        self.assertFalse(report["capabilities"]["repair"]["ready"])
        self.assertFalse(report["capabilities"]["observe"]["ready"])
        self.assertTrue(report["capabilities"]["fast_sweep"]["ready"])
        self.assertEqual(report["problems"], ["invalid oracle configuration"])

    def test_text_and_json_share_discovery(self):
        report = self.run_json()
        with (
            mock.patch(
                "bindery._doctor._collect_doctor", return_value=report
            ) as collect,
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(cli.main(["doctor"]), 0)
        collect.assert_called_once_with()
        self.assertIn("epubcheck:   epubcheck version", out.getvalue())
        self.assertIn("no problems found", out.getvalue())
        self.oracle.assert_called_once()

    def test_discoverable_in_machine_help(self):
        with (
            redirect_stdout(io.StringIO()) as out,
            self.assertRaises(SystemExit) as exit_,
        ):
            cli.main(["--help-json"])
        self.assertEqual(exit_.exception.code, 0)
        help_data = json.loads(out.getvalue())
        doctor = next(c for c in help_data["subcommands"] if c["name"] == "doctor")
        self.assertTrue(any("--json" in flag["flags"] for flag in doctor["flags"]))


class TestDoctorVersionProbe(unittest.TestCase):
    def test_java_version_probe_skips_environment_preamble(self):
        result = _doctor.subprocess.CompletedProcess(
            ["java", "-version"],
            0,
            "",
            "Picked up JAVA_TOOL_OPTIONS: -Dexample=redacted\n"
            'openjdk version "21.0.1"\nRuntime environment\n',
        )
        with mock.patch("bindery._doctor.subprocess.run", return_value=result):
            self.assertEqual(
                _doctor._probe_version(["java", "-version"]), 'openjdk version "21.0.1"'
            )

    def test_failed_java_version_probe_does_not_report_env_preamble(self):
        result = _doctor.subprocess.CompletedProcess(
            ["java", "-version"],
            0,
            "",
            "Picked up JAVA_TOOL_OPTIONS: -Dexample=redacted\n",
        )
        with mock.patch("bindery._doctor.subprocess.run", return_value=result):
            self.assertIsNone(_doctor._probe_version(["java", "-version"]))
