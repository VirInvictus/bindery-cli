"""Tests for the chapter-structure analyzer (#289): the nav/NCX target
census with nav+NCX dedupe, the document mappings (multi-chapter docs,
sections spanning documents), the unlisted chapter-grammar boundary
candidates, and the advisory contract: the census never flags a book and
never moves an exit code. Built on the shared inspection graph (#312),
never on a second parser."""

import json
import tempfile
import unittest
from pathlib import Path

from bindery import audit
from bindery._audit_chapters import _chapter_grammar, analyze_chapters
from tests.helpers import build_epub

XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def _doc(body: str) -> str:
    return f"<html {XHTML_NS}><head/><body>{body}</body></html>"


def _nav(entries: str) -> str:
    return (
        f'<html {XHTML_NS} xmlns:epub="http://www.idpf.org/2007/ops"><head/>'
        f'<body><nav epub:type="toc"><ol>{entries}</ol></nav></body></html>'
    )


def _ncx(points: str) -> str:
    return (
        '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" '
        'version="2005-1"><head/><docTitle><text>t</text></docTitle>'
        f"<navMap>{points}</navMap></ncx>"
    )


def _ncx_point(pid: str, label: str, src: str, inner: str = "") -> str:
    return (
        f'<navPoint id="{pid}"><navLabel><text>{label}</text></navLabel>'
        f'<content src="{src}"/>{inner}</navPoint>'
    )


def _opf(manifest: str, spine: str) -> str:
    return (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        'version="3.0" unique-identifier="id"><metadata/><manifest>'
        f"{manifest}</manifest><spine>{spine}</spine></package>"
    )


C1_ITEM = '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
C2_ITEM = '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
NAV_ITEM = (
    '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
    'properties="nav"/>'
)
NCX_ITEM = '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'


def _book(tmp, opf, entries, name="t.epub"):
    path = build_epub(Path(tmp) / name, opf, entries)
    return audit.load_book(path)


class TestChapterGrammar(unittest.TestCase):
    def test_markers_numbers_romans_and_named_sections(self):
        for text in (
            "Chapter 12",
            "chapter",
            "Part Two: The Long Road",
            "12. The Whore of Lorien",
            "XII",
            "xii",
            "Prologue",
            "epilogue: after",
            "Appendix A",
        ):
            self.assertTrue(_chapter_grammar(text), text)

    def test_prose_headings_are_not_grammar(self):
        for text in (
            "The Garden",
            "A Study in Scarlet",
            "",
            "In Which Nothing Happens",
        ):
            self.assertFalse(_chapter_grammar(text), text)

    def test_long_and_empty_text_rejected(self):
        self.assertFalse(_chapter_grammar("x" * 90))
        self.assertFalse(_chapter_grammar(""))


class TestChaptersFixes(unittest.TestCase):
    """Regression pins for the review findings: the canonical grammar,
    the nav+NCX spanned-section dedupe, and the ambiguous id-less rule."""

    def test_canonical_number_grammar_only(self):
        # pagination's grammar owns the numerals: roman under 100 in,
        # roman-shaped prose words and year-range numbers out
        self.assertTrue(_chapter_grammar("XII"))
        self.assertTrue(_chapter_grammar("12. Title"))
        self.assertFalse(_chapter_grammar("Mix"))
        self.assertFalse(_chapter_grammar("div"))
        self.assertFalse(_chapter_grammar("1850"))
        self.assertFalse(_chapter_grammar("12345"))

    def test_spanned_sections_dedupe_across_both_tocs(self):
        nav = _nav(
            '<li><a href="c1.xhtml">Part One</a><ol>'
            '<li><a href="c1.xhtml">Chapter 1</a></li>'
            '<li><a href="c2.xhtml">Chapter 2</a></li></ol></li>'
        )
        ncx = _ncx(
            _ncx_point(
                "n1",
                "Part One",
                "c1.xhtml",
                _ncx_point("n2", "Chapter 1", "c1.xhtml")
                + _ncx_point("n3", "Chapter 2", "c2.xhtml"),
            )
        )
        opf = _opf(
            NAV_ITEM + NCX_ITEM + C1_ITEM + C2_ITEM,
            '<itemref idref="c1"/><itemref idref="c2"/>',
        )
        c1 = _doc("<h1>Chapter 1</h1><p>prose</p>")
        c2 = _doc("<h1>Chapter 2</h1><p>prose</p>")
        with tempfile.TemporaryDirectory() as td:
            book = _book(
                td,
                opf,
                {"nav.xhtml": nav, "toc.ncx": ncx, "c1.xhtml": c1, "c2.xhtml": c2},
            )
            r = analyze_chapters(book)
        # both ToC sides describe the same spanning section: one row
        self.assertEqual(r["spanned_sections"]["count"], 1)
        self.assertEqual(r["spanned_sections"]["records"][0]["label"], "Part One")

    def test_spanned_section_includes_the_parent_target(self):
        nav = _nav(
            '<li><a href="c1.xhtml">Chapter 1</a><ol>'
            '<li><a href="c2.xhtml">Section 2</a></li></ol></li>'
        )
        ncx = _ncx(
            _ncx_point(
                "n1", "Chapter 1", "c1.xhtml", _ncx_point("n2", "Section 2", "c2.xhtml")
            )
        )
        for item, name, toc in (
            (NAV_ITEM, "nav.xhtml", nav),
            (NCX_ITEM, "toc.ncx", ncx),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                opf = _opf(
                    item + C1_ITEM + C2_ITEM,
                    '<itemref idref="c1"/><itemref idref="c2"/>',
                )
                book = _book(
                    td, opf, {name: toc, "c1.xhtml": _doc("a"), "c2.xhtml": _doc("b")}
                )
                self.assertEqual(
                    analyze_chapters(book)["spanned_sections"]["records"],
                    [{"label": "Chapter 1", "docs": ["c1.xhtml", "c2.xhtml"]}],
                )

    def test_idless_headings_in_fragment_addressed_docs_are_not_candidates(self):
        nav = _nav('<li><a href="c1.xhtml#wrap">Chapter 1</a></li>')
        opf = _opf(NAV_ITEM + C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc(
            '<div id="wrap"><h1>Chapter 1</h1></div><h2>Chapter 2</h2><p>prose</p>'
        )
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"nav.xhtml": nav, "c1.xhtml": c1})
            r = analyze_chapters(book)
        # the nav addresses an anchor inside the doc; the id-less h2
        # cannot prove itself unaddressed, so nothing is manufactured
        self.assertEqual(r["candidates"]["records"], [])

    def test_idless_headings_in_unaddressed_docs_still_report(self):
        opf = _opf(C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc("<h1>Chapter 1</h1><h2>Chapter 2</h2><p>prose</p>")
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"c1.xhtml": c1})
            r = analyze_chapters(book)
        # no targets at all: both headings are honest boundary evidence
        self.assertEqual([c["id"] for c in r["candidates"]["records"]], [None, None])


class TestChaptersCensus(unittest.TestCase):
    def test_listed_book_has_no_candidates_and_dedupes_sides(self):
        nav = _nav(
            '<li><a href="c1.xhtml">Chapter 1</a></li>'
            '<li><a href="c2.xhtml">Chapter 2</a></li>'
        )
        ncx = _ncx(
            _ncx_point("n1", "Chapter 1", "c1.xhtml")
            + _ncx_point("n2", "Chapter 2", "c2.xhtml")
        )
        opf = _opf(
            NAV_ITEM + NCX_ITEM + C1_ITEM + C2_ITEM,
            '<itemref idref="c1"/><itemref idref="c2"/>',
        )
        c1 = _doc("<h1 id='top'>Chapter 1</h1><p>prose</p>")
        c2 = _doc("<h1 id='top'>Chapter 2</h1><p>prose</p>")
        with tempfile.TemporaryDirectory() as td:
            book = _book(
                td,
                opf,
                {"nav.xhtml": nav, "toc.ncx": ncx, "c1.xhtml": c1, "c2.xhtml": c2},
            )
            r = analyze_chapters(book)
        self.assertEqual(r["docs"], 2)
        # nav and NCX both describe the same two chapters: one census each
        self.assertEqual(r["nav_targets"], 2)
        self.assertEqual(r["candidates"]["records"], [])
        self.assertEqual(r["multi_chapter_docs"]["records"], [])

    def test_multi_chapter_doc_and_unlisted_candidates(self):
        nav = _nav('<li><a href="c1.xhtml#ch1">Chapter 1</a></li>')
        opf = _opf(NAV_ITEM + C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc(
            "<h1 id='ch1'>Chapter 1</h1><p>prose</p>"
            "<h2 id='ch2'>Chapter 2</h2><p>prose</p>"
            "<h2 id='misc'>The Garden</h2><p>prose</p>"
        )
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"nav.xhtml": nav, "c1.xhtml": c1})
            r = analyze_chapters(book)
        self.assertEqual(r["nav_targets"], 1)
        self.assertEqual(r["multi_chapter_docs"]["records"], [])
        # Chapter 2 is grammar-shaped and unaddressed; The Garden is not
        # grammar and never was a candidate
        self.assertEqual(
            r["candidates"]["records"],
            [
                {
                    "doc": "c1.xhtml",
                    "index": 0,
                    "level": 2,
                    "text": "Chapter 2",
                    "id": "ch2",
                }
            ],
        )

    def test_no_fragment_target_lists_the_first_heading_only(self):
        opf = _opf(C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc(
            "<h1 id='a'>Chapter 1</h1><p>prose</p><h1 id='b'>Chapter 2</h1><p>prose</p>"
        )
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"c1.xhtml": c1})
            r = analyze_chapters(book)
        # no nav at all: both headings are candidates (index evidence)
        self.assertEqual(r["nav_targets"], 0)
        self.assertEqual([c["id"] for c in r["candidates"]["records"]], ["a", "b"])

    def test_no_fragment_target_addresses_first_heading(self):
        nav = _nav('<li><a href="c1.xhtml">The Book</a></li>')
        opf = _opf(NAV_ITEM + C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc(
            "<h1 id='a'>Chapter 1</h1><p>prose</p><h1 id='b'>Chapter 2</h1><p>prose</p>"
        )
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"nav.xhtml": nav, "c1.xhtml": c1})
            r = analyze_chapters(book)
        # the no-fragment target names the top of the doc by convention:
        # the first heading is listed, the second is the boundary evidence
        self.assertEqual([c["id"] for c in r["candidates"]["records"]], ["b"])

    def test_one_chapter_across_multiple_documents(self):
        nav = _nav(
            '<li><a href="c1.xhtml">Part One</a><ol>'
            '<li><a href="c1.xhtml">Chapter 1</a></li>'
            '<li><a href="c2.xhtml">Chapter 2</a></li></ol></li>'
        )
        opf = _opf(
            NAV_ITEM + C1_ITEM + C2_ITEM, '<itemref idref="c1"/><itemref idref="c2"/>'
        )
        c1 = _doc("<h1>Chapter 1</h1><p>prose</p>")
        c2 = _doc("<h1>Chapter 2</h1><p>prose</p>")
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"nav.xhtml": nav, "c1.xhtml": c1, "c2.xhtml": c2})
            r = analyze_chapters(book)
        self.assertEqual(
            r["spanned_sections"]["records"],
            [{"label": "Part One", "docs": ["c1.xhtml", "c2.xhtml"]}],
        )

    def test_nested_toc_depth_reported(self):
        nav = _nav(
            '<li><a href="c1.xhtml">Part One</a><ol>'
            '<li><a href="c1.xhtml">Chapter 1</a><ol>'
            '<li><a href="c1.xhtml#s">Section</a></li></ol></li></ol></li>'
        )
        opf = _opf(NAV_ITEM + C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc("<h1 id='s'>Section</h1><p>prose</p>")
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"nav.xhtml": nav, "c1.xhtml": c1})
            r = analyze_chapters(book)
        self.assertEqual(r["toc_depth"], 3)

    def test_monolith_evidence_without_verdict(self):
        opf = _opf(C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc("<h1>Chapter 1</h1><p>" + "word " * 400 + "</p>")
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"c1.xhtml": c1})
            r = analyze_chapters(book)
        self.assertEqual(r["largest_doc"], "c1.xhtml")
        self.assertGreater(r["largest_doc_chars"], 0)
        self.assertEqual(r["targets_in_largest"], 0)
        # candidates reflect headings only; the size is the monolithic
        # analyzer's verdict, never this census's
        self.assertEqual([c["id"] for c in r["candidates"]["records"]], [None])

    def test_flat_book_census_is_quiet(self):
        opf = _opf(C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc("<p>plain prose, no headings at all</p>")
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"c1.xhtml": c1})
            r = analyze_chapters(book)
        self.assertEqual(r["nav_targets"], 0)
        self.assertEqual(r["candidates"]["records"], [])
        self.assertEqual(r["toc_depth"], 0)

    def test_shell_book_census_is_empty(self):
        opf = _opf(C1_ITEM, '<itemref idref="gone"/>')
        with tempfile.TemporaryDirectory() as td:
            book = _book(td, opf, {"c1.xhtml": _doc("<p>x</p>")})
            r = analyze_chapters(book)
        self.assertEqual(r["docs"], 0)
        self.assertEqual(r["nav_targets"], 0)
        self.assertEqual(r["candidates"]["records"], [])


class TestChaptersAdvisoryContract(unittest.TestCase):
    def test_verdict_never_flags(self):
        from bindery._audit_report import _chapters_dir

        problem, status, _lines = _chapters_dir(
            {
                "candidates": {
                    "records": [
                        {
                            "doc": "c1.xhtml",
                            "index": 0,
                            "level": 2,
                            "text": "Chapter 2",
                            "id": "ch2",
                        }
                    ],
                    "count": 1,
                    "truncated": False,
                },
                "multi_chapter_docs": {"records": [], "count": 0, "truncated": False},
                "spanned_sections": {"records": [], "count": 0, "truncated": False},
            }
        )
        self.assertFalse(problem)
        self.assertIn("ADVISORY", status)

    def test_directory_run_exit_zero_and_json_carries_records(self):
        nav = _nav('<li><a href="c1.xhtml#top">Chapter 1</a></li>')
        opf = _opf(NAV_ITEM + C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc("<h1 id='top'>Chapter 1</h1><p>prose</p><h2 id='ch2'>Chapter 2</h2>")
        report = Path(tempfile.mkdtemp()) / "report.json"
        with tempfile.TemporaryDirectory() as td:
            build_epub(Path(td) / "t.epub", opf, {"nav.xhtml": nav, "c1.xhtml": c1})
            rc = audit.run_directory(Path(td), ["chapters"], 40, 60, json_path=report)
        self.assertEqual(rc, 0)
        data = json.loads(report.read_text())
        record = data["books"][0]
        verdict = record["verdicts"]["chapters"]
        self.assertFalse(verdict["problem"])
        self.assertIn("ADVISORY", verdict["status"])
        self.assertEqual(verdict["result"]["nav_targets"], 1)
        self.assertEqual(len(verdict["result"]["candidates"]["records"]), 1)
        self.assertEqual(verdict["result"]["candidates"]["records"][0]["id"], "ch2")

    def test_candidates_cap_with_truthful_truncation(self):
        import bindery._audit_chapters as mod

        opf = _opf(C1_ITEM, '<itemref idref="c1"/>')
        c1 = _doc(
            "".join(f"<h2 id='c{i}'>Chapter {i}</h2>" for i in range(6)) + "<p>x</p>"
        )
        original = mod._MAX_CANDIDATES
        mod._MAX_CANDIDATES = 3
        try:
            with tempfile.TemporaryDirectory() as td:
                book = _book(td, opf, {"c1.xhtml": c1})
                r = analyze_chapters(book)
        finally:
            mod._MAX_CANDIDATES = original
        self.assertEqual(len(r["candidates"]["records"]), 3)
        self.assertEqual(r["candidates"]["count"], 6)
        self.assertTrue(r["candidates"]["truncated"])


if __name__ == "__main__":
    unittest.main()
