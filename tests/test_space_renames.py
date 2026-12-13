"""The --encode-url-spaces rename half (v0.44.0): archive entries whose
names carry raw spaces are renamed to their underscore spellings and every
reference to them is rewritten, so epubcheck's PKG-010 advisories clear.
Also the tempered-quote fix in the reference matcher: a double-quoted href
carrying an apostrophe is ordinary and must encode (the Theaetetus hole,
2026-09-16)."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from bindery.epub import (
    RepairFlags,
    repair_epub,
    rewrite_space_renames,
    rewrite_space_renames_css,
    space_rename_map,
)
from bindery.transforms import encode_url_spaces


class TemperedValueMatcherTests(unittest.TestCase):
    def test_apostrophe_in_double_quoted_href_encodes(self):
        # The hole: [^"']* stopped at the apostrophe, so an href whose
        # filename carried one never matched and never encoded.
        s = '<item href="text/part 1 - O\'Brien.xhtml"/>'
        out, n = encode_url_spaces(s)
        self.assertEqual(n, 1)
        self.assertIn("text/part%201%20-%20O'Brien.xhtml", out)

    def test_quote_inside_single_quoted_value(self):
        s = "<item href='a \"b\" c.xhtml'/>"
        out, n = encode_url_spaces(s)
        self.assertEqual(n, 1)
        # Only spaces encode; the embedded quotes stay verbatim.
        self.assertIn('a%20"b"%20c.xhtml', out)

    def test_ordinary_values_unchanged(self):
        s = "<a href=\"plain.htm\">x</a><img src='i.jpg'/>"
        out, n = encode_url_spaces(s)
        self.assertEqual((out, n), (s, 0))


class SpaceRenameMapTests(unittest.TestCase):
    def test_space_names_map_to_underscores(self):
        m = space_rename_map(["OEBPS/text/a b.xhtml", "OEBPS/content.opf", "mimetype"])
        self.assertEqual(m, {"OEBPS/text/a b.xhtml": "OEBPS/text/a_b.xhtml"})

    def test_target_already_existing_refuses(self):
        m = space_rename_map(["a b.xhtml", "a_b.xhtml"])
        self.assertEqual(m, {})

    def test_duplicate_entry_names_refuse(self):
        # Broken archives can carry the same name twice; renaming would
        # fold them, so the map refuses instead.
        m = space_rename_map(["a b.xhtml", "a b.xhtml"])
        self.assertEqual(m, {})

    def test_unambiguous_names_rename_despite_a_sibling_refusal(self):
        m = space_rename_map(["a b.xhtml", "a_b.xhtml", "c d.xhtml"])
        self.assertEqual(m, {"c d.xhtml": "c_d.xhtml"})


class RewriteTests(unittest.TestCase):
    def test_refs_rewrite_relative_with_fragments(self):
        resolved = {"text/a b.xhtml": "text/a_b.xhtml"}
        out, n = rewrite_space_renames(
            '<a href="a b.xhtml#chap">x</a>', "text", "text", resolved
        )
        self.assertEqual(n, 1)
        self.assertIn('href="a_b.xhtml#chap"', out)

    def test_external_and_unrelated_refs_untouched(self):
        resolved = {"text/a b.xhtml": "text/a_b.xhtml"}
        s = '<a href="http://x/a b.xhtml">e</a><img src="a_b.xhtml"/>'
        out, n = rewrite_space_renames(s, "text", "text", resolved)
        self.assertEqual((out, n), (s, 0))

    def test_parent_dir_rename_preserves_the_relative_shape(self):
        # The document itself moved (its directory renamed): the lookup
        # resolves against the old layout, the replacement is spelled
        # against the new one.
        resolved = {"OEBPS text/i 1.png": "OEBPS_text/i_1.png"}
        out, n = rewrite_space_renames(
            '<img src="../OEBPS text/i 1.png"/>', "text", "text", resolved
        )
        self.assertEqual(n, 1)
        self.assertIn('src="../OEBPS_text/i_1.png"', out)

    def test_css_quoted_and_bare_urls(self):
        resolved = {"i 1.png": "i_1.png"}
        out, n = rewrite_space_renames_css(
            'a { background: url("i 1.png") }\nb { background: url(i%201.png) }',
            ".",
            ".",
            resolved,
        )
        self.assertEqual(n, 2)
        self.assertIn('url("i_1.png")', out)
        self.assertIn("url(i_1.png)", out)


class _TempEpub(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bindery_rename_")
        self.addCleanup(self.tmp.cleanup)

    def _path(self, name):
        return Path(self.tmp.name) / name

    def _build(self, name, entries):
        path = self._path(name)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
            for entry, data in entries.items():
                z.writestr(entry, data)
        return path

    def _spaces_book(self):
        doc = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            "<title>p</title></head><body><p>word word word word</p></body></html>"
        )
        return self._build(
            "spaces.epub",
            {
                "META-INF/container.xml": (
                    '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>'
                ),
                "OEBPS/content.opf": (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'unique-identifier="id">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    "<dc:title>t</dc:title><dc:language>en</dc:language>"
                    '<dc:identifier id="id">u</dc:identifier></metadata>'
                    '<manifest><item id="c1" href="text/part 1.xhtml" '
                    'media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="c1"/></spine></package>'
                ),
                "OEBPS/text/part 1.xhtml": doc,
                "OEBPS/style/s 1.css": "p { background: url('../text/part 1.xhtml') }",
            },
        )


class RenameEndToEndTests(_TempEpub):
    def test_entries_renamed_and_every_reference_rewritten(self):
        src = self._spaces_book()
        dst = self._path("out.epub")
        report = repair_epub(src, dst, RepairFlags(url_spaces=True))
        self.assertEqual(report.fixes.get("entries_renamed"), 2)
        with zipfile.ZipFile(dst) as z:
            names = z.namelist()
            self.assertNotIn("OEBPS/text/part 1.xhtml", names)
            self.assertIn("OEBPS/text/part_1.xhtml", names)
            self.assertNotIn("OEBPS/style/s 1.css", names)
            self.assertIn("OEBPS/style/s_1.css", names)
            opf = z.read("OEBPS/content.opf").decode()
            self.assertIn('href="text/part_1.xhtml"', opf)
            self.assertNotIn("part 1.xhtml", opf)
            css = z.read("OEBPS/style/s_1.css").decode()
            self.assertIn("url('../text/part_1.xhtml')", css)

    def test_collision_refuses_only_the_ambiguous_entry(self):
        doc = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>p</title>'
            "</head><body><p>word word word word</p></body></html>"
        )
        src = self._build(
            "collision.epub",
            {
                "META-INF/container.xml": (
                    '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>'
                ),
                "OEBPS/content.opf": (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'unique-identifier="id">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    "<dc:title>t</dc:title><dc:language>en</dc:language>"
                    '<dc:identifier id="id">u</dc:identifier></metadata>'
                    "<manifest>"
                    '<item id="a" href="a b.xhtml" media-type="application/xhtml+xml"/>'
                    '<item id="b" href="a_b.xhtml" media-type="application/xhtml+xml"/>'
                    '<item id="c" href="c d.xhtml" media-type="application/xhtml+xml"/>'
                    "</manifest>"
                    '<spine><itemref idref="a"/><itemref idref="b"/>'
                    '<itemref idref="c"/></spine></package>'
                ),
                "OEBPS/a b.xhtml": doc,
                "OEBPS/a_b.xhtml": doc,
                "OEBPS/c d.xhtml": doc,
            },
        )
        dst = self._path("out.epub")
        report = repair_epub(src, dst, RepairFlags(url_spaces=True))
        # "a b.xhtml" collides with the existing "a_b.xhtml" and stays;
        # "c d.xhtml" renames.
        self.assertEqual(report.fixes.get("entries_renamed"), 1)
        with zipfile.ZipFile(dst) as z:
            names = z.namelist()
            self.assertIn("OEBPS/a b.xhtml", names)
            self.assertIn("OEBPS/a_b.xhtml", names)
            self.assertIn("OEBPS/c_d.xhtml", names)
            opf = z.read("OEBPS/content.opf").decode()
            # The refused entry keeps its raw name; its reference still
            # takes the reference half's percent-encode (which epubcheck
            # decodes back to the raw name).
            self.assertIn('href="a%20b.xhtml"', opf)
            self.assertIn('href="c_d.xhtml"', opf)

    def test_renamed_rootfiles_update_the_existing_container(self):
        for opf, pdf in (
            ("OEBPS/the book.opf", "PDF/book.pdf"),
            ("OEBPS/the_book.opf", "PDF/the book.pdf"),
            ("OEBPS/the book.opf", "PDF/the book.pdf"),
        ):
            for fix_container in (False, True):
                with self.subTest(opf=opf, pdf=pdf, fix_container=fix_container):
                    self._check_renamed_rootfiles(opf, pdf, fix_container)

    def _check_renamed_rootfiles(self, opf, pdf, fix_container):
        doc = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>p</title>'
            "</head><body><p>word word word word</p></body></html>"
        )
        container = (
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<!-- <rootfile full-path="PDF/the book.pdf"/> -->'
            "<rootfiles>"
            f"<rootfile full-path='{pdf}' media-type='application/pdf'/>"
            f'<rootfile full-path="{opf}" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>'
        )
        src = self._build(
            "opfspaces.epub",
            {
                "META-INF/container.xml": container,
                opf: (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'unique-identifier="id">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    "<dc:title>t</dc:title><dc:language>en</dc:language>"
                    '<dc:identifier id="id">u</dc:identifier></metadata>'
                    "<manifest>"
                    '<item id="a" href="p.xhtml" media-type="application/xhtml+xml"/>'
                    '</manifest><spine><itemref idref="a"/></spine></package>'
                ),
                "OEBPS/p.xhtml": doc,
                pdf: "%PDF-1.4\n",
            },
        )
        dst = self._path("out.epub")
        report = repair_epub(
            src, dst, RepairFlags(url_spaces=True, fix_container=fix_container)
        )
        self.assertEqual(
            report.fixes.get("entries_renamed"), int(" " in opf) + int(" " in pdf)
        )
        self.assertEqual(report.fixes.get("container_generated", 0), int(fix_container))
        renamed_opf = opf.replace(" ", "_")
        renamed_pdf = pdf.replace(" ", "_")
        with zipfile.ZipFile(dst) as z:
            self.assertIn(renamed_opf, z.namelist())
            self.assertEqual(z.read(renamed_pdf), b"%PDF-1.4\n")
            self.assertEqual(
                z.read("META-INF/container.xml").decode(),
                container.replace(
                    f"full-path='{pdf}'", f"full-path='{renamed_pdf}'"
                ).replace(f'full-path="{opf}"', f'full-path="{renamed_opf}"'),
            )


class TestRenameWithSidecarsAndGuides(_TempEpub):
    def test_non_html_xml_sidecar_does_not_veto_a_space_rename(self):
        src = self._build(
            "input.epub",
            {
                "book page.xhtml": "<html><body>Page.</body></html>",
                "META-INF/vendor.xml": b"<vendor>caf\xe9</vendor>",
                "vendor.xml": b"<vendor>caf\xe9</vendor>",
            },
        )
        out = self._path("out.epub")
        repair_epub(src, out, RepairFlags(url_spaces=True))
        with zipfile.ZipFile(out) as archive:
            self.assertIn("book_page.xhtml", archive.namelist())
            for sidecar in ("META-INF/vendor.xml", "vendor.xml"):
                self.assertEqual(archive.read(sidecar), b"<vendor>caf\xe9</vendor>")

    def test_guide_fragment_is_checked_in_the_renamed_package_directory(self):
        src = self._build(
            "input.epub",
            {
                "My Book/content.opf": (
                    '<package><manifest><item id="a" href="chapter.xhtml" '
                    'media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="a"/></spine><guide>'
                    '<reference type="text" href="chapter.xhtml#missing"/></guide></package>'
                ),
                "My Book/chapter.xhtml": "<html><body><p>Text.</p></body></html>",
            },
        )
        out = self._path("out.epub")
        report = repair_epub(src, out, RepairFlags(url_spaces=True, strip_anchors=True))
        self.assertEqual(report.fixes.get("guide_fragments_stripped"), 1)
        with zipfile.ZipFile(out) as archive:
            self.assertIn(b'href="chapter.xhtml"', archive.read("My_Book/content.opf"))

    def test_a_stylesheet_is_counted_once_for_combined_repairs_and_for_renames(self):
        for css, asset, flags in (
            (
                'p { background: url("pic here.png"); }',
                "pic here.png",
                RepairFlags(url_spaces=True),
            ),
            (
                "@font-face { src: url(gone.woff); } p { background: url(pic[1].png); }",
                "pic[1].png",
                RepairFlags(strip_dead_font_faces=True, encode_ref_brackets=True),
            ),
        ):
            with self.subTest(asset=asset):
                src = self._build("input.epub", {"main.css": css, asset: b"image"})
                report = repair_epub(src, self._path("out.epub"), flags)
                self.assertEqual(
                    report.files_changed, 1 + report.fixes.get("entries_renamed", 0)
                )


class TestInlineCssRenames(_TempEpub):
    def test_css_rewrites_from_both_rename_entry_points(self):
        for asset, renamed, wrapper, flags in (
            ("my bg.png", "my_bg.png", ("", ""), RepairFlags(url_spaces=True)),
            (
                "pic.unknown",
                "pic.png",
                ("/*<![CDATA[*/", "/*]]>*/"),
                RepairFlags(fix_media_types=True),
            ),
        ):
            with self.subTest(asset=asset):
                css_comment = f'/* example url("{asset}") */'
                doc = (
                    "<html><head><title>Book</title><!-- <style>p{}</style> -->"
                    f'<style>{wrapper[0]}{css_comment} p{{background:url("{asset}")}}{wrapper[1]}</style>'
                    f"</head><body><p style=\"background:url('{asset}')\">Prose</p></body></html>"
                )
                media_type = (
                    "application/octet-stream" if flags.fix_media_types else "image/png"
                )
                opf = (
                    '<package version="3.0"><manifest>'
                    '<item id="ch" href="p.xhtml" media-type="application/xhtml+xml"/>'
                    f'<item id="img" href="{asset}" media-type="{media_type}"/>'
                    '</manifest><spine><itemref idref="ch"/></spine></package>'
                )
                src = self._build(
                    "css.epub",
                    {
                        "OEBPS/content.opf": opf,
                        "OEBPS/p.xhtml": doc,
                        f"OEBPS/{asset}": b"\x89PNG\r\n\x1a\n",
                    },
                )
                out = self._path("fixed.epub")
                repair_epub(src, out, flags)
                with zipfile.ZipFile(out) as book:
                    self.assertIn(f"OEBPS/{renamed}", book.namelist())
                    repaired = book.read("OEBPS/p.xhtml").decode()
                self.assertIn(
                    f'<style>{wrapper[0]}{css_comment} p{{background:url("{renamed}")}}{wrapper[1]}</style>',
                    repaired,
                )
                self.assertIn(
                    f"""style="background:url('{renamed}')" """.rstrip(), repaired
                )
                self.assertIn("<!-- <style>p{}</style> -->", repaired)


if __name__ == "__main__":
    unittest.main()
