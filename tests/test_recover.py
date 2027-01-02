"""`bindery recover` (#318): only files that match a recorded checksum are kept,
the rest is named, and the damaged book is never changed."""

import contextlib
import hashlib
import io
import json
import stat
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

from bindery import _recover, cli
from bindery._recover import RecoverRefused, recover_book
from tests.corpus import CORPUS, clean_epub3, encryption


def digests(path: Path) -> dict[str, str]:
    with zipfile.ZipFile(path) as z:
        return {n: hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist()}


class Pipe(io.RawIOBase):
    """A file that cannot seek, so zipfile writes each length after the data."""

    def __init__(self):
        self.data = bytearray()

    def writable(self):
        return True

    def write(self, data):
        self.data += data
        return len(data)


class RecoverCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.good = clean_epub3(self.root / "good.epub")
        self.original = digests(self.good)
        self.raw = self.good.read_bytes()
        self.book, self.new = self.root / "damaged.epub", self.root / "new.epub"

    def recover(self, data: bytes) -> dict:
        self.book.write_bytes(data)
        self.new.unlink(missing_ok=True)
        result = recover_book(self.book, self.new)
        self.assertEqual(self.book.read_bytes(), data)
        self.assertEqual(result["written"], self.new.exists())
        return result

    def status(self, result: dict, name: str) -> str:
        return next(r["status"] for r in result["files"] if r["name"] == name)

    def without_list(self, raw: bytes | None = None) -> bytes:
        raw = raw or self.raw
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            return raw[: z.start_dir]

    def archive(self, files: list[tuple[str | zipfile.ZipInfo, str | bytes]]) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in files:
                with warnings.catch_warnings(action="ignore"):
                    z.writestr(name, data)
        return out.getvalue()

    def files(self) -> list[tuple[str, bytes]]:
        with zipfile.ZipFile(self.good) as z:
            return [(name, z.read(name)) for name in z.namelist()]


class TestRecovery(RecoverCase):
    def test_an_undamaged_book_is_left_alone(self):
        for name, build in CORPUS.items():
            if name == "malformed-zip":
                continue
            with self.subTest(name):
                result = self.recover(build(self.root / "s.epub").read_bytes())
                self.assertEqual(result["status"], "undamaged")
                self.assertFalse(result["written"])

    def test_a_book_without_its_list_comes_back_whole(self):
        result = self.recover(self.without_list())
        self.assertEqual((result["status"], result["missing"]), ("recovered", []))
        self.assertFalse(result["list_readable"])
        self.assertEqual(digests(self.new), self.original)
        with zipfile.ZipFile(self.new) as z:
            first = z.infolist()[0]
        self.assertEqual((first.filename, first.compress_type), ("mimetype", 0))

    def test_lengths_written_after_the_data(self):
        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            with self.subTest(method):
                pipe = Pipe()
                with zipfile.ZipFile(pipe, "w", method) as z:
                    for name, data in self.files():
                        z.writestr(name, data)
                result = self.recover(self.without_list(bytes(pipe.data)))
                self.assertEqual(result["status"], "recovered")
                self.assertEqual(digests(self.new), self.original)

    def test_a_cut_book_keeps_what_came_before(self):
        with zipfile.ZipFile(self.good) as z:
            last = z.getinfo("OEBPS/c3.xhtml")
        result = self.recover(self.raw[: last.header_offset + 60])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["reading_order"], {"documents": 3, "recovered": 2})
        self.assertEqual(
            result["missing"], [{"path": "OEBPS/c3.xhtml", "in_reading_order": True}]
        )
        self.assertEqual(self.status(result, "OEBPS/c3.xhtml"), "unreadable")
        self.assertNotIn("OEBPS/c3.xhtml", digests(self.new))

    def test_damage_anywhere_never_gives_wrong_contents(self):
        def check(data: bytes) -> None:
            try:
                result = self.recover(data)
            except RecoverRefused:
                return
            if not result["written"]:
                return
            rebuilt = {r["name"] for r in result["files"] if r["status"] == "rebuilt"}
            for name, digest in digests(self.new).items():
                if name not in rebuilt:
                    self.assertEqual(self.original.get(name), digest)

        for at in range(1, len(self.raw), 61):
            with self.subTest(cut=at):
                check(self.raw[:at])
            with self.subTest(flipped=at):
                flipped = bytearray(self.raw)
                flipped[at] ^= 0x55
                check(bytes(flipped))
            with self.subTest(hole=at):
                check(self.raw[:at] + self.raw[at + 90 :])

    def test_a_damaged_chapter_is_named(self):
        sample = CORPUS["malformed-zip"](self.root / "m.epub")
        result = self.recover(sample.read_bytes())
        self.assertTrue(result["list_readable"])
        self.assertEqual(self.status(result, "OEBPS/c2.xhtml"), "unreadable")
        self.assertEqual(result["status"], "partial")

    def test_a_name_that_is_damaged_in_one_place(self):
        at = self.raw.rindex(b"OEBPS/c2.xhtml")
        data = self.raw[:at] + b"OEBPS/cX" + self.raw[at + 8 :]
        result = self.recover(data)
        self.assertEqual(self.status(result, "OEBPS/cX.xhtml"), "unreadable")
        self.assertEqual(self.status(result, "OEBPS/c2.xhtml"), "unlisted")
        self.assertEqual(result["status"], "partial")


class TestChoices(RecoverCase):
    def test_two_versions_of_a_file(self):
        files = [*self.files(), ("OEBPS/c2.xhtml", b"<html/>")]
        result = self.recover(self.without_list(self.archive(files)))
        self.assertEqual(self.status(result, "OEBPS/c2.xhtml"), "ambiguous")
        self.assertEqual(result["status"], "partial")
        same = [*self.files(), self.files()[-1]]
        result = self.recover(self.without_list(self.archive(same)))
        self.assertEqual(result["status"], "recovered")
        self.assertEqual(digests(self.new), self.original)

    def test_a_file_that_the_list_does_not_have(self):
        # An old version in front of the archive, and one damaged chapter.
        old = self.without_list(self.archive([("old.xhtml", b"<p>old</p>" * 9)]))
        sample = CORPUS["malformed-zip"](self.root / "m.epub").read_bytes()
        result = self.recover(old + sample)
        self.assertEqual(self.status(result, "old.xhtml"), "unlisted")
        self.assertNotIn("old.xhtml", digests(self.new))

    def test_a_book_inside_a_book_stays_closed(self):
        inner = zipfile.ZipInfo("OEBPS/inner.bin")
        data = self.archive([*self.files(), (inner, self.raw)])
        result = self.recover(self.without_list(data))
        self.assertEqual(result["status"], "recovered")
        self.assertEqual(digests(self.new).keys(), {*self.original, "OEBPS/inner.bin"})

    def test_unsafe_names_and_links_are_never_written(self):
        link = zipfile.ZipInfo("OEBPS/link.xhtml")
        link.create_system, link.external_attr = 3, (stat.S_IFLNK | 0o777) << 16
        bad = ["../up.txt", "/root.txt", "C:/x.txt", "a/../../b", "a\\b", "a\x1b[1m"]
        extra = [*((name, b"x") for name in bad), (link, b"/etc/passwd")]
        data = self.archive([*self.files(), *extra])
        # Keep the list's rows but not its end, so that it has to be searched.
        result = self.recover(data[: data.rindex(b"PK\x05\x06")])
        for name in [*bad, "OEBPS/link.xhtml"]:
            with self.subTest(name):
                self.assertEqual(self.status(result, name), "unsafe")
        self.assertEqual(digests(self.new), self.original)

    def test_the_two_fixed_files_are_written_again(self):
        for lost in ("mimetype", "META-INF/container.xml"):
            with self.subTest(lost):
                files = [f for f in self.files() if f[0] != lost]
                result = self.recover(self.without_list(self.archive(files)))
                self.assertEqual(self.status(result, lost), "rebuilt")
                self.assertEqual(result["status"], "recovered")
                self.assertEqual(
                    recover_book(self.new)["status"], "undamaged", "reads cleanly"
                )

    def test_no_package_document_means_no_book(self):
        files = [f for f in self.files() if not f[0].endswith(".opf")]
        result = self.recover(self.without_list(self.archive(files)))
        self.assertEqual(result["status"], "unrecoverable")
        self.assertEqual(self.status(result, "OEBPS/c1.xhtml"), "recovered")
        package = dict(self.files())["OEBPS/content.opf"]
        two = [f for f in self.files() if f[0] != "META-INF/container.xml"]
        two.append(("OEBPS/other.opf", package))
        result = self.recover(self.without_list(self.archive(two)))
        self.assertEqual(result["status"], "unrecoverable")

    def test_an_empty_header_is_not_an_empty_file(self):
        entry = zipfile.ZipInfo("OEBPS/c9.xhtml")
        entry.CRC = entry.file_size = entry.compress_size = 0
        header = entry.FileHeader()
        at = self.raw.index(b"PK\x01\x02")
        data = self.raw[:at] + header + b"lost words"
        result = self.recover(data)
        self.assertEqual(self.status(result, "OEBPS/c9.xhtml"), "unreadable")


class TestRefusals(RecoverCase):
    def refused(self, data: bytes, error=_recover.ProtectedBook) -> str:
        self.book.write_bytes(data)
        with self.assertRaises(error) as caught:
            recover_book(self.book, self.new)
        self.assertFalse(self.new.exists())
        self.assertEqual(list(self.root.glob(".bindery-*")), [])
        return str(caught.exception)

    def test_protected_books(self):
        secret = ("META-INF/encryption.xml", encryption("OEBPS/c1.xhtml", "urn:x"))
        data = self.archive([*self.files(), secret])
        self.assertIn("declared encrypted", self.refused(self.without_list(data)))
        damaged = bytearray(data)
        damaged[data.index(b"PK\x01\x02") - 20] ^= 0xFF
        self.assertIn("what it protects is unknown", self.refused(bytes(damaged)))
        flagged = bytearray(self.raw)
        flagged[self.raw.index(b"PK\x01\x02") + 8] |= 1
        self.assertIn("encrypted", self.refused(bytes(flagged)))

    def test_files_that_are_not_archives(self):
        for data in (b"", b"%PDF-1.7 not a book", b"PK\x03\x04"):
            with self.subTest(data):
                self.refused(data, RecoverRefused)

    def test_size_limits(self):
        big = ("OEBPS/big.xhtml", b"0" * 200_000)
        data = self.without_list(self.archive([*self.files(), big]))
        with mock.patch.object(_recover, "entry_limit", return_value=100_000):
            result = self.recover(data)
        row = next(r for r in result["files"] if r["name"] == big[0])
        self.assertEqual(row["status"], "unreadable")
        self.assertIn("unpacks to more than", row["reason"])
        self.new.unlink()
        with mock.patch.object(_recover, "MAX_ARCHIVE_BYTES", 10_000):
            self.refused(data, _recover.ArchiveTooLarge)


class TestCommand(RecoverCase):
    def run_cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["recover", *map(str, argv)])
        return code, out.getvalue(), err.getvalue()

    def test_report_then_write(self):
        self.book.write_bytes(self.without_list())
        code, out, _err = self.run_cli(self.book)
        self.assertEqual(code, 0)
        self.assertIn("Nothing was written", out)
        report = self.root / "r.json"
        code, out, _err = self.run_cli(
            self.book, "--output", self.new, "--json", report
        )
        self.assertEqual(code, 0)
        self.assertIn("written:", out)
        record = json.loads(report.read_text())
        digest = hashlib.sha256(self.new.read_bytes()).hexdigest()
        self.assertEqual(record["candidate"]["sha256"], digest)
        before = self.new.read_bytes()
        code, _out, err = self.run_cli(self.book, "--output", self.new)
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)
        self.assertEqual(self.new.read_bytes(), before)

    def test_exit_codes(self):
        sample = CORPUS["malformed-zip"](self.root / "m.epub")
        code, out, _err = self.run_cli(sample)
        self.assertEqual(code, 3)
        self.assertIn("unreadable: OEBPS/c2.xhtml", out)
        self.assertEqual(self.run_cli(self.good)[0], 0)
        self.assertEqual(self.run_cli(self.root / "gone")[0], 2)
        self.book.write_bytes(b"no")
        code, _out, err = self.run_cli(self.book)
        self.assertEqual(code, 1)
        self.assertEqual(len(err.splitlines()), 1)

    def test_a_failed_write_leaves_nothing(self):
        self.book.write_bytes(self.without_list())
        with mock.patch.object(_recover.os, "link", side_effect=OSError("no links")):
            self.assertEqual(self.run_cli(self.book, "--output", self.new)[0], 0)
            self.assertEqual(digests(self.new), self.original)
            self.new.unlink()
            full = mock.patch.object(Path, "read_bytes", side_effect=OSError("full"))
            with full:
                code, _out, err = self.run_cli(self.book, "--output", self.new)
        self.assertEqual(code, 1)
        self.assertIn("full", err)
        self.assertFalse(self.new.exists())
        code, _out, err = self.run_cli(
            self.book, "--output", self.root / "no" / "n.epub"
        )
        self.assertEqual(code, 2)
        self.assertEqual(len(err.splitlines()), 1)

    def test_names_are_printed_safely(self):
        data = self.archive([*self.files(), ("a\x1b[31m.txt", b"x")])
        self.book.write_bytes(data[: data.rindex(b"PK\x05\x06")])
        self.assertNotIn("\x1b", self.run_cli(self.book)[1])


if __name__ == "__main__":
    unittest.main()
