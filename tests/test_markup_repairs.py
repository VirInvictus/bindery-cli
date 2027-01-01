"""Tests for SVG/FXL viewport casing (#296), XHTML lang/dir (#300),
malformed nested lists (#301), and narrowly invalid legacy attrs (#302)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from bindery import _markup_repairs
from bindery.epub import RepairFlags, _fxl_layout_flags, repair_epub

CONTAINER = (
    '<?xml version="1.0"?><container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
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
    '</manifest><spine toc="ncx"><itemref idref="c1"/></spine></package>'
)

OPF3 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    "<dc:title>T</dc:title><dc:language>en</dc:language>"
    '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
    '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
    "</metadata><manifest>"
    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
    '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
    '</manifest><spine><itemref idref="c1"/></spine></package>'
)

OPF3_FXL = OPF3.replace(
    '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>',
    '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
    '<meta property="rendition:layout">pre-paginated</meta>',
)

NAV3 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
    "<head><title>Nav</title></head><body>"
    '<nav epub:type="toc"><ol><li><a href="c1.xhtml">Ch1</a></li></ol></nav>'
    "</body></html>"
)


def _doc2(
    body: str, head_extra: str = "", html_attrs: str = "", body_attrs: str = ""
) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
        f'<html xmlns="http://www.w3.org/1999/xhtml"{html_attrs}>'
        f"<head><title>Ch1</title>{head_extra}</head>"
        f"<body{body_attrs}>{body}</body></html>"
    )


def _doc3(
    body: str, head_extra: str = "", html_attrs: str = "", body_attrs: str = ""
) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<html xmlns="http://www.w3.org/1999/xhtml"{html_attrs}>'
        f"<head><title>Ch1</title>{head_extra}</head>"
        f"<body{body_attrs}>{body}</body></html>"
    )


def _write_epub(path: Path, files: dict[str, str | bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", CONTAINER)
        for name, content in files.items():
            z.writestr(name, content)
    return path


def _epubcheck_usable() -> bool:
    exe = shutil.which("epubcheck")
    if not exe:
        return False
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError:
        return False
    return proc.returncode == 0


def _epubcheck_codes(epub_path: Path) -> list[tuple[str, str]]:
    with tempfile.TemporaryDirectory() as tmp:
        out_json = Path(tmp) / "out.json"
        subprocess.run(
            ["epubcheck", str(epub_path), "--json", str(out_json)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        data = json.loads(out_json.read_text(encoding="utf-8"))
        return [
            (m["ID"], m["severity"])
            for m in data.get("messages", [])
            if m.get("severity") in ("FATAL", "ERROR")
        ]


class FixSvgCasingTests(unittest.TestCase):
    """Issue #296: SVG camelCase restoration and FXL viewport meta casing."""

    def test_inline_and_standalone_svg_casing_restored(self) -> None:
        doc = _doc2(
            '<svg xmlns="http://www.w3.org/2000/svg" viewbox="0 0 100 100" '
            'preserveaspectratio="xMidYMid meet">'
            '<defs><lineargradient id="g1" gradientunits="userSpaceOnUse">'
            '<stop offset="0%"/></lineargradient></defs>'
            '<rect width="10" height="10"/></svg>'
        )
        out, counts = _markup_repairs.fix_svg_casing(doc)
        self.assertEqual(counts.get("svg_names_restored"), 4)
        self.assertIn('viewBox="0 0 100 100"', out)
        self.assertIn('preserveAspectRatio="xMidYMid meet"', out)
        self.assertIn('<linearGradient id="g1" gradientUnits="userSpaceOnUse">', out)
        self.assertIn("</linearGradient>", out)
        # Idempotent
        self.assertEqual(_markup_repairs.fix_svg_casing(out), (out, {}))

        # Standalone SVG with prefix
        standalone = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<svg:svg xmlns:svg="http://www.w3.org/2000/svg" viewbox="0 0 10 10">'
            '<svg:clippath id="c"><svg:rect width="5" height="5"/></svg:clippath>'
            "</svg:svg>"
        )
        out_s, counts_s = _markup_repairs.fix_svg_casing(standalone, is_svg_doc=True)
        self.assertEqual(counts_s.get("svg_names_restored"), 2)
        self.assertIn('viewBox="0 0 10 10"', out_s)
        self.assertIn('<svg:clipPath id="c">', out_s)
        self.assertIn("</svg:clipPath>", out_s)

    def test_refuses_collisions_non_svg_css_selectors_and_scripts(self) -> None:
        # Canonical duplicate collision
        collision = _doc2(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10" '
            'viewbox="0 0 20 20"/>'
        )
        self.assertEqual(_markup_repairs.fix_svg_casing(collision), (collision, {}))

        # Non-SVG lookalike
        lookalike = _doc2('<div viewbox="0 0 10 10"><p>hi</p></div>')
        self.assertEqual(_markup_repairs.fix_svg_casing(lookalike), (lookalike, {}))

        # CSS selector targeting mis-cased name
        styled = _doc2('<svg xmlns="http://www.w3.org/2000/svg" viewbox="0 0 10 10"/>')
        self.assertEqual(
            _markup_repairs.fix_svg_casing(
                styled, css_sheets=("svg[viewbox] { width: 10px; }",)
            ),
            (styled, {}),
        )

        # Scripted SVG
        scripted = _doc2(
            '<script type="text/javascript">void 0;</script>'
            '<svg xmlns="http://www.w3.org/2000/svg" viewbox="0 0 10 10"/>'
        )
        self.assertEqual(_markup_repairs.fix_svg_casing(scripted), (scripted, {}))

    def test_package_layout_is_read_from_the_property_attribute(self) -> None:
        for meta, fixed in (
            ('<meta property="rendition:layout">pre-paginated</meta>', True),
            (
                "<opf:meta id='a>b' property = 'rendition:layout'> pre-paginated </opf:meta>",
                True,
            ),
            ('<meta data-property="rendition:layout">pre-paginated</meta>', False),
            (
                "<meta title=\"x property='rendition:layout'\">pre-paginated</meta>",
                False,
            ),
            ('<meta property="rendition:layout">reflowable</meta>', False),
            ('<!-- <meta property="rendition:layout">pre-paginated</meta> -->', False),
        ):
            with self.subTest(meta=meta):
                opf = OPF3.replace("</metadata>", f"{meta}</metadata>")
                self.assertIs(_fxl_layout_flags(opf, "OEBPS")[0], fixed)

    def test_fxl_viewport_meta_casing_and_refusals(self) -> None:
        fxl_doc = _doc3(
            "<p>Page 1</p>",
            head_extra='<meta name="VIEWPORT" content="width=600, height=800"/>',
        )
        # Inert when not FXL
        self.assertEqual(
            _markup_repairs.fix_svg_casing(fxl_doc, is_fxl=False), (fxl_doc, {})
        )
        # Normalized on FXL
        out, counts = _markup_repairs.fix_svg_casing(fxl_doc, is_fxl=True)
        self.assertEqual(counts.get("viewport_meta_cased"), 1)
        self.assertIn('<meta name="viewport" content="width=600, height=800"/>', out)
        # Ambiguous multiple viewport records refused
        multi = _doc3(
            "<p>Page 1</p>",
            head_extra=(
                '<meta name="VIEWPORT" content="width=600, height=800"/>'
                '<meta name="viewport" content="width=500, height=700"/>'
            ),
        )
        self.assertEqual(
            _markup_repairs.fix_svg_casing(multi, is_fxl=True), (multi, {})
        )
        # Missing dimensions refused (never synthesize)
        no_dims = _doc3(
            "<p>Page 1</p>",
            head_extra='<meta name="VIEWPORT" content="initial-scale=1"/>',
        )
        self.assertEqual(
            _markup_repairs.fix_svg_casing(no_dims, is_fxl=True), (no_dims, {})
        )


class FixLangDirTests(unittest.TestCase):
    """Issue #300: XHTML/SVG language-attribute and dir-value repairs."""

    def test_epub2_empty_lang_promotion_dir_and_resets(self) -> None:
        doc = _doc2(
            '<p dir="RTL">Hello</p>'
            '<div xml:lang="fr"><span xml:lang="">reset</span></div>'
            '<svg xmlns="http://www.w3.org/2000/svg" xml:lang=""><rect width="1" height="1"/></svg>',
            html_attrs=' xml:lang="" lang="en"',
        )
        out, counts = _markup_repairs.fix_lang_dir(doc, pkg_major=2)
        self.assertEqual(counts.get("dir_values_lowercased"), 1)
        self.assertEqual(counts.get("lang_attrs_synced"), 1)
        self.assertEqual(counts.get("empty_lang_removed"), 1)
        self.assertIn('xml:lang="en"', out)
        self.assertNotIn(' lang="en"', out)
        self.assertIn('<p dir="rtl">Hello</p>', out)
        # Intentional reset inside foreign ancestor preserved
        self.assertIn('<span xml:lang="">reset</span>', out)
        # Empty xml:lang on SVG without explicit ancestor lang removed
        self.assertNotIn('<svg xmlns="http://www.w3.org/2000/svg" xml:lang="">', out)
        # Idempotent
        self.assertEqual(_markup_repairs.fix_lang_dir(out, pkg_major=2), (out, {}))

    def test_epub3_paired_sync_auto_dir_and_conflict_refusal(self) -> None:
        doc = _doc3(
            '<p dir="AUTO">Hi</p><span lang="en" xml:lang="fr">conflict</span>',
            html_attrs=' lang="en" xml:lang=""',
        )
        out, counts = _markup_repairs.fix_lang_dir(doc, pkg_major=3)
        self.assertEqual(counts.get("lang_attrs_synced"), 1)
        self.assertEqual(counts.get("dir_values_lowercased"), 1)
        self.assertIn('lang="en" xml:lang="en"', out)
        self.assertIn('<p dir="auto">Hi</p>', out)
        # Conflicting populated pair refused
        self.assertIn('<span lang="en" xml:lang="fr">conflict</span>', out)
        # Idempotent
        self.assertEqual(_markup_repairs.fix_lang_dir(out, pkg_major=3), (out, {}))

    def test_refuses_css_attr_hazards(self) -> None:
        doc = _doc2('<p dir="RTL">Hi</p>')
        out, counts = _markup_repairs.fix_lang_dir(
            doc, pkg_major=2, hazards=lambda: frozenset({"attr:dir"})
        )
        self.assertEqual((out, counts), (doc, {}))


class FixNestedListsTests(unittest.TestCase):
    """Issue #301: malformed nested ol/ul attachment."""

    def test_attaches_consecutive_and_deep_nested_sublists_preserving_attrs(
        self,
    ) -> None:
        doc = _doc2(
            '<ol start="5">'
            '<li id="i1" value="5">One</li>'
            "<!-- note -->"
            '<ul><li id="s1">Sub A</li><ul><li>Deep</li></ul></ul>'
            "<ol><li>Sub B</li></ol>"
            "</ol>"
        )
        out, n = _markup_repairs.fix_nested_lists(doc)
        self.assertEqual(n, 3)
        self.assertIn(
            '<ol start="5"><li id="i1" value="5">One<!-- note -->'
            '<ul><li id="s1">Sub A<ul><li>Deep</li></ul></li></ul>'
            "<ol><li>Sub B</li></ol></li></ol>",
            out,
        )
        # Idempotent
        self.assertEqual(_markup_repairs.fix_nested_lists(out), (out, 0))

    def test_refuses_orphan_self_closing_and_css_hazards(self) -> None:
        orphan = _doc2("<ul><ul><li>Orphan</li></ul></ul>")
        self.assertEqual(_markup_repairs.fix_nested_lists(orphan), (orphan, 0))

        self_closed = _doc2("<ul><li/><ul><li>Sub</li></ul></ul>")
        self.assertEqual(
            _markup_repairs.fix_nested_lists(self_closed), (self_closed, 0)
        )

        normal = _doc2("<ul><li>One</li><ul><li>Sub</li></ul></ul>")
        self.assertEqual(
            _markup_repairs.fix_nested_lists(
                normal, css_sheets=("ul > ul { margin: 0; }",)
            ),
            (normal, 0),
        )
        self.assertEqual(
            _markup_repairs.fix_nested_lists(
                normal,
                css_sheets=("ol { counter-reset: item; }",),
            ),
            (normal, 0),
        )


class FixLegacyAttrsTests(unittest.TestCase):
    """Issue #302: narrowly invalid legacy attributes and safe EPUB 2 <wbr/>."""

    def test_epub2_repairs_and_refusals(self) -> None:
        doc = _doc2(
            '<p xsi:noNamespaceSchemaLocation="x.xsd" is="my-p">'
            "hello <wbr/>world superlong<wbr/>token "
            "<code>a <wbr/>b</code></p>",
            html_attrs=' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"',
            head_extra=(
                '<meta name="Adept.resource" value="urn:uuid:123"/>'
                '<meta name="Adept.resource" content="a" value="b"/>'
            ),
            body_attrs=' link="#00f" vlink="#808" alink="#f00"',
        )
        out, counts = _markup_repairs.fix_legacy_attrs(doc, pkg_major=2)
        self.assertEqual(counts.get("xsi_attrs_removed"), 1)
        self.assertEqual(counts.get("invalid_is_attrs_removed"), 1)
        self.assertEqual(counts.get("adept_meta_attrs_fixed"), 1)
        self.assertEqual(counts.get("epub2_wbr_removed"), 1)
        self.assertEqual(counts.get("legacy_body_link_attrs_removed"), 3)
        self.assertIn('<meta name="Adept.resource" content="urn:uuid:123"/>', out)
        # Conflicting ADEPT values preserved
        self.assertIn('<meta name="Adept.resource" content="a" value="b"/>', out)
        # Word-break-sensitive <wbr/> and <code> <wbr/> preserved
        self.assertIn("superlong<wbr/>token", out)
        self.assertIn("<code>a <wbr/>b</code>", out)
        # Idempotent
        self.assertEqual(_markup_repairs.fix_legacy_attrs(out, pkg_major=2), (out, {}))

    def test_epub3_target_is_and_body_links_guard(self) -> None:
        doc = _doc3(
            '<p is="bad"><span is="my-custom">x</span> '
            '<a id="a1" target="_blank">Anchor</a> '
            '<a href="c1.xhtml" target="_blank">Link</a> '
            "word <wbr/>next</p>",
            body_attrs=' link="#00f"',
        )
        out, counts = _markup_repairs.fix_legacy_attrs(doc, pkg_major=3)
        self.assertEqual(counts.get("legacy_target_attrs_removed"), 1)
        self.assertEqual(counts.get("invalid_is_attrs_removed"), 1)
        # Body link kept because document contains <a href>
        self.assertIsNone(counts.get("legacy_body_link_attrs_removed"))
        self.assertIn('link="#00f"', out)
        # Valid EPUB 3 hyphenated custom element and link target kept
        self.assertIn('<span is="my-custom">x</span>', out)
        self.assertIn('<a href="c1.xhtml" target="_blank">Link</a>', out)
        # EPUB 3 <wbr/> kept
        self.assertIn("<wbr/>", out)

    def test_wbr_styled_by_any_stylesheet_is_kept(self) -> None:
        # Issue #376: only the document's own <style> used to count.
        doc = _doc2("<p>hello <wbr/>world</p>")
        for css, kept in (
            ("wbr { display: none }", True),
            ("@media print { p wbr { display: none } }", True),
            ("/* wbr {} */ p { margin: 0 }", False),
        ):
            with self.subTest(css=css), tempfile.TemporaryDirectory() as tmp:
                src = _write_epub(
                    Path(tmp) / "in.epub",
                    {
                        "OEBPS/content.opf": OPF2,
                        "OEBPS/toc.ncx": NCX2,
                        "OEBPS/c1.xhtml": doc,
                        "OEBPS/s.css": css,
                    },
                )
                dst = Path(tmp) / "out.epub"
                repair_epub(src, dst, RepairFlags(fix_legacy_attrs=True))
                with zipfile.ZipFile(dst) as z:
                    self.assertEqual(
                        "<wbr/>" in z.read("OEBPS/c1.xhtml").decode(), kept
                    )


@unittest.skipUnless(_epubcheck_usable(), "epubcheck not usable")
class Batch4EpubcheckIntegrationTests(unittest.TestCase):
    """Verify Batch 4 flags clear real EPUBCheck 5.4.0 errors."""

    def test_epubcheck_clears_batch4_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. EPUB 2: SVG casing (#296), lang/dir (#300), nested list (#301), legacy attrs (#302)
            doc2 = _doc2(
                '<p dir="RTL" xsi:noNamespaceSchemaLocation="x.xsd" is="bad">Hi <wbr/>there.</p>'
                "<ul><li>One</li><ul><li>Sub</li></ul></ul>"
                '<svg xmlns="http://www.w3.org/2000/svg" viewbox="0 0 100 100">'
                '<defs><lineargradient id="g1"><stop offset="0%"/></lineargradient></defs>'
                '<rect width="10" height="10"/></svg>',
                html_attrs=' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xml:lang="" lang="en"',
                head_extra='<meta name="Adept.resource" value="urn:uuid:123"/>',
                body_attrs=' link="#00f"',
            )
            src2 = _write_epub(
                Path(tmp) / "in2.epub",
                {
                    "OEBPS/content.opf": OPF2,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/c1.xhtml": doc2,
                },
            )
            before2 = _epubcheck_codes(src2)
            self.assertIn(("RSC-005", "ERROR"), before2)

            dst2 = Path(tmp) / "out2.epub"
            rep2 = repair_epub(
                src2,
                dst2,
                RepairFlags(
                    fix_svg_casing=True,
                    fix_lang_dir=True,
                    fix_nested_lists=True,
                    fix_legacy_attrs=True,
                ),
            )
            self.assertGreaterEqual(rep2.fixes.get("svg_names_restored", 0), 2)
            self.assertGreaterEqual(rep2.fixes.get("nested_lists_attached", 0), 1)
            self.assertEqual(_epubcheck_codes(dst2), [])

            # 2. EPUB 3 FXL: viewport meta casing (#296) + lang/xml:lang sync (#300) + non-link target (#302)
            doc3 = _doc3(
                '<p><a id="a1" target="_blank">Anchor</a></p>',
                html_attrs=' lang="en" xml:lang=""',
                head_extra='<meta name="VIEWPORT" content="width=600, height=800"/>',
            )
            src3 = _write_epub(
                Path(tmp) / "in3.epub",
                {
                    "OEBPS/content.opf": OPF3_FXL,
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/c1.xhtml": doc3,
                },
            )
            before3 = _epubcheck_codes(src3)
            self.assertIn(("HTM-046", "ERROR"), before3)
            self.assertIn(("RSC-005", "ERROR"), before3)

            dst3 = Path(tmp) / "out3.epub"
            rep3 = repair_epub(
                src3,
                dst3,
                RepairFlags(
                    fix_svg_casing=True,
                    fix_lang_dir=True,
                    fix_legacy_attrs=True,
                ),
            )
            self.assertEqual(rep3.fixes.get("viewport_meta_cased"), 1)
            self.assertEqual(rep3.fixes.get("lang_attrs_synced"), 1)
            self.assertEqual(rep3.fixes.get("legacy_target_attrs_removed"), 1)
            self.assertEqual(_epubcheck_codes(dst3), [])


if __name__ == "__main__":
    unittest.main()
