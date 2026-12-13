"""Tests for the advisory accessibility analyzer (issue #70 item 5): the
missing-alt census with the decorative exclusions, the root-language
check, the accessibility-metadata absence, and the link-hygiene shapes.
Advisory by contract: the verdict never flags a book."""

import tempfile
import unittest
from pathlib import Path

from bindery.audit import analyze_a11y, load_book
from tests.helpers import build_epub


def _opf(meta: str = "") -> str:
    return (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
        f"<metadata>{meta}</metadata><manifest>"
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="c1"/></spine></package>'
    )


def _book(tmp, doc, opf=None):
    path = build_epub(Path(tmp) / "t.epub", opf or _opf(), {"c1.xhtml": doc})
    return load_book(path)


class TestA11y(unittest.TestCase):
    def test_accessibility_checks_only_actual_elements_and_attributes(self):
        text = (
            '<html data-lang="en" lang=""><body>'
            '<!-- <img src="ignored.jpg"/> --><![CDATA[<img src="ignored.png"/>]]>'
            """<p title='see href="" here'>href="/outside"</p>"""
            '<img src="page.jpg" data-aria-hidden="true" data-role="none"/>'
            '<img src="decorative.jpg" role="presentation"/>'
            '<a href="">empty</a><a href="/root">root</a></body></html>'
        )
        with tempfile.TemporaryDirectory() as td:
            result = analyze_a11y(_book(td, text))
        self.assertEqual(result["imgs"], 2)
        self.assertEqual(result["no_alt"], 1)
        self.assertEqual(len(result["docs_without_lang"]), 1)
        self.assertEqual(result["empty_hrefs"], 1)
        self.assertEqual(result["root_absolute_hrefs"], 1)

    def test_missing_alt_counts_and_decorative_excluded(self):
        doc = (
            "<html><body>"
            '<img src="a.png"/>'
            '<img src="b.png" alt="a real photo"/>'
            '<img src="c.png" role="presentation"/>'
            '<img src="d.png" aria-hidden="true"/>'
            "</body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            r = analyze_a11y(_book(td, doc))
        self.assertEqual(r["imgs"], 4)
        self.assertEqual(r["no_alt"], 1)

    def test_missing_root_lang_named(self):
        doc = "<html><body><p>x</p></body></html>"
        with tempfile.TemporaryDirectory() as td:
            r = analyze_a11y(_book(td, doc))
        self.assertEqual(r["docs_without_lang"], ["c1.xhtml"])

    def test_lang_present_is_not_named(self):
        doc = '<html lang="en"><body><p>x</p></body></html>'
        with tempfile.TemporaryDirectory() as td:
            r = analyze_a11y(_book(td, doc))
        self.assertEqual(r["docs_without_lang"], [])

    def test_xml_lang_present_is_not_named(self):
        doc = '<html xml:lang="fr"><body><p>x</p></body></html>'
        with tempfile.TemporaryDirectory() as td:
            r = analyze_a11y(_book(td, doc))
        self.assertEqual(r["docs_without_lang"], [])

    def test_accessibility_metadata_detected(self):
        opf = _opf(
            '<meta property="schema:accessMode">textual</meta>'
            '<meta property="schema:accessibilityFeature">altText</meta>'
        )
        doc = '<html lang="en"><body><p>x</p></body></html>'
        with tempfile.TemporaryDirectory() as td:
            r = analyze_a11y(_book(td, doc, opf))
        self.assertTrue(r["has_accessibility_metadata"])

    def test_link_hygiene_shapes(self):
        doc = (
            '<html lang="en"><body>'
            '<a href="">empty</a>'
            '<a href="/root-absolute">abs</a>'
            '<a href="ok.xhtml">fine</a>'
            "</body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            r = analyze_a11y(_book(td, doc))
        self.assertEqual(r["empty_hrefs"], 1)
        self.assertEqual(r["root_absolute_hrefs"], 1)

    def test_advisory_wrapper_never_flags(self):
        from bindery.audit import _a11y_dir

        problem, status, lines = _a11y_dir(
            {
                "imgs": 3,
                "no_alt": 3,
                "docs_without_lang": ["a"],
                "empty_hrefs": 1,
                "root_absolute_hrefs": 0,
                "has_accessibility_metadata": False,
            }
        )
        self.assertFalse(problem)
        self.assertEqual(status, "ADVISORY")
        self.assertEqual(len(lines), 4)


if __name__ == "__main__":
    unittest.main()
