"""Tests for OPF metadata lexemes and empty optional DC (#299), byte-verified
media type normalization (#309), OCF hygiene (#310), and EPUB version grammar
(#311)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from bindery import epub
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
    "<head><title>Ch1</title></head><body><p>Hello world.</p></body></html>"
)

DOC3 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<html xmlns="http://www.w3.org/1999/xhtml">'
    "<head><title>Ch1</title></head><body><p>Hello world.</p></body></html>"
)

NAV3 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
    '<head><title>Nav</title></head><body><nav epub:type="toc">'
    '<ol><li><a href="c1.xhtml">Ch1</a></li></ol></nav></body></html>'
)

NCX2 = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
    '<head><meta name="dtb:uid" content="urn:uuid:11111111-1111-4111-8111-111111111111"/></head>'
    "<docTitle><text>T</text></docTitle><navMap>"
    '<navPoint id="np1" playOrder="1"><navLabel><text>Ch1</text></navLabel>'
    '<content src="c1.xhtml"/></navPoint></navMap></ncx>'
)

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _write_epub(
    path: Path, files: dict[str, str | bytes], *, dirs: tuple[str, ...] = ()
) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        if "META-INF/container.xml" not in files:
            z.writestr("META-INF/container.xml", CONTAINER)
        for d in dirs:
            z.writestr(d, b"")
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


def _epubcheck_findings(path: Path) -> tuple[int, int, int, set[str]]:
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
        if m.get("severity") in ("FATAL", "ERROR", "WARNING")
    }
    return checker["nFatal"], checker["nError"], checker["nWarning"], codes


class FixOpfMetadataTests(unittest.TestCase):
    """Issue #299: empty optional DC elements, UTC modified suffix, BCP 47 separator."""

    def test_removes_empty_optional_dc_and_normalizes_utc_and_locale(self) -> None:
        opf = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>Book</dc:title>"
            "<dc:language>en_US</dc:language>"
            '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
            "<dc:date>  </dc:date>"
            "<dc:source/>"
            "<dc:description>\u00a0</dc:description>"
            '<dc:creator id="c1"></dc:creator>'
            '<meta refines="#c1" property="role">aut</meta>'
            '<meta property="dcterms:modified">2026-01-01T12:00:00+00:00</meta>'
            "</metadata>"
            "<manifest/><spine/></package>"
        )
        out, counts = epub.fix_opf_metadata(opf)
        self.assertEqual(counts["empty_dc_elements_removed"], 2)
        self.assertEqual(counts["opf_modified_utc_normalized"], 1)
        self.assertEqual(counts["opf_language_separators_fixed"], 1)
        self.assertNotIn("<dc:date>", out)
        self.assertNotIn("<dc:source", out)
        self.assertIn("<dc:description>\u00a0</dc:description>", out)
        self.assertIn('<dc:creator id="c1"></dc:creator>', out)
        self.assertIn("<dc:language>en-US</dc:language>", out)
        self.assertIn(
            '<meta property="dcterms:modified">2026-01-01T12:00:00Z</meta>', out
        )
        # Idempotent
        self.assertEqual(epub.fix_opf_metadata(out), (out, {}))

    def test_preserves_required_dc_nonzero_offsets_and_invalid_language(self) -> None:
        opf = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title></dc:title>"
            "<dc:language>not_a_valid_lang_123456789</dc:language>"
            '<dc:identifier id="uid"></dc:identifier>'
            '<meta property="dcterms:modified">2026-01-01T12:00:00+02:00</meta>'
            "</metadata><manifest/><spine/></package>"
        )
        self.assertEqual(epub.fix_opf_metadata(opf), (opf, {}))


class NormalizeMediaTypesTests(unittest.TestCase):
    """Issue #309: byte-verified media type normalization."""

    def test_normalizes_stale_raster_extensionless_xhtml_and_legacy_font(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "in.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
                        '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
                        "</metadata><manifest>"
                        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="extra" href="extra" media-type="text/html"/>'
                        '<item id="badhtml" href="bad.html" media-type="text/html"/>'
                        '<item id="img" href="pic.jpg" media-type="image/jpeg"/>'
                        '<item id="f1" href="f1.otf" media-type="application/vnd.ms-opentype"/>'
                        '<item id="fb" href="fb.jpg" media-type="image/jpeg" fallback="c1"/>'
                        '</manifest><spine><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC3,
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/extra": DOC3,
                    "OEBPS/bad.html": "<html><body><p>unclosed",
                    "OEBPS/pic.jpg": PNG_BYTES,
                    "OEBPS/fb.jpg": PNG_BYTES,
                    "OEBPS/f1.otf": b"OTTO" + b"\x00" * 32,
                },
            )
            dst = Path(tmp) / "out.epub"
            rep = repair_epub(src, dst, RepairFlags(normalize_media_types=True))
            self.assertEqual(rep.fixes.get("verified_media_types_normalized"), 3)
            with zipfile.ZipFile(dst) as z:
                opf_out = z.read("OEBPS/content.opf").decode("utf-8")
                self.assertIn("OEBPS/pic.jpg", z.namelist())
            self.assertIn(
                '<item id="extra" href="extra" media-type="application/xhtml+xml"/>',
                opf_out,
            )
            self.assertIn(
                '<item id="img" href="pic.jpg" media-type="image/png"/>', opf_out
            )
            self.assertIn(
                '<item id="f1" href="f1.otf" media-type="font/otf"/>', opf_out
            )
            # Malformed HTML and fallback-chained item stay untouched
            self.assertIn(
                '<item id="badhtml" href="bad.html" media-type="text/html"/>', opf_out
            )
            self.assertIn(
                '<item id="fb" href="fb.jpg" media-type="image/jpeg" fallback="c1"/>',
                opf_out,
            )
            # Idempotent
            dst2 = Path(tmp) / "out2.epub"
            rep2 = repair_epub(dst, dst2, RepairFlags(normalize_media_types=True))
            self.assertEqual(rep2.fixes.get("verified_media_types_normalized", 0), 0)

    def test_preserves_obfuscated_font_media_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "in.epub",
                {
                    "META-INF/encryption.xml": (
                        '<?xml version="1.0"?><encryption '
                        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
                        'xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
                        "<enc:EncryptedData><enc:EncryptionMethod "
                        'Algorithm="http://www.idpf.org/2008/embedding"/>'
                        '<enc:CipherData><enc:CipherReference URI="OEBPS/f1.otf"/>'
                        "</enc:CipherData></enc:EncryptedData></encryption>"
                    ),
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
                        '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
                        "</metadata><manifest>"
                        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="f1" href="f1.otf" media-type="application/vnd.ms-opentype"/>'
                        '</manifest><spine><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC3,
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/f1.otf": b"OTTO" + b"\x00" * 32,
                },
            )
            dst = Path(tmp) / "out.epub"
            rep = repair_epub(src, dst, RepairFlags(normalize_media_types=True))
            self.assertEqual(rep.fixes.get("verified_media_types_normalized", 0), 0)


class FixOcfHygieneTests(unittest.TestCase):
    """Issue #310: reserved manifest rows, empty ZIP dirs, leading-slash rootfiles."""

    def test_prunes_reserved_manifest_empty_dirs_and_fixes_leading_slash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "in.epub",
                {
                    "META-INF/container.xml": CONTAINER.replace(
                        "OEBPS/content.opf", "/OEBPS/content.opf"
                    ),
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
                        "</metadata><manifest>"
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                        '<item id="m1" href="../mimetype" media-type="text/plain"/>'
                        '<item id="m2" href="../META-INF/container.xml" media-type="application/xml"/>'
                        '</manifest><spine toc="ncx"><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": NCX2,
                },
                dirs=("OEBPS/", "OEBPS/empty_dir/"),
            )
            dst = Path(tmp) / "out.epub"
            rep = repair_epub(src, dst, RepairFlags(fix_ocf_hygiene=True))
            self.assertEqual(rep.fixes.get("reserved_manifest_items_pruned"), 2)
            self.assertEqual(rep.fixes.get("empty_zip_dirs_removed"), 1)
            self.assertEqual(rep.fixes.get("container_rootfile_paths_fixed"), 1)
            with zipfile.ZipFile(dst) as z:
                names = z.namelist()
                self.assertIn("OEBPS/", names)
                self.assertNotIn("OEBPS/empty_dir/", names)
                self.assertIn("mimetype", names)
                self.assertIn("META-INF/container.xml", names)
                cont = z.read("META-INF/container.xml").decode("utf-8")
                self.assertIn('full-path="OEBPS/content.opf"', cont)
                opf_out = z.read("OEBPS/content.opf").decode("utf-8")
                self.assertNotIn("../mimetype", opf_out)
                self.assertNotIn("META-INF/container.xml", opf_out)
            # Idempotent
            dst2 = Path(tmp) / "out2.epub"
            rep2 = repair_epub(dst, dst2, RepairFlags(fix_ocf_hygiene=True))
            self.assertEqual(rep2.fixes, {})

    def test_refuses_traversal_and_referenced_reserved_items(self) -> None:
        cont = CONTAINER.replace("OEBPS/content.opf", "/../OEBPS/content.opf")
        self.assertEqual(
            epub.fix_container_rootfile_leading_slash(cont, {"OEBPS/content.opf"}),
            (cont, 0),
        )
        opf_ref = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
            'version="2.0" unique-identifier="uid"><metadata/><manifest>'
            '<item id="m1" href="../META-INF/container.xml" media-type="application/xml"/>'
            '</manifest><spine><itemref idref="m1"/></spine></package>'
        )
        self.assertEqual(
            epub.prune_reserved_manifest_entries(opf_ref, "OEBPS/content.opf"),
            (opf_ref, 0),
        )


class FixVersionGrammarTests(unittest.TestCase):
    """Issue #311: redundant cross-version OPF attrs and evidence-backed version."""

    def test_strips_redundant_epub3_attrs_on_epub2_and_preserves_sole_and_rtl(
        self,
    ) -> None:
        opf = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>T</dc:title><dc:language>en</dc:language>"
            '<dc:identifier id="uid">urn:ok</dc:identifier>'
            '<meta name="cover" content="cov1"/>'
            "</metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="cov1" href="c1.png" media-type="image/png" properties="cover-image"/>'
            '<item id="cov2" href="c2.png" media-type="image/png" properties="cover-image"/>'
            "</manifest>"
            '<spine page-progression-direction="default"><itemref idref="c1"/></spine>'
            "</package>"
        )
        out, counts = epub.fix_version_grammar(opf)
        self.assertEqual(counts.get("redundant_opf_attrs_stripped"), 2)
        self.assertIn('<item id="cov1" href="c1.png" media-type="image/png"/>', out)
        # Sole cover-image without matching <meta name="cover"> stays
        self.assertIn(
            '<item id="cov2" href="c2.png" media-type="image/png" properties="cover-image"/>',
            out,
        )
        self.assertNotIn("page-progression-direction", out)
        self.assertEqual(epub.fix_version_grammar(out), (out, {}))

        rtl_opf = opf.replace(
            'page-progression-direction="default"', 'page-progression-direction="rtl"'
        ).replace(' properties="cover-image"', "")
        self.assertEqual(epub.fix_version_grammar(rtl_opf), (rtl_opf, {}))

    def test_infers_unambiguous_version_and_refuses_mixed_or_oeb(self) -> None:
        epub3_missing = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>T</dc:title><dc:language>en</dc:language>"
            '<dc:identifier id="uid">urn:ok</dc:identifier>'
            '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
            "</metadata><manifest>"
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>'
        )
        out3, counts3 = epub.fix_version_grammar(epub3_missing)
        self.assertEqual(counts3, {"package_version_inferred": 1})
        self.assertIn('version="3.0"', out3)

        epub2_missing = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.x" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>T</dc:title><dc:language>en</dc:language>"
            '<dc:identifier id="uid">urn:ok</dc:identifier></metadata><manifest>'
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '</manifest><spine toc="ncx"><itemref idref="c1"/></spine></package>'
        )
        out2, counts2 = epub.fix_version_grammar(epub2_missing)
        self.assertEqual(counts2, {"package_version_inferred": 1})
        self.assertIn('version="2.0"', out2)

        # Mixed (has nav without dcterms:modified) and OEB 1.2 refuse
        mixed = epub3_missing.replace(
            '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>', ""
        )
        self.assertEqual(epub.fix_version_grammar(mixed), (mixed, {}))
        oeb12 = epub2_missing.replace('version="2.x"', 'version="1.2"')
        self.assertEqual(epub.fix_version_grammar(oeb12), (oeb12, {}))


@unittest.skipUnless(_epubcheck_usable(), "epubcheck not usable")
class Batch2EpubcheckIntegrationTests(unittest.TestCase):
    """Real EPUBCheck verification by rule ID for #299, #309, #310, and #311."""

    def test_epubcheck_clears_opf_metadata_lexemes_and_empty_dc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "meta.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en_US</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
                        "<dc:date></dc:date><dc:source>  </dc:source>"
                        '<meta property="dcterms:modified">2026-01-01T00:00:00+00:00</meta>'
                        "</metadata><manifest>"
                        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '</manifest><spine><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC3,
                    "OEBPS/nav.xhtml": NAV3,
                },
            )
            dst = Path(tmp) / "meta_out.epub"
            _, _, _, bcodes = _epubcheck_findings(src)
            self.assertIn("OPF-092", bcodes)
            self.assertIn("RSC-005", bcodes)
            repair_epub(src, dst, RepairFlags(fix_opf_metadata=True))
            self.assertEqual(_epubcheck_findings(dst), (0, 0, 0, set()))

    def test_epubcheck_clears_verified_media_type_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = _write_epub(
                Path(tmp) / "mime.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
                        '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
                        "</metadata><manifest>"
                        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="img" href="pic.jpg" media-type="image/jpeg"/>'
                        '</manifest><spine><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC3,
                    "OEBPS/nav.xhtml": NAV3,
                    "OEBPS/pic.jpg": PNG_BYTES,
                },
            )
            dst = Path(tmp) / "mime_out.epub"
            bf, be, _, bcodes = _epubcheck_findings(src)
            self.assertEqual(bf, 0)
            self.assertGreater(be, 0)
            self.assertIn("OPF-029", bcodes)
            repair_epub(src, dst, RepairFlags(normalize_media_types=True))
            af, ae, _, acodes = _epubcheck_findings(dst)
            self.assertEqual((af, ae), (0, 0))
            self.assertNotIn("OPF-029", acodes)

    def test_epubcheck_clears_ocf_hygiene_and_version_grammar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_ocf = _write_epub(
                Path(tmp) / "ocf.epub",
                {
                    "META-INF/container.xml": CONTAINER.replace(
                        "OEBPS/content.opf", "/OEBPS/content.opf"
                    ),
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
                        "</metadata><manifest>"
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                        '<item id="cont" href="../META-INF/container.xml" media-type="application/xml"/>'
                        '</manifest><spine toc="ncx"><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": NCX2,
                },
                dirs=("OEBPS/empty_dir/",),
            )
            dst_ocf = Path(tmp) / "ocf_out.epub"
            _, _, _, bcodes = _epubcheck_findings(src_ocf)
            self.assertIn("PKG-014", bcodes)
            self.assertIn("RSC-026", bcodes)
            repair_epub(src_ocf, dst_ocf, RepairFlags(fix_ocf_hygiene=True))
            self.assertEqual(_epubcheck_findings(dst_ocf), (0, 0, 0, set()))

            src_ver = _write_epub(
                Path(tmp) / "ver.epub",
                {
                    "OEBPS/content.opf": (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
                        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        "<dc:title>T</dc:title><dc:language>en</dc:language>"
                        '<dc:identifier id="uid">urn:uuid:11111111-1111-4111-8111-111111111111</dc:identifier>'
                        '<meta name="cover" content="cov"/>'
                        "</metadata><manifest>"
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                        '<item id="cov" href="cover.png" media-type="image/png" properties="cover-image"/>'
                        "</manifest>"
                        '<spine toc="ncx" page-progression-direction="default"><itemref idref="c1"/></spine></package>'
                    ),
                    "OEBPS/c1.xhtml": DOC2,
                    "OEBPS/toc.ncx": NCX2,
                    "OEBPS/cover.png": PNG_BYTES,
                },
            )
            dst_ver = Path(tmp) / "ver_out.epub"
            _, _, _, vcodes = _epubcheck_findings(src_ver)
            self.assertIn("RSC-005", vcodes)
            repair_epub(src_ver, dst_ver, RepairFlags(fix_version_grammar=True))
            self.assertEqual(_epubcheck_findings(dst_ver), (0, 0, 0, set()))


if __name__ == "__main__":
    unittest.main()
