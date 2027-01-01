"""The v0.43.0 stdlib XML hardening: untrusted metadata files are parsed
through safe_xml_parse, which refuses DOCTYPE/ENTITY declarations (the
stdlib equivalent of defusedxml's entity protection). A refused metadata
file returns the shell book -- the archive is the book's whole story --
instead of hanging or crashing. Books over the unpacked size limits are
refused before anything in them is unpacked (#384)."""

import io
import struct
import tempfile
import tracemalloc
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import _archive, cli
from bindery._archive import ArchiveTooLarge, EpubArchive, safe_xml_parse
from bindery._splitengine import split_book
from bindery._verify import VerifyRefused, compare_books
from bindery.audit import load_book
from bindery.epub import RepairFlags, ncx_uid_mismatch, repair_epub, spine_resolution
from tests.helpers import build_epub

BOMB_CONTAINER = (
    '<?xml version="1.0"?>\n<!DOCTYPE container [<!ENTITY a "'
    + "A" * 100000
    + '"]>\n<container/>'
)


def _write_epub(path: Path, container: bytes, opf: bytes | None = None):
    import zipfile

    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", container)
        if opf is not None:
            z.writestr("content.opf", opf)


class SafeXmlParseTests(unittest.TestCase):
    def test_doctype_is_refused(self):
        self.assertIsNone(safe_xml_parse(BOMB_CONTAINER.encode()))

    def test_entity_inline_is_refused(self):
        self.assertIsNone(safe_xml_parse(b"<x>&entity;</x>"))

    def test_clean_xml_parses(self):
        root = safe_xml_parse(b"<container><rootfile/></container>")
        self.assertIsNotNone(root)

    def test_none_blob_passes_through_as_none(self):
        self.assertIsNone(safe_xml_parse(None))


class EntityBombContainerTests(unittest.TestCase):
    def test_entity_bomb_container_returns_shell_book(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bomb.epub"
            _write_epub(p, BOMB_CONTAINER.encode())
            book = load_book(p)  # must not hang, must not raise
            self.assertEqual(book.spine, [])
            self.assertEqual(book.corrupt, [])


OPF = (
    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
    '<item id="c" href="c.xhtml" media-type="application/xhtml+xml"/>'
    '</manifest><spine><itemref idref="c"/></spine></package>'
)
# A stray BOM is something the default repair fixes.
DOC = "\ufeff<html><body><p>Some prose.</p></body></html>"


class UnpackedSizeLimitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def _book(self, extra=None, name="b.epub"):
        return build_epub(self.root / name, OPF, {"c.xhtml": DOC, **(extra or {})})

    def _limit(self, **limits):
        for name, value in limits.items():
            patcher = mock.patch.object(_archive, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _refusals(self, book):
        out = self.root / "out.epub"
        yield "repair", lambda: repair_epub(book, out)
        yield (
            "transcode",
            lambda: repair_epub(book, out, RepairFlags(transcode_xml_utf8=True)),
        )
        yield "split", lambda: split_book(book, {"splits": []}, docs=[], output=out)

    def test_the_limits_are_the_documented_ones(self):
        mib = 1024 * 1024
        self.assertEqual(_archive.MAX_ARCHIVE_BYTES, 1024 * mib)
        for name, limit in (
            ("OPS/c.xhtml", 32),
            ("OPS/noextension", 32),
            ("OPS/image.svg", 32),
            ("OPS/Cover.JPG", 128),
            ("OPS/font.otf", 128),
            ("OPS/clip.mp4", 128),
        ):
            self.assertEqual(_archive.entry_limit(name), limit * mib, name)

    def test_many_small_entries_over_the_total_are_refused_unread(self):
        pages = {f"p{i}.jpg": b"\0" * 16_384 for i in range(5)}
        book = self._book(pages)
        self._limit(MAX_ARCHIVE_BYTES=64 * 1024)
        attempts = [
            *self._refusals(book),
            ("load", lambda: load_book(book)),
            ("verify", lambda: compare_books(book, book)),
        ]
        opened = mock.patch.object(
            zipfile.ZipFile, "open", side_effect=AssertionError("an entry was read")
        )
        for name, attempt in attempts:
            with self.subTest(name), opened:
                with self.assertRaises((ArchiveTooLarge, VerifyRefused)) as caught:
                    attempt()
                self.assertIn("the book unpacks to", str(caught.exception))
        self.assertEqual([p.name for p in self.root.iterdir()], ["b.epub"])
        # The cheap probes treat it like any book they cannot read.
        self.assertIsNone(spine_resolution(book))
        self.assertFalse(ncx_uid_mismatch(book))

    def test_one_entry_is_held_to_the_limit_for_its_kind(self):
        self._limit(MAX_TEXT_BYTES=4096, MAX_BINARY_BYTES=8192)
        fits = self._book({"a.jpg": b"\0" * 6000})
        self.assertTrue(repair_epub(fits, self.root / "fixed.epub"))
        self.assertEqual(load_book(fits).corrupt, [])
        for entry, size in (("a.css", 6000), ("a.jpg", 9000)):
            book = self._book({entry: b"\0" * size}, name=f"{entry}.epub")
            for name, attempt in self._refusals(book):
                with self.subTest(name, entry=entry):
                    with self.assertRaises(ArchiveTooLarge) as caught:
                        attempt()
                    self.assertIn(repr(entry), str(caught.exception))
            # An audit still describes the rest of the book.
            self.assertEqual(load_book(book).corrupt, [entry])

    def test_an_entry_that_understates_its_size_is_not_inflated_whole(self):
        book = self.root / "lie.epub"
        real = 32 * 1024 * 1024
        with zipfile.ZipFile(book, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("c.xhtml", b"\0" * real)
        # Both the local header and the central directory say 100 bytes.
        data = book.read_bytes()
        self.assertEqual(data.count(struct.pack("<L", real)), 2)
        book.write_bytes(data.replace(struct.pack("<L", real), struct.pack("<L", 100)))
        for cache in (0, _archive.TEXT_CACHE_BYTES):
            with self.subTest(cache=cache), EpubArchive(book, cache_bytes=cache) as z:
                tracemalloc.start()
                try:
                    with self.assertRaises(zipfile.BadZipFile):
                        z.read("c.xhtml")
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 2 * 1024 * 1024)

    def test_the_command_line_names_the_limit_and_keeps_sweeping(self):
        self._book({"big.css": b"\0" * 6000})
        self._book(name="small.epub")
        self._limit(MAX_TEXT_BYTES=4096)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["repair", str(self.root / "b.epub"), "--no-validate"])
        self.assertEqual(code, 1)
        self.assertIn(
            "'big.css' unpacks to 1 MiB, over the 1 MiB limit", err.getvalue()
        )
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["library", str(self.root), "--no-validate"])
        self.assertEqual(code, 2)
        self.assertIn("unreadable (too_large)", out.getvalue())
        self.assertRegex(out.getvalue(), r"unreadable:\s+1\b")


if __name__ == "__main__":
    unittest.main()
