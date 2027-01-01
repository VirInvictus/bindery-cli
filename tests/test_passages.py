"""The bounded passage search (#313): locators, bounds, the
no-match vs did-not-look separation, and read-only discipline, over
synthetic fixtures."""

import io
import re
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import _passages
from bindery._audit_book import load_book
from bindery._passages import (
    CONTRACT_VERSION,
    MAX_HITS,
    SearchHelperError,
    search_passages,
)
from bindery.cli import main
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


class TestRegexTimeLimit(unittest.TestCase):
    """Issue #380: Python's matcher backtracks, so a small pattern can run for
    hours on one paragraph. It runs in a helper that is stopped."""

    SLOW = "(a+)+b"

    def _book(self, path, bodies):
        names = [f"c{n}" for n in range(len(bodies))]
        manifest = "".join(
            f'<item id="{n}" href="{n}.xhtml" media-type="application/xhtml+xml"/>'
            for n in names
        )
        spine = "".join(f'<itemref idref="{n}"/>' for n in names)
        entries = {
            f"{n}.xhtml": _doc(f"<p>{body}</p>", "T")
            for n, body in zip(names, bodies, strict=True)
        }
        return load_book(build_epub(path, _opf(manifest, spine), entries))

    def test_a_runaway_pattern_keeps_its_hits_and_names_the_rest(self):
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(_passages, "REGEX_SECONDS", 1),
        ):
            book = self._book(
                Path(td) / "a.epub", ["xx aab", "a" * 60 + "c", "", "then aab"]
            )
            t0 = time.monotonic()
            result = search_passages(book, self.SLOW, regex=True)
            self.assertLess(time.monotonic() - t0, 15)
            nothing_yet = search_passages(
                self._book(Path(td) / "b.epub", ["a" * 60 + "c"]),
                self.SLOW,
                regex=True,
            )
        self.assertEqual([h["match"] for h in result["hits"]], ["aab"])
        coverage = result["coverage"]
        self.assertTrue(coverage["time_limit_reached"])
        self.assertEqual(
            coverage["not_scanned_time_limit"], ["c1.xhtml", "c2.xhtml", "c3.xhtml"]
        )
        self.assertEqual(coverage["docs_not_scanned_time_limit"], 3)
        self.assertEqual(coverage["docs_scanned"], 1)
        self.assertEqual(coverage["docs_not_scanned_hit_cap"], 0)
        # Nothing found so far is not the same answer as no match.
        self.assertEqual(nothing_yet["matches_total"], 0)
        self.assertFalse(nothing_yet["coverage"]["no_match"])

    def test_the_helper_matches_exactly_what_re_does(self):
        bodies = ["Chapter 1 \U0001f600 foo bar", "Chapter  22 FOO word", "words, bar"]
        with tempfile.TemporaryDirectory() as td:
            book = self._book(Path(td) / "a.epub", bodies)
        texts = book.visible_texts()
        for pattern in (
            r"Chapter\s+\d+",
            "foo|bar",
            r"\bword\b",
            r"(?<=\s)[^\W\d]+",
            r"\b",
            r"(o)\1",
            "\U0001f600",
        ):
            for case_sensitive in (False, True):
                flags = 0 if case_sensitive else re.IGNORECASE
                want = [
                    (i, m.start(), m.end(), m.group(0))
                    for i, text in enumerate(texts)
                    for m in re.finditer(pattern, text, flags)
                ]
                for cap in (1, 2, len(want) + 1, 500):
                    with self.subTest(pattern=pattern, cap=cap, cs=case_sensitive):
                        result = search_passages(
                            book,
                            pattern,
                            regex=True,
                            case_sensitive=case_sensitive,
                            max_hits=cap,
                        )
                        got = [
                            (h["spine_index"], h["offset"], h["end"], h["match"])
                            for h in result["hits"]
                        ]
                        self.assertEqual(got, want[:cap])
                        self.assertFalse(result["coverage"]["time_limit_reached"])
                        if len(want) > cap:
                            self.assertTrue(result["coverage"]["hit_cap_reached"])

    def test_a_helper_that_cannot_run_is_an_error_not_an_empty_answer(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.epub"
            book = self._book(path, ["one"])
            for executable in ("/nonexistent/python", "/bin/false"):
                err = io.StringIO()
                with (
                    self.subTest(executable=executable),
                    mock.patch.object(_passages.sys, "executable", executable),
                ):
                    with self.assertRaises(SearchHelperError):
                        search_passages(book, "o.e", regex=True)
                    with redirect_stderr(err):
                        rc = main(["search", "o.e", str(path), "--regex"])
                    self.assertEqual(rc, 1)
                    self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
            with mock.patch.object(_passages.sys, "executable", "/nonexistent/python"):
                self.assertEqual(search_passages(book, "one")["matches_total"], 1)

    def test_the_command_lists_what_it_did_not_search(self):
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(_passages, "REGEX_SECONDS", 1),
            redirect_stdout(io.StringIO()) as out,
        ):
            path = Path(td) / "a.epub"
            self._book(path, ["a" * 60 + "c", *["later"] * 12])
            rc = main(["search", self.SLOW, str(path), "--regex"])
        self.assertEqual(rc, 0)
        self.assertIn("13 document(s) were NOT searched", out.getvalue())
        self.assertIn("    c0.xhtml\n", out.getvalue())
        self.assertIn("... 3 more", out.getvalue())
        self.assertNotIn("no match", out.getvalue())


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
