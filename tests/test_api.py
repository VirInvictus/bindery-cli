"""`bindery.api` (#323): typed results, exact bytes, and no way to mistake
"not checked" for "clean"."""

import contextlib
import io
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bindery import _render, api, validate
from bindery._checks import CheckResult
from tests.corpus import (
    Page,
    Sample,
    chapter_entries,
    clean_epub3,
    encryption,
    malformed_zip,
)


class ApiCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.book = clean_epub3(self.root / "a.epub")
        self.source = api.Source.of(self.book)

    def sample(self, body: str, name: str = "b.epub", **kwargs) -> api.Source:
        pages = [Page("c1.xhtml", '<h1 id="ch1">One</h1>' + body)]
        path = Sample(pages, nav=chapter_entries(1), **kwargs).write(self.root / name)
        return api.Source.of(path)


class TestResults(ApiCase):
    def test_every_call_reads_only_and_prints_nothing(self):
        calls = {
            "inspect": lambda: api.inspect(self.source),
            "capabilities": lambda: api.capabilities(self.source),
            "search": lambda: api.search(self.source, "x"),
            "listings": lambda: api.listings(self.source),
            "quality": lambda: api.quality(self.source),
            "audit": lambda: api.audit(self.source),
            "verify": lambda: api.verify(self.source, self.source),
            "deltas": lambda: api.deltas({"messages": []}, {"messages": []}),
        }
        self.assertEqual(
            {n for n in api.__all__ if n.islower()}, {*calls, "validate", "render"}
        )
        temporary = self.root / "tmp"
        temporary.mkdir()
        before = {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        for name, call in calls.items():
            out = io.StringIO()
            with (
                self.subTest(name),
                mock.patch.object(tempfile, "tempdir", str(temporary)),
                mock.patch.object(socket, "socket", side_effect=AssertionError),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(out),
            ):
                result = call()
                self.assertEqual(
                    (result.operation, result.status), (name, "done"), result
                )
                self.assertEqual(out.getvalue(), "")
                record = json.loads(result.to_json())
                self.assertEqual(record["api_version"], api.API_VERSION)
                self.assertNotIn(str(temporary), result.to_json())
                self.assertEqual(list(temporary.iterdir()), [])
        after = {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        self.assertEqual(after, before)

    def test_findings_and_clean(self):
        text = "<p>" + "A plain sentence with enough words in it. " * 900 + "</p>"
        clean = api.audit(self.sample(text), ("emptytext",))
        self.assertEqual((clean.status, clean.clean), ("done", True), clean)
        found = api.audit(self.sample(""), ("emptytext",))
        self.assertEqual((found.status, found.clean), ("done", False))
        self.assertEqual(found.data["verdicts"]["emptytext"]["status"], "EMPTY")
        self.assertEqual(api.audit(self.source, ("nope",)).status, "refused")
        self.assertIsNone(api.inspect(self.source).clean)

    def test_quality_grades_like_the_command(self):
        from bindery import cli

        target = self.root / "q.json"
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["audit", "quality", str(self.book), "--json", str(target)])
        result = api.quality(self.source)
        self.assertEqual(result.data["grade"], json.loads(target.read_text())["grade"])
        self.assertIn("conformance is unknown", result.incomplete)

    def test_an_incomplete_answer_is_never_clean(self):
        source = self.sample("<p>word word word</p>")
        result = api.search(source, "word", max_hits=1)
        self.assertTrue(result.incomplete)
        self.assertEqual(api.search(source, "absent").incomplete, ())
        with mock.patch.object(api, "_load", wraps=api._load) as load:
            load.side_effect = lambda path: (wrapped(path)[0], ["1 damaged file(s)"])
            wrapped = load._mock_wraps
            text = api.audit(self.source, ("ocr",))
        self.assertIsNone(text.clean)

    def test_lost_content(self):
        result = api.verify(
            self.sample("<p>Kept</p><p>Lost</p>"), self.sample("<p>Kept</p>", "c.epub")
        )
        self.assertEqual((result.status, result.clean), ("done", False))
        self.assertEqual(len(result.sources), 2)


class TestRefusals(ApiCase):
    def test_a_changed_file_is_stale(self):
        clean_epub3(self.book)
        with self.book.open("ab") as f:
            f.write(b"x")
        result = api.inspect(self.source)
        self.assertEqual(
            (result.status, result.data, result.clean), ("stale", None, None)
        )

    def test_files_that_are_not_accepted(self):
        pipe = self.root / "pipe"
        os.mkfifo(pipe)
        for path in (self.root, pipe, self.root / "gone.epub", Path("/dev/null")):
            with self.subTest(path):
                result = api.inspect(api.Source(path, "0" * 64))
                self.assertEqual(result.status, "refused")
                self.assertRaises(OSError, api.Source.of, path)
        with mock.patch.object(api, "MAX_SOURCE_BYTES", 10):
            self.assertEqual(api.inspect(self.source).status, "refused")

    def test_a_damaged_book(self):
        # Damage inside a book that opens is evidence, and never clean.
        result = api.audit(api.Source.of(malformed_zip(self.root / "odd.epub")))
        self.assertEqual(result.status, "done")
        self.assertIsNot(result.clean, True)
        (self.root / "bad.epub").write_bytes(b"not a book")
        source = api.Source.of(self.root / "bad.epub")
        other = api.Source.of(self.book)
        self.assertEqual(api.inspect(source).status, "failed")
        self.assertEqual(api.verify(source, other).status, "failed")
        self.assertEqual(api.render(source, other).status, "failed")

    def test_the_answer_is_bounded(self):
        result = api.inspect(self.source, max_bytes=100)
        self.assertEqual((result.status, result.data), ("too-large", None))

    def test_bad_arguments_and_records(self):
        for result in (
            api.search(self.source, "(", regex=True),
            api.search(self.source, "x", max_hits=0),
            api.quality(self.source, profile="nope"),
            api.verify(self.source, self.source, max_rows=-1),
            api.render(self.source, self.source, expect=frozenset({"nope"})),
            api.validate(self.source, oracle="nope"),
            api.deltas({"messages": [1]}, {"messages": []}),
            api.deltas({"unknown": 1}, {"messages": []}),
            api.deltas([], {}),
        ):
            with self.subTest(result.operation):
                self.assertEqual(result.status, "refused", result)
                self.assertTrue(result.reason)

    def test_terminal_codes_do_not_pass(self):
        source = self.sample("<p>a\x1b[31mred</p>")
        result = api.search(source, "red")
        self.assertNotIn("\x1b", result.to_json())
        self.assertNotIn("\x1b[31m", str(result.data))


class TestValidate(ApiCase):
    def run_with(self, answer, available=True) -> api.Result:
        side = (
            {"side_effect": answer}
            if isinstance(answer, Exception)
            else {"return_value": answer}
        )
        with (
            mock.patch.object(validate, "epubcheck_available", return_value=available),
            mock.patch.object(validate, "run_epubcheck", **side),
            mock.patch("bindery._doctor._probe_version", return_value="5.4.0"),
        ):
            return api.validate(self.source)

    def test_statuses(self):
        for answer, status, clean in (
            (CheckResult(0, 0, 3), "done", True),
            (CheckResult(0, 1, 0), "done", False),
            (CheckResult(1, 0, 0), "done", False),
            (None, "failed", None),
            (validate.OracleTimeout("slow"), "timeout", None),
        ):
            with self.subTest(answer):
                result = self.run_with(answer)
                self.assertEqual((result.status, result.clean), (status, clean))
        result = self.run_with(CheckResult(0, 0, 0), available=False)
        self.assertEqual((result.status, result.clean), ("unavailable", None))

    def test_an_unknown_report_version(self):
        with (
            mock.patch(
                "bindery._oracle_launcher.probe_epubveri", return_value=("x", "9.0")
            ),
            mock.patch.object(
                validate.subprocess,
                "run",
                return_value=mock.Mock(
                    stdout='{"tool": "epubveri", "convention": "9"}', returncode=0
                ),
            ),
        ):
            result = api.validate(self.source, oracle="epubveri")
        self.assertEqual((result.status, result.clean), ("failed", None))

    @unittest.skipUnless(validate.epubcheck_available(), "no epubcheck")
    def test_the_real_validator(self):
        result = api.validate(self.source)
        self.assertEqual((result.status, result.clean), ("done", True), result)
        self.assertTrue(result.data["oracle_version"])


class TestRender(ApiCase):
    def test_no_browser(self):
        with mock.patch.object(_render, "find_browser", return_value=None):
            result = api.render(self.source, self.source)
        self.assertEqual((result.status, result.clean), ("unavailable", None))

    def test_a_protected_book(self):
        extra = {"META-INF/encryption.xml": encryption("OEBPS/c1.xhtml", "urn:x")}
        source = self.sample("<p>x</p>", extra=extra)
        self.assertEqual(api.render(source, source).status, "refused")


if __name__ == "__main__":
    unittest.main()
