"""The v0.44.0 audit analyzers: cover wiring (the EPUB3 half of the ruled
hybrid) and the NCX<->nav drift detector. Both advisory by contract: they
never move an exit code, they report the shape a human judges."""

import pathlib
import tempfile
import unittest

from bindery import audit
from bindery.audit import analyze_cover, analyze_tocdrift, load_book
from tests.helpers import build_epub

DOC = (
    '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
    "<head><title>t</title></head><body><p>chapter prose here</p></body></html>"
)


def _epub(tmp, opf, files, name="t.epub", opf_path="content.opf"):
    return build_epub(pathlib.Path(tmp) / name, opf, files, opf_path=opf_path)


def _opf(manifest, spine_ref="c1", meta="", guide="", version="3.0"):
    return (
        '<?xml version="1.0"?>'
        f'<package xmlns="http://www.idpf.org/2007/opf" version="{version}" '
        'unique-identifier="id">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>t</dc:title><dc:language>en</dc:language>"
        f'<dc:identifier id="id">u</dc:identifier>{meta}</metadata>'
        f"<manifest>{manifest}</manifest>"
        f'<spine><itemref idref="{spine_ref}"/></spine>{guide}</package>'
    )


class CoverAnalyzerTests(unittest.TestCase):
    def test_epub3_property_present_and_file_present_is_clean(self):
        opf = _opf(
            '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ci" href="cover.jpg" media-type="image/jpeg" '
            'properties="cover-image"/>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(_epub(tmp, opf, {"text.xhtml": DOC, "cover.jpg": "JPG"}))
        r = analyze_cover(book)
        self.assertTrue(r["epub3_declared"])
        self.assertEqual(r["epub3_item"], "ci")
        self.assertFalse(r["cover_file_absent"])
        self.assertEqual(audit._cover_dir(r)[1], "OK")

    def test_epub3_property_without_a_file_is_advisory(self):
        opf = _opf(
            '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ci" href="gone.jpg" media-type="image/jpeg" '
            'properties="cover-image"/>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(_epub(tmp, opf, {"text.xhtml": DOC}))
        r = analyze_cover(book)
        self.assertTrue(r["cover_file_absent"])
        self.assertEqual(audit._cover_dir(r)[1], "ADVISORY")

    def test_dangling_epub2_meta_is_advisory(self):
        opf = _opf(
            '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>',
            meta='<meta name="cover" content="no-such-id"/>',
        )
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(_epub(tmp, opf, {"text.xhtml": DOC}))
        r = analyze_cover(book)
        self.assertTrue(r["epub2_dangling"])
        self.assertEqual(r["epub2_meta"], "no-such-id")
        self.assertEqual(audit._cover_dir(r)[1], "ADVISORY")

    def test_resolved_epub2_meta_names_the_cover_file(self):
        opf = _opf(
            '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="img" href="cover.jpg" media-type="image/jpeg"/>',
            meta='<meta name="cover" content="img"/>',
        )
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(_epub(tmp, opf, {"text.xhtml": DOC, "cover.jpg": "JPG"}))
        r = analyze_cover(book)
        self.assertFalse(r["epub2_dangling"])
        self.assertEqual(r["cover_file"], "cover.jpg")
        self.assertEqual(audit._cover_dir(r)[1], "OK")

    def test_cover_paths_are_relative_to_the_opf(self):
        cases = (
            ("content.opf", "cover.jpg", "cover.jpg"),
            ("content.opf", "Images/cover.jpg", "Images/cover.jpg"),
            ("OEBPS/content.opf", "cover.jpg", "OEBPS/cover.jpg"),
            ("OEBPS/content.opf", "Images/cover.jpg", "OEBPS/Images/cover.jpg"),
            (
                "OEBPS/content.opf",
                "Images/cover%20art.jpg#front",
                "OEBPS/Images/cover art.jpg",
            ),
            (
                "OEBPS/Package/content.opf",
                "../Images/cover.jpg",
                "OEBPS/Images/cover.jpg",
            ),
        )
        for epub3 in (False, True):
            for opf_path, href, entry in cases:
                with self.subTest(epub3=epub3, opf_path=opf_path, href=href):
                    props = ' properties="cover-image"' if epub3 else ""
                    meta = "" if epub3 else '<meta name="cover" content="ci"/>'
                    opf = _opf(
                        '<item id="c1" href="Text/chapter.xhtml" '
                        'media-type="application/xhtml+xml"/>'
                        f'<item id="ci" href="{href}" media-type="image/jpeg"{props}/>',
                        meta=meta,
                        version="3.0" if epub3 else "2.0",
                    )
                    with tempfile.TemporaryDirectory() as tmp:
                        book = load_book(
                            _epub(tmp, opf, {entry: "JPG"}, opf_path=opf_path)
                        )
                    r = analyze_cover(book)
                    self.assertEqual(r["cover_file"], href)
                    self.assertFalse(r["cover_file_absent"])
                    self.assertEqual(audit._cover_dir(r)[1], "OK")

    def test_root_image_does_not_satisfy_a_nested_cover_reference(self):
        for epub3 in (False, True):
            with self.subTest(epub3=epub3):
                props = ' properties="cover-image"' if epub3 else ""
                meta = "" if epub3 else '<meta name="cover" content="ci"/>'
                opf = _opf(
                    '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>'
                    f'<item id="ci" href="cover.jpg" media-type="image/jpeg"{props}/>',
                    meta=meta,
                    version="3.0" if epub3 else "2.0",
                )
                with tempfile.TemporaryDirectory() as tmp:
                    book = load_book(
                        _epub(
                            tmp, opf, {"cover.jpg": "JPG"}, opf_path="OEBPS/content.opf"
                        )
                    )
                self.assertTrue(analyze_cover(book)["cover_file_absent"])

    def test_no_wiring_at_all_is_advisory(self):
        opf = _opf(
            '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(_epub(tmp, opf, {"text.xhtml": DOC}))
        self.assertEqual(audit._cover_dir(analyze_cover(book))[1], "ADVISORY")


class TocDriftTests(unittest.TestCase):
    NCX = (
        '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
        "<head/><docTitle><text>t</text></docTitle><navMap>"
        '<navPoint id="n1" playOrder="1"><navLabel><text>One</text></navLabel>'
        '<content src="text.xhtml"/></navPoint>'
        '<navPoint id="n2" playOrder="2"><navLabel><text>Two</text></navLabel>'
        '<content src="text.xhtml#two"/></navPoint>'
        "</navMap></ncx>"
    )

    def _files(self, nav_links):
        lis = "".join(
            f'<li><a href="{href}">{label}</a></li>' for label, href in nav_links
        )
        nav = (
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops"><head><title>t</title></head>'
            '<body><nav epub:type="toc"><ol>' + lis + "</ol></nav></body></html>"
        )
        return {"text.xhtml": DOC, "nav.xhtml": nav, "toc.ncx": self.NCX}

    def _opf_with_nav(self):
        return _opf(
            '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>'
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
            'properties="nav"/>'
        )

    def test_matching_tocs_are_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(
                _epub(
                    tmp,
                    self._opf_with_nav(),
                    self._files([("One", "text.xhtml"), ("Two", "text.xhtml#two")]),
                )
            )
        r = analyze_tocdrift(book)
        self.assertEqual(r["ncx_points"], 2)
        self.assertEqual(r["nav_entries"], 2)
        self.assertEqual(audit._tocdrift_dir(r)[1], "OK")

    def test_nested_ncx_and_toc_nav_agree_after_entity_decoding(self):
        files = self._files(
            [("One &amp; Two", "text.xhtml?a=1&amp;b=2"), ("Child", "text.xhtml#two")]
        )
        files["toc.ncx"] = (
            '<!DOCTYPE ncx SYSTEM "ncx-2005-1.dtd">'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            "<navPoint><navLabel><text>One &amp; Two</text></navLabel>"
            '<content src="text.xhtml?a=1&amp;b=2"/>'
            "<navPoint><navLabel><text>Child</text></navLabel>"
            '<content src="text.xhtml#two"/></navPoint></navPoint>'
            "</navMap></ncx>"
        )
        files["nav.xhtml"] = files["nav.xhtml"].replace(
            "</body>",
            '<nav epub:type="landmarks"><a href="extra.xhtml">Landmark</a></nav>'
            '<nav epub:type="page-list"><a href="text.xhtml#page">Page 1</a></nav></body>',
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = analyze_tocdrift(
                load_book(_epub(tmp, self._opf_with_nav(), files))
            )
        self.assertEqual((result["ncx_points"], result["nav_entries"]), (2, 2))
        self.assertEqual(audit._tocdrift_dir(result)[1], "OK")

    def test_missing_nav_entry_is_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(
                _epub(tmp, self._opf_with_nav(), self._files([("One", "text.xhtml")]))
            )
        r = analyze_tocdrift(book)
        self.assertEqual(len(r["missing_in_nav"]), 1)
        self.assertEqual(r["missing_in_nav"][0][0], "Two")
        self.assertEqual(audit._tocdrift_dir(r)[1], "ADVISORY")

    def test_label_mismatch_is_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(
                _epub(
                    tmp,
                    self._opf_with_nav(),
                    self._files([("One", "text.xhtml"), ("Deux", "text.xhtml#two")]),
                )
            )
        r = analyze_tocdrift(book)
        self.assertEqual(len(r["label_mismatches"]), 1)
        self.assertEqual(r["label_mismatches"][0][1], "Two")
        self.assertEqual(r["label_mismatches"][0][2], "Deux")

    def test_epub2_only_book_has_no_comparison(self):
        opf = _opf(
            '<item id="c1" href="text.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(_epub(tmp, opf, {"text.xhtml": DOC, "toc.ncx": self.NCX}))
        r = analyze_tocdrift(book)
        self.assertEqual(r["nav_entries"], 0)
        self.assertEqual(audit._tocdrift_dir(r)[1], "OK")

    def test_advisory_never_reports_problem(self):
        # the contract: both verdict dirs always answer problem=False
        with tempfile.TemporaryDirectory() as tmp:
            book = load_book(
                _epub(tmp, self._opf_with_nav(), self._files([("One", "text.xhtml")]))
            )
        for analyzer, verdict in (
            (analyze_cover, audit._cover_dir),
            (analyze_tocdrift, audit._tocdrift_dir),
        ):
            r = analyzer(book)
            self.assertFalse(verdict(r)[0])

    def test_cross_directory_targets_resolve_without_false_drift(self):
        # Issue #246: OEBPS/toc.ncx (`Text/ch1.xhtml`) and OEBPS/Text/nav.xhtml
        # (`ch1.xhtml`) refer to the same chapter and must report zero drift,
        # while genuine fragment or label differences still surface.
        from tests.helpers import build_epub

        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="u">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="u">1</dc:identifier><dc:title>T</dc:title></metadata>'
            '<manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '<item id="nav" href="Text/nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="Text/ch 1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine toc="ncx"><itemref idref="c1"/></spine></package>'
        )
        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            '<navPoint id="p1" playOrder="1"><navLabel><text>Ch 1</text></navLabel>'
            '<content src="Text/ch%201.xhtml"/></navPoint></navMap></ncx>'
        )
        nav = (
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            '<body><nav epub:type="toc"><ol><li><a href="ch 1.xhtml">Ch 1</a></li>'
            "</ol></nav></body></html>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "cross.epub"
            build_epub(
                p,
                opf,
                {
                    "OEBPS/toc.ncx": ncx,
                    "OEBPS/Text/nav.xhtml": nav,
                    "OEBPS/Text/ch 1.xhtml": DOC,
                },
                opf_path="OEBPS/content.opf",
            )
            r = analyze_tocdrift(load_book(p))
        self.assertEqual((r["ncx_points"], r["nav_entries"]), (1, 1))
        self.assertEqual(r["missing_in_nav"], [])
        self.assertEqual(r["missing_in_ncx"], [])
        self.assertEqual(r["label_mismatches"], [])
        self.assertEqual(audit._tocdrift_dir(r)[1], "OK")

    def test_cross_directory_fragment_drift_still_reports(self):
        from tests.helpers import build_epub

        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="u">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="u">1</dc:identifier><dc:title>T</dc:title></metadata>'
            '<manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '<item id="nav" href="Text/nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="Text/ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine toc="ncx"><itemref idref="c1"/></spine></package>'
        )
        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            '<navPoint id="p1" playOrder="1"><navLabel><text>Ch 1</text></navLabel>'
            '<content src="Text/ch1.xhtml#sec1"/></navPoint></navMap></ncx>'
        )
        nav = (
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            '<body><nav epub:type="toc"><ol><li><a href="ch1.xhtml">Ch 1</a></li>'
            "</ol></nav></body></html>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "frag.epub"
            build_epub(
                p,
                opf,
                {
                    "OEBPS/toc.ncx": ncx,
                    "OEBPS/Text/nav.xhtml": nav,
                    "OEBPS/Text/ch1.xhtml": DOC,
                },
                opf_path="OEBPS/content.opf",
            )
            r = analyze_tocdrift(load_book(p))
        self.assertEqual(r["missing_in_nav"], [("Ch 1", "OEBPS/Text/ch1.xhtml#sec1")])
        self.assertEqual(r["missing_in_ncx"], [("Ch 1", "OEBPS/Text/ch1.xhtml")])
        self.assertEqual(audit._tocdrift_dir(r)[1], "ADVISORY")


if __name__ == "__main__":
    unittest.main()
