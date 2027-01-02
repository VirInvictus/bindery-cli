"""Tests for NCX structure completion (#297), OPF UID recovery from NCX (#298),
and empty optional navigation/guide removal (#303)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

from bindery import _epub2_markup, epub
from bindery.cli import main
from bindery.epub import RepairFlags, repair_epub
from tests.helpers import epubcheck_codes, epubcheck_usable, write_epub

DOC2 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
    '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
    '<html xmlns="http://www.w3.org/1999/xhtml">'
    "<head><title>Ch1</title></head><body><p>Hello world.</p></body></html>"
)

DOC3 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<html xmlns="http://www.w3.org/1999/xhtml">'
    "<head><title>Ch1</title></head><body><p>Hello world.</p></body></html>"
)


class FixNcxStructureTests(unittest.TestCase):
    """Issue #297: NCX version, missing/duplicate IDs, missing dtb:uid, stale spine toc."""

    def test_adds_missing_version_ids_uid_and_renames_duplicates(self) -> None:
        ncx = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
            '<head><meta name="dtb:depth" content="1"/></head>'
            "<docTitle><text>Book</text></docTitle>"
            "<navMap>"
            '<navPoint playOrder="1"><navLabel><text>One</text></navLabel>'
            '<content src="c1.xhtml"/></navPoint>'
            '<navPoint id="np1" playOrder="2"><navLabel><text>Two</text></navLabel>'
            '<content src="c1.xhtml"/></navPoint>'
            '<navPoint id="np1" playOrder="3"><navLabel><text>Three</text></navLabel>'
            '<content src="c1.xhtml"/></navPoint>'
            "</navMap>"
            '<pageList><pageTarget type="normal" playOrder="4">'
            '<navLabel><text>1</text></navLabel><content src="c1.xhtml"/>'
            "</pageTarget></pageList>"
            "</ncx>"
        )
        out, counts = epub.fix_ncx_structure_doc(ncx, sync_uid='urn:id:"a&b"')
        self.assertEqual(counts["ncx_version_added"], 1)
        self.assertEqual(counts["ncx_missing_ids_added"], 2)
        self.assertEqual(counts["ncx_dup_ids_renamed"], 1)
        self.assertEqual(counts["ncx_uid_inserted"], 1)
        self.assertIn('version="2005-1"', out)
        self.assertIn('id="navpoint-1"', out)
        self.assertIn('id="pagetarget-1"', out)
        self.assertIn('id="np1"', out)
        self.assertIn('id="np1_2"', out)
        self.assertIn('content="urn:id:&quot;a&amp;b&quot;"', out)
        # Idempotent on second pass
        out2, counts2 = epub.fix_ncx_structure_doc(out, sync_uid='urn:id:"a&b"')
        self.assertEqual(out2, out)
        self.assertEqual(counts2, {})

    def test_valid_ncx_is_untouched(self) -> None:
        ncx = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            '<head><meta name="dtb:uid" content="urn:valid"/></head>'
            "<docTitle><text>Book</text></docTitle>"
            '<navMap><navPoint id="np1" playOrder="1">'
            '<navLabel><text>One</text></navLabel><content src="c1.xhtml"/>'
            "</navPoint></navMap></ncx>"
        )
        self.assertEqual(
            epub.fix_ncx_structure_doc(ncx, sync_uid="urn:valid"), (ncx, {})
        )

    def test_refuses_referenced_duplicate_id_and_conflicting_uid(self) -> None:
        ncx = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            "<head>"
            '<meta name="dtb:uid" content="urn:one"/>'
            '<meta name="dtb:uid" content="urn:two"/>'
            "</head>"
            "<docTitle><text>Book</text></docTitle>"
            '<navMap><navPoint id="dup" playOrder="1">'
            '<navLabel><text>One</text></navLabel><content src="c1.xhtml#dup"/>'
            '</navPoint><navPoint id="dup" playOrder="2">'
            '<navLabel><text>Two</text></navLabel><content src="c1.xhtml"/>'
            "</navPoint></navMap></ncx>"
        )
        out, counts = epub.fix_ncx_structure_doc(ncx, sync_uid="urn:three")
        self.assertEqual(out, ncx)
        self.assertEqual(counts, {})
        # sync_ncx_uid also refuses conflicting dtb:uid metas
        self.assertEqual(epub.sync_ncx_uid(ncx, "urn:three"), (ncx, False))

    def test_absent_uid_on_both_sides_leaves_head_alone(self) -> None:
        ncx = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            "<head/><docTitle><text>Book</text></docTitle>"
            '<navMap><navPoint id="np1" playOrder="1">'
            '<navLabel><text>One</text></navLabel><content src="c1.xhtml"/>'
            "</navPoint></navMap></ncx>"
        )
        self.assertEqual(epub.fix_ncx_structure_doc(ncx, sync_uid=None), (ncx, {}))

    def test_spine_toc_stale_repairs_dangling_and_wrong_type_only_with_single_ncx(
        self,
    ) -> None:
        base_opf = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>T</dc:title><dc:language>en</dc:language>"
            '<dc:identifier id="uid">urn:ok</dc:identifier></metadata>'
            "<manifest>{items}</manifest>"
            '<spine{toc}><itemref idref="c1"/></spine></package>'
        )
        one_ncx = (
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        )
        two_ncx = one_ncx + (
            '<item id="ncx2" href="toc2.ncx" media-type="application/x-dtbncx+xml"/>'
        )
        for bad_toc in ("", ' toc=""', ' toc="missing"', ' toc="c1"'):
            opf = base_opf.format(items=one_ncx, toc=bad_toc)
            out, n = epub.fix_spine_toc_stale(opf)
            self.assertEqual(n, 1, bad_toc)
            self.assertIn('toc="ncx"', out)
            self.assertEqual(epub.fix_spine_toc_stale(out), (out, 0))
        # Both flags write the same attribute, whatever the id needs escaped.
        for item_id in ("ncx", "a&amp;b"):
            opf = base_opf.format(
                items=one_ncx.replace('"ncx"', f'"{item_id}"'), toc=""
            )
            wired = epub.fix_spine_toc_ref(opf)
            self.assertIn(f'<spine toc="{item_id}">', wired[0])
            self.assertEqual(epub.fix_spine_toc_stale(opf), wired)
        # Valid toc stays untouched
        valid_opf = base_opf.format(items=one_ncx, toc=' toc="ncx"')
        self.assertEqual(epub.fix_spine_toc_stale(valid_opf), (valid_opf, 0))
        # Two NCX items refuse
        ambig_opf = base_opf.format(items=two_ncx, toc=' toc="missing"')
        self.assertEqual(epub.fix_spine_toc_stale(ambig_opf), (ambig_opf, 0))


class RecoverUidFromNcxTests(unittest.TestCase):
    """Issue #298: OPF-030 recovery from an unequivocal NCX dtb:uid."""

    def _opf(
        self,
        *,
        meta: str = "",
        unique_attr: str = ' unique-identifier="uid"',
        toc: str = ' toc="ncx"',
    ) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            f'<package xmlns="http://www.idpf.org/2007/opf" version="2.0"{unique_attr}>'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>T</dc:title><dc:language>en</dc:language>{meta}</metadata>"
            "<manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            "</manifest>"
            f'<spine{toc}><itemref idref="c1"/></spine></package>'
        )

    def _ncx(self, uid: str = "urn:uuid:12345678-1234-1234-1234-123456789abc") -> str:
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            f'<head><meta name="dtb:uid" content="{uid}"/></head>'
            "<docTitle><text>T</text></docTitle>"
            '<navMap><navPoint id="np1" playOrder="1">'
            '<navLabel><text>Ch1</text></navLabel><content src="c1.xhtml"/>'
            "</navPoint></navMap></ncx>"
        )

    def test_recovers_missing_dc_identifier_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": self._opf(),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": self._ncx("book &amp; &lt;1&gt;"),
                },
            )
            dst = Path(tmp) / "out.epub"
            rep = repair_epub(src, dst, RepairFlags(recover_uid_from_ncx=True))
            self.assertEqual(rep.fixes.get("package_uid_recovered_from_ncx"), 1)
            with zipfile.ZipFile(dst) as z:
                opf_out = z.read("OEBPS/content.opf").decode("utf-8")
            self.assertIn(
                '<dc:identifier id="uid">book &amp; &lt;1&gt;</dc:identifier>', opf_out
            )
            dst2 = Path(tmp) / "out2.epub"
            rep2 = repair_epub(dst, dst2, RepairFlags(recover_uid_from_ncx=True))
            self.assertEqual(rep2.fixes.get("package_uid_recovered_from_ncx", 0), 0)

    def test_fills_empty_declared_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": self._opf(
                        meta='<dc:identifier id="uid"></dc:identifier>'
                    ),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": self._ncx("urn:book-99"),
                },
            )
            dst = Path(tmp) / "out.epub"
            rep = repair_epub(src, dst, RepairFlags(recover_uid_from_ncx=True))
            self.assertEqual(rep.fixes.get("package_uid_recovered_from_ncx"), 1)
            with zipfile.ZipFile(dst) as z:
                opf_out = z.read("OEBPS/content.opf").decode("utf-8")
            self.assertIn(
                '<dc:identifier id="uid">urn:book-99</dc:identifier>', opf_out
            )

    def test_avoids_colliding_unique_id_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": self._opf(
                        unique_attr=' unique-identifier="c1"'
                    ),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": self._ncx("urn:fresh"),
                },
            )
            dst = Path(tmp) / "out.epub"
            rep = repair_epub(src, dst, RepairFlags(recover_uid_from_ncx=True))
            self.assertEqual(rep.fixes.get("package_uid_recovered_from_ncx"), 1)
            with zipfile.ZipFile(dst) as z:
                opf_out = z.read("OEBPS/content.opf").decode("utf-8")
            self.assertIn('unique-identifier="bookid"', opf_out)
            self.assertIn(
                '<dc:identifier id="bookid">urn:fresh</dc:identifier>', opf_out
            )

    def test_refuses_existing_identifier_multiple_ncx_blank_uid_and_encryption(
        self,
    ) -> None:
        cases = {
            "existing_alt": {
                "OEBPS/content.opf": self._opf(
                    meta='<dc:identifier id="alt">urn:existing</dc:identifier>'
                ),
                "OEBPS/c1.xhtml": DOC2,
                "OEBPS/toc.ncx": self._ncx(),
            },
            "multiple_ncx": {
                "OEBPS/content.opf": self._opf(),
                "OEBPS/c1.xhtml": DOC2,
                "OEBPS/toc.ncx": self._ncx("urn:a"),
                "OEBPS/other.ncx": self._ncx("urn:b"),
            },
            "blank_uid": {
                "OEBPS/content.opf": self._opf(),
                "OEBPS/c1.xhtml": DOC2,
                "OEBPS/toc.ncx": self._ncx("   "),
            },
            "multiple_rootfiles": {
                "META-INF/container.xml": (
                    '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    "<rootfiles>"
                    '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                    '<rootfile full-path="OEBPS/alt.opf" media-type="application/oebps-package+xml"/>'
                    "</rootfiles></container>"
                ),
                "OEBPS/content.opf": self._opf(),
                "OEBPS/c1.xhtml": DOC2,
                "OEBPS/toc.ncx": self._ncx(),
            },
            "obfuscated_font": {
                "META-INF/encryption.xml": (
                    '<?xml version="1.0"?><encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
                    'xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
                    '<enc:EncryptedData><enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
                    '<enc:CipherData><enc:CipherReference URI="OEBPS/f.otf"/></enc:CipherData>'
                    "</enc:EncryptedData></encryption>"
                ),
                "OEBPS/content.opf": self._opf(),
                "OEBPS/c1.xhtml": DOC2,
                "OEBPS/toc.ncx": self._ncx(),
                "OEBPS/f.otf": b"OTTO" + b"\x00" * 32,
            },
        }
        for label, files in cases.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                src = write_epub(Path(tmp) / "in.epub", files)
                dst = Path(tmp) / "out.epub"
                rep = repair_epub(src, dst, RepairFlags(recover_uid_from_ncx=True))
                self.assertEqual(
                    rep.fixes.get("package_uid_recovered_from_ncx", 0), 0, label
                )


class PruneEmptyNavTests(unittest.TestCase):
    """Issue #303: strictly empty optional EPUB 3 navs and empty OPF guides."""

    def test_prunes_empty_optional_navs_and_keeps_toc_headings_ids_and_live(
        self,
    ) -> None:
        nav = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops">'
            "<head><title>Nav</title></head><body>"
            '<nav epub:type="toc"><ol></ol></nav>'
            '<nav epub:type="landmarks"><ol></ol></nav>'
            '<nav epub:type="page-list"><ol/></nav>'
            '<nav epub:type="loi"/>'
            '<nav epub:type="landmarks"><h2>Landmarks</h2><ol></ol></nav>'
            '<nav id="keep-id" epub:type="landmarks"><ol></ol></nav>'
            '<nav epub:type="landmarks"><ol><li><a epub:type="bodymatter" href="c1.xhtml">Start</a></li></ol></nav>'
            "</body></html>"
        )
        out, n = _epub2_markup.prune_empty_nav(nav)
        self.assertEqual(n, 3)
        self.assertIn('epub:type="toc"', out)
        self.assertIn("<h2>Landmarks</h2>", out)
        self.assertIn('id="keep-id"', out)
        self.assertIn('href="c1.xhtml"', out)
        self.assertEqual(_epub2_markup.prune_empty_nav(out), (out, 0))

    def test_prunes_empty_guide_and_preserves_id_comment_and_references(self) -> None:
        opf_empty = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
            'version="2.0" unique-identifier="uid"><metadata/><manifest/><spine/>'
            "<guide>  </guide></package>"
        )
        out, n = epub.prune_empty_guide(opf_empty)
        self.assertEqual(n, 1)
        self.assertNotIn("<guide", out)
        self.assertEqual(epub.prune_empty_guide(out), (out, 0))

        for keep_guide in (
            '<guide id="g1"></guide>',
            "<guide><!-- keep --></guide>",
            '<guide><reference type="text" href="c1.xhtml"/></guide>',
        ):
            opf = (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
                'version="2.0" unique-identifier="uid"><metadata/><manifest/><spine/>'
                f"{keep_guide}</package>"
            )
            self.assertEqual(epub.prune_empty_guide(opf), (opf, 0), keep_guide)


@unittest.skipUnless(epubcheck_usable(), "epubcheck not usable")
class Batch1EpubcheckIntegrationTests(unittest.TestCase):
    """Real EPUBCheck verification by rule ID for #297, #298, and #303."""

    def test_epubcheck_clears_ncx_structure_and_stale_spine_toc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = write_epub(
                Path(tmp) / "ncx.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
                        "</metadata>"
                        "<manifest>"
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                        "</manifest>"
                        '<spine toc="c1"><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
                        '<head><meta name="dtb:depth" content="1"/></head>'
                        "<docTitle><text>T</text></docTitle><navMap>"
                        '<navPoint playOrder="1"><navLabel><text>Ch1</text></navLabel>'
                        '<content src="c1.xhtml"/></navPoint>'
                        '<navPoint id="np1" playOrder="2"><navLabel><text>Ch2</text></navLabel>'
                        '<content src="c1.xhtml"/></navPoint>'
                        '<navPoint id="np1" playOrder="3"><navLabel><text>Ch3</text></navLabel>'
                        '<content src="c1.xhtml"/></navPoint>'
                        "</navMap></ncx>"
                    ),
                },
            )
            dst = Path(tmp) / "ncx_out.epub"
            bf, be, bcodes = epubcheck_codes(src)
            self.assertEqual(bf, 0)
            self.assertGreater(be, 0)
            self.assertIn("OPF-050", bcodes)
            rep = repair_epub(src, dst, RepairFlags(fix_ncx_structure=True))
            self.assertTrue(rep.fixes)
            af, ae, acodes = epubcheck_codes(dst)
            self.assertEqual((af, ae, acodes), (0, 0, set()))

    def test_epubcheck_clears_recovered_uid_from_ncx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = write_epub(
                Path(tmp) / "uid.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language></metadata>"
                        "<manifest>"
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                        "</manifest>"
                        '<spine toc="ncx"><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                        '<head><meta name="dtb:uid" content="urn:uuid:22222222-2222-4222-8222-222222222222"/></head>'
                        "<docTitle><text>T</text></docTitle><navMap>"
                        '<navPoint id="np1" playOrder="1"><navLabel><text>Ch1</text></navLabel>'
                        '<content src="c1.xhtml"/></navPoint></navMap></ncx>'
                    ),
                },
            )
            dst = Path(tmp) / "uid_out.epub"
            bf, be, bcodes = epubcheck_codes(src)
            self.assertEqual(bf, 0)
            self.assertIn("OPF-030", bcodes)
            self.assertIn("RSC-005", bcodes)
            repair_epub(src, dst, RepairFlags(recover_uid_from_ncx=True))
            af, ae, acodes = epubcheck_codes(dst)
            self.assertEqual((af, ae, acodes), (0, 0, set()))

    def test_epubcheck_clears_empty_guide_and_empty_optional_nav(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_guide = write_epub(
                Path(tmp) / "guide.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:33333333-3333-4333-8333-333333333333</dc:identifier>'
                        "</metadata>"
                        "<manifest>"
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                        "</manifest>"
                        '<spine toc="ncx"><itemref idref="c1"/></spine><guide></guide></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                        '<head><meta name="dtb:uid" content="urn:uuid:33333333-3333-4333-8333-333333333333"/></head>'
                        "<docTitle><text>T</text></docTitle><navMap>"
                        '<navPoint id="np1" playOrder="1"><navLabel><text>Ch1</text></navLabel>'
                        '<content src="c1.xhtml"/></navPoint></navMap></ncx>'
                    ),
                },
            )
            dst_guide = Path(tmp) / "guide_out.epub"
            _, _, bcodes = epubcheck_codes(src_guide)
            self.assertIn("RSC-005", bcodes)
            repair_epub(src_guide, dst_guide, RepairFlags(prune_empty_nav=True))
            self.assertEqual(epubcheck_codes(dst_guide), (0, 0, set()))

            src_nav = write_epub(
                Path(tmp) / "nav.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:44444444-4444-4444-8444-444444444444</dc:identifier>'
                        '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
                        "</metadata>"
                        "<manifest>"
                        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        "</manifest>"
                        '<spine><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC3,
                    "OEBPS/nav.xhtml": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
                        "<head><title>Nav</title></head><body>"
                        '<nav epub:type="toc"><ol><li><a href="c1.xhtml">Ch1</a></li></ol></nav>'
                        '<nav epub:type="landmarks"><ol></ol></nav>'
                        "</body></html>"
                    ),
                },
            )
            dst_nav = Path(tmp) / "nav_out.epub"
            _, _, bcodes = epubcheck_codes(src_nav)
            self.assertIn("RSC-005", bcodes)
            repair_epub(src_nav, dst_nav, RepairFlags(prune_empty_nav=True))
            self.assertEqual(epubcheck_codes(dst_nav), (0, 0, set()))


@unittest.skipUnless(epubcheck_usable(), "epubcheck not usable")
class NavAriaNameEpubcheckTests(unittest.TestCase):
    """Issue #409: the full `--all` entry point, against a real EPUBCheck 5.4.0
    fixture, clears the navigation document's ARIA finding and keeps the name.

    The unit tests in test_epub pin the transform's refusals. This one proves
    the release-level path he asked for: argv, `--all`, the real oracle, the
    gate, and the written book.
    """

    def test_all_moves_the_nav_name_and_clears_the_finding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = write_epub(
                Path(tmp) / "nav-aria.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"'
                        ' unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>Nav labelledby</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:44444444-4444-4444-8444-444444444444'
                        "</dc:identifier>"
                        '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
                        "</metadata>"
                        "<manifest>"
                        '<item id="nav" href="nav.xhtml" '
                        'media-type="application/xhtml+xml" properties="nav"/>'
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        "</manifest>"
                        '<spine><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/nav.xhtml": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<html xmlns="http://www.w3.org/1999/xhtml" '
                        'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="en" lang="en">'
                        "<head><title>Contents</title></head><body>"
                        '<nav epub:type="toc" aria-labelledby="toc">'
                        '<h1 id="toc">Contents</h1>'
                        '<ol><li><a href="c1.xhtml">Chapter One</a></li></ol>'
                        "</nav></body></html>"
                    ),
                    "OEBPS/c1.xhtml": DOC3,
                },
            )
            before_f, before_e, before_codes = epubcheck_codes(src)
            self.assertEqual(before_f, 0)
            self.assertEqual(before_e, 1)
            self.assertEqual(before_codes, {"RSC-005"})

            dst = Path(tmp) / "nav-aria-out.epub"
            report = Path(tmp) / "out.json"
            with redirect_stdout(io.StringIO()):
                rc = main(
                    ["repair", str(src), str(dst), "--all", "--json", str(report)]
                )
            self.assertEqual(rc, 0)
            record = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "accept")
            self.assertEqual(record["fixes"]["nav_aria_names_moved"], 1)

            self.assertEqual(epubcheck_codes(dst), (0, 0, set()))
            with zipfile.ZipFile(dst) as archive:
                nav = archive.read("OEBPS/nav.xhtml").decode("utf-8")
            # the name survives on the element the schema allows it on
            self.assertIn('<nav epub:type="toc" title="Contents">', nav)
            self.assertNotIn("aria-labelledby", nav)
            # the heading and the navigation links are untouched
            self.assertIn('<h1 id="toc">Contents</h1>', nav)
            self.assertIn('<li><a href="c1.xhtml">Chapter One</a></li>', nav)


if __name__ == "__main__":
    unittest.main()
