"""`bindery review` (#317): the terminal only fills in a plan, nothing is
accepted for the person, and the install is a second step that proves the copy
again. A stand-in for epubcheck counts images without `alt`, so most of this
needs no Java."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from bindery import _review, cli, validate
from tests.corpus import Page, Sample, chapter_entries, encryption, monolith

PNG = (
    b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\0\x01\0\0\0\x01\x08\x06\0\0\0\x1f\x15\xc4\x89"
    b"\0\0\0\rIDATx\x9cc\xf8\xff\xff?\0\x05\xfe\x02\xfe\xa7\x9a\xa0\xa0\0\0\0\0IEND\xaeB`\x82"
)
FAKE = """#!{python}
import json, os, re, sys, zipfile
if "--version" in sys.argv:
    print("EPUBCheck v5.4.0"); raise SystemExit
if os.environ.get("FAKE_FAILS"):
    print("broken"); raise SystemExit(1)
bad = 0
with zipfile.ZipFile(sys.argv[1]) as z:
    for name in z.namelist():
        if name.endswith(".xhtml"):
            bad += len(re.findall(rb'<img (?![^>]*alt=)', z.read(name)))
bad += int(os.environ.get("FAKE_EXTRA", 0)) * ("candidate" in sys.argv[1])
rows = [dict(ID="RSC-005", severity="ERROR", message="no \\x1b[31malt", locations=[
    dict(path="c1.xhtml", line=1, column=1)] * bad)] if bad else []
print(json.dumps(dict(messages=rows, checker=dict(checkerVersion="5.4.0", nFatal=0,
    nError=bad, nWarning=0))))
"""


@unittest.skipIf(sys.version_info < (3, 14), "vir-tui needs Python 3.14")
class ReviewCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "bin").mkdir()
        fake = self.root / "bin" / "epubcheck"
        fake.write_text(FAKE.format(python=sys.executable))
        fake.chmod(0o755)
        self.environment = {
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "EPUBCHECK_JAR": "",
        }
        self.book = self.root / "book.epub"
        self.work, self.backup = self.root / "work", self.root / "backup"
        pages = [Page("c1.xhtml", '<h1 id="ch1">One</h1><p>x <img src="i.png"/></p>')]
        Sample(
            pages,
            nav=chapter_entries(1),
            items='<item id="i" href="i.png" media-type="image/png"/>',
            extra={"OEBPS/i.png": PNG},
        ).write(self.book)
        self.original = self.book.read_bytes()

    def run_cli(self, *argv, keys=(), terminal=True, **environment):
        """Run `review` and answer its prompts with `keys`."""
        out, err, answers = io.StringIO(), io.StringIO(), iter(keys)

        def answer(prompt=""):
            out.write(prompt)
            try:
                reply = next(answers)
            except StopIteration:
                raise EOFError from None
            return reply() or "" if callable(reply) else reply

        from vir_tui import menu

        with (
            mock.patch.dict(os.environ, self.environment | environment),
            mock.patch.object(_review, "interactive", return_value=terminal),
            mock.patch.object(menu, "_USE_CURSES", False),
            mock.patch("builtins.input", answer),
            mock.patch.object(
                validate._daemon_pool, "check", return_value=(None, False)
            ),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(["review", *map(str, argv)])
        self.assertNotIn("Traceback", err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def review(self, *extra, keys=("", "A", "c"), book=None, **environment):
        argv = [book or self.book, "--work", self.work, "--reviewer", "Ann"]
        return self.run_cli(*argv, *extra, keys=keys, **environment)

    def install(self, keys=("INSTALL",), book=None, **environment):
        argv = [book or self.book, "--work", self.work, "--install"]
        return self.run_cli(*argv, "--backup", self.backup, keys=keys, **environment)

    def session(self) -> dict:
        return json.loads((self.work / "review.json").read_text())


class TestReview(ReviewCase):
    def test_accept_build_and_install(self):
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.book.read_bytes(), self.original)
        self.assertIn("ready to install", out)
        self.assertIn("left out:", out)
        self.assertNotIn("\x1b", out)
        session = self.session()
        self.assertEqual(
            [(d["id"], d["decision"]) for d in session["decisions"]],
            [("add_img_alt", "accept")],
        )
        plan = json.loads((self.work / "plan.json").read_text())
        self.assertEqual(plan["consent"], {"add_img_alt": "Ann"})
        self.assertEqual(session["checks"]["after"]["errors"], 0)
        code, out, err = self.install()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            self.book.read_bytes(), (self.work / "candidate.epub").read_bytes()
        )
        (saved,) = [p for p in self.backup.rglob("*") if p.is_file()]
        self.assertEqual(saved.read_bytes(), self.original)
        # The book is no longer the one that was reviewed.
        self.assertEqual(self.install()[0], 1)

    def test_the_command_line_gives_the_same_copy(self):
        self.review()
        output = self.root / "cli.epub"
        argv = ["repair", self.book, output, "--plan", self.work / "plan.json"]
        with (
            mock.patch.dict(os.environ, self.environment),
            mock.patch.object(
                validate._daemon_pool, "check", return_value=(None, False)
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = cli.main([*map(str, argv), "--add-img-alt"])
        self.assertEqual(code, 0)
        self.assertEqual(
            output.read_bytes(), (self.work / "candidate.epub").read_bytes()
        )

    def test_nothing_is_written_without_an_accepted_row(self):
        for name, keys in (
            ("stop at the overview", ("q",)),
            ("cancel", ("", "a 1", "q")),
            ("input ends", ("", "a 1")),
            ("commit without a decision", ("", "c")),
            ("reject", ("", "R", "c")),
            ("defer", ("", "D", "c")),
        ):
            with self.subTest(name):
                code, out, _err = self.review(keys=keys)
                self.assertEqual(code, 0)
                self.assertIn("othing was", out)
                self.assertFalse(self.work.exists())
        self.assertEqual(self.book.read_bytes(), self.original)

    def test_the_diff_and_the_reason_are_shown(self):
        _code, out, _err = self.review(keys=("", "diff 1", "v 1", "q"))
        self.assertIn('alt=""', out)
        self.assertIn("RSC-005 x1", out)

    def test_a_book_that_changes_during_the_review(self):
        def change():
            self.book.write_bytes(self.original + b"x")

        code, _out, err = self.review(keys=("", "A", lambda: change() or "c"))
        self.assertEqual(code, 1)
        self.assertIn("changed while you reviewed it", err)
        self.assertFalse(self.work.exists())

    def test_a_failed_validator(self):
        code, _out, err = self.review(FAKE_FAILS="1")
        self.assertEqual(code, 1)
        self.assertIn("no usable JSON report", err)
        self.assertFalse(self.work.exists())

    def test_a_copy_that_does_not_pass_cannot_be_installed(self):
        code, out, _err = self.review(FAKE_EXTRA="5")
        self.assertEqual(code, 1, out)
        self.assertFalse(self.session()["ready"])
        code, _out, err = self.install()
        self.assertEqual(code, 1)
        self.assertEqual(self.book.read_bytes(), self.original)

    def test_usage(self):
        self.work.mkdir()
        (self.work / "x").touch()
        base = [self.book, "--work", self.root / "new"]
        for argv, words in (
            ([self.book, "--work", self.work, "--reviewer", "A"], "new or empty"),
            (base, "--reviewer"),
            ([*base, "--install"], "--backup"),
            ([*base, "--reviewer", "A", "--backup", "x"], "belongs to --install"),
            ([self.root / "gone", *base[1:], "--reviewer", "A"], "not a file"),
            ([self.root, *base[1:], "--reviewer", "A", "--id", "1"], "not a Calibre"),
        ):
            with self.subTest(words):
                code, _out, err = self.run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn(words, err)
        code, _out, err = self.run_cli(*base, "--reviewer", "A", terminal=False)
        self.assertEqual(code, 2)
        self.assertIn("a person has to decide", err)

    def test_a_protected_book_is_refused(self):
        extra = {"META-INF/encryption.xml": encryption("OEBPS/c1.xhtml", "urn:x")}
        Sample(
            [Page("c1.xhtml", "<p>x</p>")], nav=[("One", "c1.xhtml")], extra=extra
        ).write(self.book)
        code, _out, err = self.review()
        self.assertEqual(code, 1)
        self.assertEqual(len(err.strip().splitlines()), 1)


class TestInstall(ReviewCase):
    def setUp(self):
        super().setUp()
        self.review()

    def refused(self, words: str, **kwargs):
        code, _out, err = self.install(**kwargs)
        self.assertEqual(code, 1, err)
        self.assertIn(words, err)
        self.assertEqual(self.book.read_bytes(), self.original)
        self.assertFalse(self.backup.exists())

    def test_only_the_typed_word_installs(self):
        for keys in ((), ("",), ("y",), ("install",)):
            with self.subTest(keys):
                code, out, _err = self.install(keys=keys)
                self.assertEqual(code, 0)
                self.assertIn("Nothing was changed", out)
                self.assertEqual(self.book.read_bytes(), self.original)
                self.assertFalse(self.backup.exists())

    def test_a_changed_plan(self):
        plan = self.work / "plan.json"
        data = json.loads(plan.read_text())
        data["flags"]["fix_ids"] = True
        data["consent"]["fix_ids"] = "Mallory"
        plan.write_text(json.dumps(data))
        self.refused("the plan changed")

    def test_a_changed_copy(self):
        (self.work / "candidate.epub").write_bytes(b"other")
        self.refused("not the one that was reviewed")

    def test_an_edited_session(self):
        path = self.work / "review.json"
        good = json.loads(path.read_text())
        for change, words in (
            ({"candidate_sha256": "0" * 64}, "not the one that was reviewed"),
            ({"ready": False, "reason": "no"}, "did not pass"),
            ({"contract_version": 9}, "another version"),
            ({"kind": "x"}, "another version"),
            ({"source": None}, "no review"),
        ):
            with self.subTest(change):
                path.write_text(json.dumps(good | change))
                self.refused(words)

    def test_the_gate_runs_again(self):
        self.refused("does not pass now", FAKE_EXTRA="5")

    def test_a_backup_inside_the_library(self):
        (self.root / "metadata.db").touch()
        self.refused("outside the Calibre library")


class TestLibrary(ReviewCase):
    def test_a_book_chosen_by_its_calibre_id(self):
        from tests.test_library import make_library

        library = make_library(self.root / "library")
        book = library / "Author" / "Title (1)" / "Title - Author.epub"
        book.write_bytes(self.original)
        catalog = (library / "metadata.db").read_bytes()
        inside = ["--work", library / "w", "--reviewer", "Ann"]
        code, _out, err = self.run_cli(library, "--id", "1", *inside)
        self.assertEqual(code, 2)
        self.assertIn("outside the Calibre library", err)
        code, _out, err = self.review("--id", "7", book=library)
        self.assertEqual(code, 2)
        self.assertIn("book 7", err)
        code, out, err = self.review("--id", "1", book=library)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(book.read_bytes(), self.original)
        argv = [library, "--id", "1", "--work", self.work, "--install"]
        code, out, err = self.run_cli(*argv, "--backup", self.backup, keys=("INSTALL",))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(book.read_bytes(), (self.work / "candidate.epub").read_bytes())
        self.assertEqual((library / "metadata.db").read_bytes(), catalog)


class TestPlans(ReviewCase):
    def plan(self, *argv) -> Path:
        path = self.root / "draft.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["plan", *map(str, argv), "--json", str(path)])
        self.assertEqual(code, 0)
        return path

    def test_only_accepted_cuts_are_made(self):
        book = monolith(self.root / "m.epub")
        draft = self.plan("draft", book, "--doc", "OEBPS/book.xhtml")
        count = len(json.loads(draft.read_text())["splits"][0]["boundaries"])
        keys = ("", "a 1", "a 2", "r 3", "c")
        code, out, err = self.review("--plan", draft, book=book, keys=keys)
        self.assertEqual(code, 0, out + err)
        plan = json.loads((self.work / "plan.json").read_text())
        cuts = plan["splits"][0]["boundaries"]
        self.assertEqual([cut["approver"] for cut in cuts], ["Ann", "Ann"])
        self.assertEqual(len(self.session()["decisions"]), count)
        self.assertEqual(self.install(book=book)[0], 0)
        with zipfile.ZipFile(book) as z:
            self.assertEqual(sum("book" in name for name in z.namelist()), 3)

    def test_a_structure_plan_needs_every_change(self):
        book = monolith(self.root / "m.epub")
        draft = self.plan("structure", book)
        data = json.loads(draft.read_text())
        first, second = data["contents"]["entries"][:2]
        first |= {"label": "Start", "change": "edit"}
        second |= {"label": "Next", "change": "edit"}
        draft.write_text(json.dumps(data))
        code, _out, err = self.review("--plan", draft, book=book, keys=("", "a 1", "c"))
        self.assertEqual(code, 1)
        self.assertIn("1 change(s) were not accepted", err)
        self.assertFalse(self.work.exists())
        code, out, err = self.review("--plan", draft, book=book)
        # A renamed entry reads as a lost one, so the copy is on hold.
        self.assertEqual(code, 1, out + err)
        self.assertIn("lost content", out)

    def test_plans_that_cannot_be_reviewed(self):
        path = self.root / "p.json"
        digest = _review.file_sha256(self.book)
        for data, words in (
            (
                {"plan_version": 1, "source_sha256": "0", "splits": []},
                "another version",
            ),
            ({"plan_version": 1, "source_sha256": digest, "splits": 1}, "no rows"),
        ):
            with self.subTest(words):
                path.write_text(json.dumps(data))
                code, _out, err = self.review("--plan", path)
                self.assertEqual(code, 1)
                self.assertIn(words, err)


class TestRealTerminal(ReviewCase):
    """The installed program in a small pseudo-terminal."""

    def drive(self, rows: int, columns: int) -> str:
        import fcntl
        import pty
        import select
        import struct
        import subprocess
        import termios
        import time

        ours, theirs = pty.openpty()
        size = struct.pack("HHHH", rows, columns, 0, 0)
        fcntl.ioctl(theirs, termios.TIOCSWINSZ, size)
        argv = [sys.executable, "-m", "bindery", "review", str(self.book)]
        argv += ["--work", str(self.work), "--reviewer", "Ann"]
        source = str(Path(cli.__file__).parent.parent)
        process = subprocess.Popen(
            argv,
            stdin=theirs,
            stdout=theirs,
            stderr=theirs,
            env=os.environ | self.environment | {"TERM": "xterm", "PYTHONPATH": source},
            start_new_session=True,
        )
        os.close(theirs)
        seen, waiting = "", [("Press Enter", b"\r"), ("[ ] --add-img-alt", b"v\tac")]
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                if not select.select([ours], [], [], 1)[0]:
                    continue
                try:
                    data = os.read(ours, 65536)
                except OSError:
                    break
                if not data:
                    break
                seen += data.decode("utf-8", "replace")
                if waiting and waiting[0][0] in seen:
                    os.write(ours, waiting.pop(0)[1])
            self.assertEqual(process.wait(10), 0, seen[-2000:])
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(ours)
        return seen

    @unittest.skipIf(sys.platform == "win32", "needs a pseudo-terminal")
    def test_a_narrow_terminal(self):
        seen = self.drive(rows=8, columns=34)
        self.assertNotIn("\x1b[31malt", seen)
        self.assertTrue(self.session()["ready"])
        self.assertEqual(self.book.read_bytes(), self.original)


@unittest.skipUnless(validate.epubcheck_available(), "no epubcheck")
class TestRealValidator(ReviewCase):
    def test_measure_reads_the_codes(self):
        page = Page("c1.xhtml", '<h1 id="ch1">One</h1><p>x <img src="i.png"/></p>')
        sample = Sample(
            [page],
            version="2.0",
            nav=None,
            ncx=chapter_entries(1),
            items='<item id="i" href="i.png" media-type="image/png"/>',
            extra={"OEBPS/i.png": PNG},
        )
        measured = _review.measure(sample.write(self.book), "epubcheck")
        self.assertGreater(measured.counts.errors, 0)
        self.assertIn("RSC-005", {m["ID"] for m in measured.record["messages"]})


if __name__ == "__main__":
    unittest.main()
