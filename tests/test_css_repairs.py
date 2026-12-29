"""Tests for CSS syntax EOF/charset repair (#293), legacy EPUB 2 CSS
normalization (#294), and missing CSS image / inline font-face repairs (#295)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from bindery import _css_repairs, epub
from bindery.epub import RepairFlags, repair_epub

CONTAINER = (
    '<?xml version="1.0"?><container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)

DOC2 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
    '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
    '<html xmlns="http://www.w3.org/1999/xhtml">'
    '<head><title>Ch1</title><link rel="stylesheet" type="text/css" href="style.css"/>'
    "</head><body><p>Hello world.</p></body></html>"
)

NCX2 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
    '<head><meta name="dtb:uid" content="urn:uuid:11111111-1111-4111-8111-111111111111"/></head>'
    "<docTitle><text>T</text></docTitle><navMap>"
    '<navPoint id="np1" playOrder="1"><navLabel><text>Ch1</text></navLabel>'
    '<content src="c1.xhtml"/></navPoint></navMap></ncx>'
)

OPF2 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    "<dc:title>T</dc:title><dc:language>en</dc:language>"
    '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
    "</metadata><manifest>"
    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
    '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
    '<item id="css" href="style.css" media-type="text/css"/>'
    '</manifest><spine toc="ncx"><itemref idref="c1"/></spine></package>'
)

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _write_epub(path: Path, files: dict[str, str | bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", CONTAINER)
        for name, data in files.items():
            z.writestr(name, data)
    return path


def _epubcheck_usable() -> bool:
    if not shutil.which("epubcheck"):
        return False
    try:
        res = subprocess.run(
            ["epubcheck", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


def _epubcheck_codes(path: Path) -> tuple[int, int, set[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "report.json"
        subprocess.run(
            ["epubcheck", str(path), "--json", str(out)],
            capture_output=True,
            text=True,
            check=False,
        )
        data = json.loads(out.read_text(encoding="utf-8"))
    checker = data["checker"]
    codes = {
        m["ID"]
        for m in data.get("messages", [])
        if m.get("severity") in ("FATAL", "ERROR")
    }
    return checker["nFatal"], checker["nError"], codes


class FixCssSyntaxTests(unittest.TestCase):
    """Issue #293: EOF unterminated blocks and malformed initial UTF-8 @charset."""

    def test_closes_nested_at_rule_and_normalizes_initial_charset(self) -> None:
        css = "  @CHARSET 'UTF-8'\n@media screen {\n  p { color: red;\n"
        out, counts = _css_repairs.fix_css_syntax(css)
        self.assertEqual(counts["css_charset_normalized"], 1)
        self.assertEqual(counts["css_unterminated_blocks_closed"], 2)
        self.assertTrue(out.startswith('@charset "utf-8";\n'))
        self.assertTrue(out.rstrip().endswith("}}"))
        # Idempotent
        self.assertEqual(_css_repairs.fix_css_syntax(out), (out, {}))

    def test_ignores_braces_in_strings_and_comments_and_refuses_unsafe_shapes(
        self,
    ) -> None:
        valid = '/* { */ p { content: "a{b"; }\n'
        self.assertEqual(_css_repairs.fix_css_syntax(valid), (valid, {}))
        for bad in (
            'p { content: "unterminated',
            "p { /* unterminated comment",
            "p { color: ",
            "p { color: red; }}",
            '@charset "iso-8859-1";\np { color: red; }\n',
        ):
            self.assertEqual(_css_repairs.fix_css_syntax(bad), (bad, {}), bad)

    def test_inline_style_blocks_repaired_without_charset_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            doc = DOC2.replace(
                "</head>",
                "<style>/*<![CDATA[*/p { color: red;/*]]>*/</style></head>",
            )
            src = _write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": OPF2,
                    "OEBPS/c1.xhtml": doc,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/style.css": "body { margin: 0; }\n",
                },
            )
            dst = Path(tmp) / "out.epub"
            rep = repair_epub(src, dst, RepairFlags(fix_css_syntax=True))
            self.assertEqual(rep.fixes.get("css_unterminated_blocks_closed"), 1)
            with zipfile.ZipFile(dst) as z:
                c1 = z.read("OEBPS/c1.xhtml").decode("utf-8")
            self.assertIn("/*<![CDATA[*/p { color: red;\n}/*]]>*/", c1)


class FixLegacyCssTests(unittest.TestCase):
    """Issue #294: equivalent legacy EPUB 2 CSS normalization."""

    def test_normalizes_pseudo_elements_colors_currentcolor_ns_and_font_face(
        self,
    ) -> None:
        css = (
            '@namespace unused url("http://example.com/u");\n'
            '@namespace svg url("http://www.w3.org/2000/svg");\n'
            '@font-face { font-family: "F"; src: url("f.otf"); font-display: swap; }\n'
            "svg|rect { fill: red; }\n"
            "p::first-line { color: grey; border: 1px solid currentColor; }\n"
            'a::after { content: "grey ::before"; }\n'
        )
        out, n = _css_repairs.fix_legacy_epub2_css(css)
        self.assertGreaterEqual(n, 5)
        self.assertNotIn("@namespace unused", out)
        self.assertIn("@namespace svg", out)
        self.assertNotIn("font-display", out)
        self.assertIn("p:first-line", out)
        self.assertIn("color: #808080", out)
        self.assertIn("border: 1px solid;", out)
        self.assertIn('a:after { content: "grey ::before"; }', out)
        # Idempotent
        self.assertEqual(_css_repairs.fix_legacy_epub2_css(out), (out, 0))
        # Inline style attribute normalization on EPUB 2
        inline_doc = DOC2.replace(
            "<p>Hello world.</p>",
            '<p style="color: grey; border: 1px solid currentColor;">Hello world.</p>',
        )
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "in2.epub",
                {
                    "OEBPS/content.opf": OPF2,
                    "OEBPS/c1.xhtml": inline_doc,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/style.css": "body { margin: 0; }\n",
                },
            )
            dst = Path(tmp) / "out2.epub"
            rep = repair_epub(src, dst, RepairFlags(fix_legacy_css=True))
            self.assertGreaterEqual(rep.fixes.get("legacy_css_normalized", 0), 2)
            with zipfile.ZipFile(dst) as z:
                c1 = z.read("OEBPS/c1.xhtml").decode("utf-8")
            self.assertIn("color: #808080", c1)
            self.assertIn("border: 1px solid;", c1)

    def test_inert_on_epub3_and_preserves_rtl_and_vendor_extensions(self) -> None:
        css = "p { direction: rtl; -webkit-hyphens: auto; color: #123456; }\n"
        self.assertEqual(_css_repairs.fix_legacy_epub2_css(css), (css, 0))
        with tempfile.TemporaryDirectory() as tmp:
            opf3 = OPF2.replace('version="2.0"', 'version="3.0"')
            src = _write_epub(
                Path(tmp) / "in3.epub",
                {
                    "OEBPS/content.opf": opf3,
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/style.css": "p::first-line { color: grey; }\n",
                },
            )
            dst = Path(tmp) / "out3.epub"
            rep = repair_epub(src, dst, RepairFlags(fix_legacy_css=True))
            self.assertEqual(rep.fixes.get("legacy_css_normalized", 0), 0)


class CssValuesKeepTheirMeaning(unittest.TestCase):
    """Issue #372."""

    def test_color_words_inside_url_are_not_colors(self) -> None:
        fix = _css_repairs.fix_legacy_epub2_css
        for value in (
            "url(pink.png)",
            "url(images/gold.jpg) no-repeat",
            "URL( a\\)pink.png )",
            'url("gold.png")',
            "url('it)s pink.png')",
        ):
            css = f"p {{ background: {value}; }}"
            with self.subTest(css=css):
                self.assertEqual(fix(css), (css, 0))
        self.assertEqual(
            fix("p { background: url(pink.png) pink; }"),
            ("p { background: url(pink.png) #ffc0cb; }", 1),
        )

    def test_currentcolor_removal_never_leaves_a_bare_important(self) -> None:
        fix = _css_repairs.fix_legacy_epub2_css
        for value in ("currentColor !important", "currentColor ! /* x */ important"):
            css = f"p {{ border: {value}; }}"
            with self.subTest(css=css):
                self.assertEqual(fix(css), (css, 0))
        out, n = fix("p { border: 1px solid currentColor !important; }")
        self.assertEqual((out, n), ("p { border: 1px solid !important; }", 1))

    def test_protocol_relative_images_are_remote(self) -> None:
        css = 'p { background-image: url("//example.com/a.png"); }'
        for images in ({}, {"a.png": "OEBPS/img/a.png"}):
            self.assertEqual(
                _css_repairs.fix_missing_css_images(
                    css, "OEBPS", frozenset(), images, epub._resolve_href
                ),
                (css, {}),
            )

    def test_inline_css_repairs_skip_scripts_cdata_and_comments(self) -> None:
        # Issue #371: a `<style>` in a JavaScript string is not a stylesheet.
        def transform(css: str) -> tuple[str, dict[str, int]]:
            return css + "/*x*/", {"n": 1}

        block = "<style>p { color: red;</style>"
        for inert in (
            f'<script>//<![CDATA[\nvar s = "{block}";\n//]]></script>',
            f'<script>var s = "{block}";</script>',
            f"<p><![CDATA[{block}]]></p>",
            f"<!-- {block} -->",
            "<style><!-- p {} --></style>",
        ):
            with self.subTest(inert=inert):
                self.assertEqual(
                    epub._rewrite_inline_style_blocks(inert, transform), (inert, {})
                )
                out, n = epub._rewrite_inline_style_blocks(inert + block, transform)
                self.assertEqual(n, {"n": 1})
                self.assertTrue(out.startswith(inert))
        script = """<script>var s = '<p style="color: pink">';</script>"""
        self.assertEqual(
            epub._rewrite_inline_style_attrs(script, transform), (script, {})
        )
        wrapped = "<style>/*<![CDATA[*/ p {} /*]]>*/</style>"
        self.assertEqual(
            epub._rewrite_inline_style_blocks(wrapped, transform)[1], {"n": 1}
        )


class FixCssImagesTests(unittest.TestCase):
    """Issue #295: missing CSS image recovery/neutralization and inline dead @font-face."""

    def test_recovers_unique_image_and_preserves_multilayer_and_fallbacks(self) -> None:
        css = (
            'body { background-image: url("live.png"), url("missing.png"); '
            "background-position: top, bottom; }\n"
            'div { background: #fff url("moved.png") no-repeat center; }\n'
            'ul { list-style: disc url("gone.png") inside; }\n'
            'span { cursor: url("missing.cur"), auto; mask-image: url("m.png"); '
            'background-image: url("https://example.com/a.png"); }\n'
        )
        present = frozenset({"OEBPS/live.png", "OEBPS/img/moved.png"})
        unique = _css_repairs.collect_unique_archive_images(sorted(present))
        out, counts = _css_repairs.fix_missing_css_images(
            css, "OEBPS", present, unique, epub._resolve_href
        )
        self.assertEqual(counts.get("css_image_refs_recovered"), 1)
        self.assertEqual(counts.get("css_missing_images_fixed"), 2)
        self.assertIn('background-image: url("live.png"), none;', out)
        self.assertIn('background: #fff url("img/moved.png") no-repeat center;', out)
        self.assertIn("list-style: disc none inside;", out)
        # Untouched properties and remote URLs
        self.assertIn('cursor: url("missing.cur"), auto;', out)
        self.assertIn('mask-image: url("m.png");', out)
        self.assertIn('url("https://example.com/a.png")', out)
        # Idempotent
        self.assertEqual(
            _css_repairs.fix_missing_css_images(
                out, "OEBPS", present, unique, epub._resolve_href
            ),
            (out, {}),
        )

    def test_inline_style_attr_and_inline_dead_font_face(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            doc = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title>'
                '<style>@font-face { font-family: "Dead"; src: url("missing.ttf"); }'
                'p { background-image: url("gone.png"); }</style></head>'
                "<body><div style=\"background: #eee url('absent.png') no-repeat\">Hi</div>"
                "</body></html>"
            )
            src = _write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": OPF2,
                    "OEBPS/c1.xhtml": doc,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/style.css": "body { margin: 0; }\n",
                },
            )
            dst = Path(tmp) / "out.epub"
            rep = repair_epub(src, dst, RepairFlags(fix_css_images=True))
            self.assertEqual(rep.fixes.get("inline_dead_font_faces_stripped"), 1)
            self.assertEqual(rep.fixes.get("css_missing_images_fixed"), 2)
            with zipfile.ZipFile(dst) as z:
                c1 = z.read("OEBPS/c1.xhtml").decode("utf-8")
            self.assertNotIn("@font-face", c1)
            self.assertIn("background-image: none;", c1)
            self.assertIn('style="background: #eee none no-repeat"', c1)


@unittest.skipUnless(_epubcheck_usable(), "epubcheck not usable")
class Batch3EpubcheckIntegrationTests(unittest.TestCase):
    """Real EPUBCheck verification by rule ID for #293 and #295."""

    def test_epubcheck_clears_css008_and_rsc007_css_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_syn = _write_epub(
                Path(tmp) / "syn.epub",
                {
                    "OEBPS/content.opf": OPF2,
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/style.css": "  @charset 'utf-8';\np { color: red;\n",
                },
            )
            dst_syn = Path(tmp) / "syn_out.epub"
            _, _, bcodes = _epubcheck_codes(src_syn)
            self.assertIn("CSS-008", bcodes)
            repair_epub(src_syn, dst_syn, RepairFlags(fix_css_syntax=True))
            self.assertEqual(_epubcheck_codes(dst_syn), (0, 0, set()))

            src_img = _write_epub(
                Path(tmp) / "img.epub",
                {
                    "OEBPS/content.opf": OPF2,
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/style.css": (
                        'body { background: #fff url("missing.png") no-repeat; '
                        'list-style-image: url("gone.png"); }\n'
                    ),
                },
            )
            dst_img = Path(tmp) / "img_out.epub"
            _, _, icodes = _epubcheck_codes(src_img)
            self.assertIn("RSC-007", icodes)
            repair_epub(src_img, dst_img, RepairFlags(fix_css_images=True))
            self.assertEqual(_epubcheck_codes(dst_img), (0, 0, set()))


if __name__ == "__main__":
    unittest.main()
