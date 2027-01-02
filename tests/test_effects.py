"""The command contracts in `--help-json` (#323): complete, in step with the
parser, and true of what the commands really write and print."""

import argparse
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bindery import cli
from bindery._effects import EFFECTS, OUTCOMES, command_contracts
from tests.corpus import clean_epub3, monolith

ROWS = {row["command"]: row for row in command_contracts()}
HAS_STACK = importlib.util.find_spec("vir_tui") is not None
REPORT = {"messages": [], "checker": {"checkerVersion": "5.4.0"}}


def parsers() -> dict[str, argparse.ArgumentParser]:
    found = {}

    def walk(parser, name):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child, sub in action.choices.items():
                    walk(sub, f"{name} {child}".strip())
                return
        found[name] = parser

    walk(cli.build_parser(), "")
    return found


class TestTable(unittest.TestCase):
    def test_every_command_has_one_row(self):
        self.assertEqual(len(ROWS), len(command_contracts()))
        self.assertEqual(set(ROWS), set(parsers()) | {"audit quality"})

    def test_the_words_and_flags_exist(self):
        for name, row in ROWS.items():
            parser = parsers()[name if name != "audit quality" else "audit"]
            names = {a.dest for a in parser._actions if not a.option_strings}
            names |= {o for a in parser._actions for o in a.option_strings}
            with self.subTest(name):
                for effect in row["effects"]:
                    self.assertIn(effect["effect"], EFFECTS)
                    self.assertLessEqual({*effect["flags"], *effect["needs"]}, names)
                self.assertTrue(
                    {o for x in row["exits"].values() for o in x} <= set(OUTCOMES)
                )
                if row["json"]["flag"]:
                    self.assertIn(row["json"]["flag"], names)
                    self.assertTrue(row["json"]["fields"])

    def test_every_flag_that_writes_is_declared(self):
        writes = {
            "--acknowledge-held", "--apply-lossy", "--backup", "--backup-inplace",
            "--install", "--install-to-calibre", "--locations", "--manual-list", "--oracle-out",
            "--out", "--output", "--receipts", "--recover", "--screenshots", "--tag", "--work",
        }  # fmt: skip
        for name, parser in parsers().items():
            flags = {o for a in parser._actions for o in a.option_strings}
            for flag in sorted(writes & flags):
                with self.subTest(command=name, flag=flag):
                    effects = ROWS[name]["effects"]
                    self.assertTrue(any(flag in e["flags"] for e in effects))

    def test_exit_codes_match_the_prose(self):
        import re

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["--help-json"])
        data = json.loads(out.getvalue())
        self.assertEqual(data["contracts"]["commands"], list(ROWS.values()))
        self.assertIn("audit", data["api"]["calls"])
        prose = data["exit_contract"]["per_verb"]
        for name, row in ROWS.items():
            text = prose.get(name) or prose[name.split()[0]]
            said = set(re.findall(r"(?:^|[;:,(] ?)([0-3]) ", text))
            if name.startswith("plan "):
                continue  # one text covers the three plan commands
            with self.subTest(name):
                # argparse exits 2 for every command, said or not
                self.assertEqual(said - {"2"}, set(row["exits"]) - {"2"}, text)

    def test_only_the_review_asks_a_person(self):
        asking = {name for name, row in ROWS.items() if row["prompts"]}
        self.assertEqual(asking, {"review"})

    def test_success_never_claims_a_clean_book(self):
        for name in ("repair", "observe", "fast-sweep", "audit quality", "inspect"):
            with self.subTest(name):
                self.assertNotEqual(ROWS[name]["exits"]["0"], ["clean"])
        self.assertIn("partial", ROWS["repair"]["exits"]["0"])
        self.assertEqual(ROWS["audit"]["exits"]["1"][0], "findings")


class TestWhatCommandsReallyDo(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "library").mkdir()
        self.book = clean_epub3(self.root / "library" / "a.epub")
        self.report = self.root / "report.json"
        (self.root / "v.json").write_text(json.dumps(REPORT))
        (self.root / "home").mkdir()

    def files(self) -> dict[str, bytes]:
        return {
            str(p.relative_to(self.root)): p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file()
        }

    def run_cli(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            with (
                mock.patch.dict(
                    os.environ, {"XDG_CONFIG_HOME": str(self.root / "home")}
                ),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                code = cli.main([str(a) for a in argv])
        finally:
            os.chdir(cwd)
        return code, out.getvalue()

    def test_reports_are_the_only_change_and_have_the_stated_fields(self):
        book, other = self.book, self.root / "v.json"
        library = self.root / "library"
        for name, argv in {
            "repair": ["repair", book, "--no-validate"],
            "library": ["library", library, "--no-validate"],
            "audit": ["audit", "all", library],
            "audit quality": ["audit", "quality", book],
            "verify": ["verify", book, book],
            "listings": ["listings", book],
            "search": ["search", "x", book],
            "plan draft": ["plan", "draft", book, "--doc", "OEBPS/c1.xhtml"],
            "plan structure": ["plan", "structure", book],
            "deltas": ["deltas", other, other],
            "repair-plan": ["repair-plan", book, "--flags", "fix_ids"]
            + ["--consent", "fix_ids=B", "--oracle-version", "5.4.0"],
            "inspect": ["inspect", book],
            "capabilities": ["capabilities", book],
            "doctor": ["doctor"],
        }.items():
            if name == "audit" and not HAS_STACK:
                continue  # needs vir-tui and cquarry, which need Python 3.14
            with self.subTest(name):
                row = ROWS[name]
                before = self.files()
                flags = [] if "--json" in argv else [row["json"]["flag"]]
                writes = any(e["effect"] == "report" for e in row["effects"])
                code, out = self.run_cli(
                    *argv, *flags, *([self.report] if writes else [])
                )
                self.assertIn(str(code), row["exits"])
                text = self.report.read_text() if writes else out
                data = json.loads(text)
                record = data[0] if isinstance(data, list) else data
                self.assertLessEqual(set(row["json"]["fields"]), set(record))
                if field := row["json"]["version_field"]:
                    self.assertTrue(record[field])
                self.report.unlink(missing_ok=True)
                self.assertEqual(self.files(), before)

    def test_an_edited_copy_is_a_new_file(self):
        book, plan = monolith(self.root / "m.epub"), self.root / "plan.json"
        self.run_cli("plan", "draft", book, "--doc", "OEBPS/book.xhtml", "--json", plan)
        data = json.loads(plan.read_text()) | {"reviewer": "R"}
        for row in data["splits"][0]["boundaries"]:
            row |= {"approved": True, "approver": "R"}
        plan.write_text(json.dumps(data))
        before = self.files()
        argv = ["split", book, "--plan", plan, "--output", self.root / "new.epub"]
        self.assertEqual(self.run_cli(*argv, "--json", self.report)[0], 0)
        record = json.loads(self.report.read_text())
        self.assertLessEqual(set(ROWS["split"]["json"]["fields"]), set(record))
        after = self.files()
        self.assertEqual(set(after) - set(before), {"new.epub", "report.json"})
        self.assertEqual({name: after[name] for name in before}, before)
        self.assertNotEqual(self.run_cli(*argv)[0], 0)  # never replaces a file

    def test_a_repair_probe_writes_nothing_and_config_writes_its_file(self):
        before = self.files()
        self.assertEqual(self.run_cli("repair", self.book, "--no-validate")[0], 0)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.run_cli("config", "--oracle", "epubcheck")[0], 0)
        changed = set(self.files()) - set(before)
        self.assertEqual({name.split("/")[0] for name in changed}, {"home"})
        self.assertFalse(ROWS["config"]["read_only"])


if __name__ == "__main__":
    unittest.main()
