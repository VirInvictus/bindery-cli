"""The bounded passage search (#313): locators, bounds, the
no-match vs did-not-look separation, and read-only discipline, over
synthetic fixtures."""

import tempfile
import unittest
from pathlib import Path

from bindery._audit_book import load_book
from bindery._passages import (
    CONTRACT_VERSION,
    MAX_HITS,
    search_passages,
)
from tests.helpers import build_epub

XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def _doc(body: str, title: str = "Chapter") -> str:
    return (
        f"<html {XHTML_NS}><head><title>{title}</title></head>"
        f"<body><h1>{title}</h1>{body}</body></html>"
    )


def _opf(manifest: str, spine: str) -> str:
    return (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        'version="3.0" unique-identifier="id"><metadata/><manifest>'
        f"{manifest}</manifest><spine>{spine}</spine></package>"
    )


def _two_chapter_book(path: Path) -> object:
    manifest = (
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
    )
    entries = {
        "c1.xhtml": _doc("<p>alpha one.</p><p>beta two.</p>", "Opening"),
        "c2.xhtml": _doc("<p>alpha three.</p><p>gamma four.</p>", "Continuation"),
    }
    return load_book(
        build_epub(
            path, _opf(manifest, '<itemref idref="c1"/><itemref idref="c2"/>'), entries
        )
    )


class TestLocators(unittest.TestCase):
    def test_hits_carry_member_offsets_context_and_heading(self):
        with tempfile.TemporaryDirectory() as td:
            book = _two_chapter_book(Path(td) / "a.epub")
            result = search_passages(book, "alpha")
        self.assertEqual(result["matches_total"], 2)
        first, second = result["hits"]
        self.assertEqual(first["member"], "c1.xhtml")
        self.assertEqual(first["spine_index"], 0)
        self.assertEqual(first["heading"], "Opening")
        self.assertEqual(second["member"], "c2.xhtml")
        self.assertEqual(second["heading"], "Continuation")
        # Offsets are codepoint indices into the visible text and the
        # context window starts where the envelope says it does.
        visible = book.visible_texts()
        text = visible[first["spine_index"]]
        self.assertEqual(text[first["offset"] : first["end"]], "alpha")
        lo = first["context_offset"]
        self.assertTrue(first["context"].startswith(text[lo]))
        self.assertIn("alpha", first["context"])

    def test_casefold_by_default_and_case_sensitive_flag(self):
        with tempfile.TemporaryDirectory() as td:
            book = _two_chapter_book(Path(td) / "a.epub")
            folded = search_passages(book, "ALPHA")
            strict = search_passages(book, "ALPHA", case_sensitive=True)
        self.assertEqual(folded["matches_total"], 2)
        self.assertEqual(strict["matches_total"], 0)
        self.assertTrue(strict["coverage"]["no_match"])

    def test_default_search_finds_capitalized_text(self):
        # Issue #365: only the query was folded, so any match containing an
        # uppercase letter was reported as "no match".
        with tempfile.TemporaryDirectory() as td:
            book = load_book(
                build_epub(
                    Path(td) / "a.epub",
                    _opf(
                        '<item id="c1" href="c1.xhtml" '
                        'media-type="application/xhtml+xml"/>',
                        '<itemref idref="c1"/>',
                    ),
                    {
                        "c1.xhtml": _doc(
                            "<p>Stra\u00dfe \u0130stanbul \ufb01n. Hello World (a.b).</p>"
                            "<h2>Second</h2><p>HELLO again.</p>",
                            "Chapter One",
                        )
                    },
                )
            )
            text = book.visible_texts()[0]
            for query, matches in (
                ("Chapter", ["Chapter", "Chapter"]),  # the title, then the heading
                ("chapter one", ["Chapter One", "Chapter One"]),
                ("hello", ["Hello", "HELLO"]),
                ("stra\u00dfe", ["Stra\u00dfe"]),
                ("(A.B)", ["(a.b)"]),
                ("a.b).x", []),
            ):
                with self.subTest(query=query):
                    result = search_passages(book, query)
                    hits = result["hits"]
                    self.assertEqual([h["match"] for h in hits], matches)
                    for h in hits:
                        self.assertEqual(text[h["offset"] : h["end"]], h["match"])
            # The heading is found by offset too, past length-changing characters.
            headings = [h["heading"] for h in search_passages(book, "hello")["hits"]]
            self.assertEqual(headings, ["Chapter One", "Second"])

    def test_regex_mode_and_compile_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            book = _two_chapter_book(Path(td) / "a.epub")
            result = search_passages(book, r"alpha (one|three)", regex=True)
            with self.assertRaises(ValueError):
                search_passages(book, "([unclosed", regex=True)
        self.assertEqual(result["matches_total"], 2)
        self.assertEqual(result["hits"][0]["match"], "alpha one")


class TestBoundsAndCoverage(unittest.TestCase):
    def test_hit_cap_stops_midbook_and_says_what_was_not_scanned(self):
        with tempfile.TemporaryDirectory() as td:
            body = "".join(f"<p>needle {i}.</p>" for i in range(30))
            manifest = (
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
            )
            entries = {
                "c1.xhtml": _doc(body, "Dense"),
                "c2.xhtml": _doc("<p>needle tail.</p>", "Tail"),
            }
            book = load_book(
                build_epub(
                    Path(td) / "a.epub",
                    _opf(manifest, '<itemref idref="c1"/><itemref idref="c2"/>'),
                    entries,
                )
            )
            result = search_passages(book, "needle", max_hits=10)
        self.assertEqual(result["matches_total"], 10)
        self.assertTrue(result["coverage"]["hit_cap_reached"])
        self.assertEqual(result["coverage"]["docs_not_scanned_hit_cap"], 1)
        self.assertFalse(result["coverage"]["no_match"])

    def test_no_match_is_not_the_same_as_did_not_look(self):
        with tempfile.TemporaryDirectory() as td:
            book = _two_chapter_book(Path(td) / "a.epub")
            result = search_passages(book, "absent-word", max_hits=1)
        self.assertEqual(result["matches_total"], 0)
        self.assertTrue(result["coverage"]["no_match"])
        self.assertFalse(result["coverage"]["hit_cap_reached"])
        self.assertEqual(result["coverage"]["docs_scanned"], 2)

    def test_bounds_and_strict_arguments(self):
        with tempfile.TemporaryDirectory() as td:
            book = _two_chapter_book(Path(td) / "a.epub")
            with self.assertRaises(ValueError):
                search_passages(book, "alpha", max_hits=0)
            with self.assertRaises(ValueError):
                search_passages(book, "alpha", max_hits=MAX_HITS + 1)
            with self.assertRaises(ValueError):
                search_passages(book, "alpha", context_chars=100000)
            for bound in ("max_hits", "context_chars"):
                with self.subTest(bound=bound), self.assertRaises(ValueError):
                    search_passages(book, "alpha", **{bound: True})
            with self.assertRaises(ValueError):
                search_passages(book, "")
            with self.assertRaises(ValueError):
                search_passages(book, "x" * 500)

    def test_contract_version_and_surface_named(self):
        with tempfile.TemporaryDirectory() as td:
            book = _two_chapter_book(Path(td) / "a.epub")
            result = search_passages(book, "alpha")
        self.assertEqual(result["coverage"]["contract_version"], CONTRACT_VERSION)
        self.assertEqual(result["coverage"]["surface"], "visible_text_per_spine_doc")


if __name__ == "__main__":
    unittest.main()
