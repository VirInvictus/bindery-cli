"""Tests for the advisory accessibility analyzer (issue #70 item 5): the
missing-alt census with the decorative exclusions, the root-language
check, the accessibility-metadata absence, and the link-hygiene shapes.
Advisory by contract: the verdict never flags a book."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from bindery.audit import analyze_a11y, load_book

CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<rootfiles><rootfile full-path="content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)


def _opf(meta: str = "") -> str:
    return (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
        f"<metadata>{meta}</metadata><manifest>"
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="c1"/></spine></package>'
    )


def _book(tmp, doc, opf=None):
    p = Path(tmp) / "t.epub"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("content.opf", opf or _opf())
        z.writestr("c1.xhtml", doc)
    return load_book(p)


class TestA11y(unittest.TestCase):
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
