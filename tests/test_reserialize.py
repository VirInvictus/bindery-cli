"""Tests for the html5lib-backed structural reserializer. Skipped if html5lib is not
installed, since it is an optional dependency used only by --reserialize."""

import re
import unittest
import xml.etree.ElementTree as ET

from bindery.reserialize import reserialize_if_broken

try:
    import html5lib  # noqa: F401

    HAVE_HTML5LIB = True
except ImportError:
    HAVE_HTML5LIB = False

WELL_FORMED = (
    '<?xml version="1.0"?>'
    '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>fine</p></body></html>'
)
# Unclosed <p> and <div>: not well-formed XML, but recoverable by an HTML parser.
BROKEN = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
    "<p>one<p>two<div>three</body></html>"
)
# Not well-formed, and not HTML either: the reported corruption shape was a
# broken .xml sidecar coming back html/body-wrapped with ns0: prefixes.
BROKEN_NON_HTML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    "<page-template><region x=1 y=2/></page-template>"
)


class TestReserialize(unittest.TestCase):
    def test_well_formed_untouched(self):
        out, n = reserialize_if_broken(WELL_FORMED)
        self.assertEqual(n, 0)
        self.assertEqual(out, WELL_FORMED)

    @unittest.skipUnless(HAVE_HTML5LIB, "html5lib not installed")
    def test_broken_is_rebuilt_well_formed(self):
        out, n = reserialize_if_broken(BROKEN)
        self.assertEqual(n, 1)
        ET.fromstring(out)  # must now parse as XML
        # content survives
        text = re.sub(r"<[^>]+>", " ", out)
        for word in ("one", "two", "three"):
            self.assertIn(word, text)

    @unittest.skipUnless(HAVE_HTML5LIB, "html5lib not installed")
    def test_broken_non_html_xml_is_left_alone(self):
        # reported 2026-09-08: require an html root before rebuilding
        out, n = reserialize_if_broken(BROKEN_NON_HTML)
        self.assertEqual(n, 0)
        self.assertEqual(out, BROKEN_NON_HTML)

    @unittest.skipUnless(HAVE_HTML5LIB, "html5lib not installed")
    def test_idempotent(self):
        once, _ = reserialize_if_broken(BROKEN)
        twice, n = reserialize_if_broken(once)
        self.assertEqual(n, 0)
        self.assertEqual(twice, once)


class TestRootDetection(unittest.TestCase):
    def test_commented_html_does_not_identify_a_broken_xml_sidecar(self):
        doc = "<!-- example: <html><body> --><sidecar><url></sidecar>"
        self.assertEqual(reserialize_if_broken(doc), (doc, 0))


if __name__ == "__main__":
    unittest.main()


class TestForeignContentNamespaces(unittest.TestCase):
    """Issue #54: a broken XHTML document carrying inline SVG or MathML used
    to reserialize with the reserved xmlns namespace bound to a generated
    prefix (xmlns:ns1="http://www.w3.org/2000/xmlns/"), which is a fatal
    namespace error every strict parser rejects."""

    SVG_DOC = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
        "<body><p>unclosed"
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
        '<rect width="10" height="10"/></svg></body></html>'
    )
    LINKED_DOC = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
        "<body><p>unclosed"
        '<svg xmlns="http://www.w3.org/2000/svg" xml:lang="en">'
        '<image xlink:href="c.png" width="2" '
        'xmlns:xlink="http://www.w3.org/1999/xlink"/></svg></body></html>'
    )
    MATH_DOC = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
        "<body><p>unclosed"
        '<math xmlns="http://www.w3.org/1998/Math/MathML">'
        "<mi>x</mi></math></body></html>"
    )

    def _assert_wellformed(self, doc: str) -> str:
        out, n = reserialize_if_broken(doc)
        self.assertEqual(n, 1)
        self.assertNotIn("2000/xmlns/", out)
        ET.fromstring(out)  # raises on any namespace or well-formedness defect
        return out

    def test_broken_svg_document_reserializes_wellformed(self):
        self._assert_wellformed(self.SVG_DOC)

    def test_broken_math_document_reserializes_wellformed(self):
        self._assert_wellformed(self.MATH_DOC)

    def test_xlink_and_xml_lang_survive(self):
        out = self._assert_wellformed(self.LINKED_DOC)
        self.assertIn("c.png", out)
        self.assertIn("lang", out)

    def test_second_pass_is_a_noop(self):
        out, _ = reserialize_if_broken(self.SVG_DOC)
        out2, n2 = reserialize_if_broken(out)
        self.assertEqual(n2, 0)
        self.assertEqual(out2, out)
