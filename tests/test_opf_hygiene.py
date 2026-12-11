"""Tests for the OPF-hygiene flags (issue #70 item 4, the 2026-12-02
charter approval): the spine toc= wiring, the manifest/spine dedupe, the
empty-identifier strip, the spine media-type normalization, and the Nook
attribute-order half of --fix-cover. Each transform is direct-tested and
each flag is end-to-end through repair_epub; the promotion pins live in
test_spine_guard.py."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from bindery.epub import (
    RepairFlags,
    dedupe_opf_entries,
    fix_cover_meta,
    fix_spine_mimes,
    fix_spine_toc_ref,
    repair_epub,
    strip_empty_identifiers,
)

OPF_HEAD = (
    '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
    'unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    '<dc:identifier id="uid">urn:uuid:U</dc:identifier>'
)


class TestSpineTocRef(unittest.TestCase):
    def test_wires_the_single_ncx(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="toc1" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>'
        )
        out, n = fix_spine_toc_ref(opf)
        self.assertEqual(n, 1)
        self.assertIn('<spine toc="toc1">', out)

    def test_prefixed_spine_is_wired_too(self):
        opf = (
            OPF_HEAD + "</metadata><opf:manifest "
            'xmlns:opf="http://www.idpf.org/2007/opf">'
            '<opf:item id="toc1" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/></opf:manifest>'
            '<opf:spine><opf:itemref idref="c1"/></opf:spine></package>'
        )
        out, n = fix_spine_toc_ref(opf)
        self.assertEqual(n, 1)
        self.assertIn('toc="toc1"', out)

    def test_existing_toc_is_never_touched(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="toc1" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '</manifest><spine toc="toc1"><itemref idref="c1"/></spine></package>'
        )
        self.assertEqual(fix_spine_toc_ref(opf), (opf, 0))

    def test_two_ncx_items_are_ambiguous_and_skipped(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="t1" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '<item id="t2" href="toc2.ncx" media-type="application/x-dtbncx+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>'
        )
        self.assertEqual(fix_spine_toc_ref(opf), (opf, 0))

    def test_no_ncx_is_skipped(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>'
        )
        self.assertEqual(fix_spine_toc_ref(opf), (opf, 0))


class TestDedupeOpfEntries(unittest.TestCase):
    def test_manifest_href_dupe_keeps_first(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="i1" href="img.png" media-type="image/png"/>'
            '<item id="i2" href="img.png" media-type="image/png"/>'
            "</manifest><spine/></package>"
        )
        out, counts = dedupe_opf_entries(opf)
        self.assertEqual(counts, {"manifest_dupes_removed": 1})
        self.assertIn('id="i1"', out)
        self.assertNotIn('id="i2"', out)

    def test_spine_idref_dupe_keeps_first(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest><spine>"
            '<itemref idref="c1"/><itemref idref="c1"/></spine></package>'
        )
        out, counts = dedupe_opf_entries(opf)
        self.assertEqual(counts, {"spine_dupes_removed": 1})
        self.assertEqual(out.count("<itemref"), 1)

    def test_separate_spines_do_not_share_duplicate_state(self):
        opf = (
            OPF_HEAD + "</metadata><manifest/>"
            '<spine toc="ncx"><itemref idref="c1" linear="no"/>'
            '<itemref idref="c1"/></spine>'
            '<!-- <spine><itemref idref="c1"/></spine> -->'
            '<opf:spine xmlns:opf="http://www.idpf.org/2007/opf">'
            '<opf:itemref idref="c1"/><opf:itemref idref="c1"/></opf:spine>'
            "</package>"
        )
        out, counts = dedupe_opf_entries(opf)
        self.assertEqual(counts, {"spine_dupes_removed": 2})
        self.assertIn('<spine toc="ncx"><itemref idref="c1" linear="no"/></spine>', out)
        self.assertIn('<opf:itemref idref="c1"/></opf:spine>', out)
        self.assertIn('<!-- <spine><itemref idref="c1"/></spine> -->', out)

    def test_distinct_spines_with_shared_chapter_stay_untouched(self):
        opf = (
            OPF_HEAD + "</metadata><manifest/>"
            '<spine toc="ncx"><itemref idref="c1"/></spine>'
            '<spine><itemref idref="c1"/></spine></package>'
        )
        self.assertEqual(dedupe_opf_entries(opf), (opf, {}))

    def test_nonduplicate_items_untouched(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="i1" href="a.png" media-type="image/png"/>'
            '<item id="i2" href="b.png" media-type="image/png"/>'
            "</manifest><spine/></package>"
        )
        self.assertEqual(dedupe_opf_entries(opf), (opf, {}))


class TestStripEmptyIdentifiers(unittest.TestCase):
    def test_empty_identifiers_go(self):
        opf = (
            OPF_HEAD
            + "<dc:identifier>urn:uuid:A</dc:identifier>"
            + "<dc:identifier></dc:identifier>"
            + "<dc:identifier>   </dc:identifier>"
            + "</metadata></package>"
        )
        out, n = strip_empty_identifiers(opf)
        self.assertEqual(n, 2)
        self.assertIn("urn:uuid:A", out)
        # the uid element from OPF_HEAD plus the A identifier survive
        self.assertEqual(out.count("<dc:identifier"), 2)

    def test_unique_identifier_is_never_removed(self):
        # the wiring element itself: an empty dc:identifier carrying the
        # unique-identifier's id stays
        opf2 = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="uid"><metadata '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="uid"> </dc:identifier></metadata></package>'
        )
        out, n = strip_empty_identifiers(opf2)
        self.assertEqual((out, n), (opf2, 0))

    def test_self_closing_shell_is_removed(self):
        opf = (
            OPF_HEAD
            + '<dc:identifier opf:scheme="ISBN"/></metadata><manifest/></package>'
        )
        out, n = strip_empty_identifiers(opf)
        self.assertEqual(n, 1)
        self.assertNotIn("opf:scheme", out)
        self.assertIn("urn:uuid:U", out)


class TestFixSpineMimes(unittest.TestCase):
    def test_text_html_spine_item_normalized(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="c1" href="c1.html" media-type="text/html"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>'
        )
        out, n = fix_spine_mimes(opf)
        self.assertEqual(n, 1)
        self.assertIn('media-type="application/xhtml+xml"', out)
        self.assertNotIn("text/html", out)

    def test_nonspine_html_item_untouched(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="p1" href="page.html" media-type="text/html"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>'
        )
        self.assertEqual(fix_spine_mimes(opf), (opf, 0))

    def test_non_html_target_is_never_mislabeled(self):
        opf = (
            OPF_HEAD + "</metadata><manifest>"
            '<item id="d1" href="doc.pdf" media-type="application/pdf"/>'
            '</manifest><spine><itemref idref="d1"/></spine></package>'
        )
        self.assertEqual(fix_spine_mimes(opf), (opf, 0))


class TestNookReorder(unittest.TestCase):
    # the content must name a real manifest item, or the existing
    # repoint/remove logic removes the meta before the swap is observable
    MANIFEST = (
        "</metadata><manifest>"
        '<item id="cover-img" href="cover.png" media-type="image/png"/>'
        "</manifest><spine/></package>"
    )

    def test_content_before_name_is_swapped(self):
        opf = OPF_HEAD + '<meta content="cover-img" name="cover"/>' + self.MANIFEST
        out, counts = fix_cover_meta(opf, "")
        self.assertEqual(counts.get("cover_nook_reordered"), 1)
        self.assertIn('<meta name="cover" content="cover-img"/>', out)

    def test_reorder_walks_real_attributes_and_is_idempotent(self):
        title = """title='see content="x"'"""
        opf = (
            OPF_HEAD
            + f"<meta {title} content='cover-img' name='cover'/>"
            + self.MANIFEST
        )
        out, counts = fix_cover_meta(opf, "")
        self.assertEqual(counts, {"cover_nook_reordered": 1})
        self.assertIn(f"<meta {title} name='cover' content='cover-img'/>", out)
        self.assertEqual(fix_cover_meta(out, ""), (out, {}))

    def test_deleted_meta_counts_only_the_removal(self):
        opf = OPF_HEAD + '<meta content="missing" name="cover"/>' + self.MANIFEST
        self.assertEqual(fix_cover_meta(opf, "")[1], {"cover_meta_removed": 1})

    def test_name_first_is_untouched(self):
        opf = OPF_HEAD + '<meta name="cover" content="cover-img"/>' + self.MANIFEST
        out, counts = fix_cover_meta(opf, "")
        self.assertNotIn("cover_nook_reordered", counts)
        self.assertIn('<meta name="cover" content="cover-img"/>', out)


class TestEndToEnd(unittest.TestCase):
    def _book(self, td, opf):
        src = Path(td) / "in.epub"
        with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/c1.html", "<html><body><p>x</p></body></html>")
            z.writestr("OEBPS/toc.ncx", "<ncx/>")
        return src

    def test_all_four_flags_through_repair_epub(self):
        opf = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="uid"><metadata '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="uid">urn:uuid:U</dc:identifier>'
            "<dc:identifier>   </dc:identifier>"
            "</metadata><manifest>"
            '<item id="c1" href="c1.html" media-type="text/html"/>'
            '<item id="c1b" href="c1.html" media-type="text/html"/>'
            '<item id="t1" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            "</manifest><spine>"
            '<itemref idref="c1"/><itemref idref="c1"/></spine></package>'
        )
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, opf)
            dst = Path(td) / "out.epub"
            report = repair_epub(
                src,
                dst,
                RepairFlags(
                    dedupe_opf_entries=True,
                    strip_empty_identifiers=True,
                    fix_spine_mimes=True,
                    fix_ncx_ref=True,
                ),
            )
            self.assertEqual(report.fixes.get("manifest_dupes_removed"), 1)
            self.assertEqual(report.fixes.get("spine_dupes_removed"), 1)
            self.assertEqual(report.fixes.get("empty_identifiers_stripped"), 1)
            self.assertEqual(report.fixes.get("spine_mimes_normalized"), 1)
            self.assertEqual(report.fixes.get("spine_toc_wired"), 1)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/content.opf").decode()
            self.assertIn('<spine toc="t1">', out)
            self.assertIn('media-type="application/xhtml+xml"', out)
            self.assertEqual(out.count("<itemref"), 1)
            self.assertEqual(out.count("<dc:identifier"), 1)


class TestProtectedOpfHygiene(unittest.TestCase):
    def test_spine_toc_requires_real_spine_and_real_ncx_id(self):
        item = """<item data-id="wrong" id="O'Reilly" media-type="application/x-dtbncx+xml"/>"""
        opf = f"<package><manifest>{item}</manifest><!-- <spine/> --></package>"
        self.assertEqual(fix_spine_toc_ref(opf), (opf, 0))
        opf = opf.replace("</package>", "<spine/></package>")
        self.assertEqual(
            fix_spine_toc_ref(opf),
            (
                opf.replace(
                    "<spine/></package>", """<spine toc="O'Reilly"/></package>"""
                ),
                1,
            ),
        )
        for fake in (
            item.replace(' id="O\'Reilly"', ""),
            f"<!-- {item} -->",
            item.replace("media-type=", "data-media-type="),
        ):
            with self.subTest(fake=fake):
                bad = f"<package><manifest>{fake}</manifest><spine/></package>"
                self.assertEqual(fix_spine_toc_ref(bad), (bad, 0))

    def test_dedupe_does_not_count_comment_or_lookalike(self):
        item = """<item id="a" href="O'Reilly.xhtml"/>"""
        ref = """<itemref idref="O'Reilly"/>"""
        opf = (
            f'<package><manifest><!-- {item} --><item data-href="O\'Reilly.xhtml"/>'
            f'{item}</manifest><spine><![CDATA[{ref}]]><itemref data-idref="O\'Reilly"/>'
            f"{ref}</spine></package>"
        )
        self.assertEqual(dedupe_opf_entries(opf), (opf, {}))

    def test_spine_mimes_use_real_attributes_and_skip_comments(self):
        item = """<item data-id="other" id="O'Reilly" data-href="a.svg" href="O'Reilly.xhtml" media-type='text/html'/>"""
        opf = (
            f"<package><manifest><!-- {item} -->{item}</manifest>"
            """<spine><itemref data-idref="wrong" idref="O'Reilly"/></spine></package>"""
        )
        expected = opf.replace(
            "-->" + item, "-->" + item.replace("text/html", "application/xhtml+xml")
        )
        self.assertEqual(fix_spine_mimes(opf), (expected, 1))

    def test_empty_identifiers_preserve_wired_and_protected_elements(self):
        comment = '<!-- <package unique-identifier="other"><dc:identifier/> -->'
        opf = (
            comment
            + """<package data-unique-identifier="other" unique-identifier="O'Reilly">"""
            """<dc:identifier id="O'Reilly"/><dc:identifier data-id="O'Reilly"/>"""
            "</package>"
        )
        self.assertEqual(
            strip_empty_identifiers(opf),
            (opf.replace("""<dc:identifier data-id="O'Reilly"/>""", ""), 1),
        )

    def test_manifest_renames_and_cover_skip_protected_markup(self):
        from bindery.epub import fix_manifest_ids

        ghost = '<!-- <item id="1bad"/><meta name="cover" content="missing"/> -->'
        opf = f'<package>{ghost}<item id="live"/><meta name="cover" content="live"/></package>'
        self.assertEqual(fix_manifest_ids(opf), (opf, 0))
        self.assertEqual(fix_cover_meta(opf, ""), (opf, {}))


if __name__ == "__main__":
    unittest.main()
