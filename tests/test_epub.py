"""End-to-end repair on an in-memory EPUB: NCX-001 sync, entity/void fixes in content,
mimetype repair, and untouched binaries."""

import tempfile
import unittest
import warnings
import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from bindery import epub
from bindery._archive import EpubArchive
from bindery.epub import (
    RepairFlags,
    _decode_numeric_refs,
    _locate_opf,
    _resolve_href,
    collect_item_properties,
    collect_undeclared_resources,
    convert_name_anchors_doc,
    declare_missing_manifest_items,
    downgrade_epub3_tags,
    encode_bracket_refs,
    encode_bracket_refs_css,
    encode_delim_refs,
    encode_delim_refs_css,
    fix_cover_meta,
    fix_doctype,
    fix_manifest_ids,
    fix_manifest_item_properties,
    fix_ncx_ids,
    fix_package_version,
    fix_pagelist_class,
    fix_unique_identifier_wiring,
    generate_container,
    ncx_uid_mismatch,
    opf_unique_id,
    package_version,
    prune_invalid_guide_refs,
    repair_epub,
    strip_dead_font_faces,
    strip_epub3_attributes,
    strip_missing_file_hrefs,
    strip_ncx_dangling_targets,
    strip_page_map,
    strip_presentational_attrs,
    sync_ncx_uid,
)
from tests.helpers import write_zip

OPF = (
    '<?xml version="1.0"?>'
    '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    '<dc:identifier id="bookid">urn:uuid:THE-RIGHT-ID</dc:identifier>'
    "</metadata></package>"
)
NCX_BAD = (
    '<?xml version="1.0"?>'
    '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
    '<meta name="dtb:uid" content="urn:uuid:THE-WRONG-ID"/>'
    "</head></ncx>"
)
# The Hackers spelling (issue #22's residual NCX-001): every element
# carries the ncx: prefix, including the dtb:uid meta.
NCX_BAD_PREFIXED = (
    '<?xml version="1.0"?>'
    '<ncx:ncx xmlns:ncx="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
    "<ncx:head>"
    '<ncx:meta name="dtb:uid" content="urn:uuid:THE-WRONG-ID"/>'
    "</ncx:head></ncx:ncx>"
)
CONTENT = (
    '<?xml version="1.0"?>'
    '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
    '<link rel="stylesheet" href="s.css"></head>'
    "<body><p>caf&eacute;&nbsp;<br>x</p></body></html>"
)


def build(path: Path) -> None:
    write_zip(
        path,
        (
            ("OEBPS/c1.xhtml", CONTENT),
            ("OEBPS/toc.ncx", NCX_BAD),
            ("OEBPS/content.opf", OPF),
            ("OEBPS/img.jpg", b"\xff\xd8\xffBINARY"),
            ("mimetype", "application/epub+zip"),
        ),
        compression=zipfile.ZIP_DEFLATED,
    )


class TestWrapBareXhtml(unittest.TestCase):
    """Issue #267: a manifest XHTML file with no document around its markup."""

    def _wrap(self, page, *, version="2.0", media="application/xhtml+xml", **flags):
        from tests.helpers import build_epub

        opf = (
            f'<package xmlns="http://www.idpf.org/2007/opf" version="{version}">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>Bread &amp; Salt</dc:title></metadata><manifest>"
            f'<item id="c" href="c.xhtml" media-type="{media}"/></manifest>'
            '<spine><itemref idref="c"/></spine></package>'
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "a.epub", Path(td) / "b.epub"
            build_epub(src, opf, {"c.xhtml": page})
            report = repair_epub(src, dst, flags=RepairFlags(bare_xhtml=True, **flags))
            with zipfile.ZipFile(dst) as z:
                return z.read("c.xhtml").decode("utf-8"), report.fixes

    def test_shell_follows_the_package_version(self):
        import xml.etree.ElementTree as ET

        page = "\ufeff\n<p>A &nbsp;<br>b</p><!-- kept -->\n<p>caf\u00e9</p>"
        for version, doctype in (("2.0", "XHTML 1.1//EN"), ("3.0", "<!DOCTYPE html>")):
            with self.subTest(version=version):
                out, fixes = self._wrap(page, version=version)
                self.assertEqual(fixes["bare_xhtml_wrapped"], 1)
                self.assertIn(doctype, out)
                self.assertIn("<!-- kept -->\n<p>caf\u00e9</p>", out)
                root = ET.fromstring(out)
                ns = "{http://www.w3.org/1999/xhtml}"
                self.assertEqual(root.findtext(f"{ns}head/{ns}title"), "Bread & Salt")
                self.assertEqual(len(root.find(f"{ns}body")), 2)

    def test_documents_text_and_other_media_are_left_alone(self):
        for page in (
            "Plain text <b>first</b>",
            "<html><body><p>x</p></body></html>",
            "<p>x</p></body></html>",
            "<!-- lead --><p>x</p>",
            "<svg></svg>",
        ):
            with self.subTest(page=page):
                self.assertNotIn("bare_xhtml_wrapped", self._wrap(page)[1])
        self.assertNotIn(
            "bare_xhtml_wrapped", self._wrap("<p>x</p>", media="text/html")[1]
        )


class TestArchiveReuse(unittest.TestCase):
    def test_anchor_census_and_writer_share_the_same_transform_result(self):
        with tempfile.TemporaryDirectory() as temp:
            src, dst = Path(temp) / "src.epub", Path(temp) / "dst.epub"
            chapter = '<html><body><p id="live"><a href="#gone">keep</a><img src="cover.jpg" /></p></body></html>'
            write_zip(src, [("chapter.xhtml", chapter), ("cover.jpg", b"image")])
            with (
                patch.object(epub, "_PREPARED_CONTENT_MEMORY_BYTES", 1),
                patch.object(
                    epub, "_content_fix_pipeline", wraps=epub._content_fix_pipeline
                ) as transform,
            ):
                report = repair_epub(
                    src, dst, RepairFlags(strip_anchors=True, img_alt=True)
                )
            self.assertEqual(transform.call_count, 1)
            self.assertEqual(report.fixes.get("img_alt_added"), 1)
            with zipfile.ZipFile(dst) as archive:
                output = archive.read("chapter.xhtml")
            self.assertNotIn(b'href="#gone"', output)
            self.assertIn(b"keep", output)
            self.assertIn(b'alt=""', output)

    def test_budget_evicts_text_and_binary_members_are_not_retained(self):
        with tempfile.TemporaryDirectory() as temp:
            src = Path(temp) / "src.epub"
            write_zip(
                src,
                [
                    ("a.xhtml", b"a" * 45),
                    ("b.xhtml", b"b" * 45),
                    ("img.jpg", b"x" * 20),
                ],
            )
            with (
                EpubArchive(src, cache_bytes=100) as archive,
                patch.object(archive, "open", wraps=archive.open) as opens,
            ):
                for name in (
                    "a.xhtml",
                    "a.xhtml",
                    "b.xhtml",
                    "a.xhtml",
                    "img.jpg",
                    "img.jpg",
                ):
                    self.assertTrue(archive.read(name))
                self.assertEqual(opens.call_count, 5)

    def test_replacement_decode_does_not_satisfy_a_strict_read(self):
        with tempfile.TemporaryDirectory() as temp:
            src = Path(temp) / "src.epub"
            write_zip(src, [("bad.xhtml", b"<p>\xff</p>")])
            with (
                EpubArchive(src) as archive,
                patch.object(archive, "open", wraps=archive.open) as opens,
            ):
                self.assertEqual(
                    archive.read_text("bad.xhtml", errors="replace"), "<p>\ufffd</p>"
                )
                with self.assertRaises(UnicodeDecodeError):
                    archive.read_text("bad.xhtml")
                self.assertEqual(opens.call_count, 1)

    def test_overlapping_text_passes_decompress_each_chapter_once(self):
        with tempfile.TemporaryDirectory() as temp:
            src, dst = Path(temp) / "src.epub", Path(temp) / "dst.epub"
            manifest = "".join(
                f'<item id="d{i}" href="d{i}.xhtml" media-type="application/xhtml+xml"/>'
                for i in range(3)
            )
            spine = "".join(f'<itemref idref="d{i}"/>' for i in range(3))
            package = f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>{manifest}</manifest><spine>{spine}</spine></package>'
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("content.opf", package)
                for i in range(3):
                    z.writestr(f"d{i}.xhtml", CONTENT)
            opens: list[str] = []
            original = zipfile.ZipFile.open

            def observe(archive, member, *args, **kwargs):
                name = (
                    member.filename if isinstance(member, zipfile.ZipInfo) else member
                )
                if archive.filename == str(src) and name.endswith(".xhtml"):
                    opens.append(name)
                return original(archive, member, *args, **kwargs)

            with patch.object(zipfile.ZipFile, "open", observe):
                repair_epub(
                    src,
                    dst,
                    RepairFlags(
                        strip_anchors=True, strip_pagination=True, item_properties=True
                    ),
                )
            self.assertCountEqual(opens, ["d0.xhtml", "d1.xhtml", "d2.xhtml"])


class TestParts(unittest.TestCase):
    def test_opf_unique_id(self):
        self.assertEqual(opf_unique_id(OPF), "urn:uuid:THE-RIGHT-ID")

    def test_sync_ncx_uid(self):
        out, changed = sync_ncx_uid(NCX_BAD, "urn:uuid:THE-RIGHT-ID")
        self.assertTrue(changed)
        self.assertIn('content="urn:uuid:THE-RIGHT-ID"', out)
        # syncing an already-correct uid is a no-op
        _, changed2 = sync_ncx_uid(out, "urn:uuid:THE-RIGHT-ID")
        self.assertFalse(changed2)

    def test_sync_ncx_uid_with_backslash(self):
        # A uid containing backslashes must be inserted literally, not parsed as a
        # regex replacement template (where \1 would be a group reference).
        uid = r"urn:weird\1id"
        out, changed = sync_ncx_uid(NCX_BAD, uid)
        self.assertTrue(changed)
        self.assertIn(f'content="{uid}"', out)

    def test_sync_ncx_uid_prefixed_meta(self):
        # v0.57.1 (issue #22 follow-up): the 2010-era NCX spellings every
        # element as <ncx:meta>; the sync reads and rewrites the dtb:uid
        # there exactly as on the unprefixed shape.
        out, changed = sync_ncx_uid(NCX_BAD_PREFIXED, "urn:uuid:THE-RIGHT-ID")
        self.assertTrue(changed)
        self.assertIn('content="urn:uuid:THE-RIGHT-ID"', out)
        _, changed2 = sync_ncx_uid(out, "urn:uuid:THE-RIGHT-ID")
        self.assertFalse(changed2)

    def test_prefixed_meta_rev_order(self):
        # content before name, under the prefix: the reversed-order matcher
        # carries the same prefix extension.
        ncx = (
            '<ncx:ncx xmlns:ncx="http://www.daisy.org/z3986/2005/ncx/"><ncx:head>'
            '<ncx:meta content="urn:uuid:THE-WRONG-ID" name="dtb:uid"/>'
            "</ncx:head></ncx:ncx>"
        )
        out, changed = sync_ncx_uid(ncx, "urn:uuid:THE-RIGHT-ID")
        self.assertTrue(changed)
        self.assertIn('content="urn:uuid:THE-RIGHT-ID"', out)
        ET.fromstring(out)

    def test_prefixed_meta_no_false_positives(self):
        # A prefixed element whose local name merely starts with "meta"
        # (metadata) is not a dtb:uid carrier, prefix or not.
        ncx = (
            '<p:package xmlns:p="urn:x"><p:head>'
            '<p:metadata name="dtb:uid" content="urn:uuid:THE-WRONG-ID"/>'
            "</p:head></p:package>"
        )
        self.assertEqual(sync_ncx_uid(ncx, "urn:uuid:OTHER"), (ncx, False))

    def test_ncx_uid_mismatch_prefixed(self):
        # The --only ncx selector reads the same matchers: a prefixed-NCX
        # book with a drifted uid is a candidate, an in-sync one is not.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("OEBPS/c1.xhtml", CONTENT)
                z.writestr("OEBPS/toc.ncx", NCX_BAD_PREFIXED)
                z.writestr("OEBPS/content.opf", OPF)
            self.assertTrue(ncx_uid_mismatch(src))
            out, changed = sync_ncx_uid(NCX_BAD_PREFIXED, "urn:uuid:THE-RIGHT-ID")
            self.assertTrue(changed)
            src2 = Path(td) / "synced.epub"
            with zipfile.ZipFile(src2, "w") as z:
                z.writestr("OEBPS/c1.xhtml", CONTENT)
                z.writestr("OEBPS/toc.ncx", out)
                z.writestr("OEBPS/content.opf", OPF)
            self.assertFalse(ncx_uid_mismatch(src2))

    def test_sync_ncx_uid_with_raw_quote_is_valid_xml(self):
        # Issue #222: the OPF identifier is element text, where a raw quote is
        # legal; inserted unescaped into the NCX attribute it produced
        # content="ID "edition A"" (invalid XML), and every further pass
        # re-wrote the prefix span, accumulating another copy. The insertion
        # encodes for the destination quote, so the result parses and a
        # second pass is a fixed point.
        uid = 'ID "edition A"'
        out, changed = sync_ncx_uid(NCX_BAD, uid)
        self.assertTrue(changed)
        ET.fromstring(out)
        self.assertIn('content="ID &quot;edition A&quot;"', out)
        _, changed2 = sync_ncx_uid(out, uid)
        self.assertFalse(changed2)

    def test_sync_ncx_uid_escaped_equal_does_not_fire(self):
        # Issue #222: the OPF's element text carries &amp; and the NCX
        # attribute spells the same ampersand numerically; decoded, the
        # values are equal, so the sync must not fire.
        ncx = '<ncx><head><meta name="dtb:uid" content="ID &#38; X"/></head></ncx>'
        _, changed = sync_ncx_uid(ncx, "ID &amp; X")
        self.assertFalse(changed)

    def test_sync_ncx_uid_escape_carrying_uid_writes_the_value(self):
        # Issue #222 (review finding): the uid arrives as the OPF's
        # SERIALIZED text, so `&amp;` means a literal `&` in the value. The
        # insertion decodes the uid once and encodes the value for the
        # destination quote; escaping the serialized spelling would write
        # `&amp;amp;` (a double-encoded value that never measures equal and
        # re-fires on every pass).
        uid = "ID &amp; X"
        out, changed = sync_ncx_uid(NCX_BAD, uid)
        self.assertTrue(changed)
        ET.fromstring(out)
        self.assertIn('content="ID &amp; X"', out)
        _, changed2 = sync_ncx_uid(out, uid)
        self.assertFalse(changed2)

    def test_ncx_uid_mismatch_compares_decoded_values(self):
        # The --only ncx selector rides the same comparison: a book whose
        # NCX and OPF spell the same ampersand differently is in sync.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            opf = (
                '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="uid">ID &amp; X</dc:identifier>'
                "</metadata></package>"
            )
            ncx = (
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
                '<head><meta name="dtb:uid" content="ID &#38; X"/></head></ncx>'
            )
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("OEBPS/c1.xhtml", CONTENT)
                z.writestr("OEBPS/toc.ncx", ncx)
                z.writestr("OEBPS/content.opf", opf)
            self.assertFalse(ncx_uid_mismatch(src))


class TestManifestIds(unittest.TestCase):
    def test_digit_led_ids_renamed_with_refs(self):
        opf = (
            "<manifest>"
            '<item id="7cgqkgid" href="a.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="24l5xjpf" href="b.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            "</manifest>"
            '<spine toc="ncx">'
            '<itemref idref="7cgqkgid"/><itemref idref="24l5xjpf"/>'
            "</spine>"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 2)
        self.assertIn('id="id_7cgqkgid"', out)
        self.assertIn('idref="id_7cgqkgid"', out)
        self.assertIn('idref="id_24l5xjpf"', out)
        # valid ids and hrefs untouched
        self.assertIn('id="ncx"', out)
        self.assertIn('toc="ncx"', out)
        self.assertIn('href="a.xhtml"', out)

    def test_valid_ids_untouched(self):
        opf = '<item id="chapter1" href="c.xhtml" media-type="x"/>'
        out, n = fix_manifest_ids(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_prefixed_item_id_renamed_with_refs(self):
        # issue #20's prefix blindness extended to fix_manifest_ids' own lane:
        # a <opf:item id="7cgqkgid"> was invisible to the rename while the
        # spine's <itemref idref> was not, so the idref was renamed against a
        # standing id
        opf = (
            "<manifest>"
            '<opf:item id="7cgqkgid" href="a.xhtml" '
            'media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="7cgqkgid"/></spine>'
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn('id="id_7cgqkgid"', out)
        self.assertIn('idref="id_7cgqkgid"', out)

    def test_single_quoted_opf_renames_too(self):
        # reported 2026-09-08: the double-quote-only regex made a
        # single-quoting toolchain a silent count-0 no-op
        opf = (
            "<manifest>"
            "<item id='7cgqkgid' href='a.xhtml' media-type='application/xhtml+xml'/>"
            "</manifest>"
            "<spine><itemref idref='7cgqkgid'/></spine>"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn("id='id_7cgqkgid'", out)
        self.assertIn("idref='id_7cgqkgid'", out)

    def test_colon_id_renamed(self):
        out, n = fix_manifest_ids('<item id="a:b" href="x"/><itemref idref="a:b"/>')
        self.assertEqual(n, 1)
        self.assertIn('id="id_a_b"', out)
        self.assertIn('idref="id_a_b"', out)

    def test_apostrophe_id_renamed_with_refs(self):
        # The Lisey's Story shape (issue #3, 2026-10-06): calibre ids copied
        # from filenames carry an apostrophe, which is not an XML NameChar.
        # epubcheck's message says "without colons", but the original
        # empty/colon/leading-char check passed these ids wholesale, so a
        # full --all sweep left all 163 RSC-005s standing.
        opf = (
            "<manifest>"
            '<item id="Stephen_King_-_Lisey\'s_story22" href="s22.htm" '
            'media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="Stephen_King_-_Lisey\'s_story22"/></spine>'
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn('id="id_Stephen_King_-_Lisey_s_story22"', out)
        self.assertIn('idref="id_Stephen_King_-_Lisey_s_story22"', out)

    def test_space_id_renamed(self):
        out, n = fix_manifest_ids('<item id="a b" href="x"/><itemref idref="a b"/>')
        self.assertEqual(n, 1)
        self.assertIn('id="id_a_b"', out)
        self.assertIn('idref="id_a_b"', out)

    def test_collision_rename_is_deterministic(self):
        # `1:2` and `1_2` are both invalid and both want `id_1_2`. Iterating the id
        # *set* made which one got the `_` prefix depend on the hash seed, so the same
        # book repaired to different bytes from run to run.
        out, n = fix_manifest_ids('<item id="1:2" href="a"/><item id="1_2" href="b"/>')
        self.assertEqual(n, 2)
        self.assertEqual(
            out, '<item id="id_1_2" href="a"/><item id="_id_1_2" href="b"/>'
        )

    def test_fallback_and_cover_meta_references_updated(self):
        # fallback= and the EPUB 2 cover meta point at manifest ids too; leaving them
        # stale would orphan the fallback chain and break Calibre's cover detection.
        opf = (
            '<metadata><meta name="cover" content="31img"/></metadata>'
            "<manifest>"
            '<item id="31img" href="c.jpg" media-type="image/jpeg"/>'
            '<item id="2x" href="a.xhtml" fallback="31img" media-type="x"/>'
            "</manifest>"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 2)
        self.assertIn('id="id_31img"', out)
        self.assertIn('fallback="id_31img"', out)
        self.assertIn('<meta name="cover" content="id_31img"/>', out)


class TestNcxIds(unittest.TestCase):
    def test_uuid_and_colon_ids_renamed(self):
        # The wild form: navPoint ids stamped from UUIDs, which are digit-led.
        ncx = (
            '<navMap><navPoint id="620a6fe8-04fc-4496" playOrder="1"/>'
            "<navPoint id='a:b' playOrder='2'/>"
            '<navPoint id="ok_id" playOrder="3"/></navMap>'
        )
        out, n = fix_ncx_ids(ncx)
        self.assertEqual(n, 2)
        self.assertIn('id="id_620a6fe8-04fc-4496"', out)
        self.assertIn("id='id_a_b'", out)
        self.assertIn('id="ok_id"', out)

    def test_valid_ids_untouched(self):
        ncx = '<navPoint id="navPoint-1" playOrder="1"/>'
        self.assertEqual(fix_ncx_ids(ncx), (ncx, 0))

    def test_collision_rename_is_deterministic(self):
        out, n = fix_ncx_ids('<navPoint id="1:2"/><navPoint id="1_2"/>')
        self.assertEqual(n, 2)
        self.assertEqual(out, '<navPoint id="id_1_2"/><navPoint id="_id_1_2"/>')

    def test_rename_collision_avoided(self):
        # "1x" renames to id_1x, which already exists; the new name must not collide.
        out, n = fix_ncx_ids('<navPoint id="1x"/><navPoint id="id_1x"/>')
        self.assertEqual(n, 1)
        self.assertIn('id="_id_1x"', out)
        self.assertIn('id="id_1x"', out)

    def test_opt_in_via_repair_epub(self):
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
            '<navMap><navPoint id="620a6fe8" playOrder="1"/></navMap></ncx>'
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/toc.ncx", ncx)
            report = repair_epub(src, dst)  # off by default
            self.assertNotIn("fix_ncx_ids", report.fixes)
            report = repair_epub(src, dst, RepairFlags(fix_ids=True))
            self.assertEqual(report.fixes.get("fix_ncx_ids"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIn('id="id_620a6fe8"', z.read("OEBPS/toc.ncx").decode())


class TestPageMap(unittest.TestCase):
    """Phase 10's OPF/NCX edge cases: the non-standard spine page-map
    attribute and the classless NCX <pageList> (both epubcheck rejects on
    older HarperCollins / Anna's Archive conversions)."""

    def test_spine_page_map_stripped_both_quote_styles(self):
        opf = '<spine toc="ncx" page-map="page-map"><itemref idref="a"/></spine>'
        out, n = strip_page_map(opf)
        self.assertEqual(n, 1)
        self.assertEqual(out, '<spine toc="ncx"><itemref idref="a"/></spine>')
        out, n = strip_page_map("<spine page-map='page-map'/>")
        self.assertEqual((out, n), ("<spine/>", 1))

    def test_spine_without_page_map_is_untouched(self):
        opf = '<spine toc="ncx"><itemref idref="a"/></spine>'
        out, n = strip_page_map(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_pagelist_class_injected(self):
        # v0.62.0: the id rides along with the class -- class-only insertion
        # flipped epubcheck into demanding id on the element that just gained
        # the class (the Feel Free finding), while id + class validates clean
        # in both contexts
        ncx = "<pageList><pageTarget/></pageList>"
        out, n = fix_pagelist_class(ncx)
        self.assertEqual(n, 1)
        self.assertEqual(
            out,
            '<pageList id="bindery-pagelist" class="pages"><pageTarget/></pageList>',
        )

    def test_pagelist_id_collision_gets_a_suffix(self):
        ncx = '<navPoint id="bindery-pagelist"/><pageList><pageTarget/></pageList>'
        out, n = fix_pagelist_class(ncx)
        self.assertEqual(n, 1)
        self.assertIn('id="bindery-pagelist-2"', out)

    def test_pagelist_with_existing_id_gains_only_the_class(self):
        ncx = '<pageList id="pl"><pageTarget/></pageList>'
        out, n = fix_pagelist_class(ncx)
        self.assertEqual(n, 1)
        self.assertEqual(
            out, '<pageList class="pages" id="pl"><pageTarget/></pageList>'
        )

    def test_pagelist_with_existing_class_untouched(self):
        ncx = '<pageList class="pages" id="pl"><pageTarget/></pageList>'
        out, n = fix_pagelist_class(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_self_closing_pagelist(self):
        out, n = fix_pagelist_class("<pageList/>")
        self.assertEqual(
            (out, n), ('<pageList id="bindery-pagelist" class="pages"/>', 1)
        )

    def test_opt_in_via_repair_epub(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:THE-RIGHT-ID</dc:identifier>'
            "</metadata>"
            '<spine page-map="page-map"><itemref idref="a"/></spine></package>'
        )
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta name="dtb:uid" content="urn:uuid:THE-RIGHT-ID"/>'
            "</head><pageList><pageTarget/></pageList></ncx>"
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/toc.ncx", ncx)
            report = repair_epub(src, dst)  # off by default
            self.assertNotIn("page_map_stripped", report.fixes)
            self.assertNotIn("pagelist_class_added", report.fixes)
            report = repair_epub(src, dst, RepairFlags(page_map=True))
            self.assertEqual(report.fixes.get("page_map_stripped"), 1)
            self.assertEqual(report.fixes.get("pagelist_class_added"), 1)
            with zipfile.ZipFile(dst) as z:
                opf_out = z.read("OEBPS/content.opf").decode()
                ncx_out = z.read("OEBPS/toc.ncx").decode()
        self.assertNotIn("page-map", opf_out)
        self.assertIn('<pageList id="bindery-pagelist" class="pages">', ncx_out)


class TestStripEpub3Attrs(unittest.TestCase):
    """The attribute half of the 2026-09-02 RSC-005 verdict: scrub the
    EPUB3-only attributes epubcheck rejects on an EPUB2 package."""

    def test_the_three_named_attributes_go(self):
        text = (
            '<package page-progression-direction="ltr"/>'
            '<body epub:type="chapter" aria-label="chapter">'
            "<p>text</p></body>"
        )
        out, n = strip_epub3_attributes(text)
        self.assertEqual(n, 3)
        self.assertEqual(out, "<package/><body><p>text</p></body>")

    def test_single_quoted_values(self):
        out, n = strip_epub3_attributes("<body epub:type='chapter'>x</body>")
        self.assertEqual((out, n), ("<body>x</body>", 1))

    def test_reader_legitimate_attributes_survive(self):
        text = (
            '<input type="text"><section aria-live="polite" hidden="hidden">x</section>'
        )
        out, n = strip_epub3_attributes(text)
        self.assertEqual((out, n), (text, 0))

    def test_aria_label_and_description_references_are_stripped(self):
        text = """<div aria-labelledby="h1 h2" aria-describedby='hint' id="chapter">x</div>"""
        out, n = strip_epub3_attributes(text)
        self.assertEqual((out, n), ('<div id="chapter">x</div>', 2))

    def test_aria_hidden_and_role_now_stripped(self):
        # issue #11: the dominant EPUB3-semantics-on-legacy-package family
        text = '<span role="doc-pagebreak" aria-hidden="true">x</span>'
        out, n = strip_epub3_attributes(text)
        self.assertEqual((out, n), ("<span>x</span>", 2))

    def test_prose_mentioning_the_attributes_survives(self):
        # reported 2026-09-08: the unanchored regex deleted visible prose like
        # `Use epub:type="chapter" here` down to `Use here`, contradicting the
        # fix's own docstring. Only real start tags are edited.
        text = '<p>Use epub:type="chapter" here, readers.</p>'
        out, n = strip_epub3_attributes(text)
        self.assertEqual((out, n), (text, 0))

    def test_cdata_and_comments_are_protected(self):
        text = '<p><![CDATA[if (x) epub:type="chapter"]]></p><!-- aria-label="old" -->'
        out, n = strip_epub3_attributes(text)
        self.assertEqual((out, n), (text, 0))

    def test_multi_line_start_tag_is_still_scrubbed(self):
        text = '<section\n  epub:type="chapter"\n  aria-label="c">\n<p>x</p></section>'
        out, n = strip_epub3_attributes(text)
        self.assertEqual(n, 2)
        self.assertNotIn("epub:type", out)
        self.assertIn("<p>x</p>", out)


class TestPackageVersion(unittest.TestCase):
    """The EPUB2-targeted fixes are licensed by the package version."""

    def test_parses_major(self):
        self.assertEqual(package_version('<package version="2.0"/>'), 2)
        self.assertEqual(package_version("<package version='3.0.1'/>"), 3)
        self.assertEqual(package_version('<package version="1.2"/>'), 1)

    def test_prefixed_package_reads_the_same(self):
        # the issue #20 matcher class: some writers declare
        # `<opf:package version="2.0">`, and the bare-`<package` regex read
        # every such book as unversioned -- the EPUB2-targeted fixes inert
        # while the book's whole error mass is EPUB3-on-EPUB2 (2026-11-23,
        # the Morimoto cookbook: 2,600 findings behind one prefix)
        self.assertEqual(package_version('<opf:package version="2.0"/>'), 2)
        self.assertEqual(
            package_version("<opf:package xmlns:opf='u' version='3.0.1'/>"), 3
        )

    def test_prefixed_epub2_licenses_the_scrub(self):
        opf = (
            '<?xml version="1.0"?><opf:package '
            'xmlns:opf="http://www.idpf.org/2007/opf" '
            'version="2.0" unique-identifier="bookid">'
            "<opf:metadata/><opf:spine/></opf:package>"
        )
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            '<body epub:type="chapter" aria-label="c"><p>x</p></body></html>'
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/c1.xhtml", content)
            report = repair_epub(src, dst, RepairFlags(strip_epub3_attrs=True))
            self.assertEqual(report.fixes.get("epub3_attrs_stripped"), 2)

    def test_prefixed_epub3_stays_licensed_nothing(self):
        opf = (
            '<?xml version="1.0"?><opf:package '
            'xmlns:opf="http://www.idpf.org/2007/opf" '
            'version="3.0" unique-identifier="bookid">'
            "<opf:metadata/><opf:spine/></opf:package>"
        )
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            '<body epub:type="chapter"><p>x</p></body></html>'
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/c1.xhtml", content)
            report = repair_epub(src, dst, RepairFlags(strip_epub3_attrs=True))
            self.assertNotIn("epub3_attrs_stripped", report.fixes)

    def test_unknown_is_none(self):
        self.assertIsNone(package_version(None))
        self.assertIsNone(package_version("<package/>"))
        self.assertIsNone(package_version('<package version="x.y"/>'))

    def test_opt_in_via_repair_epub(self):
        # the package declares EPUB 2: that declaration is what licenses the
        # scrub (an EPUB3 package keeps its legal attributes; see the
        # version-gate test below)
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'version="2.0" unique-identifier="bookid" '
            'page-progression-direction="ltr">'
            "<metadata/><spine/></package>"
        )
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            '<body epub:type="chapter" aria-label="c"><p>x</p></body></html>'
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/c1.xhtml", content)
            report = repair_epub(src, dst)  # off by default
            self.assertNotIn("epub3_attrs_stripped", report.fixes)
            report = repair_epub(src, dst, RepairFlags(strip_epub3_attrs=True))
            self.assertEqual(report.fixes.get("epub3_attrs_stripped"), 3)
            with zipfile.ZipFile(dst) as z:
                opf_out = z.read("OEBPS/content.opf").decode()
                c_out = z.read("OEBPS/c1.xhtml").decode()
        self.assertNotIn("page-progression-direction", opf_out)
        self.assertNotIn("epub:type", c_out)
        self.assertIn("<p>x</p>", c_out)

    def test_epub3_package_is_not_scrubbed(self):
        # reported 2026-09-08: the EPUB2-targeted fixes fired on every book
        # under --all, stripping a legal epub:type="toc" off an EPUB3 nav and
        # silently removing a legal epub:type="chapter". The package version
        # gates them: EPUB 3 keeps its attributes.
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'version="3.0" unique-identifier="bookid">'
            "<metadata/><spine/></package>"
        )
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            '<body epub:type="chapter" aria-label="c"><p>x</p></body></html>'
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/c1.xhtml", content)
            report = repair_epub(src, dst, RepairFlags(strip_epub3_attrs=True))
            self.assertNotIn("epub3_attrs_stripped", report.fixes)
            with zipfile.ZipFile(dst) as z:
                c_out = z.read("OEBPS/c1.xhtml").decode()
        self.assertIn('epub:type="chapter"', c_out)
        self.assertIn('aria-label="c"', c_out)

    def test_unknown_package_version_licenses_nothing(self):
        # a missing or unparseable package version leaves the EPUB2-targeted
        # fixes unlicensed: EPUB2-ness must be proven, not assumed
        for opf in (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
            "<metadata/><spine/></package>",
            '<?xml version="1.0"?><package version="x.y"><metadata/></package>',
        ):
            with tempfile.TemporaryDirectory() as td:
                src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
                with zipfile.ZipFile(src, "w") as z:
                    z.writestr("mimetype", "application/epub+zip")
                    z.writestr("OEBPS/content.opf", opf)
                    z.writestr(
                        "OEBPS/c1.xhtml",
                        '<html xmlns="http://www.w3.org/1999/xhtml">'
                        '<body epub:type="chapter"><p>x</p></body></html>',
                    )
                report = repair_epub(src, dst, RepairFlags(strip_epub3_attrs=True))
                self.assertNotIn("epub3_attrs_stripped", report.fixes)


class TestVersionGateKeepsFlagsIntact(unittest.TestCase):
    """The package-version gate copies the flags (dataclasses.replace)
    instead of mutating them: one EPUB3 book in a sweep must not switch
    the EPUB2-targeted fixes off for every later book. The in-place
    mutation regression class of 2026-09-08, pinned on the caller's
    object because no report key can see it. Also pins both gated fields
    decoupling: a regression that neutralizes only one of the pair must
    still fail here (the downgrade half on an EPUB3 package)."""

    EPUB3_OPF = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" '
        'version="3.0" unique-identifier="bookid">'
        "<metadata/><spine/></package>"
    )
    EPUB3_CONTENT = (
        '<?xml version="1.0"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        '<body epub:type="chapter" aria-label="c" aria-labelledby="h" aria-describedby="d">'
        "<figure><figcaption>cap</figcaption></figure><p>x</p></body></html>"
    )

    def _repair(self, dst):
        src = dst.with_name("in.epub")
        with zipfile.ZipFile(src, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/content.opf", self.EPUB3_OPF)
            z.writestr("OEBPS/c1.xhtml", self.EPUB3_CONTENT)
        return src

    def test_gate_does_not_mutate_the_callers_flags(self):
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "out.epub"
            src = self._repair(dst)
            flags = RepairFlags(strip_epub3_attrs=True, downgrade_epub3=True)
            repair_epub(src, dst, flags)
        self.assertTrue(flags.strip_epub3_attrs, "gate mutated the caller's flags")
        self.assertTrue(flags.downgrade_epub3, "gate mutated the caller's flags")

    def test_both_epub2_fixes_stay_inert_on_an_epub3_package(self):
        # the replace() line neutralizes the pair together; a regression
        # that decouples them (one field replaced, one mutated to respect
        # the caller's True) re-enables the mutated half on EPUB3 books
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "out.epub"
            src = self._repair(dst)
            report = repair_epub(
                src, dst, RepairFlags(strip_epub3_attrs=True, downgrade_epub3=True)
            )
            self.assertNotIn("epub3_attrs_stripped", report.fixes)
            self.assertNotIn("epub3_tags_downgraded", report.fixes)
            with zipfile.ZipFile(dst) as z:
                c_out = z.read("OEBPS/c1.xhtml").decode()
        self.assertIn('epub:type="chapter"', c_out)
        self.assertIn("<figure>", c_out)
        self.assertIn('aria-labelledby="h"', c_out)
        self.assertIn('aria-describedby="d"', c_out)


class TestEpub2ContentModel(unittest.TestCase):
    def _repair(self, body):
        from bindery._epub2_markup import repair_markup

        text = f'<html xmlns="http://www.w3.org/1999/xhtml"><body>{body}</body></html>'
        return repair_markup(text, wrap_quotes=True, move_anchors=True)

    def test_wraps_separate_inline_runs_without_reserializing(self):
        out, counts = self._repair(
            '<blockquote class="quote">É&amp;<em>x</em><p>keep</p>'
            '<![CDATA[<phrase>]]><img src="x.jpg"/></blockquote>'
        )
        self.assertIn(
            '<blockquote class="quote"><div>É&amp;<em>x</em></div><p>keep</p>'
            '<div><![CDATA[<phrase>]]><img src="x.jpg"/></div></blockquote>',
            out,
        )
        self.assertEqual(counts, {"blockquote_inline_runs_wrapped": 2})

    def test_moves_only_empty_unique_filepos_anchors_into_the_preceding_cell(self):
        out, counts = self._repair(
            '<a href="#filepos12">Jump</a><table><tr><td>one</td></tr>'
            '<a id="filepos12"></a><a id="filepos34"></a><tr><td>two</td></tr>'
            '<a id="filepos56">keep</a></table><p id="filepos34">other</p>'
        )
        self.assertIn('<td>one<a id="filepos12"></a></td>', out)
        self.assertIn('</tr><a id="filepos34"></a><tr>', out)
        self.assertIn('</tr><a id="filepos56">keep</a>', out)
        self.assertIn('href="#filepos12"', out)
        self.assertEqual(counts, {"table_filepos_anchors_relocated": 1})

    def test_both_repairs_are_inert_outside_epub2(self):
        flags = RepairFlags(wrap_blockquote_inline=True, relocate_table_filepos=True)
        content = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            "<blockquote>text</blockquote><table><tr><td>one</td></tr>"
            '<a id="filepos12"></a></table></body></html>'
        )
        for version in ("3.0", ""):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "source.epub"
                dst = Path(tmp) / "repaired.epub"
                with zipfile.ZipFile(src, "w") as z:
                    z.writestr("mimetype", "application/epub+zip")
                    z.writestr("OEBPS/content.opf", f'<package version="{version}"/>')
                    z.writestr("OEBPS/book.xhtml", content)
                report = repair_epub(src, dst, flags)
                self.assertNotIn("blockquote_inline_runs_wrapped", report.fixes)
                self.assertNotIn("table_filepos_anchors_relocated", report.fixes)
                with zipfile.ZipFile(dst) as z:
                    self.assertEqual(z.read("OEBPS/book.xhtml").decode(), content)

    def test_refuses_unparseable_markup_and_an_internal_dtd(self):
        for text in (
            "<html><blockquote>text</html>",
            '<!DOCTYPE html [<!ENTITY word "text">]><html><blockquote>&word;</blockquote></html>',
        ):
            with self.subTest(text=text):
                from bindery._epub2_markup import repair_markup

                self.assertEqual(
                    repair_markup(text, wrap_quotes=True, move_anchors=True),
                    (text, {}),
                )


class TestBodyRunsAndAnchors(unittest.TestCase):
    """Issues #270, #273 and #274: direct-body inline content and nested anchors."""

    def _run(self, body, css="", **repairs):
        from bindery._epub2_markup import repair_markup, style_hazards

        text = f'<html xmlns="http://www.w3.org/1999/xhtml"><body>{body}</body></html>'
        out, counts = repair_markup(text, hazards=lambda: style_hazards(css), **repairs)
        again, more = repair_markup(out, hazards=lambda: style_hazards(css), **repairs)
        self.assertEqual((again, more), (out, {}), "not idempotent")
        return out[len(text) - len(body) - 14 : -14], sum(counts.values())

    def _check(self, cases, **repairs):
        for body, expected, count in cases:
            with self.subTest(body=body):
                self.assertEqual(self._run(body, **repairs), (expected or body, count))

    def test_body_runs_are_wrapped_whole(self):
        self._check(
            (
                (
                    "<p>A</p><br/><i>E</i> Plain <p>O</p>",
                    "<p>A</p><div><br/><i>E</i> Plain </div><p>O</p>",
                    1,
                ),
                ("x<p>A</p>y", "<div>x</div><p>A</p><div>y</div>", 2),
                ("<p>A</p>\u00a0<p>B</p>", "<p>A</p><div>\u00a0</div><p>B</p>", 1),
                ("<p>A</p>&#160;<hr/>", "<p>A</p><div>&#160;</div><hr/>", 1),
                (
                    "a<!-- c --><![CDATA[<b>]]><u>d</u><p>B</p>",
                    "<div>a<!-- c --><![CDATA[<b>]]><u>d</u></div><p>B</p>",
                    1,
                ),
                ('<a id="k"/><p>B</p>', '<div><a id="k"/></div><p>B</p>', 1),
                ("<p>A</p>\n <!-- c -->\n<p>B</p>", None, 0),
                ("t<script>x</script>", None, 0),
                ("t<video/>u", None, 0),
            ),
            wrap_body=True,
        )

    def test_body_and_blockquote_runs_compose(self):
        out, n = self._run(
            "a<blockquote>b</blockquote>c", wrap_body=True, wrap_quotes=True
        )
        self.assertEqual(
            out,
            "<div>a</div><blockquote><div>b</div></blockquote><div>c</div>",
        )
        self.assertEqual(n, 3)

    def test_an_undeclared_entity_counts_as_text(self):
        from bindery._epub2_markup import repair_markup

        text = (
            '<!DOCTYPE html PUBLIC "x" "x.dtd"><html><body><p>A</p>&thing;'
            "<p>B</p></body></html>"
        )
        out, counts = repair_markup(text, wrap_body=True)
        self.assertIn("<div>&thing;</div>", out)
        self.assertEqual(counts, {"body_inline_runs_wrapped": 1})

    def test_only_bare_empty_direct_anchors_are_removed(self):
        self._check(
            (
                ("<p>A</p><a/>\n<a></a><p>B</p>", "<p>A</p>\n<p>B</p>", 2),
                ("<p>A</p><a > </a >", "<p>A</p>", 1),
                ('<p>A</p><a id="k"/>', None, 0),
                ('<p>A</p><a href="#t"/>', None, 0),
                ("<p>A</p><a>t</a>", None, 0),
                ("<p>A</p><a><!-- c --></a>", None, 0),
                ("<p>A</p><a/> tail<p>B</p>", None, 0),
                ("<p><a/>A</p>", None, 0),
                ("<p>A</p><a/><script>x</script>", None, 0),
            ),
            drop_anchors=True,
        )

    def test_a_target_only_anchor_becomes_a_span(self):
        link = '<a href="#d">Read</a>'
        self._check(
            (
                (
                    '<p><a href="#t"><a id="p3"/>A</a></p>',
                    '<p><a href="#t"><span id="p3"/>A</a></p>',
                    1,
                ),
                (
                    '<p><a href=\'#t\'><b><a name="p" id="p"></a>A</b></a></p>',
                    "<p><a href='#t'><b><span id=\"p\"></span>A</b></a></p>",
                    1,
                ),
                (
                    f'<p><a id="s">{link}</a></p>',
                    f'<p><span id="s">{link}</span></p>',
                    1,
                ),
                (f'<p><a id="s">text {link}</a></p>', None, 0),
                (f'<p><a href="#x">{link}</a></p>', None, 0),
                ('<p><a href="#t"><a id="p">B</a></a></p>', None, 0),
                ('<p id="p"><a href="#t"><a id="p"/>A</a></p>', None, 0),
                ('<p><a href="#t"><a id="p" class="c"/>A</a></p>', None, 0),
                ('<p><a href="#t"><a id="p" name="q"/>A</a></p>', None, 0),
                ('<p><a href="#t">x</a><a id="p"/></p>', None, 0),
            ),
            nested_anchors=True,
        )

    def test_stylesheets_that_would_show_the_change_refuse_it(self):
        safe = (
            "a { color: blue; text-decoration: none } p { margin: 1em }",
            "* { margin: 0; padding: 0 } div { margin: 0 auto; display: block }",
            "div, span, a { border: 0; font-size: 100%; font: inherit; float: none }",
            "span, a { display: inline; vertical-align: baseline }",
            "a.note { padding: 1em } a:link { border: 1px solid } div.c { margin: 2em }",
            "/* a + b { display: block } */ @media print { p { color: red } }",
        )
        drop = ("<p>A</p><a/><p>B</p>", {"drop_anchors": True})
        wrap = ("<p>A</p>t<p>B</p>", {"wrap_body": True})
        nest = ('<p><a href="#t"><a id="p"/>A</a></p>', {"nested_anchors": True})
        wrapped = ('<p><a id="p"><a href="#t">A</a></a></p>', {"nested_anchors": True})
        for css in safe:
            for body, flags in (drop, wrap, nest):
                with self.subTest(css=css, flags=flags):
                    self.assertEqual(self._run(body, css, **flags)[1], 1)
        for css, blocked in (
            ('a:empty:before { content: "}" }', (drop, nest)),
            ("a { padding-left: 2px }", (drop, nest, wrapped)),
            ("@media screen { a { display: list-item } }", (drop, nest)),
            ("p + p { text-indent: 1em }", (drop, wrap)),
            ("p:first-child { margin: 0 }", (drop, wrap)),
            ("body > p { color: red }", (drop, wrap)),
            ("div { margin: 1em }", (wrap,)),
            ("DIV b { color: red }", (wrap,)),
            ("* { padding: 1px }", (drop, wrap, nest)),
            ("span { color: red }", (nest, wrapped)),
            ("span { display: none }", (nest, wrapped)),
            ("span { display: block }", (nest, wrapped)),
            ("a { display: block }", (drop, nest, wrapped)),
            ("span, div { font-size: 0 }", (nest, wrapped, wrap)),
            ("div { font-weight: normal }", (wrap,)),
            ("div { text-indent: 0 }", (wrap,)),
            ("div { margin: inherit }", (wrap,)),
            ("a { font-size: 80% }", (wrapped,)),
        ):
            for body, flags in blocked:
                with self.subTest(css=css, body=body):
                    self.assertEqual(self._run(body, css, **flags), (body, 0))

    def test_book_stylesheets_and_the_package_version_are_honoured(self):
        from tests.helpers import build_epub

        page = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>{}'
            '</head><body><p><a href="#p"><a id="p"/>A</a></p><a/><p>B</p>t</body></html>'
        )
        flags = RepairFlags(
            wrap_body_inline=True, strip_empty_anchors=True, nested_anchors=True
        )
        counters = (
            "nested_anchors_rewritten",
            "empty_body_anchors_removed",
            "body_inline_runs_wrapped",
        )
        blocker = "a, span, div { border: 1px solid }"
        for version, css, style, expected in (
            ("2.0", "", "", [1, 1, 1]),
            ("3.0", "", "", [1, 0, 0]),
            ("2.0", blocker, "", [0, 0, 0]),
            ("2.0", "", f"<style>{blocker}</style>", [0, 0, 0]),
        ):
            opf = (
                f'<package xmlns="http://www.idpf.org/2007/opf" version="{version}">'
                '<manifest><item id="c" href="c.xhtml" '
                'media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c"/></spine></package>'
            )
            with (
                self.subTest(version=version, css=css, style=style),
                tempfile.TemporaryDirectory() as td,
            ):
                src, dst = Path(td) / "a.epub", Path(td) / "b.epub"
                build_epub(src, opf, {"c.xhtml": page.format(style), "s.css": css})
                fixes = repair_epub(src, dst, flags=flags).fixes
                self.assertEqual([fixes.get(c, 0) for c in counters], expected)


class TestLegacyMarkup(unittest.TestCase):
    """Issues #280, #285 and #287: HTML 4 markup in EPUB 2 documents."""

    def _run(self, body, css=""):
        from bindery._epub2_markup import convert_legacy_markup, style_hazards

        text = f'<html xmlns="http://www.w3.org/1999/xhtml"><body>{body}</body></html>'
        out, counts = convert_legacy_markup(text, lambda: style_hazards(css))
        self.assertEqual(
            convert_legacy_markup(out, lambda: style_hazards(css)), (out, {})
        )
        return out[len(text) - len(body) - 14 : -14], sum(counts.values())

    def test_each_form_keeps_its_meaning(self):
        through, under = (
            f"text-decoration: {v}" for v in ("line-through", "underline")
        )
        for body, expected, count in (
            (
                "<p>a <strike>b</strike> <s id='k'>c</s><u/></p>",
                f'<p>a <span style="{through}">b</span> '
                f"<span style=\"{through}\" id='k'>c</span>"
                f'<span style="{under}"/></p>',
                3,
            ),
            (
                "<p><u style='color:red' class=\"x\">b</u></p>",
                f"<p><span style='{under}; color:red' class=\"x\">b</span></p>",
                1,
            ),
            ('<div type="titlepage"><p>a</p></div>', "<div><p>a</p></div>", 1),
            (
                '<div hidden="hidden" class="c">a</div>',
                '<div style="display: none" class="c">a</div>',
                1,
            ),
            (
                '<p>a<br clear="all"/>b<br class="q" clear=\'left\' /></p>',
                '<p>a<br style="clear: both"/>b<br style="clear: left" class="q" /></p>',
                2,
            ),
            ('<p>a<br clear="none"/></p>', "<p>a<br/></p>", 1),
            ('<ol start="1"><li>a</li></ol>', "<ol><li>a</li></ol>", 1),
            ('<p><a name="t">a</a></p>', '<p><a id="t">a</a></p>', 1),
            ('<p><a id="t" name="t"/>a</p>', '<p><a id="t"/>a</p>', 1),
        ):
            with self.subTest(body=body):
                self.assertEqual(self._run(body), (expected, count))

    def test_forms_without_a_faithful_equivalent_stay(self):
        for body in (
            '<ol start="3"><li>a</li></ol>',
            '<ol type="a"><li>a</li></ol>',
            '<p><a href="x" type="text/plain">a</a></p>',
            '<div hidden="until-found">a</div>',
            '<div hidden="hidden" style="display: block">a</div>',
            '<p><br clear="sideways"/></p>',
            '<p id="t"><a name="t">a</a></p>',
            '<p><a name="t">a</a><a name="t">b</a></p>',
            '<p><a id="u" name="t">a</a></p>',
            '<p><a name="1 2">a</a></p>',
            "<p><!-- <strike>a</strike> --><![CDATA[<u>b</u>]]></p>",
            "<div><strike>a</strike><script>x</script></div>",
        ):
            with self.subTest(body=body):
                self.assertEqual(self._run(body), (body, 0))

    def test_a_stylesheet_that_could_tell_the_difference_refuses(self):
        strike = '<p><strike class="c">a</strike></p>'
        hidden = '<div hidden="" class="c">a</div>'
        clear = '<p><br clear="all" id="b"/></p>'
        for css, body in (
            ("strike { color: red }", strike),
            ("p strike.x { color: red }", strike),
            (".c { text-decoration: none }", strike),
            ("span { color: red }", strike),
            (".C { display: block }", hidden),
            ("div { display: block }", hidden),
            ("* { display: block }", hidden),
            ("[hidden] { display: block !important }", hidden),
            ("#b { clear: none }", clear),
            ("br[clear=all] { height: 1em }", clear),
            ('[epub|type~="x"] { color: red }', '<div type="x">a</div>'),
            ("a[name] { color: red }", '<p><a name="t">a</a></p>'),
        ):
            with self.subTest(css=css):
                self.assertEqual(self._run(body, css), (body, 0))
        unrelated = (
            ".other { text-decoration: none; display: block; clear: none } "
            "p + p { margin: 0 } .c { color: red }"
        )
        for body in (strike, hidden, clear):
            with self.subTest(body=body):
                self.assertEqual(self._run(body, unrelated)[1], 1)

    def test_only_an_epub2_package_is_converted(self):
        from tests.helpers import build_epub

        page = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head>'
            "<body><p><s>a</s></p></body></html>"
        )
        for version, expected in (("2.0", 1), ("3.0", 0)):
            opf = (
                f'<package xmlns="http://www.idpf.org/2007/opf" version="{version}">'
                '<manifest><item id="c" href="c.xhtml" '
                'media-type="application/xhtml+xml"/></manifest></package>'
            )
            with self.subTest(version=version), tempfile.TemporaryDirectory() as td:
                src, dst = Path(td) / "a.epub", Path(td) / "b.epub"
                build_epub(src, opf, {"c.xhtml": page})
                fixes = repair_epub(src, dst, RepairFlags(legacy_markup=True)).fixes
                self.assertEqual(fixes.get("legacy_elements_styled", 0), expected)


class TestLandmarkDuplicates(unittest.TestCase):
    """Issue #281: a repeated entry in the EPUB 3 landmarks list."""

    def _run(self, items, kind="landmarks", head=""):
        from bindery._epub2_markup import dedupe_landmarks

        text = (
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            f'xmlns:epub="http://www.idpf.org/2007/ops">{head}<body>'
            f'<nav epub:type="{kind}"><ol>{items}</ol></nav></body></html>'
        )

        def resolve(href):
            return href.strip().removeprefix("./") or None

        out, n = dedupe_landmarks(text, resolve)
        self.assertEqual(dedupe_landmarks(out, resolve), (out, 0))
        return out.split("<ol>", 1)[1].rsplit("</ol>", 1)[0], n

    ITEM = '<li><a epub:type="cover" href="c.xhtml">Front  cover</a></li>'

    def test_only_later_repeats_go(self):
        same = (
            self.ITEM,
            '<li><a href="./c.xhtml" epub:type=" cover ">Front\ncover</a></li>',
        )
        for repeat in same:
            with self.subTest(repeat=repeat):
                items = self.ITEM + "\n  " + repeat + "\n"
                self.assertEqual(self._run(items), (self.ITEM + "\n", 1))
        self.assertEqual(self._run(self.ITEM * 3), (self.ITEM, 2))

    def test_any_difference_keeps_both(self):
        for other in (
            self.ITEM.replace("c.xhtml", "d.xhtml"),
            self.ITEM.replace("c.xhtml", "c.xhtml#a"),
            self.ITEM.replace('"cover"', '"titlepage"'),
            self.ITEM.replace("Front", "Back"),
            self.ITEM.replace("<a ", '<a id="k" '),
            self.ITEM.replace("<li>", '<li class="x">'),
            self.ITEM.replace("</li>", f"<ol>{self.ITEM}</ol></li>"),
            self.ITEM.replace(' epub:type="cover"', ""),
        ):
            with self.subTest(other=other):
                self.assertEqual(self._run(self.ITEM + other), (self.ITEM + other, 0))

    def test_other_navigation_and_scripts_stay(self):
        twice = self.ITEM * 2
        self.assertEqual(self._run(twice, kind="toc"), (twice, 0))
        self.assertEqual(self._run(twice, head="<head><script/></head>"), (twice, 0))
        self.assertEqual(self._run(f"<!-- {twice} -->")[1], 0)


class TestNavAriaName(unittest.TestCase):
    """Issue #409: a nav in the navigation document may not carry an ARIA name.

    EPUBCheck 5.4.0 allows only `aria-expanded` there, so the name moves into
    the nav's `title`, which the schema does allow and which supplies the same
    author-level name.
    """

    HEAD = (
        '<html xmlns="http://www.w3.org/1999/xhtml"'
        ' xmlns:epub="http://www.idpf.org/2007/ops"><head><title>t</title></head><body>'
    )
    TAIL = "</body></html>"
    TOC = (
        '<nav epub:type="toc" aria-labelledby="toc"><h1 id="toc">Contents</h1>'
        '<ol><li><a href="c1.xhtml">One</a></li></ol></nav>'
    )

    def _run(self, body, css="", tail=TAIL):
        from bindery._epub2_markup import fix_nav_aria_name, style_hazards

        text = self.HEAD + body + tail
        out, n = fix_nav_aria_name(text, lambda: style_hazards(css))
        self.assertEqual(fix_nav_aria_name(out, lambda: style_hazards(css)), (out, 0))
        return out, n

    def test_the_name_moves_into_title(self):
        out, n = self._run(self.TOC)
        self.assertEqual(n, 1)
        self.assertIn('<nav epub:type="toc" title="Contents">', out)
        self.assertNotIn("aria-labelledby", out)

    def test_the_navigation_links_and_structure_stay(self):
        out, _ = self._run(self.TOC)
        self.assertIn(
            '<h1 id="toc">Contents</h1><ol><li><a href="c1.xhtml">One</a></li></ol>',
            out,
        )
        self.assertIn('id="toc"', out)

    def test_aria_label_moves_too(self):
        out, n = self._run('<nav epub:type="toc" aria-label="Contents"><ol/></nav>')
        self.assertEqual(n, 1)
        self.assertIn('title="Contents"', out)
        self.assertNotIn("aria-label=", out)

    def test_other_aria_and_attributes_stay(self):
        body = (
            '<nav epub:type="toc" aria-labelledby="toc" class="k" lang="en">'
            '<h1 id="toc">Contents</h1>'
            '<ol><li><a href="c1.xhtml" aria-describedby="d" title="One">One</a></li></ol>'
            '</nav><p aria-hidden="true">x</p>'
        )
        out, n = self._run(body)
        self.assertEqual(n, 1)
        self.assertIn('class="k" lang="en"', out)
        self.assertIn('aria-describedby="d" title="One"', out)
        self.assertIn('<p aria-hidden="true">x</p>', out)

    def test_a_missing_target_stays(self):
        body = '<nav epub:type="toc" aria-labelledby="nope"><h1 id="toc">C</h1></nav>'
        self.assertEqual(self._run(body)[1], 0)

    def test_a_duplicated_target_stays(self):
        body = (
            '<nav epub:type="toc" aria-labelledby="toc"><h1 id="toc">C</h1>'
            '<p id="toc">Other</p></nav>'
        )
        self.assertEqual(self._run(body)[1], 0)

    def test_an_existing_title_stays(self):
        body = (
            '<nav epub:type="toc" aria-labelledby="toc" title="Already">'
            '<h1 id="toc">Contents</h1></nav>'
        )
        out, n = self._run(body)
        self.assertEqual(n, 0)
        self.assertIn('title="Already"', out)

    def test_both_attributes_at_once_stay(self):
        body = (
            '<nav epub:type="toc" aria-labelledby="toc" aria-label="L">'
            '<h1 id="toc">Contents</h1></nav>'
        )
        self.assertEqual(self._run(body)[1], 0)

    def test_multiple_idrefs_join_in_order(self):
        body = (
            '<nav epub:type="toc" aria-labelledby="t1  t2"><h1 id="t1">Part</h1>'
            '<h2 id="t2">One</h2></nav>'
        )
        out, n = self._run(body)
        self.assertEqual(n, 1)
        self.assertIn('title="Part One"', out)

    def test_a_reference_to_the_nav_or_an_ancestor_stays(self):
        for body in (
            '<nav epub:type="toc" id="self" aria-labelledby="self"><ol/></nav>',
            '<div id="wrap"><nav epub:type="toc" aria-labelledby="wrap">'
            "<ol/></nav></div>",
        ):
            with self.subTest(body=body):
                self.assertEqual(self._run(body)[1], 0)

    def test_an_empty_target_stays(self):
        body = '<nav epub:type="toc" aria-labelledby="toc"><h1 id="toc"> </h1></nav>'
        self.assertEqual(self._run(body)[1], 0)

    def test_a_script_document_stays(self):
        body = self.TOC + "<script>x()</script>"
        self.assertEqual(self._run(body)[1], 0)

    def test_a_stylesheet_selecting_the_attribute_stays(self):
        self.assertEqual(
            self._run(self.TOC, css="nav[aria-labelledby]{color:red}")[1], 0
        )
        self.assertEqual(self._run(self.TOC, css="nav[title]{color:red}")[1], 0)

    def test_two_navs_each_move(self):
        body = self.TOC + (
            '<nav epub:type="landmarks" aria-label="Landmarks"><ol>'
            '<li><a href="c1.xhtml">One</a></li></ol></nav>'
        )
        out, n = self._run(body)
        self.assertEqual(n, 2)
        self.assertIn('title="Contents"', out)
        self.assertIn('title="Landmarks"', out)

    def test_a_quoted_name_picks_the_other_quote(self):
        body = (
            '<nav epub:type="toc" aria-labelledby="toc">'
            '<h1 id="toc">The "Best" of It</h1></nav>'
        )
        out, n = self._run(body)
        self.assertEqual(n, 1)
        self.assertIn("title='The \"Best\" of It'", out)

    def test_markup_inside_the_target_is_not_part_of_the_name(self):
        body = (
            '<nav epub:type="toc" aria-labelledby="toc">'
            '<h1 id="toc">Contents <span>and</span> index</h1></nav>'
        )
        out, n = self._run(body)
        self.assertEqual(n, 1)
        self.assertIn('title="Contents and index"', out)

    def test_decoded_entities_are_escaped_in_title(self):
        from xml.etree import ElementTree as ET

        for body, expected in (
            ('<nav aria-label="A &amp; B &lt;x&gt;"/>', "A & B <x>"),
            ('<nav aria-label="&quot;A&apos;s &amp; B&quot;"/>', '"A\'s & B"'),
            (
                '<nav aria-labelledby="x"><h1 id="x">A &amp; B &lt;x&gt;</h1></nav>',
                "A & B <x>",
            ),
        ):
            with self.subTest(body=body):
                out, n = self._run(body)
                self.assertEqual(n, 1)
                nav = ET.fromstring(out).find(".//{http://www.w3.org/1999/xhtml}nav")
                self.assertEqual(nav.get("title"), expected)

    def test_inline_text_preserves_adjacency(self):
        out, n = self._run(
            '<nav aria-labelledby="x"><h1 id="x">Wi<em>ki</em> &amp; More</h1></nav>'
        )
        self.assertEqual(n, 1)
        self.assertIn('title="Wiki &amp; More"', out)

    def test_ambiguous_accessible_names_are_left_alone(self):
        for label in (
            '<h1 id="x" aria-label="Else">Text</h1>',
            '<h1 id="x">A<span aria-hidden="true"> hidden</span></h1>',
            '<h1 id="x">A<img alt="image" src="a.png"/></h1>',
            '<h1 id="x"><span style="display:none">Hidden</span>Text</h1>',
            '<a name="x">Legacy named anchor</a>',
        ):
            with self.subTest(label=label):
                body = '<nav aria-labelledby="x">' + label + "</nav>"
                self.assertEqual(self._run(body)[1], 0)
        self.assertEqual(self._run(self.TOC, css="h1::before{content: 'A'}")[1], 0)
        self.assertEqual(self._run(self.TOC, css="h1{display:none}")[1], 0)
        self.assertEqual(
            self._run('<nav aria-labelledby="x x"><h1 id="x">A</h1></nav>')[1],
            0,
        )

    def test_a_name_too_long_to_be_a_name_stays(self):
        long_name = "x" * 201
        body = (
            f'<nav epub:type="toc" aria-labelledby="toc">'
            f'<h1 id="toc">{long_name}</h1></nav>'
        )
        self.assertEqual(self._run(body)[1], 0)


class TestBodyRole(unittest.TestCase):
    """Issue #282: a section role on an EPUB 3 body."""

    NS = ' xmlns:epub="http://www.idpf.org/2007/ops"'

    def _run(self, attrs, root=NS, inner='<p role="doc-tip">a</p>', css=""):
        from bindery._epub2_markup import fix_body_role, style_hazards

        text = (
            f'<html xmlns="http://www.w3.org/1999/xhtml"{root}>'
            f"<body{attrs}>{inner}</body></html>"
        )
        out, n = fix_body_role(text, lambda: style_hazards(css))
        self.assertEqual(fix_body_role(out, lambda: style_hazards(css)), (out, 0))
        self.assertTrue(out.endswith(f">{inner}</body></html>"))
        return out.split("<body", 1)[1][: -len(f">{inner}</body></html>")], n

    def test_the_meaning_moves_to_epub_type(self):
        for before, after in (
            (
                ' epub:type="dedication" role="doc-dedication"',
                ' epub:type="dedication"',
            ),
            (" role='doc-chapter' id='b'", " epub:type=\"chapter\" id='b'"),
            (
                ' role="doc-chapter" epub:type="bodymatter"',
                ' epub:type="bodymatter chapter"',
            ),
            (' role="doc-part doc-part"', ' epub:type="part"'),
        ):
            with self.subTest(before=before):
                self.assertEqual(self._run(before), (after, 1))
        self.assertEqual(
            self._run(' role="doc-toc"', root=""), (f'{self.NS} epub:type="toc"', 1)
        )
        other = ' xmlns:o="http://www.idpf.org/2007/ops"'
        self.assertEqual(
            self._run(' o:type="toc" role="doc-index"', root=other),
            (' o:type="toc index"', 1),
        )

    def test_valid_unknown_or_observable_roles_stay(self):
        for attrs, kw in (
            (' role="document"', {}),
            (' role=""', {}),
            (' role="main"', {}),
            (' role="doc-chapter main"', {}),
            (' role="doc-pagebreak"', {}),
            (' class="role"', {}),
            (' role="doc-toc"', {"inner": "<p>a</p><script/>"}),
            (' role="doc-toc"', {"css": "[role=doc-toc] { color: red }"}),
            (' role="doc-toc"', {"css": "[epub|type~=toc] { color: red }"}),
            (' role="doc-toc"', {"root": ' xmlns:epub="urn:x"'}),
        ):
            with self.subTest(attrs=attrs, kw=kw):
                self.assertEqual(self._run(attrs, **kw), (attrs, 0))


class TestOrphanPrefixes(unittest.TestCase):
    """Issue #271: an epub:prefix left behind by the semantic scrub."""

    DECL = ' epub:prefix="z3998: http://example.org/z#"'

    def test_removed_only_once_nothing_uses_it(self):
        def page(attrs="", head=""):
            return f"<html{self.DECL}><head>{head}</head><body><p{attrs}>epub:prefix</p></body></html>"

        out, n = epub.strip_orphan_prefixes(page())
        self.assertEqual((out, n), (page().replace(self.DECL, ""), 1))
        self.assertEqual(epub.strip_orphan_prefixes(out), (out, 0))
        for kept in (
            page(' property="other z3998:note"'),
            page(head="<script/>"),
            page(head="<style>[epub|prefix] { color: red }</style>"),
            f"<html><!-- <p{self.DECL}/> --></html>",
        ):
            with self.subTest(kept=kept):
                self.assertEqual(epub.strip_orphan_prefixes(kept), (kept, 0))
        self.assertEqual(
            epub.strip_orphan_prefixes(page(), frozenset({"attr:prefix"}))[1], 0
        )


class TestOpfDates(unittest.TestCase):
    """Issue #287: the separator between a dc:date's date and time."""

    def _fix(self, value, tag="dc:date"):
        out, n = epub.fix_opf_dates(f"<m><{tag} a='b'>{value}</{tag}></m>")
        return out.split("'>")[1].split("</")[0], n

    def test_only_the_separator_changes(self):
        for value, expected in (
            ("2003-03-04 00:00:00-08:00", "2003-03-04T00:00:00-08:00"),
            (" 2003-03-04  23:59Z ", " 2003-03-04T23:59Z "),
            ("2003-03-04 10:00:00.25+05:30", "2003-03-04T10:00:00.25+05:30"),
        ):
            with self.subTest(value=value):
                self.assertEqual(self._fix(value), (expected, 1))
                self.assertEqual(self._fix(expected), (expected, 0))

    def test_uncertain_or_valid_values_stay(self):
        for value in (
            "2003-03-04",
            "2003-03-04T00:00:00Z",
            "2003-03-04 00:00:00",
            "2003-03-04 00:00:00 -08:00",
            "2003-03-04 00:00:00-0800",
            "2003-13-04 00:00:00Z",
            "2003-03-04 24:00:00Z",
            "03-04-2003 00:00:00Z",
            "March 4 00:00Z",
        ):
            with self.subTest(value=value):
                self.assertEqual(self._fix(value), (value, 0))
        self.assertEqual(self._fix("2003-03-04 00:00Z", "dc:title")[1], 0)
        self.assertEqual(
            epub.fix_opf_dates("<!-- <dc:date>2003-03-04 00:00Z</dc:date> -->")[1], 0
        )


class TestDowngradeEpub3Tags(unittest.TestCase):
    """The element half of the RSC-005 verdict: EPUB3 semantic elements
    downgrade to their EPUB2 equivalents, classes kept, CSS-protected names
    untouched."""

    def test_figure_and_section_become_divs(self):
        text = "<figure>x</figure><section>y</section>"
        out, n = downgrade_epub3_tags(text)
        self.assertEqual(n, 4)
        self.assertEqual(out, '<div class="figure">x</div><div class="section">y</div>')

    def test_figcaption_preserves_an_inner_paragraph(self):
        out, n = downgrade_epub3_tags("<figcaption><p>cap</p></figcaption>")
        self.assertEqual((out, n), ('<div class="figcaption"><p>cap</p></div>', 2))

    def test_existing_classes_are_kept_and_extended(self):
        text = '<figure class="photo wide" id="f1">x</figure>'
        out, _ = downgrade_epub3_tags(text)
        self.assertEqual(out, '<div class="photo wide figure" id="f1">x</div>')
        out, _ = downgrade_epub3_tags("<figure class='one'>x</figure>")
        self.assertEqual(out, "<div class='one figure'>x</div>")

    def test_self_closing_form(self):
        out, n = downgrade_epub3_tags("<figure/>")
        self.assertEqual((out, n), ('<div class="figure"/>', 1))

    def test_nav_and_header_become_divs(self):
        # the 2026-11-23 additions: nav on the named RSC-005 element finding
        # (EPUB3-on-EPUB2 toc/landmarks/page-list navs), header through the
        # unmasking door (epubcheck never reported it while the enclosing
        # illegal <section> held the parse)
        text = '<nav epub:type="toc" id="toc"><ol><li>x</li></ol></nav><header><p>y</p></header>'
        out, n = downgrade_epub3_tags(text)
        self.assertEqual(n, 4)
        self.assertIn('<div epub:type="toc" id="toc" class="nav">', out)
        self.assertIn('<div class="header"><p>y</p></div>', out)
        self.assertNotIn("<nav", out)
        self.assertNotIn("<header", out)

    def test_css_protected_nav_untouched(self):
        out, n = downgrade_epub3_tags(
            '<nav id="toc">x</nav>', protected_tags=frozenset({"nav"})
        )
        self.assertEqual((out, n), ('<nav id="toc">x</nav>', 0))

    def test_css_protected_names_untouched(self):
        text = "<figure>x</figure><section>y</section>"
        out, n = downgrade_epub3_tags(text, protected_tags=frozenset({"figure"}))
        self.assertEqual(n, 2)
        self.assertIn("<figure>x</figure>", out)
        self.assertIn('<div class="section">y</div>', out)

    def test_integration_with_and_without_css_protection(self):
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            "<body><figure>cap</figure></body></html>"
        )
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'version="2.0" unique-identifier="b"><metadata/><spine/></package>'
        )
        for sheet, expect_downgraded in ((None, True), ("figure { margin: 0 }", False)):
            with tempfile.TemporaryDirectory() as td:
                src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
                with zipfile.ZipFile(src, "w") as z:
                    z.writestr("mimetype", "application/epub+zip")
                    z.writestr("OEBPS/content.opf", opf)
                    z.writestr("OEBPS/c1.xhtml", content)
                    if sheet:
                        z.writestr("OEBPS/s.css", sheet)
                report = repair_epub(src, dst, RepairFlags(downgrade_epub3=True))
                with zipfile.ZipFile(dst) as z:
                    out = z.read("OEBPS/c1.xhtml").decode()
            if expect_downgraded:
                self.assertEqual(report.fixes.get("epub3_tags_downgraded"), 2)
                self.assertIn('<div class="figure">', out)
            else:
                # the book styles `figure` as an element selector: preservation
                # wins and the RSC-005 findings stay, which is the honest outcome
                self.assertNotIn("epub3_tags_downgraded", report.fixes)
                self.assertIn("<figure>cap</figure>", out)


class TestMimetypeRepair(unittest.TestCase):
    def _repair(self, mimetype_payload):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                if mimetype_payload is not None:
                    z.writestr("mimetype", mimetype_payload)
                z.writestr("OEBPS/c1.xhtml", CONTENT)
            report = repair_epub(src, dst)
            with zipfile.ZipFile(dst) as z:
                first = z.infolist()[0]
                data = z.read("mimetype")
            return report, first, data

    def test_missing_mimetype_added(self):
        report, first, data = self._repair(None)
        self.assertEqual(report.fixes.get("mimetype_added"), 1)
        self.assertEqual(first.filename, "mimetype")
        self.assertEqual(first.compress_type, zipfile.ZIP_STORED)
        self.assertEqual(data, b"application/epub+zip")
        # a mimetype fix IS a change: files_changed must say so (reported
        # 2026-09-08: it landed in report.fixes without incrementing). The
        # CONTENT fixture's self-close fix accounts for the other file.
        self.assertEqual(report.files_changed, 2)

    def test_padded_mimetype_normalized(self):
        report, _, data = self._repair("application/epub+zip\n")
        self.assertEqual(report.fixes.get("mimetype_normalized"), 1)
        self.assertEqual(data, b"application/epub+zip")

    def test_archive_comment_is_carried_over(self):
        # reported 2026-09-08: the rewrite dropped the archive comment field
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.comment = b"converted by a chatty tool"
                z.writestr("mimetype", b"application/epub+zip")
                z.writestr("OEBPS/c1.xhtml", CONTENT)
            repair_epub(src, dst)
            with zipfile.ZipFile(dst) as z:
                self.assertEqual(z.comment, b"converted by a chatty tool")

    def test_encrypted_ncx_is_not_a_crash(self):
        # reported 2026-09-08: --only ncx probed outside the exception net,
        # and z.read on a zip-encrypted entry raises RuntimeError, which
        # crashed the whole selection pass
        encrypted = zipfile.ZipInfo("OEBPS/toc.ncx")
        encrypted.flag_bits |= 0x1  # the "encrypted" bit; no data follows
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "drm.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", b"application/epub+zip")
                z.writestr(encrypted, b"\x00\x01")  # unreadable without a password
            self.assertFalse(ncx_uid_mismatch(src))

    def test_correct_mimetype_untouched(self):
        report, first, data = self._repair("application/epub+zip")
        self.assertNotIn("mimetype_added", report.fixes)
        self.assertNotIn("mimetype_normalized", report.fixes)
        self.assertEqual(first.compress_type, zipfile.ZIP_STORED)
        self.assertEqual(data, b"application/epub+zip")

    def test_compressed_mimetype_layout_recorded(self):
        # Issue #220: the rebuild re-stores a deflated mimetype
        # unconditionally; the repair must be counted so the gate evaluates
        # the write and the callers stop reading "no fixes".
        report, first, data = self._repair(b"application/epub+zip")
        self.assertEqual(report.fixes.get("mimetype_layout"), 1)
        self.assertEqual(first.compress_type, zipfile.ZIP_STORED)
        self.assertEqual(data, b"application/epub+zip")

    def test_misplaced_and_extra_field_mimetype_recorded(self):
        # Issue #220: not-first and extra-field are OCF layout violations the
        # rebuild fixes; both are recorded now.
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("OEBPS/c1.xhtml", CONTENT)
                misplaced = zipfile.ZipInfo("mimetype")
                # A structurally valid extra field (id 0xFECA, size 2), which
                # zipfile validates on read: OCF forbids one on mimetype.
                misplaced.extra = b"\xca\xfe\x02\x00xy"
                z.writestr(misplaced, b"application/epub+zip")
            report = repair_epub(src, dst)
            self.assertEqual(report.fixes.get("mimetype_layout"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertEqual(z.infolist()[0].filename, "mimetype")
                self.assertEqual(z.infolist()[0].extra, b"")

    def test_conforming_mimetype_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                stored = zipfile.ZipInfo("mimetype", date_time=(2001, 2, 3, 4, 5, 6))
                stored.compress_type = zipfile.ZIP_STORED
                z.writestr(stored, b"application/epub+zip")
                z.writestr("OEBPS/c1.xhtml", CONTENT)
            report = repair_epub(src, dst)
            self.assertNotIn("mimetype_added", report.fixes)
            self.assertNotIn("mimetype_normalized", report.fixes)
            self.assertNotIn("mimetype_layout", report.fixes)

    def test_mimetype_keeps_the_source_timestamp(self):
        # Written with a bare string arcname, zipfile stamped this entry with the
        # current clock, so two repairs of one book differed in exactly those bytes.
        # Carrying the source entry's timestamp over is what makes output
        # reproducible; every other entry already keeps its own.
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            stamp = (2001, 2, 3, 4, 5, 6)
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(
                    zipfile.ZipInfo("mimetype", date_time=stamp), "application/epub+zip"
                )
                z.writestr("OEBPS/c1.xhtml", CONTENT)
            repair_epub(src, dst)
            with zipfile.ZipFile(dst) as z:
                self.assertEqual(z.getinfo("mimetype").date_time, stamp)

    def test_added_mimetype_gets_a_fixed_timestamp(self):
        # Nothing to inherit when the entry is being added, so it takes the zip
        # epoch rather than the wall clock, which would break reproducibility.
        _, first, _ = self._repair(None)
        self.assertEqual(first.date_time, (1980, 1, 1, 0, 0, 0))

    def test_repair_is_byte_reproducible(self):
        # The end the two tests above serve: repairing the same book twice must
        # produce identical archives. This passed by luck before the fix, whenever
        # both runs happened to land inside the same clock second.
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            build(src)
            outs = []
            for i in range(2):
                d = Path(td) / f"out{i}.epub"
                repair_epub(src, d, RepairFlags(fix_ids=True))
                outs.append(d.read_bytes())
            self.assertEqual(outs[0], outs[1])


class TestEscapeEntitiesFlag(unittest.TestCase):
    CONTENT_UNKNOWN = (
        '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
        "<body><p>&foo;</p></body></html>"
    )

    def test_opt_in_only(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("c1.xhtml", self.CONTENT_UNKNOWN)
            # off by default: the unknown entity stays (fatal, but not ours to touch)
            report = repair_epub(src, dst)
            self.assertNotIn("escape_unknown_entities", report.fixes)
            with zipfile.ZipFile(dst) as z:
                self.assertIn("<p>&foo;</p>", z.read("c1.xhtml").decode())
            report = repair_epub(src, dst, RepairFlags(escape_entities=True))
            self.assertEqual(report.fixes.get("escape_unknown_entities"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIn("<p>&amp;foo;</p>", z.read("c1.xhtml").decode())


OPF_SQ = OPF.replace('"', "'")
NCX_BAD_SQ = NCX_BAD.replace('"', "'")


class TestSingleQuotedAttributes(unittest.TestCase):
    # A single-quoting toolchain used to make the NCX-001 sync and the OPF location
    # silently no-op: every attribute regex required double quotes.

    def test_opf_unique_id(self):
        self.assertEqual(opf_unique_id(OPF_SQ), "urn:uuid:THE-RIGHT-ID")

    def test_sync_ncx_uid(self):
        out, changed = sync_ncx_uid(NCX_BAD_SQ, "urn:uuid:THE-RIGHT-ID")
        self.assertTrue(changed)
        self.assertIn("content='urn:uuid:THE-RIGHT-ID'", out)

    def test_mismatch_detected_and_repaired(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "META-INF/container.xml",
                    "<container><rootfiles>"
                    "<rootfile full-path='OEBPS/content.opf' "
                    "media-type='application/oebps-package+xml'/>"
                    "</rootfiles></container>",
                )
                z.writestr("OEBPS/content.opf", OPF_SQ)
                z.writestr("OEBPS/toc.ncx", NCX_BAD_SQ)
            self.assertTrue(ncx_uid_mismatch(src))
            repair_epub(src, dst)
            self.assertFalse(ncx_uid_mismatch(dst))
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    "content='urn:uuid:THE-RIGHT-ID'",
                    z.read("OEBPS/toc.ncx").decode(),
                )


class TestRepairEpub(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "in.epub"
        self.dst = Path(self.tmp.name) / "out.epub"
        build(self.src)

    def tearDown(self):
        self.tmp.cleanup()

    def test_detects_ncx_mismatch(self):
        self.assertTrue(ncx_uid_mismatch(self.src))

    def test_repair_report_and_output(self):
        report = repair_epub(self.src, self.dst)
        self.assertTrue(report)
        self.assertTrue(report.ncx_uid_synced)
        self.assertIn("fix_named_entities", report.fixes)
        self.assertIn("self_close_void", report.fixes)

        with zipfile.ZipFile(self.dst) as z:
            first = z.infolist()[0]
            self.assertEqual(first.filename, "mimetype")
            self.assertEqual(first.compress_type, zipfile.ZIP_STORED)
            self.assertIn("urn:uuid:THE-RIGHT-ID", z.read("OEBPS/toc.ncx").decode())
            c = z.read("OEBPS/c1.xhtml").decode()
            self.assertNotIn("&nbsp;", c)
            self.assertNotIn("&eacute;", c)
            self.assertEqual(z.read("OEBPS/img.jpg"), b"\xff\xd8\xffBINARY")
        # the repaired book no longer has the mismatch
        self.assertFalse(ncx_uid_mismatch(self.dst))

    def test_text_after_inline_comment_survives_the_repair(self):
        # issue #58 end to end: the bare ampersand gives the default pass a
        # real fatal to clear, and the prolog strip used to amputate the text
        # after the mid-document comment in the same candidate, which epubcheck
        # accepted (the closing markup still parses). The repaired chapter must
        # carry the escaped ampersand AND the full sentence.
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            "<title>t</title></head><body>"
            "<p>Before & after <!-- editorial note -->the author's important "
            "final words.</p></body></html>"
        )
        src = Path(self.tmp.name) / "comment.epub"
        with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr(
                "META-INF/container.xml",
                '<container><rootfiles><rootfile full-path="OEBPS/content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>',
            )
            z.writestr("OEBPS/content.opf", OPF)
            z.writestr("OEBPS/toc.ncx", NCX_BAD)
            z.writestr("OEBPS/c1.xhtml", content)
        report = repair_epub(src, self.dst)
        self.assertIn("escape_bare_amp", report.fixes)
        self.assertNotIn("strip_prolog_junk", report.fixes)
        with zipfile.ZipFile(self.dst) as z:
            c = z.read("OEBPS/c1.xhtml").decode()
        self.assertIn("&amp;", c)
        self.assertIn("<!-- editorial note -->", c)
        self.assertIn("the author's important final words.", c)

    def test_opf_rootfile_selection_order(self):
        typed = (
            '<rootfile full-path="typed.opf" '
            'media-type="application/oebps-package+xml"/>'
        )
        missing = typed.replace("typed.opf", "missing.opf")
        untyped = '<rootfile full-path="legacy.opf"/>'
        alternate = '<rootfile full-path="alternate.opf" media-type="application/pdf"/>'
        for rootfiles, expected in (
            (alternate + untyped + typed, "typed.opf"),
            (alternate + missing + untyped, "legacy.opf"),
            (alternate + missing, "archive-first.opf"),
        ):
            with self.subTest(expected=expected):
                src = Path(self.tmp.name) / "rootfile-order.epub"
                with zipfile.ZipFile(src, "w") as z:
                    for member in (
                        "archive-first.opf",
                        "alternate.opf",
                        "legacy.opf",
                        "typed.opf",
                    ):
                        z.writestr(member, OPF)
                    z.writestr(
                        "META-INF/container.xml",
                        f"<container><rootfiles>{rootfiles}</rootfiles></container>",
                    )
                with zipfile.ZipFile(src) as z:
                    self.assertEqual(_locate_opf(z), expected)

    def test_opf_located_via_container_xml(self):
        # A stray decoy .opf earlier in archive order must not win over the rootfile
        # declared in META-INF/container.xml: the wrong uid would be synced.
        src = Path(self.tmp.name) / "decoy.epub"
        decoy_opf = OPF.replace("urn:uuid:THE-RIGHT-ID", "urn:uuid:DECOY-ID")
        with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("AAA/decoy.opf", decoy_opf)
            z.writestr("PDF/book.pdf", "%PDF-1.4\n")
            z.writestr(
                "META-INF/container.xml",
                "<container><rootfiles>"
                '<rootfile media-type="application/pdf" full-path="PDF/book.pdf"/>'
                '<rootfile full-path="OEBPS/content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>',
            )
            z.writestr("OEBPS/content.opf", OPF)
            z.writestr("OEBPS/toc.ncx", NCX_BAD)
        self.assertTrue(ncx_uid_mismatch(src))
        repair_epub(src, self.dst)
        with zipfile.ZipFile(self.dst) as z:
            self.assertIn("urn:uuid:THE-RIGHT-ID", z.read("OEBPS/toc.ncx").decode())

    def test_duplicate_entry_names_preserved(self):
        # zin.read(name) returns the first entry's bytes for every duplicate; each
        # entry must be read individually so no data is silently swapped.
        src = Path(self.tmp.name) / "dupes.epub"
        with zipfile.ZipFile(src, "w") as z, warnings.catch_warnings():
            warnings.simplefilter("ignore")
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/a.txt", b"first")
            z.writestr("OEBPS/a.txt", b"second")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            repair_epub(src, self.dst)
        with zipfile.ZipFile(self.dst) as z:
            datas = [z.read(i) for i in z.infolist() if i.filename == "OEBPS/a.txt"]
        self.assertEqual(datas, [b"first", b"second"])

    def test_unchanged_entry_bytes_preserved(self):
        # A clean document that is not valid UTF-8 must be copied verbatim: the old
        # unconditional decode("utf-8", "replace") + re-encode swapped its non-UTF-8
        # bytes for U+FFFD even when no transform fired.
        raw = (
            '<?xml version="1.0" encoding="iso-8859-1"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            "<body><p>caf\xe9</p></body></html>"
        ).encode("latin-1")
        with zipfile.ZipFile(self.src, "a", zipfile.ZIP_DEFLATED) as z:
            z.writestr("OEBPS/clean.xhtml", raw)
        repair_epub(self.src, self.dst)
        with zipfile.ZipFile(self.dst) as z:
            self.assertEqual(z.read("OEBPS/clean.xhtml"), raw)


class TestOptInStructuralRepairs(unittest.TestCase):
    """End-to-end: the six structural repairs fire only behind their flags, and the
    CSS precondition protects styled tags book-wide during --unwrap-illegal-tags."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "in.epub"
        self.dst = Path(self.tmp.name) / "out.epub"

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self, css: str, content: str | None = None):
        doc = content or (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head></head>'
            '<body><p id="sec:1">one</p>'
            '<div class="c" value="7">x</div>'
            "<w>bold</w><sentence>s</sentence>"
            "<span><p>inner</p></span></body></html>"
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/c1.xhtml", doc)
            z.writestr("OEBPS/style.css", css)
            z.writestr("OEBPS/content.opf", OPF)
            z.writestr("OEBPS/toc.ncx", NCX_BAD)

    STRUCTURAL_KEYS = (
        "fix_empty_body",
        "fix_missing_title",
        "fix_id_colons",
        "unwrap_block_in_inline",
        "strip_invalid_value",
        "unwrap_illegal_tags",
    )

    def test_default_repair_touches_nothing_structural(self):
        self._build(css="p { margin: 0 }")
        report = repair_epub(self.src, self.dst)
        for key in self.STRUCTURAL_KEYS:
            self.assertNotIn(key, report.fixes)
        with zipfile.ZipFile(self.dst) as z:
            c = z.read("OEBPS/c1.xhtml").decode()
        self.assertIn('id="sec:1"', c)
        self.assertIn("<w>bold</w>", c)
        self.assertIn('value="7"', c)
        self.assertIn("<span><p>inner</p></span>", c)
        self.assertNotIn("<title>Unknown", c)

    def test_flags_fire_but_css_styled_tag_is_protected(self):
        self._build(css="/* book styling */\nw { color: red }\np { margin: 0 }")
        report = repair_epub(
            self.src,
            self.dst,
            RepairFlags(
                missing_title=True,
                id_colons=True,
                block_in_inline=True,
                invalid_value=True,
                illegal_tags=True,
            ),
        )
        self.assertIn("fix_missing_title", report.fixes)
        self.assertIn("fix_id_colons", report.fixes)
        self.assertIn("unwrap_block_in_inline", report.fixes)
        self.assertIn("strip_invalid_value", report.fixes)
        # <sentence> had no styling -> unwrapped; <w> is styled -> protected.
        self.assertIn("unwrap_illegal_tags", report.fixes)
        with zipfile.ZipFile(self.dst) as z:
            c = z.read("OEBPS/c1.xhtml").decode()
        self.assertIn("<w>bold</w>", c)
        self.assertNotIn("<sentence>", c)
        self.assertIn('id="sec_1"', c)
        self.assertIn("<title>Unknown</title>", c)
        self.assertNotIn('value="7"', c)
        self.assertNotIn("<span><p>", c)
        self.assertIn("<p>inner</p>", c)

    def test_unstyled_book_loses_all_illegal_tags(self):
        self._build(css="p { margin: 0 }")
        repair_epub(self.src, self.dst, RepairFlags(illegal_tags=True))
        with zipfile.ZipFile(self.dst) as z:
            c = z.read("OEBPS/c1.xhtml").decode()
        self.assertNotIn("<w>", c)
        self.assertIn("bold", c)  # inner text survives

    def test_inline_style_block_protects_without_a_stylesheet(self):
        self._build(
            css="/* nothing relevant */",
            content=(
                '<?xml version="1.0" encoding="utf-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
                "<style>sentence { font-style: italic }</style></head>"
                "<body><w>x</w><sentence>y</sentence></body></html>"
            ),
        )
        repair_epub(self.src, self.dst, RepairFlags(illegal_tags=True))
        with zipfile.ZipFile(self.dst) as z:
            c = z.read("OEBPS/c1.xhtml").decode()
        self.assertIn("<sentence>y</sentence>", c)  # protected via inline <style>
        self.assertNotIn("<w>", c)  # unstyled -> removed

    def test_empty_body_fix_is_opt_in(self):
        # A book with nothing else wrong: no OPF/NCX sidecars, so the default run
        # must be a true noop (an empty RepairReport). The mimetype is written
        # STORED so the conforming layout does not count as a fix (issue #220).
        content = (
            '<?xml version="1.0"?><html '
            'xmlns="http://www.w3.org/1999/xhtml">'
            "<head><title>t</title></head><body> </body></html>"
        )
        with zipfile.ZipFile(self.src, "w") as z:
            stored = zipfile.ZipInfo("mimetype", date_time=(2001, 2, 3, 4, 5, 6))
            stored.compress_type = zipfile.ZIP_STORED
            z.writestr(stored, b"application/epub+zip")
            z.writestr("OEBPS/c1.xhtml", content)
        self.assertFalse(repair_epub(self.src, self.dst))
        report = repair_epub(self.src, self.dst, RepairFlags(empty_body=True))
        self.assertIn("fix_empty_body", report.fixes)

    def test_empty_body_injection_is_numeric_in_a_block(self):
        # issue #25 (Space Prison #11556): the shell doc declares XHTML 1.0
        # Strict, whose DTD epubcheck does not resolve locally, so the old
        # bare `&nbsp;` injection was an undeclared-entity parse fatal
        # (RSC-016) and the candidate died in the gate as a regression. The
        # injection must be the DTD-independent numeric reference inside the
        # block element XHTML 1.1's body content model demands.
        self._build(
            css="p { margin: 0 }",
            content=(
                '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" '
                '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">'
                '<html xmlns="http://www.w3.org/1999/xhtml">\r'
                "<head><title></title>\r</head>\r<body></body>\r</html>\r"
            ),
        )
        repair_epub(self.src, self.dst, RepairFlags(empty_body=True))
        with zipfile.ZipFile(self.dst) as z:
            c = z.read("OEBPS/c1.xhtml").decode()
        self.assertIn("<body><p>&#160;</p></body>", c)
        self.assertNotIn("&nbsp;", c)


class TestPruneMissingResources(unittest.TestCase):
    """--prune-missing-resources: references to files the archive does not
    contain are removed (RSC-007/PKG-010); everything present survives, and
    spine documents are never pruned."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "in.epub"
        self.dst = Path(self.tmp.name) / "out.epub"

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="c1.xhtml" id="c1" media-type="application/xhtml+xml"/>'
            '<item href="style.css" id="css" media-type="text/css"/>'
            '<item href="fonts/gone.ttf" id="f1" media-type="font/ttf"/>'
            '<item href="gone_spine.xhtml" id="sp" '
            'media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="c1"/><itemref idref="sp"/></spine>'
            "</package>"
        )
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            '<link rel="stylesheet" href="style.css"/>'
            '<link rel="stylesheet" href="../page-template.xpgt"/>'
            "</head><body>"
            '<a href="missing.doc">gone</a>'
            '<a href="c1.xhtml">kept</a>'
            '<img src="present.jpg" alt="p"/>'
            '<img src="gone1.jpg" alt="Figure 1"/>'
            '<img src="gone2.jpg"/>'
            '<img src="gone3.jpg" alt="   "/>'
            "</body></html>"
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/c1.xhtml", content)
            z.writestr("OEBPS/style.css", "p { margin: 0 }")
            z.writestr("OEBPS/present.jpg", b"\xff\xd8\xff")
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/toc.ncx", NCX_BAD.replace("THE-WRONG-ID", "U"))

    def test_prunes_only_missing_references(self):
        self._build()
        report = repair_epub(self.src, self.dst, RepairFlags(prune_missing=True))
        self.assertEqual(report.fixes.get("dead_links_pruned"), 1)
        self.assertEqual(report.fixes.get("missing_file_hrefs_stripped"), 1)
        self.assertEqual(report.fixes.get("missing_imgs_unwrapped"), 1)
        self.assertEqual(report.fixes.get("missing_imgs_pruned"), 2)
        self.assertEqual(report.fixes.get("manifest_items_pruned"), 1)
        with zipfile.ZipFile(self.dst) as z:
            c = z.read("OEBPS/c1.xhtml").decode()
            opf = z.read("OEBPS/content.opf").decode()
            self.assertIn("OEBPS/style.css", z.namelist())
        # the dead link element is gone entirely; the live one stays
        self.assertNotIn("page-template.xpgt", c)
        self.assertIn('<link rel="stylesheet" href="style.css"/>', c)
        # the anchor to an absent file loses its href, never its text
        self.assertIn("<a>gone</a>", c)
        self.assertIn('<a href="c1.xhtml">kept</a>', c)
        # an alt-carrying img becomes its text; bare and blank-alt imgs go
        self.assertIn("Figure 1", c)
        self.assertNotIn("gone1.jpg", c)
        self.assertNotIn("gone2.jpg", c)
        self.assertNotIn("gone3.jpg", c)
        self.assertIn('<img src="present.jpg" alt="p"/>', c)
        # orphaned non-spine manifest item pruned; the spine-declared absent
        # item survives (damaged fragments are reported, never pruned)
        self.assertNotIn("fonts/gone.ttf", opf)
        self.assertIn("gone_spine.xhtml", opf)

    def test_opt_in(self):
        self._build()
        report = repair_epub(self.src, self.dst)
        for key in (
            "dead_links_pruned",
            "missing_file_hrefs_stripped",
            "missing_imgs_unwrapped",
            "missing_imgs_pruned",
            "manifest_items_pruned",
        ):
            self.assertNotIn(key, report.fixes)

    def test_idempotent(self):
        self._build()
        repair_epub(self.src, self.dst, RepairFlags(prune_missing=True))
        dst2 = Path(self.tmp.name) / "out2.epub"
        report = repair_epub(self.dst, dst2, RepairFlags(prune_missing=True))
        for key in (
            "dead_links_pruned",
            "missing_file_hrefs_stripped",
            "missing_imgs_unwrapped",
            "missing_imgs_pruned",
            "manifest_items_pruned",
        ):
            self.assertNotIn(key, report.fixes)

    def test_escaped_ampersand_declaration_over_a_raw_entry_survives(self):
        # issue #20 (Designers & Dragons): href="K&amp;C.png" over the entry
        # "K&C.png" resolved to the escaped spelling, read as absent, and the
        # prune deleted a live declaration -- epubcheck answered RSC-008 for
        # every content reference that survived. The resolver decodes the
        # attribute-value entities before the existence check.
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            opf = (
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" '
                'unique-identifier="bookid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
                "</metadata>"
                "<manifest>"
                '<item href="c1.xhtml" id="c1" '
                'media-type="application/xhtml+xml"/>'
                '<item href="K&amp;C.png" id="pic" media-type="image/png"/>'
                "</manifest>"
                "<spine><itemref idref='c1'/></spine></package>"
            )
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr(
                    "OEBPS/c1.xhtml",
                    '<?xml version="1.0"?><html '
                    'xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
                    "</head><body><p>x</p></body></html>",
                )
                z.writestr("OEBPS/K&C.png", b"\x89PNG\r\n\x1a\n")
            report = repair_epub(src, dst, RepairFlags(prune_missing=True))
            self.assertNotIn("manifest_items_pruned", report.fixes)
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    "K&amp;C.png", z.read("OEBPS/content.opf").decode("utf-8")
                )


class TestStripBrokenAnchors(unittest.TestCase):
    """--strip-broken-anchors: hrefs to fragments the target does not define and
    to unresolvable URI schemes are stripped; anchor text is byte-identical."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "in.epub"
        self.dst = Path(self.tmp.name) / "out.epub"

    def tearDown(self):
        self.tmp.cleanup()

    def _build_name_anchors(self, version_attr: str = "") -> None:
        """issue #179 (Word HTML export): every note anchor is name-only,
        and the census counted id/xml:id alone."""
        version = f' version="{version_attr}"' if version_attr else ""
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf"'
            + version
            + ' unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="a.xhtml" id="a" media-type="application/xhtml+xml"/>'
            '<item href="b.xhtml" id="b" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/><itemref idref="b"/></spine>'
            "</package>"
        )
        doc_a = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body>"
            '<p>Text<a href="#_ftn1" name="_ftnref1">[1]</a></p>'
            '<p><a href="#_ftnref1" name="_ftn1">[1]</a> The note.</p>'
            "</body></html>"
        )
        doc_b = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body>"
            '<a href="a.xhtml#_ftnref1">back</a>'
            '<a href="a.xhtml#ghost">cross</a>'
            "</body></html>"
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/a.xhtml", doc_a)
            z.writestr("OEBPS/b.xhtml", doc_b)
            z.writestr("OEBPS/content.opf", opf)

    def test_name_anchor_hrefs_survive_and_ids_added(self):
        self._build_name_anchors()
        report = repair_epub(self.src, self.dst, RepairFlags(strip_anchors=True))
        self.assertEqual(report.fixes.get("anchor_name_ids_added"), 2)
        self.assertEqual(report.fixes.get("broken_fragment_hrefs_stripped"), 1)
        with zipfile.ZipFile(self.dst) as z:
            a = z.read("OEBPS/a.xhtml").decode()
            b = z.read("OEBPS/b.xhtml").decode()
        # the note links survive: every name anchor gained a matching id
        self.assertIn('<a href="#_ftn1" name="_ftnref1" id="_ftnref1">', a)
        self.assertIn('<a href="#_ftnref1" name="_ftn1" id="_ftn1">', a)
        self.assertIn('<a href="a.xhtml#_ftnref1">back</a>', b)
        # a genuinely dead fragment still strips
        self.assertIn("<a>cross</a>", b)

    def test_epub3_name_anchor_drops_the_name_attribute(self):
        self._build_name_anchors(version_attr="3.0")
        report = repair_epub(self.src, self.dst, RepairFlags(strip_anchors=True))
        self.assertEqual(report.fixes.get("anchor_name_ids_added"), 2)
        with zipfile.ZipFile(self.dst) as z:
            a = z.read("OEBPS/a.xhtml").decode()
        self.assertIn('<a href="#_ftn1" id="_ftnref1">', a)
        self.assertIn('<a href="#_ftnref1" id="_ftn1">', a)
        self.assertNotIn(" name=", a)

    def test_name_anchor_conversion_edges(self):
        # duplicates: the first claim wins, the second keeps the plain
        # behavior; an invalid XML name never converts; a name equal to an
        # existing id already resolves and is left alone; the pass is
        # idempotent.
        dup = '<a name="dup">a</a><a name="dup">b</a>'
        outd, nd = convert_name_anchors_doc(dup, epub3=False)
        self.assertEqual(nd, {"anchor_name_ids_added": 1})
        self.assertEqual(outd, '<a name="dup" id="dup">a</a><a name="dup">b</a>')
        mixed = '<a href="#x" name="1bad">t</a><a href="#y" name="ok">u</a>'
        outb, nb = convert_name_anchors_doc(mixed, epub3=False)
        self.assertEqual(nb, {"anchor_name_ids_added": 1})
        self.assertEqual(
            outb, '<a href="#x" name="1bad">t</a><a href="#y" name="ok" id="ok">u</a>'
        )
        exist = '<div id="x">t</div><a href="#x" name="x">a</a>'
        oute, ne = convert_name_anchors_doc(exist, epub3=False)
        self.assertEqual(ne, {})
        self.assertEqual(oute, exist)
        again, na = convert_name_anchors_doc(outd, epub3=False)
        self.assertEqual(na, {})
        self.assertEqual(again, outd)
        # an anchor already carrying either id spelling never gains a
        # second, disagreeing id: xml:id counts as identity exactly as the
        # claimed set does
        for spelling in ('<a id="y" name="x">a</a>', '<a xml:id="y" name="x">a</a>'):
            outi, ni = convert_name_anchors_doc(spelling, epub3=False)
            self.assertEqual(ni, {})
            self.assertEqual(outi, spelling)

    def _build(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="a.xhtml" id="a" media-type="application/xhtml+xml"/>'
            '<item href="b.xhtml" id="b" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/><itemref idref="b"/></spine>'
            "</package>"
        )
        doc_a = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            '</head><body><p id="real">target</p></body></html>'
        )
        doc_b = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body>"
            '<a href="a.xhtml#real">ok</a>'
            '<a href="a.xhtml#ghost">cross</a>'
            '<a href="#ghost">local</a>'
            '<a href="kindle:embed:0003?mime=image/jpg">Cover</a>'
            '<a href="https://example.com/x?a=1&amp;b=2">web</a>'
            '<a href="absent.doc#x">dangling</a>'
            "</body></html>"
        )
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta name="dtb:uid" content="urn:uuid:U"/></head>'
            "<navMap>"
            '<navPoint id="n1" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml#real"/></navPoint>'
            '<navPoint id="n2" playOrder="2"><navLabel><text>B</text></navLabel>'
            '<content src="a.xhtml#ghost"/></navPoint>'
            '<navPoint id="n3" playOrder="3"><navLabel><text>C</text></navLabel>'
            '<content src="absent.xhtml#x"/></navPoint>'
            "</navMap></ncx>"
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/a.xhtml", doc_a)
            z.writestr("OEBPS/b.xhtml", doc_b)
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/toc.ncx", ncx)

    def test_strips_only_unresolvable_hrefs(self):
        self._build()
        report = repair_epub(self.src, self.dst, RepairFlags(strip_anchors=True))
        self.assertEqual(report.fixes.get("broken_fragment_hrefs_stripped"), 2)
        self.assertEqual(report.fixes.get("nonfile_scheme_hrefs_stripped"), 1)
        self.assertEqual(report.fixes.get("ncx_fragments_stripped"), 1)
        with zipfile.ZipFile(self.dst) as z:
            b = z.read("OEBPS/b.xhtml").decode()
            ncx = z.read("OEBPS/toc.ncx").decode()
        # dead fragment refs lose the href, keep the anchor text byte-for-byte
        self.assertIn("<a>cross</a>", b)
        self.assertIn("<a>local</a>", b)
        self.assertIn("<a>Cover</a>", b)
        # every resolvable reference survives untouched
        self.assertIn('<a href="a.xhtml#real">ok</a>', b)
        self.assertIn('href="https://example.com/x?a=1&amp;b=2"', b)
        # a wholly absent target document is not ours to touch
        self.assertIn('<a href="absent.doc#x">dangling</a>', b)
        # NCX falls back to the document target; absent targets untouched
        self.assertIn('<content src="a.xhtml"/>', ncx)
        self.assertIn('<content src="absent.xhtml#x"/>', ncx)

    def test_guide_reference_broken_fragment_is_stripped(self):
        # issue #21 (Fools Crow): the guide's undefined fragment hid while the
        # target doc carried its own broken links; once the anchor pass fixed
        # those, epubcheck flagged the package edge. The guide gets the same
        # document-precision fallback as the NCX.
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="c1.xhtml" id="c1" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="c1"/></spine>'
            "<guide>"
            '<reference href="c1.xhtml#real" type="toc" title="ToC"/>'
            '<reference href="c1.xhtml#ghost" type="text" title="G"/>'
            "</guide></package>"
        )
        doc = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            '</head><body><p id="real">target</p></body></html>'
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/c1.xhtml", doc)
            report = repair_epub(src, dst, RepairFlags(strip_anchors=True))
            self.assertEqual(report.fixes.get("guide_fragments_stripped"), 1)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/content.opf").decode()
        self.assertIn('<reference href="c1.xhtml#real" type="toc"', out)
        self.assertIn('href="c1.xhtml" type="text"', out)

    def test_guide_fragment_stripped_on_a_renamed_target(self):
        # the review finding on this feature: ids_by_doc is keyed by the
        # RENAMED output spellings, so the guide strip must run after the
        # reference rewrite (pre-order it silently no-op'd on exactly the
        # books that rename)
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="a b.xhtml" id="a" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/></spine>'
            '<guide><reference href="a b.xhtml#ghost" type="toc" title="T"/></guide>'
            "</package>"
        )
        doc = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body><p>plain</p></body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/a b.xhtml", doc)
            report = repair_epub(
                src, dst, RepairFlags(strip_anchors=True, url_spaces=True)
            )
            self.assertEqual(report.fixes.get("entries_renamed"), 1)
            self.assertEqual(report.fixes.get("guide_fragments_stripped"), 1)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/content.opf").decode()
        self.assertIn('<reference href="a_b.xhtml" type="toc"', out)

    def test_playorder_contract_rehealed_after_fragment_collapse(self):
        # issue #21 (Troubled Man): the always-on playOrder pass ran before
        # the anchor pass, so two distinct-fragment navTargets that collapsed
        # onto one document left the NCX violating the same-target-shares-one-
        # value contract. The pass re-runs on the final navMap.
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="c1.xhtml" id="c1" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="c1"/></spine></package>'
        )
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta name="dtb:uid" content="urn:uuid:U"/></head>'
            "<navMap>"
            '<navPoint id="n1" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="c1.xhtml#ghost_a"/></navPoint>'
            '<navPoint id="n2" playOrder="2"><navLabel><text>B</text></navLabel>'
            '<content src="c1.xhtml#ghost_b"/></navPoint>'
            "</navMap></ncx>"
        )
        doc = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body><p>plain</p></body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/toc.ncx", ncx)
                z.writestr("OEBPS/c1.xhtml", doc)
            report = repair_epub(src, dst, RepairFlags(strip_anchors=True))
            self.assertEqual(report.fixes.get("ncx_fragments_stripped"), 2)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/toc.ncx").decode()
        self.assertEqual(out.count('<content src="c1.xhtml"/>'), 2)
        # one target, one shared playOrder value (the collapsed navPoints
        # re-sequenced onto the same value instead of a contract violation)
        self.assertIn(
            'playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="c1.xhtml"/>',
            out,
        )
        self.assertIn(
            'playOrder="1"><navLabel><text>B</text></navLabel>'
            '<content src="c1.xhtml"/>',
            out,
        )

    def test_anchor_text_conserved(self):
        self._build()
        import re as _re

        with zipfile.ZipFile(self.src) as z:
            before = _re.sub(r"<[^>]+>", "", z.read("OEBPS/b.xhtml").decode())
        repair_epub(self.src, self.dst, RepairFlags(strip_anchors=True))
        with zipfile.ZipFile(self.dst) as z:
            after = _re.sub(r"<[^>]+>", "", z.read("OEBPS/b.xhtml").decode())
        self.assertEqual(before, after)

    def test_opt_in(self):
        self._build()
        report = repair_epub(self.src, self.dst)
        for key in (
            "broken_fragment_hrefs_stripped",
            "nonfile_scheme_hrefs_stripped",
            "ncx_fragments_stripped",
        ):
            self.assertNotIn(key, report.fixes)

    def test_non_utf8_document_is_skipped_not_mojibake(self):
        # reported 2026-09-08: a fix firing on a windows-1252 document decoded
        # with U+FFFD substitutes and re-encoded UTF-8 under a declaration
        # that still named the old encoding. The entry must be copied
        # byte-for-byte and reported for manual repair instead.
        cp1252_doc = (
            '<?xml version="1.0" encoding="windows-1252"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head></head>'
            "<body><p>caf\xe9 r\xe9sum\xe9</p>"
            "<span><p>inner</p></span></body></html>"
        ).encode("windows-1252")
        utf8_doc = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head></head>'
            "<body><p>café</p>"
            "<span><p>inner</p></span></body></html>"
        ).encode()
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/bad.xhtml", cp1252_doc)
            z.writestr("OEBPS/good.xhtml", utf8_doc)
        report = repair_epub(self.src, self.dst, RepairFlags(block_in_inline=True))
        self.assertEqual(report.fixes.get("non_utf8_docs_skipped"), 1)
        with zipfile.ZipFile(self.dst) as z:
            self.assertEqual(z.read("OEBPS/bad.xhtml"), cp1252_doc)
            good = z.read("OEBPS/good.xhtml").decode("utf-8")
        # the UTF-8 sibling is still repaired
        self.assertNotIn("<span><p>", good)
        self.assertEqual(report.fixes.get("unwrap_block_in_inline"), 1)

    def test_snapshot_follows_id_deleting_fixes(self):
        # reported 2026-09-08: the id snapshot predated the unwrap fixes, so an
        # id an unwrap deleted still counted as present and fragments pointing
        # at it survived as dangling references. The anchor pass now runs last,
        # and the snapshot replicates every id-moving fix ahead of it.
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="a.xhtml" id="a" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/></spine>'
            "</package>"
        )
        doc = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body>"
            '<p><pagebreak id="pb:1"/>text</p>'
            '<a href="#pb:1">jump</a>'
            "</body></html>"
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/a.xhtml", doc)
            z.writestr("OEBPS/content.opf", opf)
        report = repair_epub(
            self.src, self.dst, RepairFlags(strip_anchors=True, illegal_tags=True)
        )
        self.assertEqual(report.fixes.get("unwrap_illegal_tags"), 1)
        self.assertEqual(report.fixes.get("broken_fragment_hrefs_stripped"), 1)
        with zipfile.ZipFile(self.dst) as z:
            out = z.read("OEBPS/a.xhtml").decode()
        self.assertNotIn("pagebreak", out)
        self.assertIn("<a>jump</a>", out)

    def test_snapshot_follows_the_watermark_strip(self):
        # issue #68: the id pre-pass ran a seven-transform subset, so an
        # element --strip-watermarks deletes still counted as a live anchor
        # target, and the fragment pointing at it survived as a dangling
        # reference. The pre-pass now runs the same pipeline as the anchor
        # pass, so an id the strip deletes leaves the snapshot with it.
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="a.xhtml" id="a" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/></spine>'
            "</package>"
        )
        doc = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body>"
            '<p id="real">prose stays</p>'
            '<p id="stamp">OceanofPDF.com</p>'
            '<a href="#stamp">jump to stamp</a>'
            "</body></html>"
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/a.xhtml", doc)
            z.writestr("OEBPS/content.opf", opf)
        report = repair_epub(
            self.src, self.dst, RepairFlags(strip_anchors=True, strip_watermarks=True)
        )
        self.assertEqual(report.fixes.get("stripped_watermarks"), 1)
        self.assertEqual(report.fixes.get("broken_fragment_hrefs_stripped"), 1)
        with zipfile.ZipFile(self.dst) as z:
            out = z.read("OEBPS/a.xhtml").decode()
        self.assertNotIn("OceanofPDF", out)
        self.assertNotIn("#stamp", out)
        self.assertIn("prose stays", out)
        self.assertIn("<a>jump to stamp</a>", out)


class TestPruneDanglingNcxTargets(unittest.TestCase):
    """--prune-dangling-ncx-targets (issue #23): navPoints/pageTargets whose
    <content src> names a document absent from the archive are removed and
    the playOrder pass re-sequences the survivors. Node-exact: live
    navigation is never dropped to repair a dead label."""

    PRESENT = frozenset({"OEBPS/a.xhtml", "OEBPS/b.xhtml"})

    def _prune(self, ncx: str) -> tuple[str, int]:
        return strip_ncx_dangling_targets(ncx, "OEBPS", self.PRESENT)

    def test_dead_leaf_is_dropped_live_sibling_kept(self):
        ncx = (
            "<navMap>"
            '<navPoint id="nav0" playOrder="1"><navLabel><text>Cover</text></navLabel>'
            '<content src="c0.xhtml"/></navPoint>'
            '<navPoint id="nav1" playOrder="2"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml"/></navPoint>'
            "</navMap>"
        )
        out, n = self._prune(ncx)
        self.assertEqual(n, 1)
        self.assertNotIn('id="nav0"', out)
        self.assertNotIn("c0.xhtml", out)
        self.assertIn('<navPoint id="nav1" playOrder="2">', out)

    def test_dead_parent_with_live_children_is_spliced(self):
        ncx = (
            "<navMap>"
            '<navPoint id="p" playOrder="1"><navLabel><text>Part</text></navLabel>'
            '<content src="gone.xhtml"/>'
            '<navPoint id="c1" playOrder="2"><navLabel><text>One</text></navLabel>'
            '<content src="a.xhtml"/></navPoint>'
            '<navPoint id="c2" playOrder="3"><navLabel><text>Two</text></navLabel>'
            '<content src="b.xhtml"/></navPoint>'
            "</navPoint>"
            "</navMap>"
        )
        out, n = self._prune(ncx)
        self.assertEqual(n, 1)
        # the dead parent's tags go; both live children stay, re-homed
        self.assertEqual(out.count("<navPoint"), 2)
        self.assertIn('<navPoint id="c1"', out)
        self.assertIn('<navPoint id="c2"', out)
        self.assertIn("<text>One</text>", out)
        self.assertIn("<text>Two</text>", out)
        self.assertNotIn("<text>Part</text>", out)
        # still balanced: every opened navPoint closes
        self.assertEqual(out.count("<navPoint"), out.count("</navPoint>"))

    def test_dead_subtree_dropped_as_one_span(self):
        ncx = (
            "<navMap>"
            '<navPoint id="p" playOrder="1"><navLabel><text>Part</text></navLabel>'
            '<content src="gone.xhtml"/>'
            '<navPoint id="c" playOrder="2"><navLabel><text>Child</text></navLabel>'
            '<content src="also-gone.xhtml"/></navPoint>'
            "</navPoint>"
            '<navPoint id="n1" playOrder="3"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml"/></navPoint>'
            "</navMap>"
        )
        out, n = self._prune(ncx)
        self.assertEqual(n, 1)  # the maximal dead subtree counts once
        self.assertNotIn("gone.xhtml", out)
        self.assertNotIn("also-gone.xhtml", out)
        self.assertIn('<navPoint id="n1"', out)

    def test_scheme_bare_fragment_and_contentless_nodes_survive(self):
        ncx = (
            "<navMap>"
            '<navPoint id="s" playOrder="1"><navLabel><text>K</text></navLabel>'
            '<content src="kindle:embed:0003?mime=image/jpg"/></navPoint>'
            '<navPoint id="f" playOrder="2"><navLabel><text>F</text></navLabel>'
            '<content src="#here"/></navPoint>'
            '<navPoint id="x" playOrder="3"><navLabel><text>X</text></navLabel>'
            "</navPoint>"
            "</navMap>"
        )
        out, n = self._prune(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_escaped_ampersand_src_resolves_to_its_entry(self):
        # issue #20's decode: src="a&amp;b.xhtml" names the raw entry a&b.xhtml
        ncx = (
            "<navMap>"
            '<navPoint id="n" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="a&amp;b.xhtml"/></navPoint>'
            "</navMap>"
        )
        out, n = strip_ncx_dangling_targets(
            ncx, "OEBPS", frozenset({"OEBPS/a&b.xhtml"})
        )
        self.assertEqual((out, n), (ncx, 0))

    def test_dead_pagetarget_and_legacy_navtarget_are_dropped(self):
        ncx = (
            '<pageList class="pages">'
            '<pageTarget id="pg1" playOrder="1"><navLabel><text>1</text></navLabel>'
            '<content src="a.xhtml"/></pageTarget>'
            '<pageTarget id="pg2" playOrder="2"><navLabel><text>2</text></navLabel>'
            '<content src="gone.xhtml"/></pageTarget>'
            "</pageList>"
        )
        out, n = self._prune(ncx)
        self.assertEqual(n, 1)
        self.assertNotIn("pg2", out)
        self.assertIn("pg1", out)
        # the legacy navTarget spelling, with a live sibling so the
        # container never empties (the wholesale-dead rule refuses first)
        navtarget = (
            "<navMap>"
            '<navPoint id="n0" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml"/></navPoint>'
            '<navTarget id="t1" playOrder="2"><navLabel><text>B</text></navLabel>'
            '<content src="gone.xhtml"/></navTarget>'
            "</navMap>"
        )
        out, n = self._prune(navtarget)
        self.assertEqual(n, 1)
        self.assertNotIn("t1", out)
        self.assertIn("n0", out)

    def test_comment_hidden_navpoints_are_untouched(self):
        ncx = (
            "<navMap>"
            "<!-- <navPoint id=\"dead\"><content src='gone.xhtml'/></navPoint> -->"
            '<navPoint id="n1" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml"/></navPoint>'
            "</navMap>"
        )
        out, n = self._prune(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_unbalanced_ncx_aborts_unchanged(self):
        # dead src on purpose: with a live one the unchanged result would
        # come from the keep path, not from either abort branch
        wrapper_crossed = (
            "<navMap>"
            '<navPoint id="n1" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="gone.xhtml"/>'
            "</navMap></navPoint>"
        )
        out, n = self._prune(wrapper_crossed)
        self.assertEqual((out, n), (wrapper_crossed, 0))
        unclosed = (
            "<navMap>"
            '<navPoint id="n1" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="gone.xhtml"/>'
            "</navMap>"
        )
        out, n = self._prune(unclosed)
        self.assertEqual((out, n), (unclosed, 0))

    def test_prune_that_would_empty_a_container_refuses(self):
        # every navPoint dead: epubcheck wants navPoint+ in navMap, so the
        # prune would trade a dead TOC for a TOC-less NCX; the manual list
        # keeps the book instead (verified: an empty navMap is itself RSC-005)
        dead_navmap = (
            "<navMap>"
            '<navPoint id="n1" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="gone1.xhtml"/></navPoint>'
            '<navPoint id="n2" playOrder="2"><navLabel><text>B</text></navLabel>'
            '<content src="gone2.xhtml"/></navPoint>'
            "</navMap>"
        )
        out, n = self._prune(dead_navmap)
        self.assertEqual((out, n), (dead_navmap, 0))
        # same rule per container: navMap lives, pageList dies wholesale
        dead_pagelist = (
            "<navMap>"
            '<navPoint id="n1" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml"/></navPoint>'
            "</navMap>"
            '<pageList class="pages">'
            '<pageTarget id="pg" playOrder="1"><navLabel><text>1</text></navLabel>'
            '<content src="gone.xhtml"/></pageTarget>'
            "</pageList>"
        )
        out, n = self._prune(dead_pagelist)
        self.assertEqual((out, n), (dead_pagelist, 0))
        # an ALREADY-empty container is not the prune's doing: bare navMap
        # with live content in another container still prunes there
        live_elsewhere = (
            "<navMap></navMap>"
            '<pageList class="pages">'
            '<pageTarget id="pg1" playOrder="1"><navLabel><text>1</text></navLabel>'
            '<content src="a.xhtml"/></pageTarget>'
            '<pageTarget id="pg2" playOrder="2"><navLabel><text>2</text></navLabel>'
            '<content src="gone.xhtml"/></pageTarget>'
            "</pageList>"
        )
        out, n = self._prune(live_elsewhere)
        self.assertEqual(n, 1)
        self.assertNotIn("pg2", out)
        self.assertIn("pg1", out)

    def test_repair_epub_prunes_and_resequences_playorder(self):
        # the issue #23 shape end to end: the dead Cover navPoint carries
        # the issue #23 shape end to end: the dead navPoint sits BETWEEN two
        # live ones (playOrder 2 of 1..3), so pruning it leaves the survivors
        # gapped ({1, 3}) and the contract-gated re-run heals the gap in the
        # same pass. (A surviving singleton or contiguous run with a non-1
        # base is contract-clean under the v0.62.0 base-free clause and heals
        # nothing: the oracle polices sharing, distinctness, and gaps, never
        # the base -- verified against epubcheck 5.3 on singleton-2, pair-2-3,
        # and offset-5-8 shapes.)
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="a.xhtml" id="a" media-type="application/xhtml+xml"/>'
            '<item href="b.xhtml" id="b" media-type="application/xhtml+xml"/>'
            '<item href="toc.ncx" id="ncx" media-type="application/x-dtbncx+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/></spine>'
            "</package>"
        )
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            "<head>"
            '<meta name="dtb:uid" content="urn:uuid:U"/>'
            "</head>"
            "<docTitle><text>t</text></docTitle>"
            "<navMap>"
            '<navPoint id="nav0" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml"/></navPoint>'
            '<navPoint id="nav1" playOrder="2"><navLabel><text>Cover</text></navLabel>'
            '<content src="c0.xhtml"/></navPoint>'
            '<navPoint id="nav2" playOrder="3"><navLabel><text>B</text></navLabel>'
            '<content src="b.xhtml"/></navPoint>'
            "</navMap></ncx>"
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr(
                    "OEBPS/a.xhtml",
                    '<?xml version="1.0"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml">'
                    "<head><title>t</title></head><body><p>x</p></body></html>",
                )
                z.writestr(
                    "OEBPS/b.xhtml",
                    '<?xml version="1.0"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml">'
                    "<head><title>b</title></head><body><p>x</p></body></html>",
                )
                z.writestr("OEBPS/toc.ncx", ncx)
            report = repair_epub(src, dst, RepairFlags(prune_ncx_targets=True))
            self.assertEqual(report.fixes.get("ncx_dangling_targets_pruned"), 1)
            self.assertGreater(report.fixes.get("fix_ncx_playorder", 0), 0)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/toc.ncx").decode()
        self.assertNotIn('id="nav1"', out)
        self.assertNotIn("c0.xhtml", out)
        # the gap healed: the dead middle slot is gone, its successor's
        # playOrder moved down to 2
        self.assertIn('id="nav0" playOrder="1"', out)
        self.assertIn('id="nav2" playOrder="2"', out)
        self.assertNotIn('playOrder="3"', out)
        ET.fromstring(out)


class TestEncodeUrlSpacesEpub(unittest.TestCase):
    """--encode-url-spaces: raw spaces in src/href attribute values are
    percent-encoded across the package, and entries whose names carry raw
    spaces are renamed to their underscore spellings with every reference
    rewritten (v0.44.0; refs to entries that refused the rename still take
    the percent-encode, and refs to absent files have nothing to rename
    so they encode as before)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "in.epub"
        self.dst = Path(self.tmp.name) / "out.epub"

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="a b.xhtml" id="a" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/></spine>'
            "</package>"
        )
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta name="dtb:uid" content="urn:uuid:U"/></head>'
            '<navMap><navPoint id="n1" playOrder="1">'
            "<navLabel><text>A</text></navLabel>"
            '<content src="a b.xhtml"/></navPoint></navMap></ncx>'
        )
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            '</head><body><a href="a b.xhtml">x</a>'
            '<img src="i 1.jpg" alt="i"/></body></html>'
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/a b.xhtml", content)
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/toc.ncx", ncx)

    def test_spaces_encoded_everywhere(self):
        self._build()
        report = repair_epub(self.src, self.dst, RepairFlags(url_spaces=True))
        # The existing entry renames and its three references rewrite;
        # the absent "i 1.jpg" has no entry to rename, so its reference
        # takes the percent-encode as always.
        self.assertEqual(report.fixes.get("entries_renamed"), 1)
        self.assertEqual(report.fixes.get("renamed_refs_rewritten"), 3)
        self.assertEqual(report.fixes.get("url_spaces_encoded"), 1)
        with zipfile.ZipFile(self.dst) as z:
            self.assertIn("OEBPS/a_b.xhtml", z.namelist())
            self.assertNotIn("OEBPS/a b.xhtml", z.namelist())
            opf = z.read("OEBPS/content.opf").decode()
            ncx = z.read("OEBPS/toc.ncx").decode()
            c = z.read("OEBPS/a_b.xhtml").decode()
        self.assertIn('href="a_b.xhtml"', opf)
        self.assertIn('src="a_b.xhtml"', ncx)
        self.assertIn('href="a_b.xhtml"', c)
        self.assertIn('src="i%201.jpg"', c)

    def test_idempotent(self):
        self._build()
        repair_epub(self.src, self.dst, RepairFlags(url_spaces=True))
        dst2 = Path(self.tmp.name) / "out2.epub"
        report = repair_epub(self.dst, dst2, RepairFlags(url_spaces=True))
        self.assertNotIn("url_spaces_encoded", report.fixes)

    def test_opt_in(self):
        self._build()
        report = repair_epub(self.src, self.dst)
        self.assertNotIn("url_spaces_encoded", report.fixes)

    def test_renamed_ref_brackets_are_percent_encoded(self):
        # issue #19: the renamed spelling can still carry '[' / ']'; epubcheck
        # refuses them in a URL path (RSC-020 'Illegal character in path
        # segment'), so the raw form re-flagged every rewritten reference and
        # five books' error counts multiplied. The encoded form decodes back
        # to the raw-spelled entry before lookup.
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr(
                "OEBPS/content.opf",
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" '
                'unique-identifier="bookid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
                "</metadata>"
                "<manifest>"
                '<item href="pic [1].jpg" id="p" media-type="image/jpeg"/>'
                "</manifest>"
                '<spine><itemref idref="p"/></spine>'
                "</package>",
            )
            z.writestr("OEBPS/pic [1].jpg", b"\xff\xd8\xffBINARY")
        report = repair_epub(self.src, self.dst, RepairFlags(url_spaces=True))
        self.assertEqual(report.fixes.get("entries_renamed"), 1)
        self.assertEqual(report.fixes.get("renamed_refs_rewritten"), 1)
        with zipfile.ZipFile(self.dst) as z:
            self.assertIn("OEBPS/pic_[1].jpg", z.namelist())
            self.assertIn(
                'href="pic_%5B1%5D.jpg"',
                z.read("OEBPS/content.opf").decode("utf-8"),
            )

    def test_renamed_ref_ampersand_stays_escaped(self):
        # issue #74: an entry name can carry a literal `&` alongside the
        # space the rename half targets (`Title B&W.png`). The author's
        # value escaped it (`&amp;`), and the rename rewrite rebuilt the
        # reference from the renamed entry's RAW spelling, writing the
        # bare `&` back into the XML attribute: `&W.png` parses as an
        # unterminated entity reference (RSC-016 fatal), and five library
        # books went 0f/Xe -> 1f/0e and were rejected for the regression.
        # The rebuilt path is attribute text and must be escaped; the CSS
        # url() variant is standalone text and keeps the raw form.
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr(
                "OEBPS/content.opf",
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" '
                'unique-identifier="bookid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
                "</metadata>"
                "<manifest>"
                '<item href="c1.xhtml" id="c1" '
                'media-type="application/xhtml+xml"/>'
                '<item href="pic B&W.png" id="p" media-type="image/png"/>'
                "</manifest>"
                '<spine><itemref idref="c1"/></spine>'
                "</package>",
            )
            z.writestr(
                "OEBPS/c1.xhtml",
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t'
                "</title></head><body><p>"
                '<img src="pic B&amp;W.png" alt="p"/></p>'
                '<a href="pic B&amp;W.png">x</a></body></html>',
            )
            z.writestr("OEBPS/pic B&W.png", b"\x89PNG")
        report = repair_epub(self.src, self.dst, RepairFlags(url_spaces=True))
        self.assertEqual(report.fixes.get("entries_renamed"), 1)
        self.assertEqual(report.fixes.get("renamed_refs_rewritten"), 3)
        with zipfile.ZipFile(self.dst) as z:
            self.assertIn("OEBPS/pic_B&W.png", z.namelist())
            opf = z.read("OEBPS/content.opf").decode("utf-8")
            c1 = z.read("OEBPS/c1.xhtml").decode("utf-8")
        self.assertIn('href="pic_B&amp;W.png"', opf)
        self.assertIn('src="pic_B&amp;W.png"', c1)
        self.assertIn('href="pic_B&amp;W.png"', c1)
        self.assertNotIn('href="pic_B&W.png"', opf)
        self.assertNotIn('"pic_B&W.png"', c1)


class TestFixUniqueIdentifier(unittest.TestCase):
    """The OPF-030 wiring repair (v0.56.0): add the id the package names to
    the first dc:identifier when no element carries it; every ambiguous
    shape refuses."""

    OPF_HEAD = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
        'unique-identifier="{uid}">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    )

    def _opf(self, uid: str, idents: str) -> str:
        return self.OPF_HEAD.format(uid=uid) + idents + "</metadata></package>"

    def test_wires_the_first_identifier(self):
        opf = self._opf(
            "bookid",
            "<dc:identifier>urn:uuid:X</dc:identifier>"
            "<dc:identifier>urn:uuid:Y</dc:identifier>",
        )
        out, n = fix_unique_identifier_wiring(opf)
        self.assertEqual(n, 1)
        self.assertIn('<dc:identifier id="bookid">', out)
        self.assertIn("<dc:identifier>urn:uuid:Y</dc:identifier>", out)
        ET.fromstring(out)

    def test_existing_attributes_are_kept(self):
        opf = self._opf(
            "bookid", '<dc:identifier opf:scheme="ISBN">978</dc:identifier>'
        )
        out, n = fix_unique_identifier_wiring(opf)
        self.assertEqual(n, 1)
        self.assertIn('<dc:identifier id="bookid" opf:scheme="ISBN">', out)

    def test_empty_attribute_refuses(self):
        opf = self._opf("", "<dc:identifier>urn:uuid:X</dc:identifier>").replace(
            'unique-identifier=""', ""
        )
        out, n = fix_unique_identifier_wiring(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_invalid_ncname_refuses(self):
        opf = self._opf("1bad", "<dc:identifier>urn:uuid:X</dc:identifier>")
        out, n = fix_unique_identifier_wiring(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_already_wired_refuses(self):
        opf = self._opf(
            "bookid", '<dc:identifier id="other">urn:uuid:X</dc:identifier>'
        )
        # uid names "bookid", the first identifier carries a DIFFERENT id:
        # wiring onto a later element is a choice, refused
        out, n = fix_unique_identifier_wiring(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_uid_carried_anywhere_refuses(self):
        opf = self._opf(
            "bookid",
            "<dc:identifier>urn:uuid:X</dc:identifier>"
            '<dc:identifier id="bookid">urn:uuid:Y</dc:identifier>',
        )
        out, n = fix_unique_identifier_wiring(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_no_identifier_refuses(self):
        opf = self._opf("bookid", "<dc:title>t</dc:title>")
        out, n = fix_unique_identifier_wiring(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_repair_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "OEBPS/content.opf",
                    self._opf("bookid", "<dc:identifier>urn:uuid:X</dc:identifier>"),
                )
                z.writestr(
                    "OEBPS/c1.xhtml",
                    '<?xml version="1.0"?><html '
                    'xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
                    "</head><body><p>x</p></body></html>",
                )
            report = repair_epub(src, dst, flags=RepairFlags(unique_identifier=True))
            self.assertEqual(report.fixes.get("unique_identifier_wired"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    '<dc:identifier id="bookid">',
                    z.read("OEBPS/content.opf").decode("utf-8"),
                )

    def test_repair_also_syncs_the_masked_ncx(self):
        # The eagle shape: the dangling uid wiring MASKS the NCX-001 check
        # (epubcheck cannot compare dtb:uid to an unresolvable identifier).
        # One run must wire the OPF AND align the NCX to the now-resolvable
        # uid, or the fix trades OPF-030 for a surfaced NCX-001.
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr(
                    "OEBPS/content.opf",
                    self._opf("bookid", "<dc:identifier>urn:uuid:X</dc:identifier>"),
                )
                z.writestr("OEBPS/toc.ncx", NCX_BAD)
                z.writestr(
                    "OEBPS/c1.xhtml",
                    '<?xml version="1.0"?><html '
                    'xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
                    "</head><body><p>x</p></body></html>",
                )
            report = repair_epub(src, dst, flags=RepairFlags(unique_identifier=True))
            self.assertEqual(report.fixes.get("unique_identifier_wired"), 1)
            self.assertTrue(report.ncx_uid_synced)
            with zipfile.ZipFile(dst) as z:
                ncx = z.read("OEBPS/toc.ncx").decode("utf-8")
            self.assertIn('content="urn:uuid:X"', ncx)


class TestDeclareMissingItems(unittest.TestCase):
    """The RSC-008 repair (issue #16): declare present-but-undeclared
    resources the book references; never touch the spine."""

    OPF = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
        'unique-identifier="id"><metadata/>'
        '<manifest><item id="c1" href="c1.xhtml" '
        'media-type="application/xhtml+xml"/></manifest>'
        "<spine><itemref idref='c1'/></spine></package>"
    )

    def test_declare_adds_sorted_deterministic_items(self):
        targets = frozenset({"OEBPS/images/b.png", "OEBPS/images/a.png"})
        out, n = declare_missing_manifest_items(self.OPF, "OEBPS", targets)
        self.assertEqual(n, 2)
        a = out.index('id="bindery-d1" href="images/a.png"')
        b = out.index('id="bindery-d2" href="images/b.png"')
        self.assertLess(a, b)
        self.assertIn('media-type="image/png"', out)
        ET.fromstring(out)

    def test_declare_skips_unknowable_media_types(self):
        out, n = declare_missing_manifest_items(
            self.OPF, "OEBPS", frozenset({"OEBPS/data.blob"})
        )
        self.assertEqual((out, n), (self.OPF, 0))

    def test_declare_id_collision_gets_prefixed(self):
        opf = self.OPF.replace(
            "</manifest>",
            '<item id="bindery-d1" href="x.png" media-type="image/png"/></manifest>',
        )
        out, n = declare_missing_manifest_items(
            opf, "OEBPS", frozenset({"OEBPS/y.png"})
        )
        self.assertEqual(n, 1)
        self.assertIn('id="_bindery-d1" href="y.png"', out)

    def test_declare_without_manifest_is_a_noop(self):
        out, n = declare_missing_manifest_items(
            "<package/>", "OEBPS", frozenset({"OEBPS/y.png"})
        )
        self.assertEqual((out, n), ("<package/>", 0))

    def test_collect_finds_img_link_css_and_guide_targets(self):
        entries = {
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<head><title>t</title>"
                '<link rel="stylesheet" href="style.css"/>'
                "<style>p { background: url(bg.png); }</style></head>"
                "<body><p>x</p><img src='images/i.png'/></body></html>"
            ),
            "OEBPS/content.opf": self.OPF,
            "OEBPS/style.css": "p { list-style-image: url(../OEBPS/dot.gif); }",
            "OEBPS/images/i.png": b"\x89PNG\r\n\x1a\n",
            "OEBPS/bg.png": b"\x89PNG\r\n\x1a\n",
            "OEBPS/dot.gif": b"GIF89a",
        }
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                for name, data in entries.items():
                    z.writestr(name, data)
            with zipfile.ZipFile(src) as z:
                opf_text = z.read("OEBPS/content.opf").decode()
                got = collect_undeclared_resources(
                    z, opf_text, "OEBPS", frozenset(z.namelist())
                )
        self.assertEqual(
            got,
            frozenset(
                {
                    "OEBPS/images/i.png",
                    "OEBPS/bg.png",
                    "OEBPS/style.css",
                    "OEBPS/dot.gif",
                }
            ),
        )

    def test_collect_skips_schemes_fragments_spaces_and_declared(self):
        entries = {
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<head><title>t</title></head><body>"
                '<a href="https://x/y.png">e</a>'
                '<a href="c1.xhtml#frag">f</a>'
                '<img src="has space.png"/>'
                '<img src="c1_x.png"/>'
                "</body></html>"
            ),
            "OEBPS/content.opf": self.OPF.replace(
                'media-type="application/xhtml+xml"/>',
                'media-type="application/xhtml+xml"/>'
                '<item id="c1_x" href="c1_x.png" media-type="image/png"/>',
            ),
            "OEBPS/c1_x.png": b"\x89PNG\r\n\x1a\n",
            "OEBPS/has space.png": b"\x89PNG\r\n\x1a\n",
        }
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                for name, data in entries.items():
                    z.writestr(name, data)
            with zipfile.ZipFile(src) as z:
                opf_text = z.read("OEBPS/content.opf").decode()
                got = collect_undeclared_resources(
                    z, opf_text, "OEBPS", frozenset(z.namelist())
                )
        self.assertEqual(got, frozenset())

    def test_repair_end_to_end_declares_the_image(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", self.OPF)
                z.writestr(
                    "OEBPS/c1.xhtml",
                    '<?xml version="1.0"?><html '
                    'xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
                    "</head><body><p>x</p><img src='images/i.png'/></body></html>",
                )
                z.writestr("OEBPS/images/i.png", b"\x89PNG\r\n\x1a\n")
            report = repair_epub(src, dst, flags=RepairFlags(declare_missing=True))
            self.assertEqual(report.fixes.get("manifest_items_declared"), 1)
            with zipfile.ZipFile(dst) as z:
                opf_out = z.read("OEBPS/content.opf").decode()
            self.assertIn('href="images/i.png"', opf_out)
            self.assertIn('media-type="image/png"', opf_out)

    def test_prefixed_manifest_items_count_as_declared(self):
        # issue #20 (Roadside Picnic): a Sony-style OPF writes <opf:item>;
        # the census matched only bare <item>, saw nothing declared, and the
        # declarer duplicated every declaration (one OPF-074 per added item).
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="id"><metadata/>'
            '<manifest xmlns:opf="http://www.idpf.org/2007/opf">'
            '<opf:item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/>'
            '<opf:item id="pic" href="images/i.png" media-type="image/png"/>'
            "</manifest>"
            "<spine><itemref idref='c1'/></spine></package>"
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr(
                    "OEBPS/c1.xhtml",
                    '<?xml version="1.0"?><html '
                    'xmlns="http://www.w3.org/1999/xhtml">'
                    "<body><img src='images/i.png'/></body></html>",
                )
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/images/i.png", b"\x89PNG\r\n\x1a\n")
            with zipfile.ZipFile(src) as z:
                got = collect_undeclared_resources(
                    z, opf, "OEBPS", frozenset(z.namelist())
                )
        self.assertEqual(got, frozenset())

    def test_escaped_ampersand_href_counts_as_declared(self):
        # issue #20 (Designers & Dragons): entry names carry raw '&' while
        # the manifest spells it &amp;. The prune read the escaped spelling
        # as an absent file (deleting live declarations; the declarer then
        # re-added the same files from the raw-& content references, and the
        # two flags swapped the items inside one run). The census resolves
        # the raw-& reference against the &amp;-spelled declaration.
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="id"><metadata/>'
            "<manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="pic" href="K&amp;C.png" media-type="image/png"/>'
            "</manifest>"
            "<spine><itemref idref='c1'/></spine></package>"
        )
        # the content reference carries the RAW ampersand (what a recovering
        # producer writes and what epubcheck's lenient reader accepts)
        content = (
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
            "<body><img src='K&C.png'/></body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("OEBPS/c1.xhtml", content)
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/K&C.png", b"\x89PNG\r\n\x1a\n")
            with zipfile.ZipFile(src) as z:
                got = collect_undeclared_resources(
                    z, opf, "OEBPS", frozenset(z.namelist())
                )
        self.assertEqual(got, frozenset())

    def test_numeric_character_reference_href_counts_as_declared(self):
        # issue #20's resolver decode covers numeric refs too (every XML
        # parser decodes them in attribute values): href="K&#38;C.png" names
        # the entry K&C.png
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="id"><metadata/>'
            "<manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="pic" href="K&#38;C.png" media-type="image/png"/>'
            "</manifest>"
            "<spine><itemref idref='c1'/></spine></package>"
        )
        content = (
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
            "<body><img src='K&C.png'/></body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("OEBPS/c1.xhtml", content)
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/K&C.png", b"\x89PNG\r\n\x1a\n")
            with zipfile.ZipFile(src) as z:
                got = collect_undeclared_resources(
                    z, opf, "OEBPS", frozenset(z.namelist())
                )
        self.assertEqual(got, frozenset())


class TestProtectedNcxAndDoctype(unittest.TestCase):
    def test_ncx_prunes_across_comments(self):
        from bindery.epub import strip_ncx_dangling_targets

        ghost = '<!-- <navPoint><content src="missing"/></navPoint> -->'
        for prefix in ("", "ncx:"):
            with self.subTest(prefix=prefix):
                live = f'<{prefix}navPoint><{prefix}content src="live"/></{prefix}navPoint>'
                dead = f'<{prefix}navPoint><{prefix}content src="missing"/></{prefix}navPoint>'
                ncx = f"<{prefix}navMap>{live}{ghost}{dead}</{prefix}navMap>"
                self.assertEqual(
                    strip_ncx_dangling_targets(ncx, "", frozenset({"live"})),
                    (f"<{prefix}navMap>{live}{ghost}</{prefix}navMap>", 1),
                )

    def test_doctype_replaces_only_actual_declaration(self):
        comment = '<!-- <!DOCTYPE html PUBLIC "comment" "comment"> -->'
        legacy = '<!DOCTYPE html PUBLIC "actual" "actual">'
        doc = f"{comment}\n{legacy}\n<html/>"
        self.assertEqual(
            fix_doctype(doc, 3), (doc.replace(legacy, "<!DOCTYPE html>"), 1)
        )


class TestActualOpfAndAnchorAttributes(unittest.TestCase):
    def test_anchor_census_decodes_ids_and_ignores_quoted_or_protected_markup(self):
        from tests.helpers import build_epub

        doc = (
            '<html><body><p id="caf&eacute;">target</p><a href="#caf%C3%A9">live</a>'
            '<!-- <p id="ghost">ghost</p> --><![CDATA[<p id="cdata"/>]]>'
            """<p title='see id="fake"'>text</p>"""
            '<a href="#ghost">comment</a><a href="#cdata">literal</a>'
            '<a href="#fake">attribute</a></body></html>'
        )
        opf = '<package><manifest><item id="ch" href="ch.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="ch"/></spine></package>'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = build_epub(root / "in.epub", opf, {"ch.xhtml": doc})
            dst = root / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_anchors=True))
            with zipfile.ZipFile(dst) as book:
                fixed = book.read("ch.xhtml").decode()
        self.assertEqual(report.fixes.get("broken_fragment_hrefs_stripped"), 3)
        self.assertIn('<a href="#caf%C3%A9">live</a>', fixed)
        for frag in ("ghost", "cdata", "fake"):
            self.assertNotIn(f'href="#{frag}"', fixed)

    def test_package_version_uses_only_the_package_version_attribute(self):
        from bindery.epub import package_version

        opf = """<!-- <package version="3.0"/> -->
        <opf:package data-version="3.0" title='see version="3.0"' VERSION = '2.0'/>"""
        self.assertEqual(package_version(opf), 2)

    def test_uid_reads_only_real_dc_identifier_and_wiring_ignores_data_ids(self):
        from bindery.epub import fix_unique_identifier_wiring, opf_unique_id

        start = '<package unique-identifier="uid"><metadata>'
        end = "</metadata></package>"
        comment = '<!-- <dc:identifier id="uid">Ghost</dc:identifier> -->'
        title = '<dc:title id="uid">Title</dc:title>'
        uid = '<dc:identifier id="uid">Real ID</dc:identifier>'
        self.assertEqual(opf_unique_id(start + comment + title + uid + end), "Real ID")
        unwired = """<dc:identifier data-id="uid" title='see id="uid"'>Real ID</dc:identifier>"""
        after, count = fix_unique_identifier_wiring(start + comment + unwired + end)
        self.assertEqual(count, 1)
        self.assertIn('<dc:identifier id="uid" data-id="uid"', after)
        self.assertEqual(opf_unique_id(after), "Real ID")
        self.assertEqual(fix_unique_identifier_wiring(after), (after, 0))

    def test_uid_insertion_preserves_the_identifier_tag_spelling(self):
        opf = '<package unique-identifier="uid"><DC:Identifier>id</DC:Identifier></package>'
        expected = opf.replace("<DC:Identifier>", '<DC:Identifier id="uid">')
        self.assertEqual(fix_unique_identifier_wiring(opf), (expected, 1))

    def test_dangling_edges_match_real_attrs_and_preserve_apostrophes(self):
        from bindery.epub import prune_dangling_edges

        comment = """<!-- <spine toc="O'Reilly"/> -->"""
        spine = """<spine title='see toc="O&apos;Reilly"' data-toc="O'Reilly" toc = "O'Reilly"/>"""
        metadata = (
            """<meta name="cover" title='see content="other"' content="O'Reilly"/>"""
        )
        fixed, count = prune_dangling_edges(comment + spine + metadata, {"O'Reilly"})
        self.assertEqual(count, 2)
        self.assertEqual(
            fixed,
            comment + spine.replace(""" toc = "O'Reilly" """.rstrip(), ""),
        )

    def test_scheme_repair_uses_the_shared_identifier_matcher(self):
        from bindery.epub import fix_opf_scheme

        opf = '<opf:dc:identifier opf:scheme="UUID">id</opf:dc:identifier>'
        self.assertEqual(
            fix_opf_scheme(opf), (opf.replace(' opf:scheme="UUID"', ""), 1)
        )


class TestFixContainer(unittest.TestCase):
    """Phase 16 B1: generate META-INF/container.xml at the located OPF. The
    gateway repair: a missing or stale container is an epubcheck fatal that
    locks the whole book out of every shipped repair, and the locator's
    first-.opf fallback never wrote the file it found."""

    OPF = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
        "</metadata></package>"
    )
    CONTAINER = (
        '<?xml version="1.0"?>'
        '<container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
        '<rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )

    @staticmethod
    def _build(path: Path, entries: dict) -> None:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                z.writestr(name, data)

    def test_missing_container_is_generated_at_the_located_opf(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(
                src,
                {
                    "mimetype": "application/epub+zip",
                    "OEBPS/content.opf": self.OPF,
                    "OEBPS/c1.xhtml": CONTENT,
                },
            )
            report = repair_epub(src, dst)  # off by default
            self.assertNotIn("container_generated", report.fixes)
            report = repair_epub(src, dst, RepairFlags(fix_container=True))
            self.assertEqual(report.fixes.get("container_generated"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIsNone(z.testzip())
                container = z.read("META-INF/container.xml").decode("utf-8")
            self.assertIn('full-path="OEBPS/content.opf"', container)
            self.assertIn("urn:oasis:names:tc:opendocument:xmlns:container", container)
            # the generated entry is timestamped from the constant epoch, so
            # two repairs of one book are byte-identical
            with zipfile.ZipFile(dst) as z:
                self.assertEqual(
                    z.getinfo("META-INF/container.xml").date_time,
                    (1980, 1, 1, 0, 0, 0),
                )

    def test_stale_container_pointing_at_an_absent_opf_is_replaced(self):
        stale = self.CONTAINER.replace("OEBPS/content.opf", "OLD/gone.opf")
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(
                src,
                {
                    "mimetype": "application/epub+zip",
                    "META-INF/container.xml": stale,
                    "OEBPS/content.opf": self.OPF,
                    "OEBPS/c1.xhtml": CONTENT,
                },
            )
            report = repair_epub(src, dst, RepairFlags(fix_container=True))
            self.assertEqual(report.fixes.get("container_generated"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertEqual(
                    len([n for n in z.namelist() if n == "META-INF/container.xml"]), 1
                )
                container = z.read("META-INF/container.xml").decode("utf-8")
            self.assertIn('full-path="OEBPS/content.opf"', container)
            self.assertNotIn("gone.opf", container)

    def test_healthy_container_is_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            original = {
                "mimetype": "application/epub+zip",
                "META-INF/container.xml": self.CONTAINER,
                "OEBPS/content.opf": self.OPF,
                "OEBPS/c1.xhtml": CONTENT,
            }
            self._build(src, original)
            report = repair_epub(src, dst, RepairFlags(fix_container=True))
            self.assertNotIn("container_generated", report.fixes)
            with zipfile.ZipFile(dst) as z:
                self.assertEqual(
                    z.read("META-INF/container.xml"),
                    original["META-INF/container.xml"].encode("utf-8"),
                )

    def test_no_locatable_opf_means_no_fix(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(
                src,
                {"mimetype": "application/epub+zip", "c1.xhtml": CONTENT},
            )
            report = repair_epub(src, dst, RepairFlags(fix_container=True))
            self.assertNotIn("container_generated", report.fixes)
            with zipfile.ZipFile(dst) as z:
                self.assertNotIn("META-INF/container.xml", z.namelist())

    def test_generated_container_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            once, twice = Path(td) / "a.epub", Path(td) / "b.epub"
            self._build(
                src,
                {
                    "mimetype": "application/epub+zip",
                    "OEBPS/content.opf": self.OPF,
                    "OEBPS/c1.xhtml": CONTENT,
                },
            )
            repair_epub(src, once, RepairFlags(fix_container=True))
            report = repair_epub(once, twice, RepairFlags(fix_container=True))
            self.assertNotIn("container_generated", report.fixes)

    def test_generate_container_escapes_xml_specials(self):
        """An OPF entry name is book-controlled and lands in a double-quoted
        XML attribute; an unescaped '&' or quote would install a fresh fatal
        into a book the repair just fixed (six-lens audit, 2026-09-12)."""
        for name in ("Tom & Jerry.opf", 'weird"name.opf', "a<b>c.opf", "plain.opf"):
            container = generate_container(name)
            root = ET.fromstring(container)
            rootfile = root.find(
                ".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile"
            )
            self.assertEqual(rootfile.get("full-path"), name)

    def test_ampersand_opf_name_round_trips_through_the_generated_container(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            once, twice = Path(td) / "a.epub", Path(td) / "b.epub"
            opf_name = "OEBPS/Tom & Jerry.opf"
            self._build(
                src,
                {
                    "mimetype": "application/epub+zip",
                    opf_name: self.OPF,
                    "OEBPS/c1.xhtml": CONTENT,
                },
            )
            report = repair_epub(src, once, RepairFlags(fix_container=True))
            self.assertEqual(report.fixes.get("container_generated"), 1)
            with zipfile.ZipFile(once) as z:
                self.assertIsNone(z.testzip())
                container = z.read("META-INF/container.xml").decode("utf-8")
                root = ET.fromstring(container)
                rootfile = root.find(
                    ".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile"
                )
                self.assertEqual(rootfile.get("full-path"), opf_name)
                # the escaping reader: the locator resolves the escaped
                # attribute back to the raw zip entry, not the first-.opf
                # fallback (which a stray duplicate .opf could poison)
                self.assertEqual(_locate_opf(z), opf_name)
            # and the escaped container reads back as healthy, not stale
            report = repair_epub(once, twice, RepairFlags(fix_container=True))
            self.assertNotIn("container_generated", report.fixes)


class TestPruneDanglingEdges(unittest.TestCase):
    """Phase 16 B2: pruning an item must rewrite the edges that point at it
    (spine@toc, item@media-overlay, item@fallback, the EPUB2 cover meta),
    not leave dangling idrefs the gate then rejects."""

    def test_unit_rewrites_each_edge_class(self):
        from bindery.epub import prune_dangling_edges

        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
            '<item id="keep" href="k.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="snd" href="s.mp3" media-overlay="dead"/>'
            '<item id="img" href="i.png" fallback="dead"/>'
            "</manifest>"
            '<spine toc="dead"><itemref idref="keep"/></spine>'
            '<meta name="cover" content="dead"/>'
            "</package>"
        )
        out, n = prune_dangling_edges(opf, {"dead"})
        self.assertEqual(n, 4)
        self.assertNotIn('toc="dead"', out)
        self.assertNotIn('media-overlay="dead"', out)
        self.assertNotIn('fallback="dead"', out)
        self.assertNotIn('content="dead"', out)
        self.assertIn("<spine>", out)  # the optional attribute, removed whole
        self.assertIn('<itemref idref="keep"/>', out)

    def test_edges_to_live_items_are_kept(self):
        from bindery.epub import prune_dangling_edges

        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
            '<item id="alive" href="a.png" media-type="image/png"/>'
            "</manifest>"
            '<spine toc="ncx"><itemref idref="alive"/></spine>'
            '<meta name="cover" content="alive"/>'
            "</package>"
        )
        out, n = prune_dangling_edges(opf, {"dead"})
        self.assertEqual((out, n), (opf, 0))

    def test_guide_refs_to_gone_paths_drop(self):
        # the prune cascade's href edge (2026-11-23): the guide names files,
        # not ids, and a reference whose file a prune dropped reads
        # OPF-031 + RSC-007 -- errors the prune manufactured
        from bindery.epub import prune_guide_refs_to

        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf"><guide>'
            '<reference type="cover" href="text/cover.xhtml"/>'
            '<reference type="toc" href="text/nav.xhtml"/>'
            '<reference type="text" href="text/title.xhtml#start"/>'
            '<reference type="site" href="https://example.com"/>'
            "</guide></package>"
        )
        out, n = prune_guide_refs_to(opf, "OEBPS", {"OEBPS/text/cover.xhtml"})
        self.assertEqual(n, 1)
        self.assertNotIn("cover.xhtml", out)
        self.assertIn('href="text/nav.xhtml"', out)
        self.assertIn('href="text/title.xhtml#start"', out)  # live path, fragment kept
        self.assertIn("https://example.com", out)  # a scheme is never this class

    def test_guide_refs_accept_prefixed_elements(self):
        from bindery.epub import prune_guide_refs_to

        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf"><guide>'
            '<opf:reference type="cover" href="c.xhtml"/>'
            '<opf:reference type="toc" href="nav.xhtml"/>'
            "</guide></package>"
        )
        out, n = prune_guide_refs_to(opf, "", {"c.xhtml"})
        self.assertEqual(n, 1)
        self.assertNotIn("c.xhtml", out)
        self.assertIn('href="nav.xhtml"', out)

    def test_end_to_end_prune_drops_guide_refs_to_pruned_files(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item id="keep" href="k.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="dead" href="dead.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="keep"/></spine>'
            "<guide>"
            '<reference type="cover" href="dead.xhtml"/>'
            '<reference type="text" href="k.xhtml"/>'
            "</guide>"
            "</package>"
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/k.xhtml", CONTENT)
            report = repair_epub(src, dst, RepairFlags(prune_missing=True))
            self.assertEqual(report.fixes.get("manifest_items_pruned"), 1)
            self.assertEqual(report.fixes.get("prune_guide_refs_dropped"), 1)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/content.opf").decode("utf-8")
        self.assertIn('href="k.xhtml"', out)
        self.assertNotIn('type="cover"', out)

    def test_end_to_end_prune_rewrites_what_it_drops(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item id="keep" href="k.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="dead" href="dead.css" media-type="text/css"/>'
            '<item id="snd" href="s.mp3" media-type="audio/mpeg" media-overlay="dead"/>'
            "</manifest>"
            '<spine toc="dead"><itemref idref="keep"/></spine>'
            '<meta name="cover" content="dead"/>'
            "</package>"
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/k.xhtml", CONTENT)
                # the audio file survives the prune; only its edge dies
                z.writestr("OEBPS/s.mp3", b"ID3snd")
            report = repair_epub(src, dst, RepairFlags(prune_missing=True))
            self.assertEqual(report.fixes.get("manifest_items_pruned"), 1)
            self.assertEqual(report.fixes.get("prune_edges_rewritten"), 3)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/content.opf").decode("utf-8")
            self.assertNotIn('"dead"', out)
            self.assertIn('<spine><itemref idref="keep"/></spine>', out)
            self.assertNotIn("dead.css", out)  # the item itself is gone too


class TestFixMediaTypes(unittest.TestCase):
    """Phase 16 B3: manifest media-type normalization. The prevalence class
    is images declared with the wrong type (a jpg stamped image/png by an
    aggregator); the fix is attribute-only, magic-byte-verified."""

    @staticmethod
    def _build(path: Path, media_type: str, data: bytes, quote='"') -> None:
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
            "</metadata>"
            "<manifest>"
            f'<item id="pic" href={quote}pic.jpg{quote} '
            f"media-type={quote}{media_type}{quote}/>"
            "</manifest>"
            '<spine><itemref idref="pic"/></spine></package>'
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/pic.jpg", data)

    def test_wrong_media_type_is_normalized(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, "image/png", b"\xff\xd8\xff\xe0JFIF")
            report = repair_epub(src, dst)  # off by default
            self.assertNotIn("media_types_normalized", report.fixes)
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertEqual(report.fixes.get("media_types_normalized"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    'media-type="image/jpeg"',
                    z.read("OEBPS/content.opf").decode("utf-8"),
                )

    def test_placeholder_image_rename_rewrites_all_references(self):
        cases = (
            (
                "p%20ic.unknown",
                "p ic.unknown",
                "p_ic.jpg",
                b"\xff\xd8\xff\xe0JFIF",
                "jpeg",
            ),
            ("pic", "pic", "pic.png", b"\x89PNG\r\n\x1a\n", "png"),
            ("pic.unknown", "pic.unknown", "pic.gif", b"GIF89a", "gif"),
            ("pic.unknown", "pic.unknown", None, b"\xff\xd8\xff\xe0JFIF", "jpeg"),
            ("pic.unknown", "pic.unknown", None, b"not an image", "png"),
        )
        for href, raw, renamed, data, media in cases:
            with (
                self.subTest(href=href, renamed=renamed, media=media),
                tempfile.TemporaryDirectory() as td,
            ):
                src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
                with zipfile.ZipFile(src, "w") as z:
                    z.writestr("mimetype", "application/epub+zip")
                    z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
                    z.writestr(
                        "OEBPS/content.opf",
                        (
                            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
                            '<manifest><item id="doc" href="doc.xhtml" media-type="application/xhtml+xml"/>'
                            f'<item id="pic" href="{href}" media-type="application/octet-stream"/>'
                            '</manifest><spine><itemref idref="doc"/></spine></package>'
                        ),
                    )
                    chapter = CONTENT.replace(
                        "</head>",
                        f'<style>p {{ background: url("{href}") }}</style></head>',
                    )
                    z.writestr(
                        "OEBPS/doc.xhtml",
                        chapter.replace(
                            "</body>",
                            f'<img src="{href}" style="background: url({href})" /></body>',
                        ),
                    )
                    z.writestr(
                        "OEBPS/sub/style.css", f'p {{ background: url("../{href}") }}'
                    )
                    z.writestr(
                        "OEBPS/sub/art.svg", f'<svg><image href="../{href}" /></svg>'
                    )
                    z.writestr(f"OEBPS/{raw}", data)
                    if renamed is None and media == "jpeg":
                        z.writestr("OEBPS/pic.jpg", b"other member")
                flags = RepairFlags(
                    fix_media_types=True, url_spaces=True, prune_missing=True
                )
                report = repair_epub(src, dst, flags)
                with zipfile.ZipFile(dst) as z:
                    opf = z.read("OEBPS/content.opf").decode()
                    if renamed is None:
                        self.assertIn(
                            f'href="{href}" media-type="application/octet-stream"', opf
                        )
                        self.assertIsNone(report.fixes.get("media_types_normalized"))
                        self.assertEqual(z.read(f"OEBPS/{raw}"), data)
                        continue
                    self.assertEqual(report.fixes.get("entries_renamed"), 1)
                    self.assertEqual(report.fixes.get("media_types_normalized"), 1)
                    self.assertNotIn(f"OEBPS/{raw}", z.namelist())
                    self.assertEqual(z.read(f"OEBPS/{renamed}"), data)
                    self.assertIn(f'href="{renamed}" media-type="image/{media}"', opf)
                    document = z.read("OEBPS/doc.xhtml").decode()
                    self.assertIn(f'src="{renamed}"', document)
                    self.assertIn(f'style="background: url({renamed})"', document)
                    self.assertIn(
                        f'<style>p {{ background: url("{renamed}") }}</style>', document
                    )
                    self.assertIn(
                        f'url("../{renamed}")', z.read("OEBPS/sub/style.css").decode()
                    )
                    self.assertIn(
                        f'href="../{renamed}"', z.read("OEBPS/sub/art.svg").decode()
                    )
                again = Path(td) / "again.epub"
                repair_epub(dst, again, flags)
                self.assertEqual(dst.read_bytes(), again.read_bytes())

    def test_single_quoted_declaration_keeps_its_quote_style(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, "image/png", b"\xff\xd8\xff\xe0JFIF", quote="'")
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertEqual(report.fixes.get("media_types_normalized"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    "media-type='image/jpeg'",
                    z.read("OEBPS/content.opf").decode("utf-8"),
                )

    def test_percent_encoded_entry_name_still_resolves(self):
        # the audit's silent no-op: the peek opened the percent-DECODED
        # resolved path against the zip's RAW entry names, so a wild-style
        # book ("im%20g.jpg" stored, href="im%20g.jpg") never normalized its
        # declaration. The normalized-to-raw map fixed the resolution.
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            opf = (
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
                "</metadata>"
                "<manifest>"
                '<item id="pic" href="im%20g.jpg" media-type="image/png"/>'
                "</manifest>"
                '<spine><itemref idref="pic"/></spine></package>'
            )
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/im%20g.jpg", b"\xff\xd8\xff\xe0JFIF")
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertEqual(report.fixes.get("media_types_normalized"), 1)

    def test_correct_declaration_is_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, "image/jpeg", b"\xff\xd8\xff\xe0JFIF")
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertNotIn("media_types_normalized", report.fixes)

    def test_extension_lie_is_kept_when_the_magic_disagrees(self):
        # a PNG renamed .jpg declared image/png: the extension map alone
        # would "normalize" it to image/jpeg and make the declaration worse
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, "image/png", b"\x89PNG\r\n\x1a\ndata")
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertNotIn("media_types_normalized", report.fixes)

    def test_absent_file_is_left_to_the_prune(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            opf = (
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
                "</metadata>"
                '<manifest><item id="pic" href="pic.jpg" media-type="image/png"/></manifest>'
                '<spine><itemref idref="pic"/></spine></package>'
            )
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
                z.writestr("OEBPS/content.opf", opf)
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertNotIn("media_types_normalized", report.fixes)


class TestFontMediaTypes(unittest.TestCase):
    """v0.56.0: the CSS-007 font half of --fix-media-types. The font/*
    spellings are blessed on both package versions; the magic must confirm
    the extension; .eot is never touched (epubcheck rejects EOT as a font
    src however it is declared)."""

    @staticmethod
    def _build(path: Path, href: str, media_type: str, data: bytes) -> None:
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
            "</metadata>"
            "<manifest>"
            f'<item id="f" href="{href}" media-type="{media_type}"/>'
            "</manifest>"
            "<spine/></package>"
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/" + href, data)

    def test_font_declared_text_plain_is_normalized(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, "f.ttf", "text/plain", b"\x00\x01\x00\x00\x00")
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertEqual(report.fixes.get("media_types_normalized"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    'media-type="font/ttf"',
                    z.read("OEBPS/content.opf").decode("utf-8"),
                )

    def test_font_with_wrong_magic_is_left(self):
        # text/plain declared over a file whose bytes are no font magic:
        # the declaration is wrong but the extension cannot be trusted either
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, "f.ttf", "text/plain", b"not a font at all")
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertNotIn("media_types_normalized", report.fixes)

    def test_woff2_octet_stream_normalized(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, "f.woff2", "application/octet-stream", b"wOF2\x00\x01")
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertEqual(report.fixes.get("media_types_normalized"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    'media-type="font/woff2"',
                    z.read("OEBPS/content.opf").decode("utf-8"),
                )

    def test_eot_is_never_touched(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(
                src, "f.eot", "application/vnd.ms-fontobject", b"\x00\x00\x00lol"
            )
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertNotIn("media_types_normalized", report.fixes)

    def test_probe_survives_source_output_offset_drift(self):
        # issue #18: writestr stamps the ZipInfo it is handed with the
        # DESTINATION offsets, and the copy loop used to hand it the
        # source's own info. On a book whose output entries land at
        # different offsets than the source's (different deflate level),
        # the peek's by-name open then read the wrong entry's local
        # header; 56 books came back unreadable in the 2026-10-25
        # structural run. The image sits BEFORE the OPF so its info is
        # already stamped by the time the OPF's peek probes it; the
        # source is written at compresslevel 9 so the output (default
        # level) drifts from the first deflate entry onward.
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            filler = b"filler text line\n" * 400
            opf = (
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
                "</metadata>"
                "<manifest>"
                '<item id="pic" href="pic.jpg" media-type="image/png"/>'
                "</manifest>"
                "<spine/></package>"
            )
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
                for i in range(6):
                    z.writestr(f"OEBPS/f{i}.xhtml", filler)
                z.writestr("OEBPS/pic.jpg", b"\xff\xd8\xff\xe0JFIF")
                z.writestr("OEBPS/content.opf", opf)
            report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertEqual(report.fixes.get("media_types_normalized"), 1)

    def test_badzipfile_from_the_probe_is_a_skipped_probe(self):
        # issue #18's hardening half: zipfile.BadZipFile subclasses
        # Exception directly (not OSError), so the peek's except tuple
        # missed it and one entry that cannot be opened killed the whole
        # book as unreadable. The probe is best-effort by contract: the
        # item keeps its (wrong but honest) declaration. The failure is
        # injected for the by-name open only — the copy loop's
        # read(item) goes through a ZipInfo and must still succeed.
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, "pic.jpg", "image/png", b"\xff\xd8\xff\xe0JFIF")
            real_open = zipfile.ZipFile.open

            def failing_open(self, name, mode="r", pwd=None, **kw):
                if isinstance(name, str) and name.endswith("pic.jpg"):
                    raise zipfile.BadZipFile("Bad magic number for file header")
                return real_open(self, name, mode, pwd, **kw)

            with mock.patch.object(zipfile.ZipFile, "open", failing_open):
                report = repair_epub(src, dst, RepairFlags(fix_media_types=True))
            self.assertNotIn("media_types_normalized", report.fixes)


class TestFixCover(unittest.TestCase):
    """Phase 16 C, the cover-wiring ruling (2026-09-12: hybrid). The
    deterministic half is the EPUB2 cover meta: a dangling content id is
    re-pointed from the guide when the guide names an existing manifest
    item, and removed when nothing identifies the item. The EPUB3
    properties="cover-image" slice stays audit-only (choosing which image
    is the cover by name is the guesswork the charter forbids)."""

    OPF_HEAD = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:identifier id="bookid">urn:uuid:X</dc:identifier>'
    )
    OPF_TAIL = "</package>"

    @staticmethod
    def _build(path: Path, opf: str) -> None:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/c1.xhtml", CONTENT)
            z.writestr("OEBPS/cover.jpg", b"\xff\xd8\xff\xe0JFIF")

    def test_dangling_meta_is_repointed_from_the_guide(self):
        opf = (
            self.OPF_HEAD
            + '<meta name="cover" content="gone"/>'
            + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="real" href="cover.jpg" media-type="image/jpeg"/>'
            '</manifest><spine><itemref idref="c1"/></spine>'
            '<guide><reference type="cover" title="Cover" href="cover.jpg"/></guide>'
            + self.OPF_TAIL
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, opf)
            report = repair_epub(src, dst)  # off by default
            self.assertNotIn("cover_meta_repointed", report.fixes)
            report = repair_epub(src, dst, RepairFlags(fix_cover=True))
            self.assertEqual(report.fixes.get("cover_meta_repointed"), 1)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/content.opf").decode("utf-8")
            self.assertIn('content="real"', out)
            self.assertNotIn('content="gone"', out)

    def test_dangling_meta_without_a_guide_is_removed(self):
        opf = (
            self.OPF_HEAD
            + '<meta name="cover" content="gone"/>'
            + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine>' + self.OPF_TAIL
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, opf)
            report = repair_epub(src, dst, RepairFlags(fix_cover=True))
            self.assertEqual(report.fixes.get("cover_meta_removed"), 1)
            with zipfile.ZipFile(dst) as z:
                out = z.read("OEBPS/content.opf").decode("utf-8")
            self.assertNotIn('name="cover"', out)

    def test_healthy_meta_is_untouched(self):
        opf = (
            self.OPF_HEAD
            + '<meta name="cover" content="real"/>'
            + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="real" href="cover.jpg" media-type="image/jpeg"/>'
            '</manifest><spine><itemref idref="c1"/></spine>' + self.OPF_TAIL
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, opf)
            report = repair_epub(src, dst, RepairFlags(fix_cover=True))
            self.assertNotIn("cover_meta_repointed", report.fixes)
            self.assertNotIn("cover_meta_removed", report.fixes)
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    'content="real"', z.read("OEBPS/content.opf").decode("utf-8")
                )

    def test_single_quoted_meta_keeps_its_quote_style(self):
        opf = (
            self.OPF_HEAD
            + "<meta name='cover' content='gone'/>"
            + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="real" href="cover.jpg" media-type="image/jpeg"/>'
            '</manifest><spine><itemref idref="c1"/></spine>'
            '<guide><reference type="cover" title="Cover" href="cover.jpg"/></guide>'
            + self.OPF_TAIL
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            self._build(src, opf)
            report = repair_epub(src, dst, RepairFlags(fix_cover=True))
            self.assertEqual(report.fixes.get("cover_meta_repointed"), 1)
            with zipfile.ZipFile(dst) as z:
                self.assertIn(
                    "content='real'", z.read("OEBPS/content.opf").decode("utf-8")
                )

    def test_cover_file_absent_is_left_to_the_prune(self):
        # the meta's item EXISTS but its file is gone: --fix-cover alone
        # leaves it (the declaration is honest), the prune removes the item
        # and the edge completion removes the meta
        opf = (
            self.OPF_HEAD
            + '<meta name="cover" content="real"/>'
            + "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="real" href="gone.jpg" media-type="image/jpeg"/>'
            '</manifest><spine><itemref idref="c1"/></spine>' + self.OPF_TAIL
        )
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("META-INF/container.xml", TestFixContainer.CONTAINER)
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/c1.xhtml", CONTENT)
            report = repair_epub(src, dst, RepairFlags(fix_cover=True))
            self.assertNotIn("cover_meta_repointed", report.fixes)
            self.assertNotIn("cover_meta_removed", report.fixes)
            report = repair_epub(
                src, dst, RepairFlags(fix_cover=True, prune_missing=True)
            )
            self.assertEqual(report.fixes.get("manifest_items_pruned"), 1)
            self.assertEqual(report.fixes.get("prune_edges_rewritten"), 1)


class TestStripStubDocs(unittest.TestCase):
    """--strip-stub-docs (the lossy lane's live fixture): a Bookmate-style
    export whose chapters are all the same short "content unavailable"
    placeholder. The identity rule mirrors the emptytext analyzer's
    placeholder signals: short (not blank), the SAME text across >= 3 spine
    docs and >= 30% of the spine; the whole-spine-stubs book is refused (it
    is EMPTY: re-source, never repair)."""

    STUB_TEXT = "This content is not available."
    CONTAINER = (
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )

    def _build(
        self,
        td,
        *,
        stubs=3,
        chapters=5,
        stub_text=STUB_TEXT,
        interleave=True,
        cover=False,
        carriers=0,
        guide=None,
    ):
        """A Bookmate-like book: `chapters` real chapters plus `stubs` spine
        docs carrying one identical short placeholder. `cover` adds an image
        carrier whose only text is the placeholder itself (the oceanofpdf
        cover shape); `carriers` adds that many image-carrier spine docs
        carrying the same text; `guide` is appended after </spine>."""
        src = Path(td) / "in.epub"
        manifest = [
            f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>'
            for i in range(chapters)
        ]
        manifest.append(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        )
        spine = [f'<itemref idref="c{i}"/>' for i in range(chapters)]
        stub_ids = [f"s{i}" for i in range(stubs)]
        for sid in stub_ids:
            manifest.append(
                f'<item id="{sid}" href="{sid}.xhtml" '
                'media-type="application/xhtml+xml"/>'
            )
        if cover:
            manifest.append(
                '<item id="cov" href="cover.xhtml" media-type="application/xhtml+xml"/>'
            )
        for j in range(carriers):
            manifest.append(
                f'<item id="im{j}" href="im{j}.xhtml" '
                'media-type="application/xhtml+xml"/>'
            )
        if interleave:
            # stubs woven through the spine, the real export's shape
            order = []
            for i in range(chapters):
                order.append(f"c{i}")
                if i < stubs:
                    order.append(f"s{i}")
        else:
            order = [f"c{i}" for i in range(chapters)] + stub_ids[:stubs]
        if cover:
            order.append("cov")
        order += [f"im{j}" for j in range(carriers)]
        spine = [f'<itemref idref="{i}"/>' for i in order]
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:STUB-BOOK</dc:identifier>'
            "</metadata>"
            f"<manifest>{''.join(manifest)}</manifest>"
            f"<spine>{''.join(spine)}</spine>{guide or ''}</package>"
        )
        ncx_points = "".join(
            f'<navPoint id="np-{i}" playOrder="{n + 1}">'
            f"<navLabel><text>{i}</text></navLabel>"
            f'<content src="{i}.xhtml"/></navPoint>'
            for n, i in enumerate(order)
        )
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta name="dtb:uid" content="urn:uuid:STUB-BOOK"/>'
            "</head><docTitle><text>T</text></docTitle>"
            f"<navMap>{ncx_points}</navMap></ncx>"
        )
        nav_lis = "".join(f'<li><a href="{i}.xhtml">{i}</a></li>' for i in order)
        nav = (
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops"><body>'
            f'<nav id="toc" epub:type="toc"><ol>{nav_lis}</ol></nav></body></html>'
        )
        with zipfile.ZipFile(src, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("META-INF/container.xml", self.CONTAINER)
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/toc.ncx", ncx)
            z.writestr("OEBPS/nav.xhtml", nav)
            for i in range(chapters):
                z.writestr(
                    f"OEBPS/c{i}.xhtml",
                    f"<html><body><p>Chapter {i}: "
                    + ("Real chapter prose lives here. " * 40)
                    + "</p></body></html>",
                )
            for sid in stub_ids[:stubs]:
                z.writestr(
                    f"OEBPS/{sid}.xhtml",
                    f"<html><body><p>{stub_text}</p></body></html>",
                )
            if cover:
                # the oceanofpdf cover shape: the book's cover image plus a
                # one-line ad whose text is the very placeholder the stub
                # class counts
                z.writestr(
                    "OEBPS/cover.xhtml",
                    '<html><body><div id="cover"><img alt="image" '
                    'src="cover.jpg"/></div><p><a href="https://oceanofpdf.com">'
                    f"<i>{stub_text}</i></a></p></body></html>",
                )
                z.writestr("OEBPS/cover.jpg", b"\xff\xd8\xff\xe0")
            for j in range(carriers):
                z.writestr(
                    f"OEBPS/im{j}.xhtml",
                    '<html><body><img alt="image" src="im.jpg"/>'
                    f"<p>{stub_text}</p></body></html>",
                )
        return src

    def test_prunes_only_the_declared_toc_and_preserves_nested_live_targets(self):
        prose = '<ul><li>See <a href="s0.xhtml">appendix</a> for details.</li></ul>'
        live_item = '<li><a href="c0.xhtml">Read</a></li>'
        stub_item = '<li><a href="s0.xhtml">Stub</a></li>'
        nested_item = (
            '<li><a href="s1.xhtml">Stub parent</a><ol>' + live_item + "</ol></li>"
        )
        nav = (
            '<html xmlns:epub="http://www.idpf.org/2007/ops"><body>'
            f'<nav epub:type="toc"><ol><li/>{nested_item}{stub_item}</ol></nav>'
            f'<nav epub:type="landmarks"><ol>{stub_item}</ol></nav>{prose}</body></html>'
        )
        ncx_live = '<n:navPoint playOrder="2"><n:content src="c0.xhtml"/></n:navPoint>'
        ncx_stub = '<n:navPoint playOrder="3"><n:content src="s0.xhtml"/></n:navPoint>'
        ncx = (
            '<n:navMap xmlns:n="http://www.daisy.org/z3986/2005/ncx/">'
            '<n:navPoint id="separator"/>'
            '<n:navPoint playOrder="1"><n:content src="s1.xhtml"/>'
            + ncx_live
            + "</n:navPoint>"
            '<n:navPoint playOrder="4"><n:content src="c1.xhtml"/>'
            + ncx_stub
            + "</n:navPoint></n:navMap>"
        )
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td)
            with zipfile.ZipFile(src) as book:
                files = {name: book.read(name) for name in book.namelist()}
            chapter = (
                files["OEBPS/c0.xhtml"].decode().replace("</body>", prose + "</body>")
            )
            files.update(
                {
                    "OEBPS/c0.xhtml": chapter,
                    "OEBPS/nav.xhtml": nav,
                    "OEBPS/toc.ncx": ncx,
                    "OEBPS/undeclared.xhtml": nav,
                }
            )
            write_zip(src, files.items())
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_stub_docs=True))
            self.assertEqual(report.fixes.get("stub_nav_items_dropped"), 2)
            self.assertEqual(report.fixes.get("stub_navpoints_dropped"), 2)
            with zipfile.ZipFile(dst) as book:
                self.assertEqual(book.read("OEBPS/c0.xhtml").decode(), chapter)
                self.assertEqual(book.read("OEBPS/undeclared.xhtml").decode(), nav)
                patched_nav = book.read("OEBPS/nav.xhtml").decode()
                self.assertIn(
                    f'<nav epub:type="toc"><ol><li/>{live_item}</ol></nav>', patched_nav
                )
                self.assertIn(
                    f'<nav epub:type="landmarks"><ol>{stub_item}</ol></nav>',
                    patched_nav,
                )
                patched_ncx = book.read("OEBPS/toc.ncx").decode()
                self.assertIn('<n:navPoint id="separator"/>', patched_ncx)
                for target in ("c0.xhtml", "c1.xhtml"):
                    self.assertIn(target, patched_ncx)
                for target in ("s0.xhtml", "s1.xhtml"):
                    self.assertNotIn(target, patched_ncx)

    def test_stub_class_dropped_with_full_cascade(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_stub_docs=True))
            self.assertEqual(report.fixes.get("stub_docs_dropped"), 3)
            self.assertEqual(report.fixes.get("stub_manifest_items_dropped"), 3)
            self.assertEqual(report.fixes.get("stub_itemrefs_dropped"), 3)
            self.assertEqual(report.fixes.get("stub_navpoints_dropped"), 3)
            self.assertEqual(report.fixes.get("stub_nav_items_dropped"), 3)
            with zipfile.ZipFile(dst) as z:
                names = z.namelist()
                opf = z.read("OEBPS/content.opf").decode()
                ncx = z.read("OEBPS/toc.ncx").decode()
                nav = z.read("OEBPS/nav.xhtml").decode()
        self.assertNotIn("s0.xhtml", "\n".join(names))
        self.assertIn("c0.xhtml", "\n".join(names))
        self.assertNotIn('idref="s0"', opf)
        self.assertNotIn('id="s0"', opf)
        self.assertNotIn('src="s0.xhtml"', ncx)
        # the navPoint removal runs before the always-on playOrder
        # resequencing, so the surviving sequence is strictly 1..5
        self.assertNotIn('playOrder="6"', ncx)
        self.assertIn('playOrder="5"', ncx)
        self.assertNotIn('href="s1.xhtml"', nav)

    def test_off_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst)
        self.assertNotIn("stub_docs_dropped", report.fixes)

    def test_image_carrier_divider_pages_refused(self):
        # the Great Change misfire (issue #1, 2026-10-05): four part-divider
        # pages whose only content is a full-bleed <img>, byte-near-identical
        # except the image number. Their identical head <title> used to weld
        # them (plus the title page) into a fake stub class and offer a strip
        # that deleted real illustrations; the gate caught the deletion at
        # apply time, but the offer itself was wrong. Stub identity pools
        # BODY text and image carriers are exempt outright.
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td, stubs=4, chapters=5)
            rebuilt = Path(td) / "dividers.epub"
            with zipfile.ZipFile(src) as zin, zipfile.ZipFile(rebuilt, "w") as zout:
                for item in zin.infolist():
                    data = zin.read(item)
                    base = item.filename.rsplit("/", 1)[-1]
                    if base.startswith("s") and base.endswith(".xhtml"):
                        data = (
                            b"<html><head><title>T</title></head><body>"
                            b'<p class="centered">'
                            b'<img class="full" src="1.jpg"/></p></body></html>'
                        )
                    zout.writestr(item, data)
            dst = Path(td) / "out.epub"
            report = repair_epub(rebuilt, dst, RepairFlags(strip_stub_docs=True))
        self.assertEqual(report.fixes, {})

    def test_whole_spine_of_stubs_is_refused(self):
        # every doc is the same stub: the book is EMPTY, not repairable
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td, stubs=4, chapters=0)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_stub_docs=True))
        self.assertNotIn("stub_docs_dropped", report.fixes)

    def test_no_repeat_is_refused(self):
        # short docs with DISTINCT text are furniture, not a placeholder class
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td, stubs=3, chapters=5)
            # rewrite the three stub docs with distinct texts
            with zipfile.ZipFile(src) as zin:
                entries = {n: zin.read(n) for n in zin.namelist()}
            for i, t in enumerate(("one", "two", "three")):
                entries[f"OEBPS/s{i}.xhtml"] = (
                    f"<html><body><p>{t}</p></body></html>".encode()
                )
            with zipfile.ZipFile(src, "w") as zout:
                for n, b in entries.items():
                    zout.writestr(n, b)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_stub_docs=True))
        self.assertNotIn("stub_docs_dropped", report.fixes)

    def test_below_fraction_is_refused(self):
        # 3 identical stubs across a 14-doc spine (21%) is under the 30% bar
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td, stubs=3, chapters=12)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_stub_docs=True))
        self.assertNotIn("stub_docs_dropped", report.fixes)

    def test_cover_carrier_with_placeholder_text_survives(self):
        # the Morimoto shape (2026-11-23): the oceanofpdf shells stamp a
        # one-line ad on every page they gut, so the COVER -- an image
        # carrier whose only text is the ad line -- counted as the stub
        # class and dropped, leaving the guide's cover reference dangling
        # (OPF-031 + RSC-007, the -3-error regression the gate rejected).
        # An image carrier is furniture whatever short text it carries.
        guide = (
            "<guide>"
            '<reference type="cover" href="cover.xhtml"/>'
            '<reference type="toc" href="c0.xhtml"/>'
            "</guide>"
        )
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td, stubs=3, chapters=5, cover=True, guide=guide)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_stub_docs=True))
            with zipfile.ZipFile(dst) as z:
                names = z.namelist()
                opf = z.read("OEBPS/content.opf").decode()
        self.assertEqual(report.fixes.get("stub_docs_dropped"), 3)
        self.assertIn("OEBPS/cover.xhtml", names)
        self.assertIn('idref="cov"', opf)
        self.assertIn('href="cover.xhtml"', opf)  # the guide reference survives
        self.assertNotIn("stub_guide_refs_dropped", report.fixes)

    def test_guide_ref_to_a_true_stub_drops(self):
        # the cascade's href edge: a guide reference naming a doc the drop
        # removed would read OPF-031 + RSC-007 on the pruned book
        guide = (
            "<guide>"
            '<reference type="text" href="s0.xhtml"/>'
            '<reference type="cover" href="cover.xhtml"/>'
            "</guide>"
        )
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td, stubs=3, chapters=5, cover=True, guide=guide)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_stub_docs=True))
            with zipfile.ZipFile(dst) as z:
                opf = z.read("OEBPS/content.opf").decode()
        self.assertEqual(report.fixes.get("stub_docs_dropped"), 3)
        self.assertEqual(report.fixes.get("stub_guide_refs_dropped"), 1)
        self.assertNotIn('href="s0.xhtml"', opf)
        self.assertIn('href="cover.xhtml"', opf)

    def test_carriers_do_not_license_the_class(self):
        # placeholder text on image-carrier pages never counts toward the
        # stub license: 4 ad-stamped carriers + 2 true stubs read as a
        # 6-doc class pre-fix and fired; the carriers stay out of the
        # count, so 2 < STUB_MIN_REPEAT refuses
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td, stubs=2, chapters=5, carriers=4)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(strip_stub_docs=True))
        self.assertNotIn("stub_docs_dropped", report.fixes)

    def test_links_into_dropped_stubs_read_absent(self):
        # the Goldfinger class (2026-11-23): a surviving doc linking into a
        # dropped stub doc sailed through the prune -- its existence set
        # still described the source archive, where the stub files exist --
        # and dangled on the pruned book (26 RSC-007s, every repair of
        # these books gate-rejected since the stub strip shipped). The
        # prune's set is the stub drop's set: the href strips, the anchor
        # text stays.
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td, stubs=3, chapters=5)
            linked = Path(td) / "linked.epub"
            with zipfile.ZipFile(src) as zin, zipfile.ZipFile(linked, "w") as zout:
                for item in zin.infolist():
                    data = zin.read(item)
                    if item.filename.endswith("c0.xhtml"):
                        data = data.replace(
                            b"</body>",
                            b'<p>Continued <a href="s0.xhtml#filepos1">here</a>'
                            b" in the next placeholder.</p></body>",
                        )
                    zout.writestr(item, data)
            dst = Path(td) / "out.epub"
            report = repair_epub(
                linked,
                dst,
                RepairFlags(
                    strip_stub_docs=True, prune_missing=True, strip_anchors=True
                ),
            )
            with zipfile.ZipFile(dst) as z:
                c0 = z.read("OEBPS/c0.xhtml").decode()
        self.assertEqual(report.fixes.get("stub_docs_dropped"), 3)
        self.assertEqual(report.fixes.get("missing_file_hrefs_stripped"), 1)
        self.assertNotIn("s0.xhtml", c0)
        self.assertIn("Continued", c0)
        self.assertIn("here", c0)


SCARRED_OPF = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="ID1" '
    'version="2.0">'
    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    "<dc:title>Century Rain</dc:title>"
    '<dc:creator xmlns:ns0="http://www.idpf.org/2007/opf" ns0:role="aut">'
    "Alastair Reynolds</dc:creator>"
    '<dc:identifier id="ID1" ns0:scheme="calibre">'
    "fccddb12-6dd3-4896-ab23-c676558ca98b</dc:identifier>"
    "</metadata>"
    '<manifest><item id="c1" href="c1.xhtml" '
    'media-type="application/xhtml+xml"/><item id="ncx" href="toc.ncx" '
    'media-type="application/x-dtbncx+xml"/></manifest>'
    '<spine toc="ncx"><itemref idref="c1"/></spine></package>'
)

# The Hackers shape (issue #22): no xmlns:dc on <metadata>; every dc:
# element self-declares inline except <dc:date>, whose ELEMENT prefix is
# then unbound, and the identifier's ns0:scheme is out of scope too.
EMBED_SCARRED_OPF = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="ID1" '
    'version="2.0">'
    "<metadata>"
    '<dc:title xmlns:dc="http://purl.org/dc/elements/1.1/">Hackers</dc:title>'
    '<dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:ns0="http://www.idpf.org/2007/opf" ns0:role="aut" '
    'ns0:file-as="Levy, Steven">Steven Levy</dc:creator>'
    '<dc:identifier xmlns:dc="http://purl.org/dc/elements/1.1/" id="ID1" '
    'ns0:scheme="calibre">fccddb12-6dd3-4896-ab23-c676558ca98b</dc:identifier>'
    "<dc:date>2001-01-02</dc:date>"
    "</metadata>"
    '<manifest><item id="c1" href="c1.xhtml" '
    'media-type="application/xhtml+xml"/><item id="ncx" href="toc.ncx" '
    'media-type="application/x-dtbncx+xml"/></manifest>'
    '<spine toc="ncx"><itemref idref="c1"/></spine></package>'
)


class TestUnboundPrefix(unittest.TestCase):
    """Issue #9: the Calibre embed scar. One dc: element carries an
    ns0:-prefixed attribute whose declaration sits on a sibling, out of XML
    scope: two RSC-016 fatals plus OPF-030 on the unique-identifier, and the
    NCX uid sync measures as no gain while the package is unparseable."""

    def _build(self, td: str) -> tuple[Path, Path]:
        src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
        with zipfile.ZipFile(src, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/c1.xhtml", CONTENT)
            z.writestr("OEBPS/toc.ncx", NCX_BAD)
            z.writestr("OEBPS/content.opf", SCARRED_OPF)
        return src, dst

    def test_off_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._build(td)
            report = repair_epub(src, dst)
        self.assertNotIn("unbound_prefixes_bound", report.fixes)

    def test_scarred_opf_bound_and_ncx_synced(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._build(td)
            self.assertTrue(ncx_uid_mismatch(src))
            report = repair_epub(src, dst, RepairFlags(unbound_prefix=True))
            self.assertEqual(report.fixes.get("unbound_prefixes_bound"), 1)
            self.assertTrue(report.ncx_uid_synced)
            with zipfile.ZipFile(dst) as z:
                opf = z.read("OEBPS/content.opf").decode()
            self.assertIn(
                '<dc:identifier xmlns:ns0="http://www.idpf.org/2007/opf" '
                'id="ID1" ns0:scheme="calibre">',
                opf,
            )
            # the healthy sibling is untouched
            self.assertIn(
                '<dc:creator xmlns:ns0="http://www.idpf.org/2007/opf" ns0:role="aut">',
                opf,
            )
            # the bound package parses and its unique-identifier resolves
            ET.fromstring(opf)
            self.assertFalse(ncx_uid_mismatch(dst))

    def _build_embed_scar(self, td: str) -> tuple[Path, Path]:
        src, dst = Path(td) / "in.epub", Path(td) / "out.epub"
        with zipfile.ZipFile(src, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/c1.xhtml", CONTENT)
            # the real specimen's NCX is prefixed throughout (v0.57.1)
            z.writestr("OEBPS/toc.ncx", NCX_BAD_PREFIXED)
            z.writestr("OEBPS/content.opf", EMBED_SCARRED_OPF)
        return src, dst

    def test_embed_scar_element_and_attribute_bound(self):
        # Issue #22: one run binds both halves of the 9.7.0 scar. On the
        # specimen each fix alone left the other masked behind a still-fatal
        # package (1f/1e -> 1f/0e); together they parse it clean. The NCX
        # sync fires on the specimen's prefixed meta spelling (v0.57.1).
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._build_embed_scar(td)
            report = repair_epub(src, dst, RepairFlags(unbound_prefix=True))
            self.assertEqual(report.fixes.get("unbound_prefixes_bound"), 2)
            self.assertTrue(report.ncx_uid_synced)
            with zipfile.ZipFile(dst) as z:
                opf = z.read("OEBPS/content.opf").decode()
            self.assertIn(
                '<dc:date xmlns:dc="http://purl.org/dc/elements/1.1/">2001-01-02</dc:date>',
                opf,
            )
            self.assertIn(
                '<dc:identifier xmlns:ns0="http://www.idpf.org/2007/opf" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" id="ID1"',
                opf,
            )
            ET.fromstring(opf)

    def test_off_by_default_embed_scar(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._build_embed_scar(td)
            report = repair_epub(src, dst)
        self.assertNotIn("unbound_prefixes_bound", report.fixes)


class TestNumericRefHrefDecode(unittest.TestCase):
    """The hex branch of the issue #20 decode: the regex captured the x into
    the digits group and int('x2013', 16) raised ValueError on the first href
    carrying &#x2013;, killing the whole-library --all sweep (2026-11-03; 36
    hrefs across 5 books, every one an external URL the decode reaches before
    the scheme check). XML spells hex refs with a lowercase x only; the regex
    was right, the int call ate the x."""

    def test_hex_ref_decodes(self):
        self.assertEqual(_decode_numeric_refs("8&#x2013;5-million"), "8–5-million")

    def test_decimal_ref_unchanged(self):
        self.assertEqual(_decode_numeric_refs("K&#38;C.png"), "K&C.png")

    def test_out_of_range_ref_stays_encoded(self):
        self.assertEqual(_decode_numeric_refs("a&#x110000;b"), "a&#x110000;b")

    def test_internal_hex_ref_href_resolves_to_its_entry(self):
        # the issue #20 contract extended to hex: href="a&#x2013;b.xhtml"
        # names the raw entry a–b.xhtml
        self.assertEqual(_resolve_href("OEBPS", "a&#x2013;b.xhtml"), "OEBPS/a–b.xhtml")

    def test_external_hex_ref_href_survives_the_anchor_prune(self):
        # the crash shape end-to-end: an <a> href carrying &#x2013; (an
        # external URL) went through _resolve_href inside
        # strip_missing_file_hrefs and raised, killing the sweep
        text = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>'
            '<a href="http://techcrunch.com/2011/02/01kleiner-perkins-leads'
            '-8&#x2013;5-million-round-for-path/">x</a>'
            "</p></body></html>"
        )
        out, n = strip_missing_file_hrefs(text, "OEBPS", frozenset({"OEBPS/c1.xhtml"}))
        self.assertEqual(n, 0)
        self.assertEqual(out, text)


class TestFixPackageVersion(unittest.TestCase):
    """--fix-package-version (OPF-001): only the literal version="1.0"
    qualifies; everything else refuses (the 2026-11-03 triage: 25 of 26
    carriers are exactly this spelling, and the 26th -- an OEB-1.0-namespace
    package with no version attribute -- is the designed refusal)."""

    def test_only_the_real_version_token_is_changed(self):
        for old, new in (("2.0.1", "2.0"), ("3.1", "3.0")):
            with self.subTest(version=old):
                prefix = """<!-- <package version="3.1"> -->
                <opf:package data-version='3.1' title='see version="1.0"' """
                opf = prefix + f'version="{old}">'
                expected = prefix + f'version="{new}">'
                self.assertEqual(fix_package_version(opf), (expected, 1))
        ambiguous = '<package version="3.1" version="2.0.1">'
        self.assertEqual(fix_package_version(ambiguous), (ambiguous, 0))

    def test_rewrites_double_quoted_one_dot_zero(self):
        opf = '<package xmlns="http://www.idpf.org/2007/opf" version="1.0" unique-identifier="id">'
        out, n = fix_package_version(opf)
        self.assertEqual(n, 1)
        self.assertIn('version="2.0"', out)

    def test_rewrites_single_quoted_one_dot_zero(self):
        opf = "<package version='1.0'>"
        out, n = fix_package_version(opf)
        self.assertEqual(n, 1)
        self.assertIn("version='2.0'", out)

    def test_namespaced_package_tag_is_matched(self):
        opf = '<opf:package xmlns:opf="http://www.idpf.org/2007/opf" version="1.0">'
        out, n = fix_package_version(opf)
        self.assertEqual(n, 1)
        self.assertIn('version="2.0"', out)

    def test_missing_attribute_refuses(self):
        opf = '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id">'
        self.assertEqual(fix_package_version(opf), (opf, 0))

    def test_other_values_refuse(self):
        for v in ("1.1", "1.0.1", "2.0", "3.0", "1"):
            opf = f'<package version="{v}">'
            self.assertEqual(fix_package_version(opf), (opf, 0), v)

    def test_package_version_reads_two_after_the_fix(self):
        from bindery.epub import package_version

        out, _ = fix_package_version('<package version="1.0">')
        self.assertEqual(package_version(out), 2)


class TestContainerVersionAndGuides(unittest.TestCase):
    def test_container_version_preserves_every_rendition(self):
        rootfiles = (
            '<rootfiles><rootfile full-path="alternate.pdf" media-type="application/pdf"/>'
            '<rootfile full-path="book.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles>"
        )
        for attrs in ("", " version='2.0'"):
            text = "<ocf:container" + attrs + ">" + rootfiles + "</ocf:container>"
            out, count = epub.fix_container_version(text)
            expected = (
                (
                    '<ocf:container version="1.0">'
                    if not attrs
                    else "<ocf:container version='1.0'>"
                )
                + rootfiles
                + "</ocf:container>"
            )
            self.assertEqual((out, count), (expected, 1))
            self.assertEqual(epub.fix_container_version(out), (out, 0))

    def test_conflicting_and_nested_guides_are_left_alone(self):
        guide = '<guide><reference type="text" href="chapter.xhtml"/></guide>'
        different = guide.replace("chapter.xhtml", "intro.xhtml")
        start = (
            '<package version="2.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>Title</dc:title></metadata>"
        )
        for text in (
            start + guide + different + "</package>",
            start + "<metadata>" + guide + guide + "</metadata></package>",
            '<package version="3.0">' + guide + guide + "</package>",
        ):
            self.assertEqual(epub.dedupe_guides(text), (text, 0))
        self.assertEqual(
            epub.dedupe_guides(start + guide * 3 + "</package>"),
            (start + guide + "</package>", 2),
        )


class TestFixDoctype(unittest.TestCase):
    """--fix-doctype (HTM-004): only a PRESENT-but-forbidden declaration
    fires -- EPUB 3 requires any DOCTYPE to be <!DOCTYPE html>, and EPUB
    2's OPS content docs are XHTML 1.1, so an XHTML 1.x public doctype in
    the other profile is the census's two flagged shapes. An ABSENT
    DOCTYPE is legal in both profiles and the oracle tolerates it: the
    first whole-library firing census measured insertion flat on ~2,400
    of 2,545 firing books (never converging, since an equal book never
    applies), so insertion was removed before release."""

    XHTML11 = (
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
    )

    def test_epub2_wrong_doctype_is_replaced(self):
        text = (
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" '
            '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">\n<html></html>'
        )
        out, n = fix_doctype(text, 2)
        self.assertEqual(n, 1)
        self.assertTrue(out.startswith(self.XHTML11))
        self.assertNotIn("XHTML 1.0 Strict", out)

    def test_epub3_legacy_doctype_becomes_html(self):
        text = f"{self.XHTML11}\n<html></html>"
        out, n = fix_doctype(text, 3)
        self.assertEqual(n, 1)
        self.assertTrue(out.startswith("<!DOCTYPE html>\n<html>"))

    def test_epub3_xhtml10_doctype_is_also_forbidden(self):
        text = (
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
            '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">\n'
            "<html></html>"
        )
        out, n = fix_doctype(text, 3)
        self.assertEqual(n, 1)
        self.assertTrue(out.startswith("<!DOCTYPE html>\n<html>"))

    def test_missing_doctype_is_a_noop(self):
        # legal in both profiles; the oracle tolerates it and insertion
        # measured flat on the whole first firing census
        text = '<?xml version="1.0" encoding="utf-8"?>\n<html></html>'
        self.assertEqual(fix_doctype(text, 2), (text, 0))
        self.assertEqual(fix_doctype(text, 3), (text, 0))

    def test_matching_doctype_is_a_noop(self):
        text = f"{self.XHTML11}\n<html></html>"
        self.assertEqual(fix_doctype(text, 2), (text, 0))

    def test_whitespace_variant_of_the_expected_form_is_a_noop(self):
        text = (
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN"\n '
            '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n<html></html>'
        )
        self.assertEqual(fix_doctype(text, 2), (text, 0))

    def test_internal_subset_is_left_alone(self):
        text = '<!DOCTYPE html [ <!ENTITY custom "x"> ]>\n<html></html>'
        self.assertEqual(fix_doctype(text, 2), (text, 0))

    def test_unknown_version_licenses_nothing(self):
        text = f"{self.XHTML11}\n<html></html>"
        self.assertEqual(fix_doctype(text, None), (text, 0))


class TestPruneInvalidGuideRefs(unittest.TestCase):
    """--prune-invalid-guide-refs (OPF-032): a guide reference whose target
    is declared but is not an OPS content document is removed; the guide is
    furniture, so removal is content-neutral. Undeclared targets (OPF-031,
    declare-missing's lane) and external schemes are left alone."""

    OPF = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
        'unique-identifier="id"><metadata/>'
        "<manifest>"
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="cover" href="images/cover.jpg" media-type="image/jpeg"/>'
        '<item id="css" href="style.css" media-type="text/css"/>'
        "</manifest>"
        "<spine><itemref idref='c1'/></spine>"
        "<guide>"
        '<reference type="cover" title="Cover" href="images/cover.jpg"/>'
        '<reference type="text" title="Chapter" href="c1.xhtml"/>'
        '<reference type="other.ms-thumbimage-standard" title="T" '
        'href="images/cover.jpg"/>'
        '<reference type="toc" title="Toc" href="style.css"/>'
        "</guide></package>"
    )

    def test_non_content_doc_references_are_removed(self):
        out, n = prune_invalid_guide_refs(self.OPF, "OEBPS")
        # cover.jpg x2 removed; c1.xhtml kept; style.css removed (a CSS item
        # is declared but not a content doc)
        self.assertEqual(n, 3)
        self.assertNotIn('type="cover"', out)
        self.assertNotIn("other.ms-thumbimage-standard", out)
        self.assertNotIn('title="Toc"', out)
        self.assertIn('href="c1.xhtml"', out)

    def test_undeclared_target_is_left_alone(self):
        opf = self.OPF.replace(
            "</guide>",
            '<reference type="start" title="S" href="ghost.xhtml"/></guide>',
        )
        out, n = prune_invalid_guide_refs(opf, "OEBPS")
        self.assertEqual(n, 3)
        self.assertIn('href="ghost.xhtml"', out)

    def test_external_scheme_is_left_alone(self):
        opf = self.OPF.replace(
            "</guide>",
            '<reference type="web" title="W" href="https://example.com/x.jpg"/>'
            "</guide>",
        )
        out, n = prune_invalid_guide_refs(opf, "OEBPS")
        self.assertEqual(n, 3)
        self.assertIn("https://example.com/x.jpg", out)


class TestPruneMissingGuideRefs(unittest.TestCase):
    """Issue #269: a guide reference to a file the book does not have."""

    DEAD = '<reference type="title-page" title="T" href="Text/ghost.xhtml#a"/>'
    LIVE = '<reference type="text" title="C" href="c1.xhtml"/>'

    def _run(self, refs, present=(), prefix=""):
        opf = (
            f"<package><manifest><item id='c' href='c1.xhtml' "
            f"media-type='application/xhtml+xml'/></manifest><{prefix}guide>"
            f"{refs}</{prefix}guide></package>"
        )
        names = frozenset({"OEBPS/c1.xhtml", *present})
        out, n = epub.prune_missing_guide_refs(opf, "OEBPS", names)
        self.assertEqual(epub.prune_missing_guide_refs(out, "OEBPS", names), (out, 0))
        return out.split("</manifest>")[1].removesuffix("</package>"), n

    def test_dead_reference_goes_and_an_empty_guide_with_it(self):
        paired = self.DEAD.replace("/>", "></reference>")
        for dead in (self.DEAD, paired, f"\n  {self.DEAD}\n"):
            with self.subTest(dead=dead):
                self.assertEqual(self._run(dead), ("", 1))
                self.assertEqual(
                    self._run(dead.rstrip() + self.LIVE),
                    (f"<guide>{self.LIVE}</guide>", 1),
                )
        opf = self.DEAD.replace("<reference", "<o:reference")
        self.assertEqual(self._run(opf, prefix="o:"), ("", 1))
        self.assertEqual(self._run(f"<!-- n -->{self.DEAD}"), ("<!-- n -->", 1))

    def test_every_other_reference_stays(self):
        for refs, present in (
            (self.LIVE, ()),
            (self.DEAD, ("OEBPS/Text/ghost.xhtml",)),
            (self.DEAD, ("OEBPS/other/Ghost.xhtml",)),
            ('<reference type="x" title="W" href="https://example.com/a"/>', ()),
            ('<reference type="x" title="W"/>', ()),
            (f"<!-- {self.DEAD} -->", ()),
        ):
            with self.subTest(refs=refs, present=present):
                self.assertEqual(
                    self._run(refs, present), (f"<guide>{refs}</guide>", 0)
                )

    def test_every_guide_prune_removes_the_empty_guide(self):
        opf = f"<package><guide>{self.DEAD}</guide></package>"
        out, n = epub.prune_guide_refs_to(opf, "", {"Text/ghost.xhtml"})
        self.assertEqual((out, n), ("<package></package>", 1))


class TestFixItemProperties(unittest.TestCase):
    """--fix-item-properties (OPF-014): the census reads what each content
    document contains and the patcher merges the tokens into the owning
    manifest item. EPUB 3 vocabulary only (the caller gates on the package
    version)."""

    def _book(self, td, *, scripted=True, remote=False, version="3.0"):
        src = Path(td) / "in.epub"
        props = ' properties="nav"' if version == "3.0" else ""
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            f'version="{version}" unique-identifier="id"><metadata/>'
            "<manifest>"
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml"'
            f"{props}/>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest>"
            "<spine><itemref idref='c1'/></spine></package>"
        )
        doc = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body><p>x</p></body></html>'
        nav = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>n</title>'
            + ("<script>1</script>" if scripted else "")
            + (
                '<link href="https://example.com/x.css" rel="stylesheet"/>'
                if remote
                else ""
            )
            + '</head><body><nav epub:type="toc"><ul><li><a href="c1.xhtml">c</a></li></ul></nav></body></html>'
        )
        with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/nav.xhtml", nav)
            z.writestr("OEBPS/c1.xhtml", doc)
        return src, opf

    def test_scripted_nav_gains_the_token_merged_sorted(self):
        with tempfile.TemporaryDirectory() as td:
            src, opf = self._book(td, scripted=True)
            with zipfile.ZipFile(src) as z:
                props = collect_item_properties(z)
            self.assertEqual(props, {"OEBPS/nav.xhtml": frozenset({"scripted"})})
            out, n = fix_manifest_item_properties(opf, "OEBPS", props)
            self.assertEqual(n, 1)
            self.assertIn('properties="nav scripted"', out)

    def test_remote_resources_detected_from_link_and_src(self):
        with tempfile.TemporaryDirectory() as td:
            src, opf = self._book(td, scripted=True, remote=True)
            with zipfile.ZipFile(src) as z:
                props = collect_item_properties(z)
            self.assertEqual(
                props["OEBPS/nav.xhtml"], frozenset({"scripted", "remote-resources"})
            )
            out, _ = fix_manifest_item_properties(opf, "OEBPS", props)
            self.assertIn('properties="nav remote-resources scripted"', out)

    def test_script_types_and_real_resource_references(self):
        documents = {
            "blocks.xhtml": (
                '<script type="application/json">{"example":"x"}</script>'
                '<script type="text/x-template" src="https://example.com/data">'
                '<![CDATA[</script><img src="https://example.com/fake"/>]]></script>'
                '<script type="text/javascript; charset=utf-8">x</script>'
            ),
            "module.xhtml": '<script type="MoDuLe">x</script>',
            "classic.xhtml": '<script type="Text/JavaScript">x</script>',
            "form.xhtml": "<form></form>",
            "text.xhtml": (
                '<!-- <form/><img src="https://example.com/fake"/> -->'
                '<p>audio src="https://example.com/outside" and url(https://example.com/x)</p>'
                """<p title="literal src='https://example.com/fake'"></p>"""
                '<p data-src="https://example.com/fake"> &lt;svg/&gt; </p>'
                "<style>/* url(https://example.com/comment) */"
                'p::after { content: "url(https://example.com/string)" }</style>'
            ),
            "image.xhtml": '<img src="https://example.com/image"/>',
            "link.xhtml": '<link rel="stylesheet" href="https://example.com/css"/>',
            "style-attribute.xhtml": (
                '<p style="background-image: url(&quot;https://example.com/a&quot;);"></p>'
            ),
            "style-body.xhtml": (
                "<style><![CDATA[p { background: url(https://example.com/a) }]]></style>"
            ),
        }
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, body in documents.items():
                z.writestr(name, "<html>" + body + "</html>")
        with zipfile.ZipFile(buf) as z:
            props = collect_item_properties(z)
        self.assertEqual(
            props,
            {
                "module.xhtml": frozenset({"scripted"}),
                "classic.xhtml": frozenset({"scripted"}),
                "form.xhtml": frozenset({"scripted"}),
                "image.xhtml": frozenset({"remote-resources"}),
                "link.xhtml": frozenset({"remote-resources"}),
                "style-attribute.xhtml": frozenset({"remote-resources"}),
                "style-body.xhtml": frozenset({"remote-resources"}),
            },
        )

    def test_item_already_carrying_the_token_is_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            src, opf = self._book(td, scripted=True)
            with zipfile.ZipFile(src) as z:
                props = collect_item_properties(z)
            patched, _ = fix_manifest_item_properties(opf, "OEBPS", props)
            out, n = fix_manifest_item_properties(patched, "OEBPS", props)
            self.assertEqual(n, 0)

    def test_content_doc_without_findings_is_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            src, _ = self._book(td, scripted=False)
            with zipfile.ZipFile(src) as z:
                self.assertEqual(collect_item_properties(z), {})

    def test_form_and_svg_earn_their_tokens(self):
        # epubcheck 5.3 demands scripted for form documents (tag-off bisection
        # on the Rustonomicon's scraped GitHub page isolated the form) and
        # svg for documents carrying an <svg>; both are the same declare-
        # reality move
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            opf = (
                '<?xml version="1.0"?><package '
                'xmlns="http://www.idpf.org/2007/opf" version="3.0" '
                'unique-identifier="id"><metadata/><manifest>'
                '<item id="c1" href="c1.xhtml" '
                'media-type="application/xhtml+xml"/></manifest>'
                "<spine><itemref idref='c1'/></spine></package>"
            )
            doc = (
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t'
                "</title></head><body>"
                '<form action="x"><input/></form>'
                '<svg xmlns="http://www.w3.org/2000/svg"><circle r="1"/></svg>'
                "</body></html>"
            )
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/c1.xhtml", doc)
            with zipfile.ZipFile(src) as z:
                props = collect_item_properties(z)
        self.assertEqual(props, {"OEBPS/c1.xhtml": frozenset({"scripted", "svg"})})


def _flag_book_opf(*, version="2.0", extra_items="", guide=""):
    """The minimal one-content-doc package the flag end-to-end classes
    build their books from (the shared half of the boilerplate the
    v0.62.x review flagged as a second parallel harness)."""
    return (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" '
        f'version="{version}" unique-identifier="id">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:identifier id="id">x</dc:identifier>'
        "<dc:title>t</dc:title><dc:language>en</dc:language></metadata>"
        "<manifest>"
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        f"{extra_items}</manifest>"
        "<spine><itemref idref='c1'/></spine>"
        f"{guide}</package>"
    )


_PLAIN_DOC = (
    '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
    "<head><title>t</title></head><body><p>x</p></body></html>"
)


def _run_flag_repair(flags, opf, docs):
    """Build the minimal book from (opf, docs), run repair_epub with
    `flags`, and return (report, {entry: decoded text}) for every text
    entry of the candidate (bytes entries are not decoded)."""
    with tempfile.TemporaryDirectory() as td:
        s, d = Path(td) / "in.epub", Path(td) / "out.epub"
        with zipfile.ZipFile(s, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/content.opf", opf)
            for name, data in docs.items():
                z.writestr(name, data)
        report = repair_epub(s, d, flags)
        with zipfile.ZipFile(d) as z:
            entries = {
                n: z.read(n).decode("utf-8")
                for n in z.namelist()
                if isinstance(docs.get(n), str) or n.endswith(".opf")
            }
    return report, entries


class TestFlagPackageVersionEndToEnd(unittest.TestCase):
    """--fix-package-version through the real repair: the OPF-001 carrier
    (version="1.0") gets the 2.0 spelling and the count lands in fixes."""

    def test_repair_epub_rewrites_the_version(self):
        report, entries = _run_flag_repair(
            RepairFlags(package_version=True),
            _flag_book_opf(version="1.0"),
            {"OEBPS/c1.xhtml": _PLAIN_DOC},
        )
        self.assertEqual(report.fixes.get("package_version_fixed"), 1)
        opf = entries["OEBPS/content.opf"]
        self.assertIn('version="2.0"', opf)
        ET.fromstring(opf)


class TestFlagDoctypeEndToEnd(unittest.TestCase):
    """--fix-doctype through the real repair: an EPUB2 doc carrying the
    forbidden XHTML 1.0 Strict declaration gains the XHTML 1.1 one, keyed
    off the package version."""

    def test_repair_epub_replaces_the_epub2_doctype(self):
        doc = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" '
            '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            "<head><title>t</title></head><body><p>x</p></body></html>"
        )
        report, entries = _run_flag_repair(
            RepairFlags(doctype=True), _flag_book_opf(), {"OEBPS/c1.xhtml": doc}
        )
        self.assertEqual(report.fixes.get("doctype_normalized"), 1)
        out = entries["OEBPS/c1.xhtml"]
        self.assertIn('"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd"', out)
        self.assertNotIn("XHTML 1.0 Strict", out)


class TestFlagGuidePruneEndToEnd(unittest.TestCase):
    """--prune-invalid-guide-refs through the real repair: the Random House
    msr shape (a guide cover reference to a declared JPEG) is removed."""

    def test_repair_epub_prunes_the_jpeg_guide_ref(self):
        opf = _flag_book_opf(
            extra_items='<item id="cover" href="cover.jpg" media-type="image/jpeg"/>',
            guide=(
                '<reference type="other.ms-coverimage-standard" title="Cover" '
                'href="cover.jpg"/>'
                '<reference type="toc" title="T" href="c1.xhtml"/>'
            ),
        )
        report, entries = _run_flag_repair(
            RepairFlags(prune_guide_refs=True),
            opf,
            {"OEBPS/c1.xhtml": _PLAIN_DOC, "OEBPS/cover.jpg": b"\xff\xd8\xff\xe0"},
        )
        self.assertEqual(report.fixes.get("invalid_guide_refs_pruned"), 1)
        opf_out = entries["OEBPS/content.opf"]
        self.assertIn('href="c1.xhtml"', opf_out)
        self.assertNotIn("ms-coverimage-standard", opf_out)


class TestFlagItemPropertiesEndToEnd(unittest.TestCase):
    """--fix-item-properties through the real repair: an EPUB3 nav with a
    script gains `scripted` beside `nav`; the same defect on an EPUB2
    package refuses (properties is EPUB3 vocabulary)."""

    def _run(self, version):
        opf = _flag_book_opf(
            version=version,
            extra_items=(
                '<item id="nav" href="nav.xhtml" '
                'media-type="application/xhtml+xml" properties="nav"/>'
            ),
        ).replace("<itemref idref='c1'/>", "<itemref idref='nav'/>")
        docs = {
            "OEBPS/nav.xhtml": (
                '<html xmlns="http://www.w3.org/1999/xhtml">'
                "<head><title>n</title><script>1</script></head>"
                "<body><p>x</p></body></html>"
            )
        }
        return _run_flag_repair(RepairFlags(item_properties=True), opf, docs)

    def test_epub3_nav_gains_scripted(self):
        report, entries = self._run("3.0")
        self.assertEqual(report.fixes.get("item_properties_added"), 1)
        self.assertIn('properties="nav scripted"', entries["OEBPS/content.opf"])

    def test_epub2_package_refuses(self):
        report, entries = self._run("2.0")
        self.assertNotIn("item_properties_added", report.fixes)
        out = entries["OEBPS/content.opf"]
        self.assertIn('properties="nav"', out)
        self.assertNotIn("scripted", out)


class TestPathAndCssResourceRepairs(unittest.TestCase):
    def test_css_imports_preserve_css_escapes_comments_and_inactive_rules(self):
        text = (
            '/* @import "comment.css"; */\n'
            "@layer foundation;\n"
            '@import "missing.css";\n'
            r'@import "keep\20 me.css";'
            "\n"
            r"@import url(\6b eep.css);"
            "\n"
            '@import url("https://example.com/no.css");\n'
            "@import url(//example.com/no.css);\n"
            '@import "layer.css" layer(book);\n'
            "@import URL(gone.css) screen;\n"
            'p::after { content: "@import not-css"; }\n'
            '@import "inactive.css";\n'
        )
        after, count = epub.prune_missing_css_imports(
            text, "book", frozenset({"book/keep me.css", "book/keep.css"})
        )
        expected = text.replace('@import "missing.css";', "").replace(
            "@import URL(gone.css) screen;", ""
        )
        self.assertEqual((after, count), (expected, 2))

    def _case_book(self, link):
        opf = _flag_book_opf(
            version="3.0",
            extra_items=(
                '<item id="upper" href="C1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="taken" href="C1-case-2.xhtml" media-type="application/xhtml+xml"/>'
            ),
        ).replace("</spine>", '<itemref idref="upper"/></spine>')
        docs = {
            "OEBPS/c1.xhtml": _PLAIN_DOC.replace(
                "<p>x</p>",
                f'<p><a href="{link}">C1.xhtml</a><a href="c1.xhtml">lower</a></p>',
            ),
            "OEBPS/C1.xhtml": _PLAIN_DOC.replace("<p>x</p>", "<p>Upper</p>"),
            "OEBPS/C1-case-2.xhtml": _PLAIN_DOC,
        }
        return _run_flag_repair(RepairFlags(rename_case_collisions=True), opf, docs)

    def test_case_rename_updates_exact_manifest_and_link_routes(self):
        report, changed = self._case_book("C1.xhtml")
        self.assertEqual(
            report.renamed_entries, {"OEBPS/C1.xhtml": "OEBPS/C1-case-3.xhtml"}
        )
        opf = ET.fromstring(changed["OEBPS/content.opf"])
        self.assertEqual(
            [(el.get("id"), el.get("href")) for el in opf.findall(".//{*}item")],
            [
                ("c1", "c1.xhtml"),
                ("upper", "C1-case-3.xhtml"),
                ("taken", "C1-case-2.xhtml"),
            ],
        )
        self.assertEqual(
            [el.get("idref") for el in opf.findall(".//{*}itemref")], ["c1", "upper"]
        )
        self.assertIn('href="C1-case-3.xhtml">C1.xhtml</a>', changed["OEBPS/c1.xhtml"])
        self.assertIn('href="c1.xhtml">lower</a>', changed["OEBPS/c1.xhtml"])

    def test_case_rename_refuses_nonexact_link(self):
        report, changed = self._case_book("c1.XHTML")
        self.assertEqual(report.renamed_entries, {})
        self.assertIn('href="c1.XHTML"', changed["OEBPS/c1.xhtml"])


class TestUnambiguousSpineRepairs(unittest.TestCase):
    def test_recovery_appends_only_proved_auxiliaries_in_epub2_and_epub3(self):
        for version in ("2.0", "3.0"):
            for declared in (False, True):
                with self.subTest(version=version, declared=declared):
                    item = '<item id="extra" href="note.xhtml" media-type="application/xhtml+xml"/>'
                    opf = _flag_book_opf(
                        version=version, extra_items=item if declared else ""
                    )
                    chapter = _PLAIN_DOC.replace(
                        "<p>x</p>", '<a href="note.xhtml#note">Read note</a>'
                    )
                    docs = {
                        "OEBPS/c1.xhtml": chapter,
                        "OEBPS/note.xhtml": _PLAIN_DOC.replace("<p>", '<p id="note">'),
                    }
                    report, materials = _run_flag_repair(
                        RepairFlags(recover_auxiliary_spine=True), opf, docs
                    )
                    self.assertEqual(
                        report.fixes.get("auxiliary_spine_items_recovered"), 1
                    )
                    self.assertEqual(materials["OEBPS/c1.xhtml"], chapter)
                    tree = ET.fromstring(materials["OEBPS/content.opf"])
                    refs = tree.findall(".//{*}itemref")
                    self.assertEqual(refs[0].attrib, {"idref": "c1"})
                    key = "extra" if declared else "bindery-aux-1"
                    self.assertEqual(refs[1].attrib, {"idref": key, "linear": "no"})
                    items = {
                        el.get("id"): el.get("href")
                        for el in tree.findall(".//{*}item")
                    }
                    self.assertEqual(items, {"c1": "c1.xhtml", key: "note.xhtml"})

    def test_recovery_refuses_missing_or_nonunique_fragments(self):
        main = _PLAIN_DOC.replace("<p>x</p>", '<a href="note.xhtml#note">Read note</a>')
        for body in ("<p>x</p>", '<p id="note"/><p id="note"/>'):
            with self.subTest(body=body):
                docs = {
                    "OEBPS/c1.xhtml": main,
                    "OEBPS/note.xhtml": _PLAIN_DOC.replace("<p>x</p>", body),
                }
                report, _ = _run_flag_repair(
                    RepairFlags(recover_auxiliary_spine=True), _flag_book_opf(), docs
                )
                self.assertNotIn("auxiliary_spine_items_recovered", report.fixes)

    def test_recovery_uses_epub3_toc_for_a_fragmentless_declared_target(self):
        opf = _flag_book_opf(
            version="3.0",
            extra_items=(
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                '<item id="note" href="note.xhtml" media-type="application/xhtml+xml"/>'
            ),
        )
        docs = {
            "OEBPS/c1.xhtml": _PLAIN_DOC,
            "OEBPS/nav.xhtml": _PLAIN_DOC.replace(
                "<p>x</p>",
                '<nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="toc">'
                '<a href="note.xhtml">Note</a></nav>',
            ),
            "OEBPS/note.xhtml": _PLAIN_DOC,
        }
        report, members = _run_flag_repair(
            RepairFlags(recover_auxiliary_spine=True), opf, docs
        )
        self.assertEqual(report.fixes.get("auxiliary_spine_items_recovered"), 1)
        self.assertIn(
            '<itemref idref="note" linear="no"/>', members["OEBPS/content.opf"]
        )

    def test_recovery_leaves_empty_spine_without_an_inferred_reading_order(self):
        opf = _flag_book_opf(
            version="3.0",
            extra_items=(
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            ),
        ).replace("<itemref idref='c1'/>", "")
        docs = {
            "OEBPS/c1.xhtml": _PLAIN_DOC,
            "OEBPS/nav.xhtml": _PLAIN_DOC.replace(
                "<p>x</p>",
                '<nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="toc">'
                '<a href="c1.xhtml">Chapter</a></nav>',
            ),
        }
        report, members = _run_flag_repair(
            RepairFlags(recover_auxiliary_spine=True), opf, docs
        )
        self.assertNotIn("auxiliary_spine_items_recovered", report.fixes)
        self.assertIn("<spine></spine>", members["OEBPS/content.opf"])

    def test_orphan_prune_needs_no_plausible_target_and_retains_live_spine(self):
        opf = _flag_book_opf().replace(
            "</spine>", '<itemref idref="unknown"></itemref></spine>'
        )
        for docs, expected in (
            ({"OEBPS/c1.xhtml": _PLAIN_DOC}, True),
            ({"OEBPS/c1.xhtml": _PLAIN_DOC, "OEBPS/unknown": _PLAIN_DOC}, False),
            ({"OEBPS/c1.xhtml": _PLAIN_DOC, "OEBPS/note.xhtml": _PLAIN_DOC}, False),
            ({}, False),
        ):
            with self.subTest(docs=tuple(docs)):
                report, members = _run_flag_repair(
                    RepairFlags(prune_orphaned_spine=True), opf, docs
                )
                self.assertEqual(
                    bool(report.fixes.get("orphaned_spine_items_pruned")), expected
                )
                refs = ET.fromstring(members["OEBPS/content.opf"]).findall(
                    ".//{*}itemref"
                )
                self.assertEqual(
                    [ref.get("idref") for ref in refs],
                    ["c1"] if expected else ["c1", "unknown"],
                )


class TestScriptedAndXlinkRepairs(unittest.TestCase):
    def test_real_handlers_and_declared_svg_get_only_their_properties(self):
        opf = _flag_book_opf(
            version="3.0",
            extra_items=(
                '<item id="image" href="image.svg" media-type="image/svg+xml"/>'
                '<item id="text" href="text.xhtml" media-type="application/xhtml+xml"/>'
            ),
        )
        docs = {
            "OEBPS/c1.xhtml": _PLAIN_DOC.replace(
                "<p>", '<svg xmlns="http://www.w3.org/2000/svg"/><p onclick="1">'
            ),
            "OEBPS/image.svg": (
                '<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>'
            ),
            "OEBPS/text.xhtml": _PLAIN_DOC.replace(
                "<p>", '<p only="1" once="1" data-onclick="1">'
            ),
        }
        report, members = _run_flag_repair(RepairFlags(item_properties=True), opf, docs)
        self.assertEqual(report.fixes.get("item_properties_added"), 2)
        items = {
            item.get("id"): item.get("properties")
            for item in ET.fromstring(members["OEBPS/content.opf"]).findall(
                ".//{*}item"
            )
        }
        self.assertEqual(
            items, {"c1": "scripted svg", "image": "scripted", "text": None}
        )

    def test_prune_only_inert_documents_and_preserve_other_tokens(self):
        template = '<item id="{key}" href="{key}.xhtml" media-type="application/xhtml+xml" properties="nav scripted"/>'
        cases = {
            "plain": "<p>Readable</p>",
            "json": '<script type="application/ld+json">{"k":1}</script>',
            "script": '<script type="module">1</script>',
            "handler": '<p onclick="1">Readable</p>',
            "form": "<form/>",
            "unknown": '<script type="text/x-unknown">1</script>',
            "broken": "<p>Unclosed",
            "svg": '<svg xmlns="http://www.w3.org/2000/svg" onload="1"/>',
        }
        opf = _flag_book_opf(
            version="3.0",
            extra_items="".join(
                template.format(key=key) for key in (*cases, "missing")
            ),
        )
        docs = {
            f"OEBPS/{key}.xhtml": _PLAIN_DOC.replace("<p>x</p>", markup)
            for key, markup in cases.items()
        }
        report, members = _run_flag_repair(
            RepairFlags(prune_stale_scripted=True), opf, docs
        )
        self.assertEqual(report.fixes.get("stale_scripted_pruned"), 2)
        items = {
            item.get("id"): item.get("properties")
            for item in ET.fromstring(members["OEBPS/content.opf"]).findall(
                ".//{*}item"
            )
        }
        self.assertEqual(items["plain"], "nav")
        self.assertEqual(items["json"], "nav")
        self.assertTrue(
            all(
                items[key] == "nav scripted"
                for key in (
                    "script",
                    "handler",
                    "form",
                    "unknown",
                    "broken",
                    "svg",
                    "missing",
                )
            )
        )

    def test_svg_xlink_only_binds_unambiguous_uses(self):
        root = '<svg xmlns="http://www.w3.org/2000/svg">'
        child = '<use xlink:href="#missing"/>'
        ns = ' xmlns:xlink="http://www.w3.org/1999/xlink"'
        text = root + child + "</svg>"
        self.assertEqual(
            epub.fix_svg_xlink(text), (root[:4] + ns + root[4:] + child + "</svg>", 1)
        )
        for control in (
            root + "<g" + ns + ">" + child + "</g></svg>",
            root + '<g xmlns:xlink="urn:other"/>' + child + "</svg>",
            root + "<!--" + child + "--></svg>",
            root + child + '<use unknown:href="#other"/></svg>',
        ):
            with self.subTest(control=control):
                self.assertEqual(epub.fix_svg_xlink(control), (control, 0))


class TestFlagDoubleColonTagsEndToEnd(unittest.TestCase):
    """--fix-double-colon-tags through the real repair: the Book of
    Debugging's C++ sample shape (the library's last fatal) escapes and
    the count lands in fixes."""

    def test_repair_epub_escapes_the_pseudo_tag(self):
        docs = {
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<head><title>t</title></head><body><pre><code><span>"
                "std::vector<std::shared_ptr>&gt; data;</span>"
                "</code></pre></body></html>"
            )
        }
        report, entries = _run_flag_repair(
            RepairFlags(double_colon_tags=True), _flag_book_opf(), docs
        )
        self.assertEqual(report.fixes.get("double_colon_tags_escaped"), 1)
        out = entries["OEBPS/c1.xhtml"]
        self.assertIn("&lt;std::shared_ptr&gt;", out)
        self.assertNotIn("<std::shared_ptr>", out)


class TestItemPropertiesInsertionBranch(unittest.TestCase):
    """v0.62.1's insertion branch (an item with NO properties attribute)
    emitted `<item .../ properties="...">` on the universal self-closed
    shape -- an attribute after the solidus violates EmptyElemTag, so the
    gate rejected every candidate on exactly the books the flag targets,
    and no test drove the branch because every fixture pre-carried
    properties="nav" (the v0.62.1 review's ship-blocking finding)."""

    OPF = (
        '<?xml version="1.0"?><package '
        'xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="id"><metadata/>'
        '<manifest><item id="c1" href="c1.xhtml" '
        'media-type="application/xhtml+xml"/></manifest>'
        "<spine><itemref idref='c1'/></spine></package>"
    )

    def test_self_closed_item_inserts_well_formed(self):
        out, n = fix_manifest_item_properties(
            self.OPF, "OEBPS", {"OEBPS/c1.xhtml": frozenset({"scripted"})}
        )
        self.assertEqual(n, 1)
        self.assertIn('properties="scripted"', out)
        # the solidus must sit immediately before `>`
        self.assertIn('properties="scripted"/>', out)
        self.assertNotIn("/ properties=", out)
        ET.fromstring(out)

    def test_paired_item_inserts_well_formed(self):
        opf = self.OPF.replace(
            'media-type="application/xhtml+xml"/>',
            'media-type="application/xhtml+xml">',
        )
        opf = opf.replace(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml">',
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"></item>',
        )
        out, n = fix_manifest_item_properties(
            opf, "OEBPS", {"OEBPS/c1.xhtml": frozenset({"scripted"})}
        )
        self.assertEqual(n, 1)
        ET.fromstring(out)

    def test_doctype_unterminated_declaration_is_left_alone(self):
        text = "<!DOCTYPE html\n<html></html>"
        self.assertEqual(fix_doctype(text, 2), (text, 0))


class TestStripPresentationalAttrs(unittest.TestCase):
    """--strip-presentational-attrs (the 2026-11-04 census's largest
    attribute family): deprecated presentational hints stripped from real
    start tags, element-scoped where the name is legal elsewhere, and the
    honest caveat that readers honoring the hints render differently."""

    def test_element_agnostic_family_is_stripped(self):
        doc = (
            '<html><body><table border="1" bgcolor="#fff" align="center">'
            '<td valign="top" hspace="2" vspace="3" compact="compact">x</td>'
            "</table></body></html>"
        )
        out, n = strip_presentational_attrs(doc)
        # attribute-counted (strip_epub3_attributes' convention)
        self.assertEqual(n, 7)
        self.assertNotIn("border=", out)
        self.assertNotIn("bgcolor=", out)
        self.assertNotIn("align=", out)
        self.assertNotIn("valign=", out)
        self.assertNotIn("compact", out)

    def test_body_color_family_is_body_scoped(self):
        doc = (
            '<html><body link="#00f" vlink="#f0f" alink="#ff0" text="#000">'
            "<p>x</p></body></html>"
        )
        out, n = strip_presentational_attrs(doc)
        self.assertEqual(n, 4)
        self.assertNotIn("link=", out)
        self.assertNotIn("vlink=", out)

    def test_link_attr_off_body_survives(self):
        # `link` on anything but <body> is a different attribute class
        doc = "<html><body><p><link>z</link></p></body></html>"
        self.assertEqual(strip_presentational_attrs(doc), (doc, 0))

    def test_list_type_is_stripped_but_style_type_survives(self):
        doc = (
            '<html><head><style type="text/css"></style></head><body>'
            '<ol type="1"><li>x</li></ol></body></html>'
        )
        out, n = strip_presentational_attrs(doc)
        self.assertEqual(n, 1)
        self.assertIn('<style type="text/css">', out)
        self.assertNotIn("<ol type=", out)

    def test_amazon_junk_is_stripped(self):
        doc = '<html><body><p data-AmznRemoved="y" data-AmznRemoved-M8="z">x</p></body></html>'
        out, n = strip_presentational_attrs(doc)
        self.assertEqual(n, 2)
        self.assertNotIn("data-AmznRemoved", out)

    def test_prose_mentions_survive(self):
        doc = "<p>the align=&quot;center&quot; hint is deprecated</p>"
        self.assertEqual(strip_presentational_attrs(doc), (doc, 0))


class TestEncodeRefBrackets(unittest.TestCase):
    """--encode-ref-brackets: raw [ ] in the PATH portion of internal
    references whose target exists are percent-encoded (the issue #19
    mechanism); fragments and queries are untouched; entry names stay raw."""

    def test_path_brackets_encode(self):
        doc = '<html><body><a href="x[1].html#frag">x</a></body></html>'
        out, n = encode_bracket_refs(doc, "", frozenset({"x[1].html"}))
        self.assertEqual(n, 1)
        self.assertIn('href="x%5B1%5D.html#frag"', out)

    def test_fragment_brackets_stay_raw(self):
        # a clean path with brackets only in the fragment is not an
        # RSC-020 finding: nothing encodes, nothing counts
        doc = '<html><body><a href="x.html#f[1]">x</a></body></html>'
        self.assertEqual(encode_bracket_refs(doc, "", frozenset({"x.html"})), (doc, 0))

    def test_query_brackets_stay_raw(self):
        doc = '<html><body><a href="x.html?a=[1]">x</a></body></html>'
        self.assertEqual(encode_bracket_refs(doc, "", frozenset({"x.html"})), (doc, 0))

    def test_unresolvable_target_stays(self):
        doc = '<html><body><a href="ghost[1].html">x</a></body></html>'
        self.assertEqual(encode_bracket_refs(doc, "", frozenset({"x.html"})), (doc, 0))

    def test_external_scheme_stays(self):
        doc = '<html><body><a href="https://e.com/a[1]">x</a></body></html>'
        self.assertEqual(encode_bracket_refs(doc, "", frozenset()), (doc, 0))

    def test_css_url_variant_encodes(self):
        out, n = encode_bracket_refs_css(
            "a { background: url(img[3].png) }", "", frozenset({"img[3].png"})
        )
        self.assertEqual(n, 1)
        self.assertIn("url(img%5B3%5D.png)", out)


class TestEncodeDelimRefs(unittest.TestCase):
    """--encode-ref-delims: literal #/? in a filename reference whose raw
    delimiter defeats its own resolution are percent-encoded (issue #26,
    the Elminster bookmate conversion). Two gates: the reference must NOT
    resolve as written, and the encoded spelling must match an archive
    entry; entry names stay raw."""

    def test_css_comments_do_not_contain_live_references(self):
        text = '/* @import "a[b].css"; url(a#b.png) */\n@import "a[b].css"; x{src:url(a#b.png)}'
        present = {"Styles/a[b].css", "Styles/a#b.png"}
        bracketed, brackets = encode_bracket_refs_css(text, "Styles", present)
        fixed, delimiters = encode_delim_refs_css(bracketed, "Styles", present)
        self.assertEqual((brackets, delimiters), (1, 1))
        self.assertEqual(fixed.splitlines()[0], text.splitlines()[0])
        self.assertIn('@import "a%5Bb%5D.css"; x{src:url(a%23b.png)}', fixed)

    def test_defeated_delim_encodes(self):
        # the issue's shape: the raw # splits the reference into a missing
        # path plus a fragment; the encoded spelling finds the entry
        doc = '<html><body><a href="Book_#01.htm">x</a></body></html>'
        out, n = encode_delim_refs(doc, "", frozenset({"Book_#01.htm"}))
        self.assertEqual(n, 1)
        self.assertIn('href="Book_%2301.htm"', out)

    def test_query_delim_encodes(self):
        doc = '<html><body><a href="a?b.html">x</a></body></html>'
        out, n = encode_delim_refs(doc, "", frozenset({"a?b.html"}))
        self.assertEqual(n, 1)
        self.assertIn('href="a%3Fb.html"', out)

    def test_working_fragment_never_touched(self):
        # a reference that resolves as written means what RFC 3986 says it
        # means; encoding it would dangle it (the entry a#b does not exist)
        doc = '<html><body><a href="doc.xhtml#intro">x</a></body></html>'
        self.assertEqual(
            encode_delim_refs(doc, "", frozenset({"doc.xhtml", "a#b"})),
            (doc, 0),
        )

    def test_both_exist_rfc_spelling_wins(self):
        # where both the pre-delimiter path and the whole-value path exist,
        # the reference currently resolves: its # means fragment
        doc = '<html><body><a href="a#b">x</a></body></html>'
        self.assertEqual(encode_delim_refs(doc, "", frozenset({"a", "a#b"})), (doc, 0))

    def test_genuinely_missing_file_stays(self):
        # the encoded spelling finds nothing: the file is missing, the
        # prune/declare lane, never a rewrite
        doc = '<html><body><a href="Book_#01.htm">x</a></body></html>'
        self.assertEqual(
            encode_delim_refs(doc, "", frozenset({"other.html"})), (doc, 0)
        )

    def test_external_scheme_stays(self):
        # a remote URL's #/? are its own syntax, never filename damage
        doc = '<html><body><a href="https://e.com/a?q=1#f">x</a></body></html>'
        self.assertEqual(encode_delim_refs(doc, "", frozenset()), (doc, 0))

    def test_display_text_and_comments_stay(self):
        # the start-tag/PI anchor and the protected-span walker: an
        # href-shaped string in display text or a comment is not a reference
        doc = (
            '<html><body><p>href="Book_#01.htm" in text</p>'
            '<!-- <a href="Book_#01.htm"> --></body></html>'
        )
        self.assertEqual(
            encode_delim_refs(doc, "", frozenset({"Book_#01.htm"})), (doc, 0)
        )

    def test_opf_manifest_and_ncx_src_encode(self):
        opf = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="d" href="Book_#01.htm" '
            'media-type="application/xhtml+xml"/></manifest></package>'
        )
        out, n = encode_delim_refs(opf, "", frozenset({"Book_#01.htm"}))
        self.assertEqual(n, 1)
        self.assertIn('href="Book_%2301.htm"', out)
        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            '<navPoint id="n1"><content src="Book_#01.htm"/></navPoint>'
            "</navMap></ncx>"
        )
        out, n = encode_delim_refs(ncx, "", frozenset({"Book_#01.htm"}))
        self.assertEqual(n, 1)
        self.assertIn('src="Book_%2301.htm"', out)

    def test_css_url_variant_encodes(self):
        out, n = encode_delim_refs_css(
            "a { background: url(img#1.png) }", "", frozenset({"img#1.png"})
        )
        self.assertEqual(n, 1)
        self.assertIn("url(img%231.png)", out)

    def test_idempotent_on_encoded_spelling(self):
        # a second run finds the reference resolving: nothing re-encodes
        doc = '<html><body><a href="Book_%2301.htm">x</a></body></html>'
        self.assertEqual(
            encode_delim_refs(doc, "", frozenset({"Book_#01.htm"})), (doc, 0)
        )

    def test_numeric_entity_value_never_rewritten(self):
        # the code-review find: a numeric character reference's own spelling
        # carries a raw `#`, so the raw-text split and the verbatim rewrite
        # would corrupt a WORKING reference (&#38; -> &%2338;, a malformed
        # entity). Any value carrying `&#` is refused wholesale.
        doc = '<html><body><a href="K&#38;C.png">x</a></body></html>'
        self.assertEqual(encode_delim_refs(doc, "", frozenset({"K&C.png"})), (doc, 0))

    def test_entity_encoded_delimiter_not_corrupted(self):
        # same refusal on a genuinely damaged entity-spelled name: the fix
        # cannot re-spell what the attribute text does not carry literally
        doc = '<html><body><a href="Book_&#35;01.htm">x</a></body></html>'
        self.assertEqual(
            encode_delim_refs(doc, "", frozenset({"Book_#01.htm"})), (doc, 0)
        )

    def test_entity_plus_real_delimiter_still_encodes(self):
        # a NAMED entity in the value is ordinary text (no `&#` in it): the
        # real literal delimiter encodes and the entity spelling survives
        doc = '<html><body><a href="K&amp;C#1.png">x</a></body></html>'
        out, n = encode_delim_refs(doc, "", frozenset({"K&C#1.png"}))
        self.assertEqual(n, 1)
        self.assertIn('href="K&amp;C%231.png"', out)

    def test_bare_fragment_anchor_never_rewritten(self):
        # an empty path portion is an in-document anchor, never filename
        # damage -- even when an archive entry shares the name
        doc = '<html><body><a href="#intro">x</a></body></html>'
        self.assertEqual(encode_delim_refs(doc, "", frozenset({"#intro"})), (doc, 0))

    def test_repair_end_to_end_guard_and_encode(self):
        # the issue's composed shape at repair level: 2 content items, one
        # shipped under a #-bearing name. The prune_dead_spine census must
        # NOT count the recoverable item dead (no amputation), and the
        # delim encode rewrites the manifest href; the OPF branch dispatch
        # includes the flag so a standalone selection reaches the OPF.
        opf = (
            '<?xml version="1.0"?><package '
            'xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="id"><metadata '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="id">u</dc:identifier>'
            "<dc:title>t</dc:title><dc:language>en</dc:language></metadata>"
            "<manifest>"
            '<item id="tp" href="titlepage.xhtml" '
            'media-type="application/xhtml+xml"/>'
            '<item id="d1" href="Book_#01.htm" '
            'media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="tp"/><itemref idref="d1"/></spine>'
            "</package>"
        )
        doc = (
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
            "<head><title>t</title></head><body><p>word word word word</p>"
            "</body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            s = Path(td) / "in.epub"
            with zipfile.ZipFile(s, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/titlepage.xhtml", doc)
                z.writestr("OEBPS/Book_#01.htm", doc)
            # delim encode alone: the OPF href is rewritten, the entry stays
            d = Path(td) / "out.epub"
            report = repair_epub(s, d, RepairFlags(encode_ref_delims=True))
            self.assertEqual(report.fixes.get("refs_delim_encoded"), 1)
            with zipfile.ZipFile(d) as z:
                out = z.read("OEBPS/content.opf").decode()
                self.assertIn("OEBPS/Book_#01.htm", z.namelist())
            self.assertIn('href="Book_%2301.htm"', out)
            self.assertNotIn("dead_spine_items_pruned", report.fixes)
            # prune flag alone: the census guard refuses the recoverable,
            # so the shell signature never fires on this book
            d2 = Path(td) / "out2.epub"
            report2 = repair_epub(s, d2, RepairFlags(prune_dead_spine=True))
            self.assertNotIn("dead_spine_items_pruned", report2.fixes)


class TestPruneDeadSpine(unittest.TestCase):
    """--prune-dead-spine: the shell repair. Fires ONLY at the shell
    signature (>= 50% of the manifest's content hrefs name files the
    archive does not carry) -- a lone missing chapter never crosses it,
    so the spine non-goal stays in force for ordinary damage. Proven on
    the Wandering Inn facility copies at 742e -> 5e with 0 fatals."""

    def _opf(self, version="2.0", items=()):
        manifest = "".join(
            f'<item id="{iid}" href="{href}" media-type="application/xhtml+xml"/>'
            for iid, href in items
        )
        spine = "".join(f'<itemref idref="{iid}"/>' for iid, _ in items)
        return (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            f'version="{version}" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="id">x</dc:identifier>'
            "<dc:title>t</dc:title><dc:language>en</dc:language></metadata>"
            f"<manifest>{manifest}</manifest>"
            f"<spine>{spine}</spine></package>"
        )

    def _doc(self, title):
        return (
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
            f"<head><title>{title}</title></head><body><p>{title}</p></body></html>"
        )

    def _build(self, td, opf, docs):
        s = Path(td) / "in.epub"
        with zipfile.ZipFile(s, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/content.opf", opf)
            for name, data in docs.items():
                z.writestr(name, data)
        return s

    def test_shell_signature_prunes_items_and_refs(self):
        # 4 content items, only 1 file shipped: 75% missing = shell
        opf = self._opf(
            version="2.0",
            items=[
                ("live", "live.xhtml"),
                ("d1", "ghost1.xhtml"),
                ("d2", "ghost2.xhtml"),
                ("d3", "ghost3.xhtml"),
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            s = self._build(td, opf, {"OEBPS/live.xhtml": self._doc("L")})
            d = Path(td) / "out.epub"
            report = repair_epub(s, d, RepairFlags(prune_dead_spine=True))
            self.assertGreaterEqual(report.fixes.get("dead_spine_items_pruned"), 3)
            with zipfile.ZipFile(d) as z:
                out = z.read("OEBPS/content.opf").decode()
        self.assertNotIn("ghost1.xhtml", out)
        self.assertNotIn('idref="d1"', out)
        self.assertIn('idref="live"', out)
        ET.fromstring(out)

    def test_sub_shell_fraction_refuses(self):
        # 1 of 4 missing: 25% — a lone missing chapter never crosses the
        # signature and the spine non-goal stays in force
        opf = self._opf(
            version="2.0",
            items=[
                ("live", "live.xhtml"),
                ("b", "b.xhtml"),
                ("c", "c.xhtml"),
                ("ghost", "ghost.xhtml"),
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            docs = {
                "OEBPS/live.xhtml": self._doc("L"),
                "OEBPS/b.xhtml": self._doc("B"),
                "OEBPS/c.xhtml": self._doc("C"),
            }
            s = self._build(td, opf, docs)
            d = Path(td) / "out.epub"
            report = repair_epub(s, d, RepairFlags(prune_dead_spine=True))
            self.assertNotIn("dead_spine_items_pruned", report.fixes)
            with zipfile.ZipFile(d) as z:
                out = z.read("OEBPS/content.opf").decode()
        self.assertIn("ghost.xhtml", out)

    def test_delim_recoverables_excluded_from_the_dead_census(self):
        # issue #26's guard at the mixed extreme: 3 genuinely missing files
        # PLUS 2 delim-recoverable hrefs (files shipped under #-bearing
        # names) of 5 content items. The census counts only the genuine 3
        # (60% >= 50%, the shell signature fires) and prunes exactly those;
        # the recoverable docs survive for the delim encode.
        opf = self._opf(
            version="2.0",
            items=[
                ("live", "live.xhtml"),
                ("g1", "ghost1.xhtml"),
                ("g2", "ghost2.xhtml"),
                ("g3", "ghost3.xhtml"),
                ("r1", "Book_#01.htm"),
                ("r2", "Book_#02.htm"),
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            docs = {
                "OEBPS/live.xhtml": self._doc("L"),
                "OEBPS/Book_#01.htm": self._doc("R1"),
                "OEBPS/Book_#02.htm": self._doc("R2"),
            }
            s = self._build(td, opf, docs)
            d = Path(td) / "out.epub"
            report = repair_epub(s, d, RepairFlags(prune_dead_spine=True))
            self.assertEqual(report.fixes.get("dead_spine_items_pruned"), 3)
            with zipfile.ZipFile(d) as z:
                out = z.read("OEBPS/content.opf").decode()
                names = z.namelist()
        self.assertNotIn("ghost1.xhtml", out)
        self.assertNotIn('idref="g1"', out)
        self.assertIn('href="Book_#01.htm"', out)
        self.assertIn('idref="r1"', out)
        self.assertIn("OEBPS/Book_#02.htm", names)

    def test_images_and_ncx_items_are_never_dead(self):
        # the dead set is content-doc items only: the NCX/CSS/images keep
        # their manifest entries whatever their files' fate
        opf = self._opf(
            version="2.0",
            items=[
                ("live", "live.xhtml"),
                ("d1", "g1.xhtml"),
                ("d2", "g2.xhtml"),
                ("d3", "g3.xhtml"),
            ],
        )
        opf = opf.replace(
            "</manifest>",
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '<item id="css" href="s.css" media-type="text/css"/>'
            '<item id="img" href="i.jpg" media-type="image/jpeg"/>'
            "</manifest>",
        )
        with tempfile.TemporaryDirectory() as td:
            docs = {"OEBPS/live.xhtml": self._doc("L")}
            s = self._build(td, opf, docs)
            d = Path(td) / "out.epub"
            repair_epub(s, d, RepairFlags(prune_dead_spine=True))
            with zipfile.ZipFile(d) as z:
                out = z.read("OEBPS/content.opf").decode()
        self.assertIn('id="ncx"', out)
        self.assertIn('id="css"', out)
        self.assertIn('id="img"', out)


class TestIssue29PercentDecodedFragments(unittest.TestCase):
    """issue #29: fragments are URI percent-encoded on the wire
    (`href="#caf%C3%A9"` names `<h2 id="café">`); the anchor, NCX, and guide
    cleaners must decode the fragment before the existence check or they
    strip valid links, ToC entries, and guide landmarks on internationalized
    books."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "in.epub"
        self.dst = Path(self.tmp.name) / "out.epub"

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="bookid">urn:uuid:U</dc:identifier>'
            "</metadata>"
            "<manifest>"
            '<item href="a.xhtml" id="a" media-type="application/xhtml+xml"/>'
            '<item href="b.xhtml" id="b" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/><itemref idref="b"/></spine>'
            '<guide><reference type="text" title="café" href="a.xhtml#caf%C3%A9"/>'
            '<reference type="ghost" title="g" href="a.xhtml#ghost"/></guide>'
            "</package>"
        )
        doc_a = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body>"
            '<h2 id="café">Café</h2>'
            '<p id="тест">Тест</p>'
            '<a href="#caf%C3%A9">self café</a>'
            '<a href="#%D1%82%D0%B5%D1%81%D1%82">self тест</a>'
            "</body></html>"
        )
        doc_b = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body>"
            '<a href="a.xhtml#caf%C3%A9">cross café</a>'
            '<a href="a.xhtml#%D1%82%D0%B5%D1%81%D1%82">cross тест</a>'
            '<a href="a.xhtml#ghost">cross ghost</a>'
            "</body></html>"
        )
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta name="dtb:uid" content="urn:uuid:U"/></head>'
            "<navMap>"
            '<navPoint id="n1" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml#caf%C3%A9"/></navPoint>'
            '<navPoint id="n2" playOrder="2"><navLabel><text>B</text></navLabel>'
            '<content src="a.xhtml#ghost"/></navPoint>'
            "</navMap></ncx>"
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/a.xhtml", doc_a)
            z.writestr("OEBPS/b.xhtml", doc_b)
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/toc.ncx", ncx)

    def test_percent_encoded_fragments_survive(self):
        self._build()
        report = repair_epub(self.src, self.dst, RepairFlags(strip_anchors=True))
        # the fixture carries one ghost control per cleaner; each strip count
        # of exactly 1 means the ghosts died and nothing else did
        self.assertEqual(report.fixes.get("broken_fragment_hrefs_stripped"), 1)
        self.assertEqual(report.fixes.get("ncx_fragments_stripped"), 1)
        self.assertEqual(report.fixes.get("guide_fragments_stripped"), 1)
        with zipfile.ZipFile(self.dst) as z:
            a = z.read("OEBPS/a.xhtml").decode()
            b = z.read("OEBPS/b.xhtml").decode()
            ncx = z.read("OEBPS/toc.ncx").decode()
            opf = z.read("OEBPS/content.opf").decode()
        # every percent-encoded link keeps its href byte-for-byte
        self.assertIn('href="#caf%C3%A9"', a)
        self.assertIn('href="#%D1%82%D0%B5%D1%81%D1%82"', a)
        self.assertIn('href="a.xhtml#caf%C3%A9"', b)
        self.assertIn('href="a.xhtml#%D1%82%D0%B5%D1%81%D1%82"', b)
        self.assertIn('src="a.xhtml#caf%C3%A9"', ncx)
        self.assertIn('href="a.xhtml#caf%C3%A9"', opf)

    def test_ghost_fragments_still_strip(self):
        # the control: a fragment the target really does not define is still
        # dead under the decoded comparison
        self._build()
        report = repair_epub(self.src, self.dst, RepairFlags(strip_anchors=True))
        self.assertEqual(report.fixes.get("broken_fragment_hrefs_stripped"), 1)
        self.assertEqual(report.fixes.get("ncx_fragments_stripped"), 1)
        self.assertEqual(report.fixes.get("guide_fragments_stripped"), 1)
        with zipfile.ZipFile(self.dst) as z:
            b = z.read("OEBPS/b.xhtml").decode()
        self.assertIn("<a>cross ghost</a>", b)


class TestIssue30OpfIdLookbehind(unittest.TestCase):
    """issue #30: the OPF and NCX id matchers share the fix_id_colons
    lookbehind; data-id is arbitrary data and xml:id needs its own reference
    graph, so neither is an id here."""

    OPF = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id">'
        "<metadata/>"
        '<manifest><item data-id="0-foo" id="valid_id" href="c1.xhtml" '
        'media-type="application/xhtml+xml"/></manifest>'
        "<spine><itemref idref='valid_id'/></spine></package>"
    )

    def test_manifest_data_id_not_renamed(self):
        out, n = fix_manifest_ids(self.OPF)
        self.assertEqual((out, n), (self.OPF, 0))

    def test_manifest_digit_id_renamed_beside_a_data_id(self):
        opf = self.OPF.replace('id="valid_id"', 'id="0-bar"').replace(
            "idref='valid_id'", "idref='0-bar'"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn('data-id="0-foo"', out)
        self.assertIn('id="id_0-bar"', out)
        self.assertIn("idref='id_0-bar'", out)

    def test_ncx_data_id_not_renamed(self):
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            '<navPoint data-id="0x" id="0y" playOrder="1">'
            "<navLabel><text>A</text></navLabel></navPoint></navMap></ncx>"
        )
        out, n = fix_ncx_ids(ncx)
        self.assertEqual(n, 1)
        self.assertIn('data-id="0x"', out)
        self.assertIn('id="id_0y"', out)


class TestIssue32DowngradeGuards(unittest.TestCase):
    """issue #32: the downgrade never rewrites comments or CDATA and its
    class merge cannot fire inside data-class."""

    def test_data_class_not_merged(self):
        text = '<figure data-class="custom" class="real">x</figure>'
        out, n = downgrade_epub3_tags(text)
        self.assertEqual(n, 2)  # open + close of the one element
        self.assertEqual(out, '<div data-class="custom" class="real figure">x</div>')

    def test_data_class_only_still_gets_a_class(self):
        text = '<figure data-class="custom">x</figure>'
        out, n = downgrade_epub3_tags(text)
        self.assertEqual(n, 2)
        self.assertEqual(out, '<div data-class="custom" class="figure">x</div>')

    def test_commented_markup_untouched(self):
        comment = '<!-- <section id="old"><figure>x</figure></section> -->'
        out, n = downgrade_epub3_tags(comment)
        self.assertEqual((out, n), (comment, 0))

    def test_real_downgrade_beside_comment(self):
        comment = '<!-- <section id="old"><figure>x</figure></section> -->'
        out, n = downgrade_epub3_tags(comment + "<section>y</section>")
        self.assertEqual(n, 2)
        self.assertIn(comment, out)
        self.assertIn('<div class="section">y</div>', out)

    def test_cdata_untouched(self):
        doc = '<style>/*<![CDATA[*/ .x { quotes: "<figure/>" } /*]]>*/</style>'
        out, n = downgrade_epub3_tags(doc)
        self.assertEqual((out, n), (doc, 0))


class TestIssue33ManifestCloseTag(unittest.TestCase):
    """issue #33: the declarer's literal ``</manifest>`` check and replace
    silently no-opped on prefixed close tags and whitespace spellings; the
    close-tag matcher carries the same prefix tolerance as every other OPF
    matcher."""

    def test_prefixed_close_tag_declares(self):
        opf = (
            '<?xml version="1.0"?>'
            '<opf:package xmlns:opf="http://www.idpf.org/2007/opf" '
            'version="2.0" unique-identifier="id"><metadata/>'
            '<opf:manifest><opf:item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></opf:manifest>'
            "<opf:spine><opf:itemref idref='c1'/></opf:spine></opf:package>"
        )
        out, n = declare_missing_manifest_items(
            opf, "OEBPS", frozenset({"OEBPS/y.png"})
        )
        self.assertEqual(n, 1)
        self.assertIn('id="bindery-d1" href="y.png"', out)
        self.assertLess(out.index("y.png"), out.index("</opf:manifest>"))

    def test_whitespace_close_tag_declares(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="id"><metadata/>'
            '<manifest><item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest >'
            "</package>"
        )
        out, n = declare_missing_manifest_items(
            opf, "OEBPS", frozenset({"OEBPS/y.png"})
        )
        self.assertEqual(n, 1)
        self.assertIn("</manifest >", out)  # the original spelling survives
        self.assertLess(out.index("y.png"), out.index("</manifest >"))


class TestIssue30XmlIdAnchorTarget(unittest.TestCase):
    """The code-review follow-up to #30: xml:id left the strict id matchers,
    but it is a real XML id the oracle resolves fragments against, so the
    anchor index must still collect it -- a href targeting an xml:id-declared
    anchor is kept, not stripped."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "in.epub"
        self.dst = Path(self.tmp.name) / "out.epub"

    def tearDown(self):
        self.tmp.cleanup()

    def test_xml_id_targeted_link_kept(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid"><metadata>'
            '<dc:identifier xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'id="bookid">urn:uuid:U</dc:identifier></metadata>'
            "<manifest>"
            '<item href="a.xhtml" id="a" media-type="application/xhtml+xml"/>'
            '<item href="b.xhtml" id="b" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="a"/><itemref idref="b"/></spine></package>'
        )
        doc_a = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            '</head><body><p xml:id="tgt">target</p></body></html>'
        )
        doc_b = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body>"
            '<a href="a.xhtml#tgt">ok</a>'
            '<a href="a.xhtml#ghost">dead</a>'
            "</body></html>"
        )
        with zipfile.ZipFile(self.src, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/a.xhtml", doc_a)
            z.writestr("OEBPS/b.xhtml", doc_b)
            z.writestr("OEBPS/content.opf", opf)
        report = repair_epub(self.src, self.dst, RepairFlags(strip_anchors=True))
        # exactly one strip: the ghost control; the xml:id-targeted link is kept
        self.assertEqual(report.fixes.get("broken_fragment_hrefs_stripped"), 1)
        with zipfile.ZipFile(self.dst) as z:
            b = z.read("OEBPS/b.xhtml").decode()
        self.assertIn('href="a.xhtml#tgt"', b)
        self.assertIn("<a>dead</a>", b)


class TestStripDeadFontFaces(unittest.TestCase):
    """--strip-dead-font-faces (issue #27): a @font-face block whose every
    url() misses the archive is dead by construction -- the font never
    loaded, so the fallback rendering is what the file already does. One
    live reference keeps the block; comments are never rewritten."""

    DEAD = (
        "@font-face {\n  font-family: 'Dante';\n"
        "  src: url(styles/XXXXXXXXXXXXXXXX) format('truetype');\n}\n"
    )
    LIVE = (
        "@font-face {\n  font-family: 'Kept';\n"
        "  src: url(fonts/kept.ttf) format('truetype');\n}\n"
    )

    def test_dead_block_dropped(self):
        css = self.DEAD + "p { margin: 0; }"
        out, n = strip_dead_font_faces(css, "OEBPS", frozenset({"OEBPS/p.css"}))
        self.assertEqual(n, 1)
        self.assertNotIn("@font-face", out)
        self.assertIn("p { margin: 0; }", out)

    def test_live_block_kept(self):
        css = self.LIVE + "p { margin: 0; }"
        out, n = strip_dead_font_faces(
            css, "OEBPS", frozenset({"OEBPS/fonts/kept.ttf"})
        )
        self.assertEqual((out, n), (css, 0))

    def test_one_live_reference_keeps_the_block(self):
        css = (
            "@font-face {\n  font-family: 'Mixed';\n"
            "  src: url(styles/DEADBEEFDEADBEEF) format('truetype'),"
            " url(fonts/kept.ttf) format('truetype');\n}\n"
        )
        out, n = strip_dead_font_faces(
            css, "OEBPS", frozenset({"OEBPS/fonts/kept.ttf"})
        )
        self.assertEqual((out, n), (css, 0))

    def test_local_only_and_scheme_blocks_kept(self):
        css = (
            "@font-face { font-family: 'L'; src: local('Dante'); }\n"
            "@font-face { font-family: 'R'; src: url(https://fonts.example/d.ttf); }\n"
        )
        out, n = strip_dead_font_faces(css, "OEBPS", frozenset())
        self.assertEqual((out, n), (css, 0))

    def test_fragment_and_space_references_kept(self):
        css = (
            "@font-face { font-family: 'F'; src: url(fonts/a.ttf#x); }\n"
            "@font-face { font-family: 'S'; src: url(fonts/a b.ttf); }\n"
        )
        out, n = strip_dead_font_faces(css, "OEBPS", frozenset())
        self.assertEqual((out, n), (css, 0))

    def test_nested_brace_block_refused(self):
        # the flat-brace matcher declines anything it cannot read exactly:
        # a block with nested braces is not provably this class
        css = "@font-face { src: url(a.ttf); foo { bar: baz }; }\n"
        out, n = strip_dead_font_faces(css, "OEBPS", frozenset())
        self.assertEqual((out, n), (css, 0))

    def test_comment_protected(self):
        css = "/* " + self.DEAD + " */\np { margin: 0; }"
        out, n = strip_dead_font_faces(css, "OEBPS", frozenset())
        self.assertEqual((out, n), (css, 0))

    def test_idempotent(self):
        css = self.DEAD + "p { margin: 0; }"
        once, n1 = strip_dead_font_faces(css, "OEBPS", frozenset())
        twice, n2 = strip_dead_font_faces(once, "OEBPS", frozenset())
        self.assertEqual(n1, 1)
        self.assertEqual(n2, 0)
        self.assertEqual(once, twice)

    def test_repair_level_end_to_end(self):
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="id"><metadata>'
            '<dc:identifier xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'id="id">urn:uuid:U</dc:identifier></metadata>'
            '<manifest><item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/>'
            '<item id="ps" href="page_styles.css" media-type="text/css"/>'
            "</manifest>"
            '<spine><itemref idref="c1"/></spine></package>'
        )
        content = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            '<link rel="stylesheet" href="page_styles.css" type="text/css"/>'
            "</head><body><p>x</p></body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                z.writestr("OEBPS/content.opf", opf)
                z.writestr("OEBPS/c1.xhtml", content)
                z.writestr(
                    "OEBPS/page_styles.css",
                    self.DEAD + self.LIVE,
                )
                z.writestr("OEBPS/fonts/kept.ttf", b"\x00\x01\x02\x03")
            report = repair_epub(src, dst, RepairFlags(strip_dead_font_faces=True))
            self.assertEqual(report.fixes.get("dead_font_faces_stripped"), 1)
            with zipfile.ZipFile(dst) as z:
                css = z.read("OEBPS/page_styles.css").decode()
        self.assertNotIn("Dante", css)
        self.assertIn("Kept", css)


class TestStripDeadFontFacesReviewEdges(unittest.TestCase):
    """The pre-commit review's two edges: a query-carrying url() whose path
    portion exists is a LIVE reference (first #/? starts fragment/query, the
    issue #26 oracle model), and a comment carrying `}` inside a block body
    refuses the drop (the truncated flat-brace match would leave comment
    garbage in the stylesheet)."""

    def test_query_carrying_live_reference_keeps_the_block(self):
        css = "@font-face{font-family:X;src:url(fonts/x.woff?v=1);}"
        out, n = strip_dead_font_faces(css, "OEBPS", frozenset({"OEBPS/fonts/x.woff"}))
        self.assertEqual((out, n), (css, 0))

    def test_query_carrying_dead_reference_keeps_the_block(self):
        # the query shape is refused outright, dead or not: this pass never
        # acts on a ?-carrying value (every sibling reference pass does the same)
        css = "@font-face{font-family:X;src:url(styles/DEAD?v=1);}"
        out, n = strip_dead_font_faces(css, "OEBPS", frozenset())
        self.assertEqual((out, n), (css, 0))

    def test_comment_with_close_brace_inside_refuses_the_drop(self):
        css = "@font-face{font-family:X;src:url(dead.woff)/* } */;}\np{margin:0}"
        out, n = strip_dead_font_faces(css, "OEBPS", frozenset())
        self.assertEqual((out, n), (css, 0))


class TestIssue34AttrLookbehind(unittest.TestCase):
    """issue #34: the #30 lookbehind class generalized to fix_manifest_ids'
    edge-attribute matchers, the dtb:uid sync pair, and _COVER_META_RE --
    `\\b` fires right after a hyphen, so data-* attributes read as the
    manifest edge attribute and a rename-plan collision would rewrite
    arbitrary data."""

    OPF = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id">'
        "<metadata>"
        '<meta name="cover" content="c"/>'
        "</metadata>"
        '<manifest><item id="c1" href="c1.xhtml" '
        'media-type="application/xhtml+xml"/></manifest>'
        "<spine><itemref idref='c1'/></spine></package>"
    )

    def test_data_fallback_and_data_media_overlay_untouched(self):
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item data-fallback="0-f" data-media-overlay="0-m" '
            'id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest></package>"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_real_fallback_renamed_beside_a_data_fallback(self):
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item data-fallback="0-item" fallback="0-item" '
            'id="0-item" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest></package>"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn('data-fallback="0-item"', out)
        self.assertIn('fallback="id_0-item"', out)
        self.assertIn('id="id_0-item"', out)

    def test_spine_data_toc_untouched(self):
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="0-item" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<spine data-toc="0-item" toc="0-item">'
            "<itemref idref='0-item'/></spine></package>"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn('data-toc="0-item"', out)
        self.assertIn('toc="id_0-item"', out)

    def test_cover_content_renamed_beside_a_data_content(self):
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="0-item" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<metadata><meta data-content="0-item" name="cover" content="0-item"/>'
            "</metadata></package>"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn('data-content="0-item"', out)
        self.assertIn('content="id_0-item"', out)

    def test_reverse_cover_content_renamed(self):
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="0-item" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<metadata><meta content="0-item" name="cover"/></metadata></package>'
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn('content="id_0-item"', out)

    def test_dtb_uid_data_attributes_ignored(self):
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta data-name="dtb:uid" data-content="urn:uuid:WRONG"/>'
            "</head></ncx>"
        )
        out, synced = sync_ncx_uid(ncx, "urn:uuid:RIGHT")
        self.assertFalse(synced)
        self.assertEqual(out, ncx)

    def test_cover_meta_data_name_not_wired_or_removed(self):
        # fix_cover_meta's hybrid: a dangling data-name="cover" meta is not
        # the cover convention; nothing is repointed or removed
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id">'
            '<metadata><meta data-name="cover" data-content="ghost"/></metadata>'
            '<manifest><item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            "<spine><itemref idref='c1'/></spine>"
            '<guide><reference type="cover" title="c" href="c1.xhtml"/></guide>'
            "</package>"
        )
        out, counts = fix_cover_meta(opf, "OEBPS")
        self.assertEqual(counts, {})
        self.assertIn('data-name="cover"', out)


class TestIssue34AttrLookbehindCompletion(unittest.TestCase):
    """The review pass over #34 probed three more same-class matchers that
    still fired on data-* attributes; these pin them (and the interleaved
    attribute orders the first fixtures did not cover)."""

    def test_package_data_version_not_rewritten(self):
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'data-version="1.0" version="1.0" unique-identifier="id">'
            "</package>"
        )
        out, n = fix_package_version(opf)
        self.assertEqual(n, 1)
        self.assertIn('data-version="1.0"', out)
        self.assertIn('version="2.0"', out)

    def test_package_only_data_version_untouched(self):
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'data-version="1.0" unique-identifier="id"></package>'
        )
        out, n = fix_package_version(opf)
        self.assertEqual((out, n), (opf, 0))

    def test_guide_data_type_cover_not_the_cover_statement(self):
        # a reference whose only cover claim is data-type is NOT the
        # producer's cover statement: the dangling meta is removed (the old
        # matcher read data-type and re-pointed at the reference's target)
        opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id">'
            '<metadata><meta name="cover" content="ghost"/></metadata>'
            '<manifest><item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            "<spine><itemref idref='c1'/></spine>"
            '<guide><reference data-type="cover" type="text" title="t" '
            'href="c1.xhtml"/></guide></package>'
        )
        out, counts = fix_cover_meta(opf, "OEBPS")
        self.assertEqual(counts.get("cover_meta_removed"), 1)
        self.assertNotIn("cover_meta_repointed", counts)
        self.assertNotIn('name="cover"', out)
        self.assertIn('data-type="cover"', out)

    def test_pagelist_data_id_and_data_class_satisfy_nothing(self):
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            '<pageList data-id="x" data-class="pages">'
            '<pageTarget id="p1"/><pageTarget id="p2"/></pageList>'
            "</navMap></ncx>"
        )
        out, n = fix_pagelist_class(ncx)
        self.assertEqual(n, 1)
        self.assertIn('data-id="x"', out)
        self.assertIn('data-class="pages"', out)
        self.assertIn('<pageList id="bindery-pagelist" class="pages"', out)

    def test_pagelist_real_id_gets_only_class(self):
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            '<pageList id="real" data-class="pages">'
            '<pageTarget id="p1"/></pageList>'
            "</navMap></ncx>"
        )
        out, n = fix_pagelist_class(ncx)
        self.assertEqual(n, 1)
        self.assertIn('<pageList class="pages" id="real"', out)

    def test_forward_cover_interleaved_data_content(self):
        # the order where the lookbehind must discriminate INSIDE the
        # matcher's [^>]* run: name=cover first, then data-content, then
        # the real content
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="0-item" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<metadata><meta name="cover" data-content="0-item" content="0-item"/>'
            "</metadata></package>"
        )
        out, n = fix_manifest_ids(opf)
        self.assertEqual(n, 1)
        self.assertIn('data-content="0-item"', out)
        self.assertIn('content="id_0-item"', out)

    def test_reverse_dtb_uid_interleaved_data_name(self):
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta data-name="dtb:uid" content="urn:uuid:OLD" '
            'name="dtb:uid"/></head></ncx>'
        )
        out, synced = sync_ncx_uid(ncx, "urn:uuid:NEW")
        self.assertTrue(synced)
        self.assertIn('data-name="dtb:uid"', out)
        self.assertIn('content="urn:uuid:NEW"', out)


class TestXmlSidecarDispatch(unittest.TestCase):
    """Issue #55: `.xml` sits in CONTENT_SUFFIXES for the XHTML-with-an-xml-
    extension shape, but a non-HTML .xml sidecar (page-map.xml, iBooks
    display-options) used to receive the HTML transforms, and the default
    self_close_void rewrote any element whose local name matches an HTML
    void tag (`<link>keep</link>` -> `<link/>keep`) into broken XML."""

    OPF = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
        'unique-identifier="uid"><metadata '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>T</dc:title><dc:language>en</dc:language>"
        '<dc:identifier id="uid">u1</dc:identifier></metadata>'
        "<manifest>"
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="pm" href="page-map.xml" '
        'media-type="application/oebps-page-map+xml"/>'
        '<item id="c2" href="legacy.xml" '
        'media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="c1"/></spine></package>'
    )
    PAGE_MAP = (
        '<?xml version="1.0"?>'
        '<page-map xmlns="http://www.idpf.org/2007/opf">'
        '<page name="1" href="c1.xhtml"/><link>keep</link>'
        "<source>src</source></page-map>"
    )
    DISPLAY_OPTIONS = (
        '<?xml version="1.0"?>'
        '<display_options xmlns="http://www.apple.com/ibooks/html">'
        '<option name="page-spread" value="center"/>'
        '<platform name="*"><option name="fixed-layout" value="true"/>'
        "</platform></display_options>"
    )
    LEGACY_XML = (
        '<?xml version="1.0"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title>'
        "</head><body><p>prose</p><link>keep</link><source>src</source></body>"
        "</html>"
    )

    def _build(self, path):
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr(
                "META-INF/container.xml",
                '<?xml version="1.0"?><container version="1.0" '
                'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles>'
                "</container>",
            )
            z.writestr("content.opf", self.OPF)
            z.writestr("c1.xhtml", "<html><body><p>prose</p></body></html>")
            z.writestr("page-map.xml", self.PAGE_MAP)
            z.writestr(
                "META-INF/com.apple.ibooks.display-options.xml",
                self.DISPLAY_OPTIONS,
            )
            z.writestr("legacy.xml", self.LEGACY_XML)

    def test_sidecars_are_byte_identical_and_legacy_xml_still_repaired(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            self._build(src)
            repair_epub(src, dst)
            with zipfile.ZipFile(dst) as z:
                page_map = z.read("page-map.xml")
                display = z.read("META-INF/com.apple.ibooks.display-options.xml")
                legacy = z.read("legacy.xml").decode("utf-8")
        self.assertEqual(page_map.decode("utf-8"), self.PAGE_MAP)
        self.assertEqual(display.decode("utf-8"), self.DISPLAY_OPTIONS)
        # the manifest-declared XHTML .xml carrier still gets the HTML pass
        self.assertIn("<link/>", legacy.replace("</link>", ""))
        self.assertNotIn("<link>keep</link>", legacy)

    def test_void_pairs_in_sidecars_are_not_counts(self):
        # the report's self_close_void count comes only from the manifest-
        # declared legacy.xml carrier (two void pairs): the page-map's own
        # link/source pair would double the count if the sidecars still ran
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            self._build(src)
            report = repair_epub(src, dst)
        self.assertEqual(report.fixes.get("self_close_void"), 4)


class TestPaginationIndexByContentName(unittest.TestCase):
    """Issue #46: the strip's per-document numbering flags were consumed by
    a positional counter that three earlier `continue` branches (a dropped
    stub, a replaced container, a non-UTF-8 skip) never advanced, so every
    later content document read a SHIFTED document's verdict and lost its
    own numbering. The lookup is by archive name now."""

    CANTO = (
        '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
        "<body>{paras}</body></html>"
    )

    @staticmethod
    def _canto_body() -> str:
        # standalone numbers 1..5 on both documents: the shared-value shape
        # collect_internal_numbering flags as the book's own numbering, so
        # neither canto may contribute page numbers (issue #38's guard)
        long = (
            "the quick brown fox jumped over the lazy dog and kept running "
            "for many miles across the wide green fields under a bright sky"
        )
        paras = "".join(f"<p>{long}.</p><p>{n}</p>" for n in range(1, 6))
        return TestPaginationIndexByContentName.CANTO.format(paras=paras)

    def test_replaced_container_does_not_shift_the_numbering_flags(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip")
                # the stale shape --fix-container replaces wholesale: the
                # entry names an OPF that is not in the archive
                z.writestr(
                    "META-INF/container.xml",
                    '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    "<rootfiles><rootfile full-path='gone.opf' "
                    'media-type="application/oebps-package+xml"/></rootfiles>'
                    "</container>",
                )
                z.writestr(
                    "content.opf",
                    '<?xml version="1.0"?><package '
                    'xmlns="http://www.idpf.org/2007/opf" version="2.0" '
                    'unique-identifier="uid"><metadata '
                    'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    "<dc:title>T</dc:title><dc:language>en</dc:language>"
                    '<dc:identifier id="uid">u1</dc:identifier></metadata>'
                    "<manifest>"
                    '<item id="c1" href="canto1.xhtml" '
                    'media-type="application/xhtml+xml"/>'
                    '<item id="c2" href="canto2.xhtml" '
                    'media-type="application/xhtml+xml"/>'
                    '</manifest><spine><itemref idref="c1"/>'
                    '<itemref idref="c2"/></spine></package>',
                )
                z.writestr("canto1.xhtml", self._canto_body())
                z.writestr("canto2.xhtml", self._canto_body())
            report = repair_epub(
                src, dst, RepairFlags(strip_pagination=True, fix_container=True)
            )
            self.assertIn("container_generated", report.fixes)
            with zipfile.ZipFile(dst) as z:
                canto1 = z.read("canto1.xhtml").decode("utf-8")
            # the first canto kept its verse numbers: its own flagged verdict
            # was read, not the container entry's
            self.assertIn("<p>3</p>", canto1)


class TestRenameComposition(unittest.TestCase):
    """Issue #49: the delimiter/bracket encodes ran before the space-rename
    rewrite while being handed the POST-rename existence set, the stub
    subtraction mixed source-spelling stubs into renamed sets, and the
    undeclared census read source references against renamed names. Under
    --encode-url-spaces co-firing, each produced a broken reference or a
    missed repair."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "in.epub"
        self.dst = Path(self.tmp.name) / "out.epub"

    def tearDown(self):
        self.tmp.cleanup()

    def test_delim_encode_composes_with_the_rename(self):
        # the entry carries BOTH a space and a raw #: the rename rewrites the
        # manifest href to the underscore spelling, and the delim encode then
        # encodes the # against the renamed layout. The old order encoded the
        # space around an unrewritten reference and broke it.
        ncx = (
            '<?xml version="1.0"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
            '<meta name="dtb:uid" content="u"/></head>'
            '<navMap><navPoint id="n1" playOrder="1">'
            "<navLabel><text>C</text></navLabel>"
            '<content src="Ch #01.xhtml"/></navPoint></navMap></ncx>'
        )
        opf = (
            '<?xml version="1.0"?><package '
            'xmlns="http://www.idpf.org/2007/opf" unique-identifier="b">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="b">u</dc:identifier></metadata>'
            '<manifest><item id="c1" href="Ch #01.xhtml" '
            'media-type="application/xhtml+xml"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '</manifest><spine toc="ncx"><itemref idref="c1"/></spine></package>'
        )
        with zipfile.ZipFile(self.src, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/Ch #01.xhtml", "<html><body><p>x</p></body></html>")
            z.writestr("OEBPS/content.opf", opf)
            z.writestr("OEBPS/toc.ncx", ncx)
        repair_epub(
            self.src,
            self.dst,
            RepairFlags(url_spaces=True, encode_ref_delims=True),
        )
        with zipfile.ZipFile(self.dst) as z:
            self.assertIn("OEBPS/Ch_#01.xhtml", z.namelist())
            opf_out = z.read("OEBPS/content.opf").decode()
            ncx_out = z.read("OEBPS/toc.ncx").decode()
        # the OPF and NCX relocations both compose: the reference is
        # rewritten to the renamed spelling, then the # is encoded
        self.assertIn('href="Ch_%2301.xhtml"', opf_out)
        self.assertIn('src="Ch_%2301.xhtml"', ncx_out)

    def test_css_delim_encode_composes_with_the_rename(self):
        css = "p { background-image: url(Ch #01.xhtml); }"
        opf = (
            '<?xml version="1.0"?><package '
            'xmlns="http://www.idpf.org/2007/opf" unique-identifier="b">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="b">u</dc:identifier></metadata>'
            '<manifest><item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/>'
            '<item id="css" href="s.css" media-type="text/css"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>'
        )
        content = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            '<link rel="stylesheet" href="s.css"/></head>'
            "<body><p>x</p></body></html>"
        )
        with zipfile.ZipFile(self.src, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/Ch #01.xhtml", "<html><body><p>x</p></body></html>")
            z.writestr("OEBPS/s.css", css)
            z.writestr("OEBPS/c1.xhtml", content)
            z.writestr("OEBPS/content.opf", opf)
        repair_epub(
            self.src,
            self.dst,
            RepairFlags(url_spaces=True, encode_ref_delims=True),
        )
        with zipfile.ZipFile(self.dst) as z:
            css_out = z.read("OEBPS/s.css").decode()
        self.assertIn("url(Ch_%2301.xhtml)", css_out)

    def test_stub_subtraction_uses_renamed_spellings(self):
        # the dropped stub's name carries a space: the prune's existence set
        # subtracts the renamed spellings, so the surviving link into the
        # dropped stub is pruned instead of dangling
        stub_body = "<html><body><p>content unavailable</p></body></html>"
        real = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            "<p>the quick brown fox jumped over the lazy dog and kept running "
            "for many miles across the wide green fields under a bright sky.</p>"
            '<a href="stub 1.xhtml">gone</a>'
            "</body></html>"
        )
        opf = (
            '<?xml version="1.0"?><package '
            'xmlns="http://www.idpf.org/2007/opf" unique-identifier="b">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="b">u</dc:identifier></metadata>'
            "<manifest>"
            '<item id="s1" href="stub 1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="s2" href="stub 2.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="s3" href="stub 3.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="r" href="real.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="s1"/><itemref idref="s2"/>'
            '<itemref idref="s3"/><itemref idref="r"/></spine></package>'
        )
        with zipfile.ZipFile(self.src, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/stub 1.xhtml", stub_body)
            z.writestr("OEBPS/stub 2.xhtml", stub_body)
            z.writestr("OEBPS/stub 3.xhtml", stub_body)
            z.writestr("OEBPS/real.xhtml", real)
            z.writestr("OEBPS/content.opf", opf)
        report = repair_epub(
            self.src,
            self.dst,
            RepairFlags(strip_stub_docs=True, prune_missing=True, url_spaces=True),
        )
        self.assertEqual(report.fixes.get("stub_docs_dropped"), 3)
        with zipfile.ZipFile(self.dst) as z:
            self.assertNotIn("OEBPS/stub 1.xhtml", z.namelist())
            real_out = z.read("OEBPS/real.xhtml").decode()
        self.assertNotIn('href="stub', real_out)

    def test_undeclared_census_reads_the_source_layout(self):
        # the referenced-but-undeclared image sits under a raw-space name and
        # the reference spells it percent-encoded (the legal spelling; a raw
        # space in a reference is the encode family's own repair target):
        # the census must consult the pre-rename layout -- with URL decoding
        # for the encoded spelling -- or the file reads absent and the
        # declaration never fires
        opf = (
            '<?xml version="1.0"?><package '
            'xmlns="http://www.idpf.org/2007/opf" unique-identifier="b">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="b">u</dc:identifier></metadata>'
            '<manifest><item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>'
        )
        content = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            '<img src="img%201.jpg" alt="i"/></body></html>'
        )
        with zipfile.ZipFile(self.src, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/img 1.jpg", b"\xff\xd8\xffBINARY")
            z.writestr("OEBPS/c1.xhtml", content)
            z.writestr("OEBPS/content.opf", opf)
        repair_epub(
            self.src,
            self.dst,
            RepairFlags(declare_missing=True, url_spaces=True),
        )
        with zipfile.ZipFile(self.dst) as z:
            opf_out = z.read("OEBPS/content.opf").decode()
        self.assertIn("img_1.jpg", opf_out)


class TestMediaRefGraph(unittest.TestCase):
    """Issue #70 item 2: the reference kinds beyond img/link/url() -- the
    audio/video/source/object/poster attributes, the SVG image target, and
    the bare-string CSS import -- join the census, the rename and encode
    rewrites, and the missing-reference prune."""

    def _book(self, td, entries):
        src = Path(td) / "in.epub"
        with zipfile.ZipFile(src, "w") as z:
            for name, data in entries.items():
                z.writestr(name, data)
        return src

    def _census(self, src, opf_name="OEBPS/content.opf", opf_dir="OEBPS"):
        with zipfile.ZipFile(src) as z:
            opf_text = z.read(opf_name).decode()
            return collect_undeclared_resources(
                z, opf_text, opf_dir, frozenset(z.namelist())
            )

    def test_census_sees_media_refs_and_the_svg_image(self):
        entries = {
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<body>"
                '<video src="media/clip.mp4" poster="media/shot.png"></video>'
                '<audio src="media/audio.mp3"></audio>'
                '<object data="media/obj.dat"></object>'
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink">'
                '<image xlink:href="media/pic.svg"/></svg>'
                "</body></html>"
            ),
            "OEBPS/content.opf": (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
                "<manifest>"
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            ),
            "OEBPS/media/clip.mp4": b"0",
            "OEBPS/media/shot.png": b"0",
            "OEBPS/media/audio.mp3": b"0",
            "OEBPS/media/obj.dat": b"0",
            "OEBPS/media/pic.svg": b"<svg/>",
        }
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, entries)
            self.assertEqual(
                self._census(src),
                frozenset(
                    {
                        "OEBPS/media/clip.mp4",
                        "OEBPS/media/shot.png",
                        "OEBPS/media/audio.mp3",
                        "OEBPS/media/obj.dat",
                        "OEBPS/media/pic.svg",
                    }
                ),
            )

    def test_census_sees_a_bare_css_import(self):
        entries = {
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<head><style>@import 'extra.css';</style></head>"
                "<body><p>x</p></body></html>"
            ),
            "OEBPS/content.opf": (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
                "<manifest>"
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            ),
            "OEBPS/extra.css": "p { color: red; }",
        }
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, entries)
            self.assertEqual(self._census(src), frozenset({"OEBPS/extra.css"}))

    def test_rename_rewrites_poster_and_data_and_the_svg_image(self):
        entries = {
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<body>"
                '<video src="a clip.mp4" poster="a shot.png"></video>'
                '<object data="an obj.dat"></object>'
                "</body></html>"
            ),
            "OEBPS/pic.svg": (
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink">'
                '<image xlink:href="an img.png"/></svg>'
            ),
            "OEBPS/content.opf": (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
                "<manifest>"
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            ),
            "OEBPS/a clip.mp4": b"0",
            "OEBPS/a shot.png": b"0",
            "OEBPS/an obj.dat": b"0",
            "OEBPS/an img.png": b"0",
        }
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, entries)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(url_spaces=True))
            self.assertEqual(report.fixes.get("entries_renamed"), 4)
            with zipfile.ZipFile(dst) as z:
                c1 = z.read("OEBPS/c1.xhtml").decode()
                svg = z.read("OEBPS/pic.svg").decode()
            self.assertIn('src="a_clip.mp4"', c1)
            self.assertIn('poster="a_shot.png"', c1)
            self.assertIn('data="an_obj.dat"', c1)
            self.assertIn('xlink:href="an_img.png"', svg)
            self.assertNotIn("a clip.mp4", c1)

    def test_prune_strips_missing_media_refs_but_keeps_the_element(self):
        entries = {
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<body>"
                '<video src="gone.mp4">Fallback text stays.</video>'
                '<audio src="also-gone.mp3"></audio>'
                '<video poster="gone-poster.png"><source src="gone-source.mp4"/></video>'
                '<object data="gone-object.bin">Object fallback.</object>'
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink">'
                '<image xlink:href="gone-image.png"/></svg>'
                '<img src="here.png" alt="ok"/>'
                "</body></html>"
            ),
            "OEBPS/content.opf": (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
                "<manifest>"
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            ),
            "OEBPS/here.png": b"0",
        }
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, entries)
            dst = Path(td) / "out.epub"
            report = repair_epub(src, dst, RepairFlags(prune_missing=True))
            self.assertEqual(report.fixes.get("missing_media_refs_stripped"), 6)
            with zipfile.ZipFile(dst) as z:
                c1 = z.read("OEBPS/c1.xhtml").decode()
            self.assertIn("Fallback text stays.", c1)
            self.assertIn("<video>Fallback text stays.</video>", c1)
            self.assertNotIn("gone.mp4", c1)
            self.assertNotIn("also-gone.mp3", c1)
            self.assertIn("<video><source/></video>", c1)
            self.assertIn("<object>Object fallback.</object>", c1)
            self.assertIn("<image/>", c1)
            for name in (
                "gone-poster.png",
                "gone-source.mp4",
                "gone-object.bin",
                "gone-image.png",
            ):
                self.assertNotIn(name, c1)
            self.assertIn('src="here.png"', c1)

    def test_standalone_svg_reference_repairs(self):
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            '<image xlink:href="fig[1].png"/><image xlink:href="fig#2.png"/>'
            '<image xlink:href="missing.png"/><image xlink:href="keep.png"/></svg>'
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            write_zip(
                src,
                [
                    ("mimetype", "application/epub+zip"),
                    ("art.svg", svg),
                    ("fig[1].png", b"bracketed"),
                    ("fig#2.png", b"delimited"),
                    ("keep.png", b"kept"),
                ],
            )
            report = repair_epub(
                src,
                dst,
                RepairFlags(
                    encode_ref_brackets=True,
                    encode_ref_delims=True,
                    prune_missing=True,
                ),
            )
            self.assertEqual(report.fixes["bracket_refs_encoded"], 1)
            self.assertEqual(report.fixes["refs_delim_encoded"], 1)
            self.assertEqual(report.fixes["missing_media_refs_stripped"], 1)
            with zipfile.ZipFile(dst) as archive:
                self.assertEqual(
                    archive.read("art.svg").decode(),
                    svg.replace("fig[1].png", "fig%5B1%5D.png")
                    .replace("fig#2.png", "fig%232.png")
                    .replace(' xlink:href="missing.png"', ""),
                )

    def test_mathml_and_switch_properties_declared(self):
        entries = {
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<body><p>plain</p></body></html>"
            ),
            "OEBPS/c2.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<body><math xmlns='http://www.w3.org/1998/Math/MathML'/></body>"
                "</html>"
            ),
            "OEBPS/c3.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops">'
                "<body><epub:switch><epub:case required-namespace='x'/>"
                "</epub:switch></body></html>"
            ),
            "OEBPS/content.opf": (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
                "<manifest>"
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="c3" href="c3.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, entries)
            with zipfile.ZipFile(src) as z:
                props = collect_item_properties(z)
            self.assertEqual(props["OEBPS/c2.xhtml"], frozenset({"mathml"}))
            self.assertEqual(props["OEBPS/c3.xhtml"], frozenset({"switch"}))
            self.assertNotIn("OEBPS/c1.xhtml", props)


class TestCssBareImports(unittest.TestCase):
    """The three stylesheet passes ride the bare-string @import beside
    url(): the rename rewrite, the bracket encode, and the delim encode
    (issue #70 item 2)."""

    def test_rename_rewrites_a_bare_import(self):
        from bindery.epub import rewrite_space_renames_css

        text = '@import "old sheet.css";\np { color: red; }'
        out, n = rewrite_space_renames_css(
            text,
            "Styles",
            "Styles",
            {"Styles/old sheet.css": "Styles/old_sheet.css"},
        )
        self.assertEqual(n, 1)
        self.assertIn('@import "old_sheet.css";', out)

    def test_bracket_encode_covers_a_bare_import(self):
        from bindery.epub import encode_bracket_refs_css

        text = '@import "sub/pic [1].css";'
        out, n = encode_bracket_refs_css(text, "Styles", {"Styles/sub/pic [1].css"})
        self.assertEqual(n, 1)
        self.assertIn('@import "sub/pic %5B1%5D.css";', out)

    def test_delim_encode_covers_a_bare_import(self):
        from bindery.epub import encode_delim_refs_css

        text = '@import "sub/a#b.css";'
        out, n = encode_delim_refs_css(text, "Styles", {"Styles/sub/a#b.css"})
        self.assertEqual(n, 1)
        self.assertIn('@import "sub/a%23b.css";', out)


class TestCensusCoverage(unittest.TestCase):
    """The census coverage the review called out: a stylesheet ENTRY's bare
    @import, and a standalone .svg file's image reference, both feed
    --declare-missing-items (issue #70 item 2)."""

    def _census_of(self, entries):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            with zipfile.ZipFile(src, "w") as z:
                for name, data in entries.items():
                    z.writestr(name, data)
            with zipfile.ZipFile(src) as z:
                opf_text = z.read("OEBPS/content.opf").decode()
                return collect_undeclared_resources(
                    z, opf_text, "OEBPS", frozenset(z.namelist())
                )

    def test_stylesheet_entry_bare_import_is_census_material(self):
        entries = {
            "OEBPS/content.opf": (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
                "<manifest>"
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="st" href="main.css" media-type="text/css"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            ),
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<body><p>x</p></body></html>"
            ),
            # the DECLARED sheet imports an undeclared one: the census must
            # see the import the same way it sees a url() target
            "OEBPS/main.css": "@import 'extra.css';\np { color: red; }",
            "OEBPS/extra.css": "b { color: blue; }",
        }
        self.assertEqual(
            self._census_of(entries),
            frozenset({"OEBPS/extra.css"}),
        )

    def test_standalone_svg_image_reference_is_census_material(self):
        entries = {
            "OEBPS/content.opf": (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
                "<manifest>"
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="sv" href="plate.svg" media-type="image/svg+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            ),
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                "<body><p>x</p></body></html>"
            ),
            # the declared svg references a file the OPF never declared
            "OEBPS/plate.svg": (
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink">'
                '<image xlink:href="plate-art.png"/></svg>'
            ),
            "OEBPS/plate-art.png": b"\x89PNG\r\n\x1a\n",
        }
        self.assertEqual(
            self._census_of(entries),
            frozenset({"OEBPS/plate-art.png"}),
        )


class TestPackageIdentityRepairs(unittest.TestCase):
    OPEN = (
        '<package xmlns="http://www.idpf.org/2007/opf" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0"'
    )
    METADATA = '<metadata><dc:identifier id="kept">urn:kept</dc:identifier></metadata>'

    def test_rewire_requires_a_unique_target_and_keeps_valid_wiring(self):
        before = self.OPEN + ">" + self.METADATA + "</package>"
        target = before.replace("<package", '<package unique-identifier="kept"', 1)
        self.assertEqual(epub.rewire_package_uid(before), (target, 1))
        self.assertEqual(epub.rewire_package_uid(target), (target, 0))
        for doc in (
            before.replace(
                "</metadata>",
                '<dc:identifier id="different">other</dc:identifier></metadata>',
            ),
            before.replace("</package>", '<meta id="kept"/></package>'),
            before.replace("urn:kept", ""),
        ):
            self.assertEqual(epub.rewire_package_uid(doc), (doc, 0))

    def test_rewire_composes_with_ncx_sync_and_refuses_encryption_metadata(self):
        opf = self.OPEN + ">" + self.METADATA + "</package>"
        ncx = '<ncx><head><meta name="dtb:uid" content="urn:stale"/></head></ncx>'
        with tempfile.TemporaryDirectory() as td:
            src, out = Path(td) / "in.epub", Path(td) / "out.epub"
            for encrypted in (False, True):
                members = [("content.opf", opf), ("toc.ncx", ncx)]
                if encrypted:
                    members.append(("META-INF/encryption.xml", "<encryption/>"))
                write_zip(src, members)
                report = repair_epub(src, out, RepairFlags(rewire_package_uid=True))
                self.assertEqual(
                    report.fixes.get("package_uid_rewired", 0), int(not encrypted)
                )
                with zipfile.ZipFile(out) as archive:
                    self.assertEqual(
                        archive.read("toc.ncx").decode(),
                        ncx if encrypted else ncx.replace("urn:stale", "urn:kept"),
                    )

    def test_prune_requires_an_unused_manifest_row(self):
        bad = (
            '<item id="self" href="#place" media-type="application/oebps-package+xml"/>'
        )
        base = self.OPEN + ">" + self.METADATA + "<manifest>" + bad + "</manifest>"
        clean = base + "<spine/></package>"
        result, count = epub.prune_package_self_refs(clean, "OPS/content.opf")
        self.assertEqual((result, count), (clean.replace(bad, ""), 1))
        for doc in (
            base + '<spine><itemref idref="self"/></spine></package>',
            base + '<meta name="cover" content="self"/></package>',
            base
            + '<metadata><meta refines="#%73elf">caption</meta></metadata></package>',
            clean.replace(bad, bad.replace("/>", ' properties="cover-image"/>')),
            clean.replace(bad, bad.replace("/>", ' media-overlay="other"/>')),
            clean.replace(
                bad, bad + '<item id="other" href="text.xhtml" fallback="self"/>'
            ),
            clean.replace(bad, bad + '<item id="self" href="text.xhtml"/>'),
        ):
            with self.subTest(doc=doc):
                self.assertEqual(
                    epub.prune_package_self_refs(doc, "OPS/content.opf"), (doc, 0)
                )


class TestArchiveEncodingRepairs(unittest.TestCase):
    def test_recompression_preserves_member_names_order_and_contents(self):
        with tempfile.TemporaryDirectory() as td:
            source, target = Path(td) / "source.epub", Path(td) / "target.epub"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("mimetype", epub.MIMETYPE)
                archive.writestr(
                    "page.xhtml", "<html/>", compress_type=zipfile.ZIP_BZIP2
                )
                archive.writestr(
                    "font.bin", b"font", compress_type=zipfile.ZIP_DEFLATED
                )
            report = repair_epub(
                source, target, RepairFlags(normalize_zip_compression=True)
            )
            self.assertEqual(report.fixes["zip_members_recompressed"], 1)
            self.assertEqual(report.files_changed, 1)
            with zipfile.ZipFile(source) as original, zipfile.ZipFile(target) as output:
                self.assertEqual(original.namelist(), output.namelist())
                self.assertEqual(
                    [original.read(n) for n in original.namelist()],
                    [output.read(n) for n in output.namelist()],
                )
                chapter = output.getinfo("page.xhtml")
                self.assertEqual(
                    (chapter.compress_type, chapter.extract_version),
                    (zipfile.ZIP_DEFLATED, 20),
                )
            report = repair_epub(
                target, source, RepairFlags(normalize_zip_compression=True)
            )
            self.assertFalse(report)

    def test_transcoding_covers_package_and_content_preserving_other_members(self):
        xml = '<?xml version="1.0" encoding="Windows-1252"?>'
        opf = xml + "<package><metadata><title>Café</title></metadata></package>"
        body = xml + "<html><body><p>£ café</p></body></html>"
        sidecar = b"<vendor>caf\xe9</vendor>"
        with tempfile.TemporaryDirectory() as td:
            source, target = Path(td) / "source.epub", Path(td) / "target.epub"
            write_zip(
                source,
                [
                    ("mimetype", epub.MIMETYPE),
                    ("content.opf", opf.encode("cp1252")),
                    ("chapter.xhtml", body.encode("cp1252")),
                    ("vendor.xml", sidecar),
                ],
            )
            result = repair_epub(source, target, RepairFlags(transcode_xml_utf8=True))
            self.assertEqual(result.fixes["xml_documents_transcoded"], 2)
            with zipfile.ZipFile(target) as archive:
                for member, old in (("content.opf", opf), ("chapter.xhtml", body)):
                    self.assertEqual(
                        archive.read(member),
                        old.replace("Windows-1252", "UTF-8").encode(),
                    )
                self.assertEqual(archive.read("vendor.xml"), sidecar)

    def test_transcoding_refuses_ambiguity_and_conflicting_boms(self):
        markup = '<?xml version="1.0" encoding="ISO-8859-1"?><html><p>Café</p></html>'
        for data in (
            markup.encode(),
            b"\xef\xbb\xbf" + markup.encode("iso-8859-1"),
            markup.replace("ISO-8859-1", "unknown").encode("iso-8859-1"),
        ):
            self.assertIsNone(epub._transcode_declared_xml(data, "html"))


class TestWatermarkRefusalReport(unittest.TestCase):
    def test_refusal_is_reported_without_rewriting_the_document(self):
        text = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Opening.</p>'
            '<a href="https://oceanofpdf.com/free">Our long review of this book '
            "written by the editor</a><p>Closing.</p></body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            write_zip(
                src, [("mimetype", "application/epub+zip"), ("chapter.xhtml", text)]
            )
            report = repair_epub(src, dst, RepairFlags(strip_watermarks=True))
            self.assertTrue(report)
            self.assertEqual(report.total, 0)
            self.assertEqual(report.watermark_refusals, 1)
            with zipfile.ZipFile(dst) as archive:
                self.assertEqual(archive.read("chapter.xhtml"), text.encode())


if __name__ == "__main__":
    unittest.main()


class TestRecoveredTitlesAndLinks(unittest.TestCase):
    def run_repair(self, files, flags):
        with tempfile.TemporaryDirectory() as td:
            src, dst, second = (
                Path(td) / f"{name}.epub" for name in ("src", "dst", "again")
            )
            with zipfile.ZipFile(src, "w") as archive:
                archive.writestr("mimetype", epub.MIMETYPE)
                for name, text in files.items():
                    archive.writestr(name, text)
            report = repair_epub(src, dst, flags)
            repair_epub(dst, second, flags)
            self.assertEqual(dst.read_bytes(), second.read_bytes())
            with zipfile.ZipFile(dst) as archive:
                return report, {name: archive.read(name) for name in files}

    @staticmethod
    def doc(body):
        return (
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            f"<head><title/></head><body>{body}</body></html>"
        )

    def test_toc_then_heading_then_package_title(self):
        files = {
            "book.opf": (
                '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>Book &amp; Title</dc:title></metadata>"
                '<manifest><item id="nav" href="nav.xhtml" properties="nav" '
                'media-type="application/xhtml+xml"/></manifest></package>'
            ),
            "nav.xhtml": (
                '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
                '<head><title>Contents</title></head><body><nav epub:type="toc">'
                '<a href="chapter.xhtml#one">TOC &amp; <em>chapter</em></a>'
                "</nav></body></html>"
            ),
            "chapter.xhtml": self.doc('<h1 id="one">Other heading</h1>'),
            "heading.xhtml": self.doc("<h2>My &lt;heading&gt;</h2>"),
            "untitled.xhtml": self.doc("<p>text</p>"),
        }
        _, output = self.run_repair(files, RepairFlags(missing_title=True))
        self.assertIn(b"<title>TOC &amp; chapter</title>", output["chapter.xhtml"])
        self.assertIn(b"<title>My &lt;heading&gt;</title>", output["heading.xhtml"])
        self.assertIn(b"<title>Book &amp; Title</title>", output["untitled.xhtml"])

    def test_ncx_supplies_the_toc_title_in_epub2(self):
        files = {
            "book.opf": (
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
                '<manifest><item id="ncx" href="Navigation/toc.ncx" '
                'media-type="application/x-dtbncx+xml"/></manifest><spine toc="ncx"/></package>'
            ),
            "Navigation/toc.ncx": (
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
                '<navPoint id="np" playOrder="1"><navLabel><text>NCX title</text></navLabel>'
                '<content src="../chapter.xhtml"/></navPoint></navMap></ncx>'
            ),
            "chapter.xhtml": self.doc("<h1>Other title</h1>"),
        }
        _, output = self.run_repair(files, RepairFlags(missing_title=True))
        self.assertIn(b"<title>NCX title</title>", output["chapter.xhtml"])

    def test_path_recovery_prefers_one_match_and_runs_before_pruning(self):
        files = {
            "text/chapter.xhtml": self.doc(
                '<img src="../Images/cover.jpg" alt="cover"/>'
                '<a href="../Lost/next.xhtml#point">Next</a>'
                '<img src="../Images/claimed.jpg" alt="unknown"/>'
            ),
            "images/Cover.jpg": b"image",
            "images/a/claimed.jpg": b"one",
            "images/b/claimed.jpg": b"two",
            "text/next.xhtml": self.doc('<p id="point">Destination</p>'),
            "toc.ncx": (
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
                '<navPoint id="np" playOrder="1"><navLabel><text>Next</text></navLabel>'
                '<content src="Lost/next.xhtml#point"/></navPoint></navMap></ncx>'
            ),
        }
        report, output = self.run_repair(files, RepairFlags(repoint_missing_paths=True))
        self.assertEqual(report.fixes["missing_paths_repointed"], 3)
        self.assertIn(b'src="../images/Cover.jpg"', output["text/chapter.xhtml"])
        self.assertIn(b'href="next.xhtml#point"', output["text/chapter.xhtml"])
        self.assertIn(b'src="../Images/claimed.jpg"', output["text/chapter.xhtml"])
        self.assertIn(b'src="text/next.xhtml#point"', output["toc.ncx"])
        _, pruned = self.run_repair(
            files,
            RepairFlags(
                repoint_missing_paths=True, prune_missing=True, prune_ncx_targets=True
            ),
        )
        self.assertIn(b'src="../images/Cover.jpg"', pruned["text/chapter.xhtml"])
        self.assertIn(b'src="text/next.xhtml#point"', pruned["toc.ncx"])

    def test_moved_fragment_precedes_strip_and_refuses_ambiguous_ids(self):
        files = {
            "a.xhtml": self.doc('<a href="#note">Note</a><a href="#same">Same</a>'),
            "b.xhtml": self.doc('<p id="note">Found</p><p id="same">One</p>'),
            "c.xhtml": self.doc('<p id="same">Two</p>'),
        }
        report, output = self.run_repair(
            files, RepairFlags(repoint_moved_fragments=True)
        )
        self.assertEqual(report.fixes["moved_fragments_repointed"], 1)
        self.assertIn(b'href="b.xhtml#note"', output["a.xhtml"])
        self.assertIn(b'href="#same"', output["a.xhtml"])
        _, stripped = self.run_repair(
            files, RepairFlags(repoint_moved_fragments=True, strip_anchors=True)
        )
        self.assertIn(b'href="b.xhtml#note"', stripped["a.xhtml"])
        self.assertIn(b"<a>Same</a>", stripped["a.xhtml"])


class TestBatch2RepairCoreFixes(unittest.TestCase):
    """Regression coverage for issues #243, #244, and #248."""

    def test_opf_pass_ordering_converges_in_one_pass(self):
        # Issue #243: parseability and version normalization must run ahead of
        # ET.fromstring-based OPF passes so --all converges in a single pass.
        from tests.helpers import build_epub

        ch1 = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
            "<body><p>hi</p></body></html>"
        )
        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
            '<head><meta name="dtb:uid" content="old-uid"/></head>'
            '<navMap><navPoint id="p1" playOrder="1"><navLabel><text>1</text></navLabel>'
            '<content src="ch1.xhtml"/></navPoint></navMap></ncx>'
        )
        with tempfile.TemporaryDirectory() as td:
            # 1. unbound prefix + rewire_package_uid + NCX dtb:uid sync
            opf1 = (
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
                'unique-identifier="missing"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:title ns0:scheme="x">T</dc:title>'
                '<dc:identifier xmlns:ns0="http://www.idpf.org/2007/opf" id="real-id">'
                "urn:uuid:1234</dc:identifier></metadata>"
                '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest>'
                '<spine toc="ncx"><itemref idref="c1"/></spine></package>'
            )
            src1, dst1, dst1_2 = (
                Path(td) / "s1.epub",
                Path(td) / "d1.epub",
                Path(td) / "d1_2.epub",
            )
            build_epub(src1, opf1, {"ch1.xhtml": ch1, "toc.ncx": ncx})
            flags1 = RepairFlags(unbound_prefix=True, rewire_package_uid=True)
            r1 = repair_epub(src1, dst1, flags=flags1)
            r1_2 = repair_epub(dst1, dst1_2, flags=flags1)
            self.assertEqual(r1.fixes.get("unbound_prefixes_bound"), 1)
            self.assertEqual(r1.fixes.get("package_uid_rewired"), 1)
            self.assertTrue(r1.ncx_uid_synced)
            self.assertEqual(r1_2.fixes, {})
            self.assertFalse(r1_2.ncx_uid_synced)

            # 2. comment double-hyphen + prune_package_self_refs
            opf2 = (
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
                'unique-identifier="u"><!-- bad -- comment -->'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="u">urn:uuid:2</dc:identifier><dc:title>T</dc:title></metadata>'
                '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="self" href="content.opf" media-type="application/oebps-package+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            )
            src2, dst2, dst2_2 = (
                Path(td) / "s2.epub",
                Path(td) / "d2.epub",
                Path(td) / "d2_2.epub",
            )
            build_epub(src2, opf2, {"ch1.xhtml": ch1})
            flags2 = RepairFlags(
                comment_double_hyphens=True, prune_package_self_refs=True
            )
            r2 = repair_epub(src2, dst2, flags=flags2)
            r2_2 = repair_epub(dst2, dst2_2, flags=flags2)
            self.assertEqual(r2.fixes.get("fix_comment_double_hyphen"), 1)
            self.assertEqual(r2.fixes.get("package_self_refs_pruned"), 1)
            self.assertEqual(r2_2.fixes, {})

            # 3. package_version (2.0.1 -> 2.0) + prune_orphaned_spine
            opf3 = (
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0.1" '
                'unique-identifier="u"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="u">urn:uuid:3</dc:identifier><dc:title>T</dc:title></metadata>'
                '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/><itemref idref="ghost"/></spine></package>'
            )
            src3, dst3, dst3_2 = (
                Path(td) / "s3.epub",
                Path(td) / "d3.epub",
                Path(td) / "d3_2.epub",
            )
            build_epub(src3, opf3, {"ch1.xhtml": ch1})
            flags3 = RepairFlags(package_version=True, prune_orphaned_spine=True)
            r3 = repair_epub(src3, dst3, flags=flags3)
            r3_2 = repair_epub(dst3, dst3_2, flags=flags3)
            self.assertEqual(r3.fixes.get("package_version_fixed"), 1)
            self.assertEqual(r3.fixes.get("orphaned_spine_items_pruned"), 1)
            self.assertEqual(r3_2.fixes, {})

            # 4. strip_empty_identifiers + unique_identifier predicts wired_uid for NCX sync
            opf4 = (
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
                'unique-identifier="uid1"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:identifier></dc:identifier><dc:identifier>urn:uuid:4444</dc:identifier>"
                "<dc:title>T</dc:title></metadata>"
                '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest>'
                '<spine toc="ncx"><itemref idref="c1"/></spine></package>'
            )
            src4, dst4, dst4_2 = (
                Path(td) / "s4.epub",
                Path(td) / "d4.epub",
                Path(td) / "d4_2.epub",
            )
            build_epub(src4, opf4, {"ch1.xhtml": ch1, "toc.ncx": ncx})
            flags4 = RepairFlags(strip_empty_identifiers=True, unique_identifier=True)
            r4 = repair_epub(src4, dst4, flags=flags4)
            r4_2 = repair_epub(dst4, dst4_2, flags=flags4)
            self.assertEqual(r4.fixes.get("empty_identifiers_stripped"), 1)
            self.assertEqual(r4.fixes.get("unique_identifier_wired"), 1)
            self.assertTrue(r4.ncx_uid_synced)
            self.assertEqual(r4_2.fixes, {})
            self.assertFalse(r4_2.ncx_uid_synced)

    def test_opf_and_ncx_transforms_skip_xml_comments(self):
        # Issue #244: OPF and NCX transforms must never insert into or rewrite
        # inside XML comments or CDATA.
        from bindery import epub
        from tests.helpers import build_epub

        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
            "<manifest><!-- </manifest> -->"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>'
        )
        declared, n_decl = epub.declare_missing_manifest_items(
            opf, "", frozenset({"img.jpg"})
        )
        self.assertEqual(n_decl, 1)
        self.assertIn("<!-- </manifest> -->", declared)
        self.assertIn(
            '<item id="bindery-d1" href="img.jpg" media-type="image/jpeg"/>\n</manifest>',
            declared,
        )

        ncx = (
            "<ncx><head>"
            '<!-- <meta name="dtb:uid" content="old"/> -->'
            '<meta name="dtb:uid" content="good"/>'
            "</head></ncx>"
        )
        self.assertEqual(epub.sync_ncx_uid(ncx, "good"), (ncx, False))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "c.epub"
            opf_u = (
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="u">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="u">good</dc:identifier></metadata>'
                '<manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest>'
                '<spine toc="ncx"/></package>'
            )
            build_epub(p, opf_u, {"toc.ncx": ncx})
            self.assertFalse(epub.ncx_uid_mismatch(p))

        # Sibling OPF/NCX transforms leave commented-out markup untouched.
        commented_ncx = '<!-- <navPoint id="123"/><pageList/> -->'
        self.assertEqual(epub.fix_ncx_ids(commented_ncx), (commented_ncx, 0))
        self.assertEqual(epub.fix_pagelist_class(commented_ncx), (commented_ncx, 0))

        commented_opf = (
            '<!-- <dc:identifier opf:scheme="ISBN">1</dc:identifier>'
            '<spine page-map="pm"><itemref idref="dead"/></spine>'
            '<item id="dead" href="missing.jpg" media-type="image/jpeg"/>'
            '<reference type="cover" href="missing.jpg"/> -->'
        )
        self.assertEqual(epub.fix_opf_scheme(commented_opf), (commented_opf, 0))
        self.assertEqual(epub.strip_page_map(commented_opf), (commented_opf, 0))
        self.assertEqual(
            epub.prune_missing_manifest_items(commented_opf, "", frozenset()),
            (commented_opf, 0, set()),
        )
        self.assertEqual(
            epub.prune_dead_spine_items(commented_opf, {"dead"}), (commented_opf, 0)
        )
        self.assertEqual(
            epub.prune_invalid_guide_refs(commented_opf, ""), (commented_opf, 0)
        )
        self.assertEqual(
            epub.fix_manifest_item_properties(
                commented_opf, "", {"missing.jpg": frozenset({"svg"})}
            ),
            (commented_opf, 0),
        )
        self.assertEqual(
            epub.strip_stub_manifest(commented_opf, "", frozenset({"missing.jpg"})),
            (commented_opf, 0, 0, set()),
        )
        with tempfile.TemporaryDirectory() as td:
            p_decl = Path(td) / "decl.epub"
            opf_decl = (
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
                '<manifest><!-- <item id="i" href="pic.jpg" media-type="image/jpeg"/> -->'
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c1"/></spine>'
                '<guide><!-- <reference type="cover" href="ghost.jpg"/> --></guide></package>'
            )
            build_epub(
                p_decl,
                opf_decl,
                {
                    "c1.xhtml": '<html><body><img src="pic.jpg" alt=""/></body></html>',
                    "pic.jpg": b"\xff\xd8\xff",
                    "ghost.jpg": b"\xff\xd8\xff",
                },
            )
            with zipfile.ZipFile(p_decl) as zf:
                present = frozenset(zf.namelist())
                undecl = epub.collect_undeclared_resources(zf, opf_decl, "", present)
            self.assertEqual(undecl, frozenset({"pic.jpg"}))

    def test_attribute_tag_case_and_uri_edge_cases(self):
        # Issue #248: walk_attrs in strip_missing_file_hrefs, preserved tag
        # case in strip_missing_media_refs, whitespace-stripped external scheme
        # detection in _resolve_href, and exact ".." refusal in _local_archive_path.
        from bindery import epub

        live_anchor = (
            '<p><a title=\'see href="missing.xhtml"\' href="live.xhtml">text</a></p>'
        )
        self.assertEqual(
            epub.strip_missing_file_hrefs(live_anchor, "", frozenset({"live.xhtml"})),
            (live_anchor, 0),
        )
        dead_anchor = (
            '<p><a title=\'see href="missing.xhtml"\' href="dead.xhtml">text</a></p>'
        )
        self.assertEqual(
            epub.strip_missing_file_hrefs(dead_anchor, "", frozenset({"live.xhtml"})),
            ("<p><a title='see href=\"missing.xhtml\"'>text</a></p>", 1),
        )

        upper_media = '<p><VIDEO src="missing.mp4">fallback</VIDEO></p>'
        self.assertEqual(
            epub.strip_missing_media_refs(upper_media, "", frozenset()),
            ("<p><VIDEO>fallback</VIDEO></p>", 1),
        )
        prefixed_img = '<svg><image ns0:href="missing.png"/></svg>'
        self.assertEqual(
            epub.strip_missing_media_refs(prefixed_img, "", frozenset()),
            ("<svg><image/></svg>", 1),
        )

        self.assertIsNone(epub._resolve_href("OEBPS", " https://example.com/a.jpg"))
        self.assertIsNone(epub._local_archive_path("OEBPS", "../.."))
