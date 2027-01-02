"""The whole review workflow on scratch books (#318): recover, inspect, plan,
review, build, verify, then cancel, install, and restore. Each step is the real
command, and each is tied to the one before it by digest."""

import contextlib
import io
import json
import shutil
import unittest

from bindery import cli
from bindery._archive import file_sha256
from tests.corpus import CORPUS, monolith
from tests.test_review import ReviewCase


class TestWorkflow(ReviewCase):
    def command(self, *argv, code: int = 0) -> str:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            found = cli.main([*map(str, argv)])
        self.assertEqual(found, code, out.getvalue() + err.getvalue())
        return out.getvalue() + err.getvalue()

    def read(self, name: str) -> dict:
        return json.loads((self.root / name).read_text())

    def test_from_a_damaged_file_to_an_installed_book(self):
        whole = monolith(self.root / "whole.epub").read_bytes()
        damaged = self.root / "damaged.epub"
        damaged.write_bytes(whole[: whole.index(b"PK\x01\x02")])
        book = self.root / "recovered.epub"
        self.command("inspect", damaged, code=1)
        self.command(
            "recover", damaged, "--output", book, "--json", self.root / "recover.json"
        )
        source = file_sha256(book)
        self.assertEqual(self.read("recover.json")["candidate"]["sha256"], source)
        original = book.read_bytes()

        graph = json.loads(self.command("inspect", book, "--json"))
        self.assertEqual(graph["source"]["sha256"], source)
        plan = self.root / "draft.json"
        self.command("plan", "draft", book, "--doc", "OEBPS/book.xhtml", "--json", plan)
        self.assertEqual(self.read("draft.json")["source_sha256"], source)
        # A draft approves nothing, so it cannot be used as it is.
        unreviewed = ["--output", self.root / "no.epub"]
        self.command("split", "--plan", plan, book, *unreviewed, code=1)

        code, out, err = self.review("--plan", plan, book=book)
        self.assertEqual(code, 0, out + err)
        session = self.session()
        candidate = self.work / "candidate.epub"
        self.assertEqual(session["source"]["sha256"], source)
        self.assertEqual(session["candidate_sha256"], file_sha256(candidate))
        proof = self.root / "verify.json"
        self.command("verify", book, candidate, "--strict", "--json", proof)
        self.assertEqual(self.read("verify.json")["report"]["source"]["sha256"], source)
        self.assertEqual(book.read_bytes(), original)

        code, out, _err = self.install(book=book, keys=("no",))
        self.assertEqual((code, book.read_bytes()), (0, original))
        code, out, err = self.install(book=book)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(file_sha256(book), session["candidate_sha256"])
        (saved,) = [p for p in self.backup.rglob("*") if p.is_file()]
        shutil.copyfile(saved, book)
        self.assertEqual(book.read_bytes(), original)
        # The plan is for the original, so it works again after a restore.
        self.assertEqual(self.install(book=book)[0], 0)

    def test_a_good_book_is_left_alone(self):
        for name in ("clean-epub2", "clean-epub3", "rich-text-profiles"):
            with self.subTest(name):
                book = CORPUS[name](self.root / f"{name}.epub")
                before = book.read_bytes()
                new = self.root / "new.epub"
                self.command("recover", book, "--output", new)
                code, out, _err = self.review(book=book)
                self.assertEqual(code, 0)
                self.assertIn("nothing to decide", out)
                self.assertFalse(new.exists() or self.work.exists())
                self.assertEqual(book.read_bytes(), before)

    def test_unsupported_books_stop_with_a_reason(self):
        for name, words in (
            ("encryption-descriptor", "encrypted"),
            ("scripted-item", "script"),
            ("smil-overlays", "overlay"),
            ("multiple-rootfiles", "rootfiles"),
        ):
            with self.subTest(name):
                book = CORPUS[name](self.root / f"{name}.epub")
                before = book.read_bytes()
                plan = self.root / "plan.json"
                said = self.command("plan", "structure", book, "--json", plan, code=1)
                self.assertIn(words, said)
                self.assertEqual(book.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
