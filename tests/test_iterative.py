"""--iterative (issue #275): salvage the good repairs from a rejected whole."""

import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from bindery import _iterative, cli
from bindery.validate import CheckResult, OracleFailure

EMPTY, ALT, TITLE = "--fix-empty-body", "--add-img-alt", "--fix-missing-title"
PAGE = (
    "<html><head>{title}</head><body>{body}</body></html>".format(
        title="<title/>", body='<p><img src="a.png"/></p>'
    ),
    "<html><head><title>t</title></head><body></body></html>",
)


def _build(path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("a.xhtml", PAGE[0])
        z.writestr("b.xhtml", PAGE[1])


def _state(path):
    with zipfile.ZipFile(path) as z:
        text = z.read("a.xhtml").decode() + z.read("b.xhtml").decode()
    return {
        ALT: 'alt=""' in text,
        TITLE: "<title/>" not in text,
        EMPTY: "&#160;" in text,
    }


class IterativeRepairTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.src, self.out = self.root / "in.epub", self.root / "out.epub"
        _build(self.src)
        self.original = self.src.read_bytes()

    def _run(self, errors, *extra, flags=(ALT, TITLE, EMPTY), dst=True):
        """Run the CLI with `errors(state)` in place of the validator."""

        def measure(path, *_args, **_kw):
            count = errors(_state(path))
            return count if isinstance(count, CheckResult) else CheckResult(0, count, 0)

        report = self.root / "r.json"
        argv = ["repair", str(self.src), *([str(self.out)] if dst else [])]
        argv += [*flags, "--iterative", "--force", "--json", str(report), *extra]
        with (
            mock.patch.object(cli, "epubcheck_available", return_value=True),
            mock.patch.object(cli, "find_epubveri", return_value="/bin/epubveri"),
            mock.patch.object(cli, "_measure", side_effect=measure) as calls,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            rc = cli.main(argv)
        self.calls = calls.call_args_list
        self.assertEqual(self.src.read_bytes(), self.original)
        return rc, json.loads(report.read_text())

    @staticmethod
    def _poisoned(state):
        # Two independent gains, and one repair that costs three errors.
        return 4 - state[ALT] - state[TITLE] + 3 * state[EMPTY]

    def test_good_repairs_are_kept_and_the_bad_one_is_dropped(self):
        rc, record = self._run(self._poisoned)
        self.assertEqual((rc, record["status"], record["applied"]), (0, "accept", True))
        self.assertEqual(_state(self.out), {ALT: True, TITLE: True, EMPTY: False})
        self.assertEqual(record["fixes"], {"img_alt_added": 1, "fix_missing_title": 1})
        self.assertEqual(
            (record["before"]["errors"], record["after"]["errors"]), (4, 2)
        )
        with zipfile.ZipFile(self.out) as z:
            self.assertEqual(z.namelist(), ["mimetype", "a.xhtml", "b.xhtml"])
        report = record["iterative"]
        self.assertEqual(report["stop_reason"], "converged")
        results = [(a["flag"], a["result"]) for a in report["attempts"]]
        self.assertEqual(results[0], (ALT, "accepted"))
        self.assertIn((TITLE, "accepted"), results)
        self.assertIn((EMPTY, "rejected"), results)
        rejected = next(a for a in report["attempts"] if a["flag"] == EMPTY)
        self.assertEqual(rejected["reason"], "worse than the last accepted state")
        self.assertGreater(report["no_op"], 0)

    def test_a_probe_reports_the_same_result_and_writes_nothing(self):
        _, written = self._run(self._poisoned)
        self.out.unlink()
        _, probed = self._run(self._poisoned, dst=False)
        self.assertFalse(self.out.exists())
        for key in ("status", "after", "fixes", "candidate_sha256", "iterative"):
            self.assertEqual(probed[key], written[key], key)

    def test_a_blocked_repair_is_retried_only_after_the_book_changes(self):
        def errors(state):
            # The alt text counts only once the title is there.
            alt = (-1 if state[TITLE] else 1) if state[ALT] else 0
            return 4 - state[TITLE] + alt + 5 * state[EMPTY]

        _, record = self._run(errors)
        self.assertEqual(_state(self.out), {ALT: True, TITLE: True, EMPTY: False})
        tries = [
            (a["flag"], a["result"], a["before"]["errors"])
            for a in record["iterative"]["attempts"]
        ]
        alt = [t for t in tries if t[0] == ALT]
        self.assertEqual(alt, [(ALT, "rejected", 4), (ALT, "accepted", 3)])
        self.assertEqual(len(tries), len(set(tries)))

    def test_nothing_salvaged_keeps_the_rejection(self):
        rc, record = self._run(lambda s: 4 + sum(s.values()))
        self.assertEqual((rc, record["status"]), (1, "reject"))
        self.assertFalse(self.out.exists())
        self.assertEqual(record["after"]["errors"], 7)
        self.assertEqual(record["iterative"]["stop_reason"], "converged")
        self.assertEqual(len(record["iterative"]["attempts"]), 3)

    def test_gain_and_harm_that_cancel_out_are_separated(self):
        rc, record = self._run(lambda s: 4 - s[ALT] + s[EMPTY], flags=(ALT, EMPTY))
        self.assertEqual((rc, record["status"]), (0, "accept"))
        self.assertEqual(record["after"]["errors"], 3)

    def test_a_partial_repair_stays_partial_until_the_fatals_are_gone(self):
        def errors(state):
            return CheckResult(3 - state[ALT] - state[TITLE] + state[EMPTY], 0, 0)

        rc, record = self._run(errors)
        self.assertEqual((rc, record["status"]), (0, "partial"))
        # 3 -> 2 as a whole, then nothing more: the combined candidate stands.
        self.assertEqual(record["after"]["fatals"], 2)
        self.assertEqual(_state(self.out), {ALT: True, TITLE: True, EMPTY: True})
        self.assertIn("iterative", record)

    def test_budgets_stop_the_run_and_keep_what_passed(self):
        limits = dict(_iterative.repair_iteratively.__kwdefaults__)
        for limit, reason in (
            ({"max_attempts": 1}, "attempt_budget"),
            ({"max_seconds": -1}, "time_budget"),
        ):
            with (
                self.subTest(limit=limit),
                mock.patch.dict(
                    _iterative.repair_iteratively.__kwdefaults__, limits | limit
                ),
            ):
                rc, record = self._run(self._poisoned)
                self.assertEqual(record["iterative"]["stop_reason"], reason)
                kept = reason == "attempt_budget"
                self.assertEqual(len(record["iterative"]["attempts"]), int(kept))
                self.assertEqual(record["status"], "accept" if kept else "reject")
                self.assertEqual(rc, 0 if kept else 1)

    def test_a_validator_failure_ends_the_run_without_accepting(self):
        runs = []

        def errors(state):
            runs.append(state)
            if len(runs) == 4:  # source, combined, alt, then the title attempt
                raise OracleFailure("gone")
            return self._poisoned(state)

        rc, record = self._run(errors)
        self.assertEqual((rc, record["status"]), (0, "accept"))
        self.assertEqual(_state(self.out), {ALT: True, TITLE: False, EMPTY: False})
        report = record["iterative"]
        self.assertEqual(report["stop_reason"], "validator_error")
        self.assertEqual(report["attempts"][-1]["result"], "error")
        self.assertIsNone(report["attempts"][-1]["after"])
        self.assertEqual(len(runs), 4)

    def test_a_repair_that_passes_at_once_costs_nothing_extra(self):
        for oracle in ("epubcheck", "epubveri"):
            with self.subTest(oracle=oracle):
                _, record = self._run(lambda s: 4 - sum(s.values()), "--oracle", oracle)
                self.assertEqual(record["status"], "accept")
                self.assertNotIn("iterative", record)
                self.assertEqual(len(self.calls), 2)

    def test_the_chosen_validator_measures_every_attempt(self):
        _, record = self._run(self._poisoned, "--oracle", "epubveri")
        self.assertEqual(record["status"], "accept")
        self.assertEqual({call.args[1] for call in self.calls}, {"/bin/epubveri"})

    def test_only_enabled_flags_are_tried(self):
        _, record = self._run(self._poisoned, flags=(TITLE, EMPTY))
        tried = {a["flag"] for a in record["iterative"]["attempts"]}
        self.assertEqual(tried, {TITLE, EMPTY})
        self.assertFalse(_state(self.out)[ALT])

    def test_default_fixes_without_a_gain_become_the_starting_point(self):
        # Otherwise every flag repeats them, and one that does nothing still
        # costs a validation.
        with zipfile.ZipFile(self.src, "a") as z:
            z.writestr("c.xhtml", "<html><body><p>a&nbsp;b</p></body></html>")
        self.original = self.src.read_bytes()
        _, record = self._run(self._poisoned, "--fix-ids", "--fix-doctype")
        attempts = record["iterative"]["attempts"]
        self.assertEqual((attempts[0]["flag"], attempts[0]["result"]), (None, "equal"))
        self.assertLessEqual({a["flag"] for a in attempts}, {None, ALT, TITLE, EMPTY})
        self.assertEqual(record["fixes"]["fix_named_entities"], 1)

    def test_harmful_default_fixes_end_the_run(self):
        with zipfile.ZipFile(self.src, "a") as z:
            z.writestr("c.xhtml", "<html><body><p>a&nbsp;b</p></body></html>")
        self.original = self.src.read_bytes()
        seen = []

        def errors(_state):
            seen.append(1)
            return 4 if len(seen) == 1 else 9

        rc, record = self._run(errors)
        self.assertEqual((rc, record["status"]), (1, "reject"))
        self.assertEqual(record["iterative"]["stop_reason"], "default_fixes_rejected")
        self.assertEqual(len(record["iterative"]["attempts"]), 1)

    def test_a_state_seen_before_is_refused(self):
        # A step that passes on its own but lands on bytes already visited.
        outcome = cli.Outcome(
            self.src,
            "reject",
            CheckResult(0, 4, 0),
            CheckResult(0, 9, 0),
            "",
            source_sha256="start",
            candidate_sha256="bad",
        )

        def process(book, work, *, flags, before, before_digest):
            (work / "repaired.epub").write_bytes(book.read_bytes())
            status = "accept" if flags.img_alt else "nochange"
            return cli.Outcome(
                book, status, before, CheckResult(0, 1, 0), "", candidate_sha256="start"
            )

        (self.root / "source.epub").write_bytes(self.original)
        flags = cli.RepairFlags(img_alt=True)
        result = _iterative.repair_iteratively(outcome, self.root, flags, process)
        self.assertEqual(result.status, "reject")
        attempt = result.iterative["attempts"][0]
        self.assertEqual(attempt["reason"], "returns to an earlier state")

    def test_small_steps_cannot_pass_where_the_whole_would_not(self):
        refusal = ("reject", False, False)
        with mock.patch.object(_iterative, "repair_verdict", return_value=refusal):
            rc, record = self._run(self._poisoned)
        self.assertEqual((rc, record["status"]), (1, "reject"))
        reasons = {a.get("reason") for a in record["iterative"]["attempts"]}
        self.assertIn("no better than the original book", reasons)

    def test_usage_refusals(self):
        for argv, code in (
            (["repair", str(self.src), "--iterative", "--no-validate"], 1),
            (["library", str(self.root), "--iterative", "--no-validate"], 1),
            (["repair", str(self.src), "--iterative", "--bisect-on-reject"], 2),
        ):
            with (
                self.subTest(argv=argv),
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                try:
                    rc = cli.main(argv)
                except SystemExit as exc:
                    rc = exc.code
                self.assertEqual(rc, code)
                self.assertIn("--iterative", err.getvalue())

    def test_a_library_run_installs_the_salvaged_book_and_backs_up(self):
        book = self.root / "lib" / "Author" / "Book (1)" / "Book.epub"
        book.parent.mkdir(parents=True)
        book.write_bytes(self.original)
        backups, report = self.root / "backups", self.root / "lib.json"

        def measure(path, *_args, **_kw):
            return CheckResult(0, self._poisoned(_state(path)), 0)

        for apply in ([], ["--apply", "--backup", str(backups)]):
            with (
                mock.patch.object(cli, "epubcheck_available", return_value=True),
                mock.patch.object(cli, "_measure", side_effect=measure),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                argv = ["library", str(self.root / "lib"), "--sweep", "--only", "all"]
                argv += [ALT, TITLE, EMPTY, "--iterative", "--quiet"]
                cli.main([*argv, "--json", str(report), *apply])
            record = json.loads(report.read_text())["books"][0]
            self.assertEqual(record["status"], "accept")
            self.assertEqual(record["applied"], bool(apply))
            self.assertEqual(record["iterative"]["stop_reason"], "converged")
            if not apply:
                self.assertEqual(book.read_bytes(), self.original)
        self.assertEqual(_state(book), {ALT: True, TITLE: True, EMPTY: False})
        saved = [p for p in backups.rglob("*") if p.is_file()]
        self.assertEqual([p.read_bytes() for p in saved], [self.original])
        self.assertEqual([p.name for p in book.parent.iterdir()], ["Book.epub"])


if __name__ == "__main__":
    unittest.main()
