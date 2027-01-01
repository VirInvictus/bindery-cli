"""Tests for missing-script recovery/removal (#304), CSS/XHTML charset encoding
repair (#305), missing-semicolon entity recovery (#306), EPUB 2 Unicode NFC
normalization (#307), and extended URI encoding / external link recovery (#308)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unicodedata
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from bindery import _text_uri_repairs
from bindery.epub import RepairFlags, _resolve_href, repair_epub
from bindery.transforms import _attr_escape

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

NAV3 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
    "<head><title>Nav</title></head><body>"
    '<nav epub:type="toc"><ol><li><a href="c1.xhtml">Ch1</a></li></ol></nav>'
    "</body></html>"
)


def _doc2(body: str, head_extra: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        f"<head><title>Ch1</title>{head_extra}</head>"
        f"<body>{body}</body></html>"
    )


def _doc3(body: str, head_extra: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        f"<head><title>Ch1</title>{head_extra}</head>"
        f"<body>{body}</body></html>"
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


class FixMissingScriptsTests(unittest.TestCase):
    """Issue #304: recover or remove provably unavailable local <script src>."""

    def test_repoints_unique_script_removes_dead_and_re_evaluates_scripted(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            opf3_scripted = OPF3.replace(
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml" properties="scripted"/>',
            )
            # Case 1: dead script removed -> document becomes inert -> scripted pruned
            src1 = _write_epub(
                Path(tmp) / "in1.epub",
                {
                    "OEBPS/content.opf": opf3_scripted,
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/c1.xhtml": _doc3(
                        "<p>Hi</p>",
                        head_extra='<script src="missing.js"></script>',
                    ),
                },
            )
            dst1 = Path(tmp) / "out1.epub"
            rep1 = repair_epub(src1, dst1, RepairFlags(fix_missing_scripts=True))
            self.assertEqual(rep1.fixes.get("missing_scripts_removed"), 1)
            self.assertEqual(rep1.fixes.get("stale_scripted_pruned"), 1)
            with zipfile.ZipFile(dst1) as z:
                self.assertNotIn("missing.js", z.read("OEBPS/c1.xhtml").decode())
                self.assertNotIn(
                    'properties="scripted"', z.read("OEBPS/content.opf").decode()
                )

            # Case 2: repoints unique script & keeps scripted when form/live script remains
            opf3_with_js = opf3_scripted.replace(
                "</manifest>",
                '<item id="js1" href="js/app.js" media-type="text/javascript"/></manifest>',
            )
            src2 = _write_epub(
                Path(tmp) / "in2.epub",
                {
                    "OEBPS/content.opf": opf3_with_js,
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/js/app.js": "console.log(1);",
                    "OEBPS/c1.xhtml": _doc3(
                        '<form action="c1.xhtml"><p>Hi</p></form>',
                        head_extra=(
                            '<script src="app.js"></script>'
                            '<script src="gone.js"></script>'
                            '<script id="keep" src="gone2.js"></script>'
                            '<script src="https://example.com/r.js"></script>'
                            '<script type="application/json" src="data.json"></script>'
                            '<script src="gone3.js">/* keep */</script>'
                        ),
                    ),
                },
            )
            dst2 = Path(tmp) / "out2.epub"
            rep2 = repair_epub(src2, dst2, RepairFlags(fix_missing_scripts=True))
            self.assertEqual(rep2.fixes.get("missing_scripts_repointed"), 1)
            self.assertEqual(rep2.fixes.get("missing_scripts_removed"), 1)
            self.assertIsNone(rep2.fixes.get("stale_scripted_pruned"))
            with zipfile.ZipFile(dst2) as z:
                c1 = z.read("OEBPS/c1.xhtml").decode()
                opf = z.read("OEBPS/content.opf").decode()
            self.assertIn('src="js/app.js"', c1)
            self.assertNotIn('src="gone.js"', c1)
            self.assertIn('id="keep"', c1)
            self.assertIn("https://example.com/r.js", c1)
            self.assertIn('type="application/json"', c1)
            self.assertIn("/* keep */", c1)
            self.assertIn('properties="scripted"', opf)

    def _package_after(self, docs: dict[str, str], **flags: bool) -> tuple[str, dict]:
        """The repaired OPF of a book whose every document declares `scripted`."""
        items = "".join(
            f'<item id="{name}" href="{name}.xhtml" '
            'media-type="application/xhtml+xml" properties="scripted"/>'
            for name in docs
        )
        opf = OPF3.replace(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>', items
        )
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": opf,
                    "OEBPS/nav.xhtml": NAV3,
                    **{f"OEBPS/{name}.xhtml": doc for name, doc in docs.items()},
                },
            )
            report = repair_epub(src, Path(tmp) / "out.epub", RepairFlags(**flags))
            with zipfile.ZipFile(Path(tmp) / "out.epub") as z:
                return z.read("OEBPS/content.opf").decode(), report.fixes

    def test_script_removal_leaves_other_documents_properties_alone(self) -> None:
        # Issue #376: c2 is inert too, but this flag never touched it.
        docs = {
            "c1": _doc3("<p>Hi</p>", head_extra='<script src="gone.js"></script>'),
            "c2": _doc3("<p>No script here</p>"),
        }
        opf, fixes = self._package_after(docs, fix_missing_scripts=True)
        self.assertEqual(fixes.get("stale_scripted_pruned"), 1)
        self.assertNotIn('href="c1.xhtml" media-type="application/xhtml+xml" p', opf)
        self.assertIn(
            'href="c2.xhtml" media-type="application/xhtml+xml" properties="scripted"',
            opf,
        )
        opf, fixes = self._package_after(
            docs, fix_missing_scripts=True, prune_stale_scripted=True
        )
        self.assertEqual(fixes.get("stale_scripted_pruned"), 2)
        self.assertNotIn("scripted", opf)

    def test_script_removal_reads_the_repaired_document(self) -> None:
        # The source text does not parse until the default pass has run.
        docs = {
            "c1": _doc3("<p>A & B<br></p>", head_extra='<script src="x.js"></script>')
        }
        for extra in ({}, {"strip_anchors": True}):
            with self.subTest(extra=extra):
                opf, fixes = self._package_after(
                    docs, fix_missing_scripts=True, **extra
                )
                self.assertEqual(fixes.get("missing_scripts_removed"), 1)
                self.assertEqual(fixes.get("stale_scripted_pruned"), 1)
                self.assertNotIn("scripted", opf)


class FixCharsetEncodingTests(unittest.TestCase):
    """Issue #305: verified CSS encoding transcoding & XHTML charset meta reconciliation."""

    def test_css_transcoding_and_refusals(self) -> None:
        # Latin-1 non-UTF-8 CSS transcoded cleanly
        latin1 = '@charset "iso-8859-1";\n/* caf\xe9 */\nbody { margin: 0; }\n'.encode(
            "latin-1"
        )
        out = _text_uri_repairs.transcode_css_to_utf8(latin1)
        self.assertIsNotNone(out)
        assert out is not None
        decoded = out.decode("utf-8")
        self.assertTrue(decoded.startswith('@charset "utf-8";'))
        self.assertIn("café", decoded)
        self.assertNotIn("\ufffd", decoded)
        # Idempotent
        self.assertIsNone(_text_uri_repairs.transcode_css_to_utf8(out))

        # UTF-16 BOM CSS transcoded cleanly
        utf16 = '@charset "utf-16";\n/* café */\n'.encode("utf-16")
        out16 = _text_uri_repairs.transcode_css_to_utf8(utf16)
        self.assertIsNotNone(out16)
        assert out16 is not None
        self.assertIn("café", out16.decode("utf-8"))

        # Pure ASCII under legacy label
        ascii_legacy = b'@charset "windows-1252";\np { color: red; }\n'
        out_ascii = _text_uri_repairs.transcode_css_to_utf8(ascii_legacy)
        self.assertEqual(out_ascii, b'@charset "utf-8";\np { color: red; }\n')

        # UTF-8 BOM with stale legacy label -> reconciled
        bom_stale = b'\xef\xbb\xbf@charset "iso-8859-1";\n/* caf\xc3\xa9 */\n'
        out_bom = _text_uri_repairs.transcode_css_to_utf8(bom_stale)
        self.assertEqual(out_bom, '@charset "utf-8";\n/* café */\n'.encode())

        # Refusal: non-ASCII valid UTF-8 bytes without BOM under legacy label (ambiguous)
        ambig = '@charset "iso-8859-1";\n/* café */\n'.encode()
        self.assertIsNone(_text_uri_repairs.transcode_css_to_utf8(ambig))

        # Refusal: undeclared non-UTF-8 bytes (no @charset, no BOM)
        undeclared = "/* caf\xe9 */".encode("latin-1")
        self.assertIsNone(_text_uri_repairs.transcode_css_to_utf8(undeclared))

    def test_xhtml_charset_meta_reconciliation_and_refusals(self) -> None:
        doc = _doc3(
            "<p>café</p>",
            head_extra='<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"/>',
        )
        out, n = _text_uri_repairs.reconcile_xhtml_charset_meta(doc)
        self.assertEqual(n, 1)
        self.assertIn('content="text/html; charset=utf-8"', out)
        # Idempotent
        self.assertEqual(_text_uri_repairs.reconcile_xhtml_charset_meta(out), (out, 0))

        # Contradictory multiple charset metas refused
        conflict = _doc3(
            "<p>x</p>",
            head_extra=(
                '<meta charset="utf-8"/>'
                '<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"/>'
            ),
        )
        self.assertEqual(
            _text_uri_repairs.reconcile_xhtml_charset_meta(conflict), (conflict, 0)
        )

        # Non-UTF-8 XML declaration refused (keep valid UTF-16 untouched)
        utf16_decl = doc.replace('encoding="utf-8"', 'encoding="UTF-16"')
        self.assertEqual(
            _text_uri_repairs.reconcile_xhtml_charset_meta(utf16_decl), (utf16_decl, 0)
        )


class TranscodedCssSurvivesLaterPasses(unittest.TestCase):
    def test_cached_source_never_replaces_transcoded_bytes(self) -> None:
        # Issue #372: an earlier census cached the source text, and the CSS
        # pass then wrote that text back over the transcoded stylesheet.
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": OPF2,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/c1.xhtml": _doc2("<p>Hi</p>"),
                    "OEBPS/style.css": '@charset "iso-8859-1";\np { color: red;',
                },
            )
            dst = Path(tmp) / "out.epub"
            report = repair_epub(
                src,
                dst,
                RepairFlags(
                    fix_charset_encoding=True, fix_css_syntax=True, declare_missing=True
                ),
            )
            self.assertEqual(report.fixes.get("css_transcoded_utf8"), 1)
            with zipfile.ZipFile(dst) as z:
                css = z.read("OEBPS/style.css").decode("utf-8")
            self.assertTrue(css.startswith('@charset "utf-8";'), css)
            self.assertTrue(css.rstrip().endswith("}"), css)


class FixUnterminatedEntitiesTests(unittest.TestCase):
    """Issue #306: unambiguous missing-semicolon named entity recovery."""

    def test_recovers_safe_boundaries_and_refuses_prefixes_urls_and_dtd(self) -> None:
        doc = _doc2(
            '<p title="A &copy 2026">Hello&nbsp world &mdash&amp; AT&amp;T '
            '&nbspworld &unknown <a href="https://example.com?a=1&copy=2&reg">link</a></p>'
        )
        out, n = _text_uri_repairs.fix_unterminated_entities(doc)
        self.assertEqual(n, 3)
        self.assertIn('title="A &#169; 2026"', out)
        self.assertIn("Hello&#160; world &#8212;&amp; AT&amp;T", out)
        # Prefix of longer word, unknown name, and URL query params untouched
        self.assertIn("&nbspworld", out)
        self.assertIn("&unknown", out)
        self.assertIn('href="https://example.com?a=1&copy=2&reg"', out)
        # Idempotent
        self.assertEqual(_text_uri_repairs.fix_unterminated_entities(out), (out, 0))

        # Internal DTD subset refused wholesale
        dtd = '<!DOCTYPE html [<!ENTITY nbsp "X">]><html><body>&nbsp </body></html>'
        self.assertEqual(_text_uri_repairs.fix_unterminated_entities(dtd), (dtd, 0))


XHTML = '<html xmlns="http://www.w3.org/1999/xhtml">'


class RewrittenAttributesStayWellFormed(unittest.TestCase):
    """Issue #371: repaired attribute values were written unescaped, so a
    well-formed document came out unparseable (RSC-016)."""

    def test_repointed_script_names_are_escaped(self) -> None:
        for name in ("a&b.js", "it's.js", 'say"hi".js'):
            for quote in ('"', "'"):
                present = f"OEBPS/js/{name}"
                old = _attr_escape(name, quote)
                doc = f"{XHTML}<head><script src={quote}{old}{quote}></script></head></html>"
                with self.subTest(name=name, quote=quote):
                    ET.fromstring(doc)
                    out, counts = _text_uri_repairs.fix_missing_scripts(
                        doc,
                        "OEBPS",
                        frozenset({present}),
                        _text_uri_repairs.collect_unique_archive_scripts([present]),
                        _resolve_href,
                    )
                    self.assertEqual(counts, {"missing_scripts_repointed": 1})
                    script = next(
                        e for e in ET.fromstring(out).iter() if e.tag.endswith("script")
                    )
                    self.assertEqual(script.get("src"), f"js/{name}")

    def test_reconciled_meta_content_keeps_its_escapes(self) -> None:
        for spelled, decoded in (("&quot;1&quot;", '"1"'), ("a&amp;b", "a&b")):
            doc = (
                f'{XHTML}<head><meta http-equiv="Content-Type" '
                f'content="text/html; charset=iso-8859-1; x={spelled}"/></head></html>'
            )
            out, n = _text_uri_repairs.reconcile_xhtml_charset_meta(doc)
            self.assertEqual(n, 1)
            meta = next(e for e in ET.fromstring(out).iter() if e.tag.endswith("meta"))
            self.assertEqual(
                meta.get("content"), f"text/html; charset=utf-8; x={decoded}"
            )

    def test_recovered_mailto_escapes_the_quote_it_lands_in(self) -> None:
        for quote, spelled in (("'", "o&apos;reilly"), ('"', "o'reilly")):
            doc = (
                f"{XHTML}<body><a href={quote}http://{spelled}@example.com{quote}>"
                "o'reilly@example.com</a></body></html>"
            )
            out, n = _text_uri_repairs.recover_external_links(doc)
            self.assertEqual(n, 1)
            link = next(e for e in ET.fromstring(out).iter() if e.tag.endswith("}a"))
            self.assertEqual(link.get("href"), "mailto:o'reilly@example.com")

    def test_epubcheck_sees_no_fatal_after_an_escaped_repoint(self) -> None:
        if not _epubcheck_usable():
            self.skipTest("epubcheck not available")
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": OPF3.replace(
                        'href="c1.xhtml" media-type="application/xhtml+xml"',
                        'href="c1.xhtml" media-type="application/xhtml+xml" '
                        'properties="scripted"',
                    ).replace(
                        "</manifest>",
                        '<item id="js1" href="js/a&amp;b.js" '
                        'media-type="text/javascript"/></manifest>',
                    ),
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/js/a&b.js": "console.log(1);",
                    "OEBPS/c1.xhtml": _doc3(
                        "<p>Hi</p>", head_extra='<script src="a&amp;b.js"></script>'
                    ),
                },
            )
            dst = Path(tmp) / "out.epub"
            repair_epub(src, dst, RepairFlags(fix_missing_scripts=True))
            self.assertNotIn("FATAL", [sev for _id, sev in _epubcheck_codes(dst)])


class ScriptAndStyleContentsAreNotMarkup(unittest.TestCase):
    """Issue #371: the entity repair promised to leave script and style
    contents alone and did not."""

    def test_entity_repair_leaves_raw_text_alone(self) -> None:
        fix = _text_uri_repairs.fix_unterminated_entities
        for inert in (
            '<script>var u = "x?a=1&copy; &nbsp x";</script>',
            '<SCRIPT type="a>b">x &nbsp y</SCRIPT>',
            '<svg:style>a:after{content:"&nbsp x"}</svg:style>',
            "<script>a &nbsp b /*<![CDATA[*/ '</script>' /*]]>*/ c &nbsp d</script>",
        ):
            with self.subTest(inert=inert):
                doc = f"{XHTML}<head>{inert}</head><body><p>a &nbsp b</p></body></html>"
                out, n = fix(doc)
                self.assertEqual(n, 1)
                self.assertIn(inert, out)
                self.assertIn("<p>a &#160; b</p>", out)

    def test_entity_repair_still_reads_around_scripts(self) -> None:
        # A self-closing script has no contents, and a start tag's own
        # attributes are ordinary markup.
        fix = _text_uri_repairs.fix_unterminated_entities
        out, n = fix(
            f'{XHTML}<head><script src="a.js"/></head><body title="a &nbsp b">'
            '<p>a &nbsp b</p><script title="a &nbsp b">x &nbsp y</script></body></html>'
        )
        self.assertEqual(n, 3)
        self.assertIn('<script title="a &#160; b">x &nbsp y</script>', out)

    def test_displayed_query_strings_keep_their_keys(self) -> None:
        text = f"{XHTML}<body><p>http://x.example/?a=1&copy=2</p></body></html>"
        self.assertEqual(_text_uri_repairs.fix_unterminated_entities(text), (text, 0))


class NormalizeEpub2NfcTests(unittest.TestCase):
    """Issue #307: opt-in EPUB 2 Unicode NFC normalization on text-only surfaces."""

    def test_normalizes_prose_hangul_and_safe_opf_while_protecting_code_ids_and_epub3(
        self,
    ) -> None:
        # Decomposed e + combining acute & Hangul Jamo
        decomposed = "cafe\u0301 \u1100\u1161"
        doc = _doc2(
            f'<p id="cafe\u0301"><a href="cafe\u0301.xhtml">{decomposed}</a></p>'
            f"<pre>{decomposed}</pre><code>{decomposed}</code>"
            f"<p><em>e</em>\u0301</p>"
            f'<svg xmlns="http://www.w3.org/2000/svg"><text>{decomposed}</text></svg>'
        )
        out, n = _text_uri_repairs.normalize_epub2_text_nfc(doc)
        self.assertEqual(n, 2)
        self.assertIn(
            f'<p id="cafe\u0301"><a href="cafe\u0301.xhtml">{unicodedata.normalize("NFC", decomposed)}</a></p>',
            out,
        )
        self.assertIn(f"<pre>{decomposed}</pre><code>{decomposed}</code>", out)
        # Cross-node leading combining mark refused
        self.assertIn("<em>e</em>\u0301", out)
        self.assertIn(f"<text>{unicodedata.normalize('NFC', decomposed)}</text>", out)
        # Idempotent
        self.assertEqual(_text_uri_repairs.normalize_epub2_text_nfc(out), (out, 0))

        # Safe OPF metadata normalized; dc:identifier preserved
        opf_nfd = OPF2.replace(
            "<dc:title>T</dc:title>", f"<dc:title>{decomposed}</dc:title>"
        ).replace(
            "urn:uuid:11111111-1111-4111-8111-111111111111",
            "urn:cafe\u0301",
        )
        opf_out, n_opf = _text_uri_repairs.normalize_epub2_opf_nfc(opf_nfd)
        self.assertEqual(n_opf, 1)
        self.assertIn(
            f"<dc:title>{unicodedata.normalize('NFC', decomposed)}</dc:title>", opf_out
        )
        self.assertIn("urn:cafe\u0301", opf_out)

        # Inert on EPUB 3 end-to-end
        with tempfile.TemporaryDirectory() as tmp:
            src3 = _write_epub(
                Path(tmp) / "in3.epub",
                {
                    "OEBPS/content.opf": OPF3,
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/c1.xhtml": _doc3(f"<p>{decomposed}</p>"),
                },
            )
            dst3 = Path(tmp) / "out3.epub"
            rep3 = repair_epub(src3, dst3, RepairFlags(normalize_epub2_nfc=True))
            self.assertEqual(rep3.fixes.get("epub2_text_nfc_normalized", 0), 0)


class FixUriRefsTests(unittest.TestCase):
    """Issue #308: extended RFC 3986 path encoding & corroborated external link recovery."""

    def test_encodes_disallowed_path_chars_and_recovers_corroborated_external_links(
        self,
    ) -> None:
        doc = _doc3(
            '<p><a href="http://user@example.com">user@example.com</a> '
            '<a href="http://user%40example.org">user@example.org</a> '
            '<a href="https://example.com/page.">https://example.com/page</a> '
            '<a href="http://a@example.com">b@example.com</a> '
            '<a href="https://example.com.">https://example.com.</a> '
            '<a href="https://example.com.">Example</a></p>'
        )
        out, n = _text_uri_repairs.recover_external_links(doc)
        self.assertEqual(n, 3)
        self.assertIn('href="mailto:user@example.com"', out)
        self.assertIn('href="mailto:user@example.org"', out)
        self.assertIn('href="https://example.com/page"', out)
        # Contradictory label and uncorroborated FQDN trailing dot preserved
        self.assertIn('href="http://a@example.com"', out)
        self.assertIn('href="https://example.com.">https://example.com.</a>', out)
        self.assertIn('href="https://example.com.">Example</a>', out)
        # Idempotent
        self.assertEqual(_text_uri_repairs.recover_external_links(out), (out, 0))


@unittest.skipUnless(_epubcheck_usable(), "epubcheck not usable")
class Batch5EpubcheckIntegrationTests(unittest.TestCase):
    """Verify Batch 5 flags clear real EPUBCheck 5.4.0 errors."""

    def test_epubcheck_clears_batch5_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. EPUB 3: missing local script (#304), non-UTF-8 CSS + stale XHTML charset (#305),
            #    and literal braces in local href (#308)
            opf3 = OPF3.replace(
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml" properties="scripted"/>'
                '<item id="c2" href="ch{1}.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="css" href="s.css" media-type="text/css"/>',
            ).replace("</spine>", '<itemref idref="c2"/></spine>')
            src3 = _write_epub(
                Path(tmp) / "in3.epub",
                {
                    "OEBPS/content.opf": opf3,
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/s.css": '@charset "iso-8859-1";\n/* caf\xe9 */\nbody { margin: 0; }\n'.encode(
                        "latin-1"
                    ),
                    "OEBPS/c1.xhtml": _doc3(
                        '<p><a href="ch{1}.xhtml">Next</a></p>',
                        head_extra=(
                            '<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"/>'
                            '<link rel="stylesheet" href="s.css"/>'
                            '<script src="missing.js"></script>'
                        ),
                    ),
                    "OEBPS/ch{1}.xhtml": _doc3("<p>Chapter 2</p>"),
                },
            )
            before3 = _epubcheck_codes(src3)
            self.assertIn(("RSC-007", "ERROR"), before3)
            self.assertIn(("CSS-004", "ERROR"), before3)
            self.assertIn(("RSC-020", "ERROR"), before3)

            dst3 = Path(tmp) / "out3.epub"
            rep3 = repair_epub(
                src3,
                dst3,
                RepairFlags(
                    fix_missing_scripts=True,
                    fix_charset_encoding=True,
                    fix_uri_refs=True,
                ),
            )
            self.assertEqual(rep3.fixes.get("missing_scripts_removed"), 1)
            self.assertEqual(rep3.fixes.get("stale_scripted_pruned"), 1)
            self.assertEqual(rep3.fixes.get("css_transcoded_utf8"), 1)
            self.assertEqual(rep3.fixes.get("xhtml_charset_reconciled"), 1)
            self.assertGreaterEqual(rep3.fixes.get("uri_path_chars_encoded", 0), 2)
            self.assertEqual(_epubcheck_codes(dst3), [])

            # 2. EPUB 2: missing-semicolon entity (#306) + NFC normalization (#307)
            src2 = _write_epub(
                Path(tmp) / "in2.epub",
                {
                    "OEBPS/content.opf": OPF2,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/c1.xhtml": _doc2("<p>cafe\u0301&nbsp world</p>"),
                },
            )
            before2 = _epubcheck_codes(src2)
            self.assertIn(("RSC-016", "FATAL"), before2)

            dst2 = Path(tmp) / "out2.epub"
            rep2 = repair_epub(
                src2,
                dst2,
                RepairFlags(
                    fix_unterminated_entities=True,
                    normalize_epub2_nfc=True,
                ),
            )
            self.assertEqual(rep2.fixes.get("unterminated_entities_recovered"), 1)
            self.assertEqual(rep2.fixes.get("epub2_text_nfc_normalized"), 1)
            self.assertEqual(_epubcheck_codes(dst2), [])
            with zipfile.ZipFile(dst2) as z:
                c1_text = z.read("OEBPS/c1.xhtml").decode("utf-8")
            self.assertIn("café&#160; world", c1_text)
            self.assertTrue(unicodedata.is_normalized("NFC", c1_text))


if __name__ == "__main__":
    unittest.main()
