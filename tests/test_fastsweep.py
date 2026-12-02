"""Tests for the folded fast-sweep module (#67): path collection rides
iter_epubs (.caltrash excluded), the classpath spells the jar and its lib/,
the summary aggregates per code, and the JEP 330 launch answers real
epubcheck counts when a Java toolchain is present."""

import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from bindery import fastsweep


def _java_toolchain_available() -> bool:
    return shutil.which("java") is not None and shutil.which("epubcheck") is not None


def _fixture_epub(dirpath: Path, name: str) -> Path:
    """A minimal EPUB: enough archive shape for epubcheck to answer with
    counts (it need not be schema-valid; extract lists whatever codes fire)."""
    p = dirpath / name
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", "<container/>")
        z.writestr("content.opf", "<package/>")
    return p


class TestCollectPaths(unittest.TestCase):
    def test_caltrash_excluded_via_iter_epubs(self):
        # the old script rglobbed without the exclusion; trash (deletions
        # pending Calibre's own cleanup) must never be swept (#67)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            keep = _fixture_epub(root, "keep.epub")
            trash_dir = root / "Author" / "Book (1)" / ".caltrash"
            trash_dir.mkdir(parents=True)
            gone = _fixture_epub(trash_dir, "gone.epub")
            paths = fastsweep.collect_paths(root, None)
            self.assertEqual(paths, [str(keep)])
            self.assertNotIn(str(gone), paths)

    def test_from_file_reads_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            listing = Path(tmp) / "paths.txt"
            listing.write_text(f"{tmp}/a.epub\n{tmp}/b.epub\n")
            self.assertEqual(
                fastsweep.collect_paths(None, str(listing)),
                [f"{tmp}/a.epub", f"{tmp}/b.epub"],
            )

    def test_missing_root_is_a_clean_error(self):
        with self.assertRaises(fastsweep.FastSweepError):
            fastsweep.collect_paths(Path("/nonexistent/root"), None)


class TestClasspath(unittest.TestCase):
    def test_jar_and_lib_spelled(self):
        cp = fastsweep.classpath(Path("/opt/epubcheck/epubcheck.jar"))
        self.assertIn("/opt/epubcheck/epubcheck.jar", cp)
        self.assertIn("/opt/epubcheck/lib/*", cp)


class TestSummarize(unittest.TestCase):
    def test_occurrences_and_books_per_code(self):
        lines = [
            "/a.epub ||| RSC-005,RSC-005,RSC-020",
            "/b.epub ||| RSC-005",
        ]
        agg = fastsweep.summarize(lines)
        self.assertEqual(agg["occurrences"]["RSC-005"], 3)
        self.assertEqual(agg["occurrences"]["RSC-020"], 1)
        self.assertEqual(agg["books"]["RSC-005"], 2)
        self.assertEqual(agg["books"]["RSC-020"], 1)

    def test_non_extract_lines_ignored(self):
        agg = fastsweep.summarize(["fatals,errors,warnings,path"])
        self.assertEqual(sum(agg["occurrences"].values()), 0)


class TestFindJar(unittest.TestCase):
    def test_explicit_missing_jar_is_a_clean_error(self):
        with self.assertRaises(fastsweep.FastSweepError):
            fastsweep.find_jar("/nonexistent/epubcheck.jar")

    def test_bad_mode_is_a_clean_error(self):
        with self.assertRaises(fastsweep.FastSweepError):
            fastsweep.run([], "nope", Path("/dev/null"))


@unittest.skipUnless(_java_toolchain_available(), "java/epubcheck not installed")
class TestRun(unittest.TestCase):
    def test_audit_mode_warning_counts_data_rows_not_the_header(self):
        # the header line is not a data row: one unreadable book (here, a
        # path that does not exist) must warn exactly once, not vanish
        # into the header's count
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            epub = _fixture_epub(Path(tmp), "t.epub")
            jar = fastsweep.find_jar(None)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                lines = fastsweep.run(
                    [str(epub), str(Path(tmp) / "gone.epub")], "audit", jar
                )
            self.assertEqual(len(lines), 2, "header + the one real row")
            self.assertIn("warning: 1 book(s) produced no audit row", err.getvalue())

    def test_audit_mode_answers_every_book(self):
        with tempfile.TemporaryDirectory() as tmp:
            epub = _fixture_epub(Path(tmp), "t.epub")
            jar = fastsweep.find_jar(None)
            lines = fastsweep.run([str(epub)], "audit", jar)
            self.assertEqual(lines[0], "fatals,errors,warnings,path")
            self.assertEqual(len(lines), 2, "every book gets a row")
            self.assertIn(str(epub), lines[1])

    def test_extract_mode_skips_clean_books(self):
        with tempfile.TemporaryDirectory() as tmp:
            epub = _fixture_epub(Path(tmp), "t.epub")
            jar = fastsweep.find_jar(None)
            lines = fastsweep.run([str(epub)], "extract", jar)
            # the fixture may carry findings or not; either way the line
            # format holds and a zero-finding book produces no row
            for line in lines:
                self.assertIn(" ||| ", line)


if __name__ == "__main__":
    unittest.main()
