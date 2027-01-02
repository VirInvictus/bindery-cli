"""The conformance corpus (#318): what the review commands say about each
shape in `tests/corpus.py`, and that none of them crashes on one."""

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from bindery import cli
from bindery._audit_book import load_book
from bindery._capabilities import FIXTURE_PLAN, classify_profile
from bindery._graph import build_graph
from bindery._verify import compare_books
from bindery.validate import run_epubcheck
from tests.corpus import CORPUS
from tests.helpers import epubcheck_usable

NAV = "OEBPS/nav.xhtml"

# name -> (profile, variants, a phrase from each hold)
PROFILES = {
    "clean-epub2": ("epub2", ["reflowable"], []),
    "ncx-only": ("epub2", ["reflowable"], []),
    "fixed-layout": ("epub3", ["fixed-layout"], []),
    "encryption-descriptor": (
        "epub3",
        ["reflowable"],
        ["protected: OEBPS/c2.xhtml is declared encrypted"],
    ),
    "smil-overlays": ("epub3", ["overlays"], ["media overlays declared"]),
    "scripted-item": ("epub3", ["scripted"], ["scripted content declared"]),
    "multiple-rootfiles": ("epub3", ["multi-rootfile"], ["multiple rootfiles (2)"]),
    "version-grammar-contradiction": (
        "epub2",
        ["reflowable"],
        ["declared EPUB 2 but a nav document is present"],
    ),
    "advisory-version-34": ("epub3", ["reflowable"], ["advisory profile"]),
}

# name -> (fatals, errors, the first code), for the samples that are not valid
FINDINGS = {
    "fallback-chain": (0, 1, "OPF-045"),
    "moved-headings": (0, 1, "RSC-012"),
    "missing-nav-content-present": (0, 1, "RSC-005"),
    "truly-missing-content": (0, 1, "RSC-001"),
    "duplicate-id": (0, 4, "OPF-043"),
    "malformed-zip": (1, 0, "PKG-008"),
    "version-grammar-contradiction": (0, 4, "HTM-004"),
    "advisory-version-34": (0, 1, "OPF-001"),
}


class CorpusCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def sample(self, name: str) -> Path:
        return CORPUS[name](self.root / f"{name}.epub")

    def graph(self, name: str) -> dict:
        return build_graph(load_book(self.sample(name)))


class TestCorpus(CorpusCase):
    def test_the_plan_and_the_builders_name_the_same_books(self):
        shipped = [row["name"] for row in FIXTURE_PLAN if row["status"] == "shipped"]
        self.assertEqual(shipped, list(CORPUS))
        for row in FIXTURE_PLAN:
            self.assertTrue(row["purpose"] and row["owner"])

    def test_profiles(self):
        for name in CORPUS:
            with self.subTest(name):
                profile = classify_profile(load_book(self.sample(name)))
                expected, variants, holds = PROFILES.get(
                    name, ("epub3", ["reflowable"], [])
                )
                self.assertEqual(profile["profile"], expected)
                self.assertEqual(profile["variants"], variants)
                self.assertEqual(len(profile["holds"]), len(holds), profile["holds"])
                for hold, phrase in zip(profile["holds"], holds, strict=True):
                    self.assertIn(phrase, hold)

    def test_every_review_command_reads_every_sample(self):
        for name in CORPUS:
            path = self.sample(name)
            before = path.read_bytes()
            for argv in (
                ["inspect", str(path)],
                ["inspect", str(path), "--json"],
                ["capabilities", str(path)],
                ["search", "ferry", str(path)],
                ["audit", "quality", str(path)],
                ["verify", str(path), str(path), "--strict"],
            ):
                with self.subTest(name=name, verb=argv[0]):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = cli.main(argv)
                    self.assertEqual((code, err.getvalue()), (0, ""))
                    self.assertTrue(out.getvalue())
            self.assertEqual(path.read_bytes(), before)

    def test_a_sample_compared_with_itself_is_identical(self):
        for name in CORPUS:
            with self.subTest(name):
                path = self.sample(name)
                self.assertEqual(compare_books(path, path)["verdict"], "identical")

    @unittest.skipUnless(epubcheck_usable(), "epubcheck is not installed")
    def test_validity(self):
        for name in CORPUS:
            with self.subTest(name):
                result = run_epubcheck(self.sample(name), evidence=True)
                code = (result.finding or {}).get("code")
                self.assertEqual(
                    (result.fatals, result.errors, code),
                    FINDINGS.get(name, (0, 0, None)),
                )


class TestShapes(CorpusCase):
    """The fact each damaged or unusual sample exists to show."""

    def test_an_unreadable_chapter_is_reported(self):
        graph = self.graph("malformed-zip")
        row = next(r for r in graph["documents"] if r["path"] == "OEBPS/c2.xhtml")
        self.assertFalse(row["readable"])
        self.assertEqual(
            graph["coverage"]["corrupt_entries"]["records"], ["OEBPS/c2.xhtml"]
        )
        self.assertEqual(graph["references"]["unresolved"], 0)

    def test_an_unlisted_chapter_is_an_orphan_and_a_missing_one_is_not(self):
        orphan = self.graph("missing-nav-content-present")
        self.assertEqual(orphan["orphans"]["records"], ["OEBPS/c2.xhtml"])
        self.assertIsNone(orphan["nav"]["path"])
        missing = self.graph("truly-missing-content")
        self.assertEqual(missing["orphans"]["records"], [NAV])
        self.assertEqual(missing["coverage"]["unresolved_itemrefs"], 1)
        self.assertEqual([r["resolved"] for r in missing["spine"]], [True, False, True])

    def test_contents_entries_that_lost_their_ids(self):
        rows = self.graph("moved-headings")["references"]["records"]
        states = [r["fragment_found"] for r in rows if r["kind"] == "nav"]
        self.assertEqual(states, [False, False, False])

    def test_notes_stay_off_the_main_reading_order(self):
        spine = self.graph("nonlinear-notes")["spine"]
        self.assertEqual([r["linear"] for r in spine], [True, True, False])

    def test_duplicate_ids_are_named(self):
        duplicates = self.graph("duplicate-id")["duplicates"]
        self.assertEqual(duplicates["manifest_ids"]["records"], ["p2"])
        self.assertEqual(
            duplicates["html_ids"]["records"],
            [{"doc": "OEBPS/c1.xhtml", "id": "ch1", "count": 2}],
        )

    def test_nested_contents_keep_their_depth(self):
        (part,) = self.graph("ncx-only")["ncx"]["toc"]
        self.assertEqual(part["label"], "Part One")
        self.assertEqual(
            [child["label"] for child in part["children"]], ["Chapter 2", "Chapter 3"]
        )


if __name__ == "__main__":
    unittest.main()
