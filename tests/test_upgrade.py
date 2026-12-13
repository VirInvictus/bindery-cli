"""Tests for the 2.0-C readiness ports (issue #70 item 3b): the guide to
landmark epub:type mapping and the xml:lang to lang root-attribute sync.
Pure functions, no consumer yet -- these pins are what the upgrade flags
will build on."""

import unittest

from bindery.upgrade import (
    GUIDE_EPUBTYPE_MAP,
    guide_epubtype_for,
    sync_lang_attributes,
)


class TestGuideEpubtypeMap(unittest.TestCase):
    def test_known_guide_types_map(self):
        self.assertEqual(guide_epubtype_for("cover"), "cover")
        self.assertEqual(guide_epubtype_for("toc"), "toc")
        self.assertEqual(guide_epubtype_for("text"), "bodymatter")
        self.assertEqual(guide_epubtype_for("title-page"), "titlepage")
        self.assertEqual(guide_epubtype_for("acknowledgements"), "acknowledgments")

    def test_lookup_is_case_insensitive(self):
        self.assertEqual(guide_epubtype_for("Cover"), "cover")
        self.assertEqual(guide_epubtype_for("TOC"), "toc")

    def test_calibre_spelled_others_map(self):
        self.assertEqual(guide_epubtype_for("other.chapter"), "chapter")
        self.assertEqual(guide_epubtype_for("other.footnotes"), "footnotes")
        self.assertEqual(guide_epubtype_for("loi"), "loi")

    def test_notes_maps_to_nothing(self):
        # EPUB 3 has no notes landmark: the empty value means "no
        # epub:type", and the lookup answers None, not ""
        self.assertEqual(GUIDE_EPUBTYPE_MAP["notes"], "")
        self.assertIsNone(guide_epubtype_for("notes"))

    def test_unknown_guide_type_is_none(self):
        self.assertIsNone(guide_epubtype_for("other.cryptic"))
        self.assertIsNone(guide_epubtype_for(""))

    def test_calibre_custom_guide_type_restores_the_epubtype(self):
        # Calibre round-trips a downgraded EPUB 3 landmark as
        # other.calibre-epub-type-X; its own upgrade restores X. The map
        # alone would answer None and silently lose the landmark.
        self.assertEqual(guide_epubtype_for("other.calibre-epub-type-part"), "part")
        self.assertEqual(guide_epubtype_for("other.Calibre-Epub-Type-Note"), "note")

    def test_bare_custom_prefix_without_a_value_is_none(self):
        self.assertIsNone(guide_epubtype_for("other.calibre-epub-type-"))


class TestSyncLangAttributes(unittest.TestCase):
    def test_adds_lang_from_xml_lang(self):
        s = '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="fr"><body/></html>'
        out, n = sync_lang_attributes(s)
        self.assertEqual(n, 1)
        self.assertIn('xml:lang="fr" lang="fr"', out)
        self.assertIn("<body/>", out)

    def test_single_quoted_value_keeps_its_quote(self):
        s = "<html xml:lang='de'><body/></html>"
        out, n = sync_lang_attributes(s)
        self.assertEqual(n, 1)
        self.assertIn("lang='de'", out)
        self.assertNotIn('lang="de"', out)

    def test_existing_lang_is_a_noop(self):
        s = '<html xml:lang="fr" lang="fr"><body/></html>'
        out, n = sync_lang_attributes(s)
        self.assertEqual((out, n), (s, 0))

    def test_unquoted_lang_already_declares_the_attribute(self):
        s = '<html lang=en xml:lang="fr"><body/></html>'
        self.assertEqual(sync_lang_attributes(s), (s, 0))

    def test_no_xml_lang_is_a_noop(self):
        s = '<html xmlns="http://www.w3.org/1999/xhtml"><body/></html>'
        self.assertEqual(sync_lang_attributes(s), (s, 0))

    def test_no_html_root_is_a_noop(self):
        self.assertEqual(sync_lang_attributes("<body/>"), ("<body/>", 0))

    def test_lang_inside_another_attribute_does_not_count(self):
        # a `lang=` spelled inside another attribute's quoted value is not
        # the root's declaration: the walker reads real attributes only,
        # and the sync still adds the real one
        s = '<html xml:lang="fr" title="the lang= trap"><body/></html>'
        out, n = sync_lang_attributes(s)
        self.assertEqual(n, 1)
        self.assertEqual(out.count(' lang="fr"'), 1, "exactly the added lang")

    def test_data_lang_is_not_a_lang(self):
        s = '<html xml:lang="fr" data-lang="x"><body/></html>'
        out, n = sync_lang_attributes(s)
        self.assertEqual(n, 1)
        self.assertIn('lang="fr"', out)

    def test_only_the_first_html_start_tag_is_touched(self):
        s = '<html xml:lang="fr"><body><p>html</p></body></html>'
        out, n = sync_lang_attributes(s)
        self.assertEqual(n, 1)
        self.assertEqual(out.count("lang="), 2)  # xml:lang + lang

    def test_sync_never_touches_a_comment_html(self):
        # a `<html ...>` spelled inside a pre-root comment is protected
        # text: the sync matches per unprotected chunk, so the real root
        # is the one that changes
        s = '<!-- <html xml:lang="de"> --><html xml:lang="fr"><body/></html>'
        out, n = sync_lang_attributes(s)
        self.assertEqual(n, 1)
        self.assertIn('<!-- <html xml:lang="de"> -->', out)
        self.assertIn('<html xml:lang="fr" lang="fr">', out)


if __name__ == "__main__":
    unittest.main()
