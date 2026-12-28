"""Tests for the source/candidate preservation proof (#314, slice 1):
ordered text alignment with split/merge recognition, the asset inventory
(cover vs noncover gating), package metadata, the strict gate bound by an
approved candidate digest, and the verify verb's exit contract. Every
fixture is a synthetic EPUB built in the temp dir; nothing here touches a
library."""

import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

from bindery import cli
from bindery._verify import compare_books
from tests.helpers import build_epub

XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082"
)
PNG_ALT = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6300010000050002"
    "0d0a2db40000000049454e44ae426082"
)


def _doc(body: str = "<p>alpha one.</p><p>beta two.</p>", title: str = "t") -> str:
    return f"<html {XHTML_NS}><head><title>{title}</title></head><body>{body}</body></html>"


def _opf(
    manifest: str,
    spine: str,
    *,
    cover_meta: str = "",
    version: str = "3.0",
) -> str:
    meta = f"<metadata>{cover_meta}</metadata>"
    return (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        f'version="{version}" unique-identifier="id">{meta}<manifest>'
        f"{manifest}</manifest><spine>{spine}</spine></package>"
    )


def _book(
    path: Path, body: str = "<p>alpha one.</p><p>beta two.</p>", cover: bool = False
) -> Path:
    manifest = '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
    if cover:
        manifest += (
            '<item id="img" href="cover.png" media-type="image/png" '
            'properties="cover-image"/>'
        )
    entries = {"c1.xhtml": _doc(body)}
    if cover:
        entries["cover.png"] = PNG
    return build_epub(path, _opf(manifest, '<itemref idref="c1"/>'), entries)


class TestTextAlignment(unittest.TestCase):
    def test_identical_books_verify_identical(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            b = _book(Path(td) / "b.epub")
            report = compare_books(a, b)
            self.assertEqual(report["verdict"], "identical")
            self.assertEqual(report["text"]["lost_total"], 0)

    def test_lost_paragraph_is_loss_and_strict_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            b = _book(Path(td) / "b.epub", body="<p>alpha one.</p>")
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["verdict"], "loss")
            self.assertEqual(report["text"]["lost_total"], 1)
            self.assertEqual(report["text"]["lost"][0]["text"], "beta two.")
            rc = cli.main(["verify", str(a), str(b), "--strict"])
            self.assertEqual(rc, 1)
            rc = cli.main(["verify", str(a), str(b)])
            self.assertEqual(rc, 0)

    def test_same_count_changed_chapter_is_loss(self):
        # The issue's core complaint: equal counts and clean validators
        # prove nothing; a swapped chapter body must read as loss.
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            b = _book(
                Path(td) / "b.epub",
                body="<p>alpha one.</p><p>gamma REWRITTEN.</p>",
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["verdict"], "loss")
            self.assertEqual(report["text"]["lost"][0]["text"], "beta two.")

    def test_split_paragraph_is_restructured_not_loss(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            b = _book(
                Path(td) / "b.epub",
                body="<p>alpha one.</p><p>beta</p><p>two.</p>",
            )
            report = compare_books(a, b, strict=True)
            self.assertNotEqual(report["verdict"], "loss")
            self.assertGreaterEqual(report["text"]["restructured"], 1)
            self.assertEqual(report["text"]["lost_total"], 0)
            rc = cli.main(["verify", str(a), str(b), "--strict"])
            self.assertEqual(rc, 0)

    def test_merged_paragraph_is_restructured_not_loss(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            b = _book(Path(td) / "b.epub", body="<p>alpha one. beta two.</p>")
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["verdict"], "changed")
            self.assertEqual(report["text"]["lost_total"], 0)

    def test_reordered_paragraphs_are_reported_not_gated(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            b = _book(Path(td) / "b.epub", body="<p>beta two.</p><p>alpha one.</p>")
            report = compare_books(a, b, strict=True)
            self.assertNotEqual(report["verdict"], "loss")
            self.assertGreaterEqual(report["text"]["reordered"], 1)
            rc = cli.main(["verify", str(a), str(b), "--strict"])
            self.assertEqual(rc, 0)

    def test_pre_interior_whitespace_is_byte_exact(self):
        # Collapse-then-compare would bless this damage; pre blocks must
        # stay whitespace-sensitive.
        with tempfile.TemporaryDirectory() as td:
            a = _book(
                Path(td) / "a.epub",
                body="<pre>code  spaced</pre><p>alpha one.</p><p>beta two.</p>",
            )
            b = _book(
                Path(td) / "b.epub",
                body="<pre>code spaced</pre><p>alpha one.</p><p>beta two.</p>",
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["verdict"], "loss")
            self.assertGreaterEqual(
                report["text"]["whitespace_sensitive"]["pre_changed"], 1
            )

    def test_content_moving_between_files_is_not_loss(self):
        with tempfile.TemporaryDirectory() as td:
            opf = (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
                'version="3.0" unique-identifier="id"><metadata/><manifest>'
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/><itemref idref="c2"/></spine>'
                "</package>"
            )
            a = build_epub(
                Path(td) / "a.epub",
                opf,
                {
                    "c1.xhtml": _doc("<p>alpha one.</p><p>beta two.</p>"),
                    "c2.xhtml": _doc("<p>gamma three.</p>"),
                },
            )
            # The candidate moves the second paragraph into a new first
            # file: re-filed content, not lost content.
            opf_b = opf.replace(
                "</manifest>",
                '<item id="c0" href="c0.xhtml" media-type="application/xhtml+xml"/></manifest>',
            ).replace(
                "<spine>",
                '<spine><itemref idref="c0"/>',
            )
            b = build_epub(
                Path(td) / "b.epub",
                opf_b,
                {
                    "c0.xhtml": _doc("<p>alpha one.</p>"),
                    "c1.xhtml": _doc("<p>beta two.</p>"),
                    "c2.xhtml": _doc("<p>gamma three.</p>"),
                },
            )
            report = compare_books(a, b, strict=True)
            self.assertNotEqual(report["verdict"], "loss")
            self.assertEqual(report["text"]["lost_total"], 0)


class TestAssetsAndMetadata(unittest.TestCase):
    def test_missing_noncover_image_gates_strict(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = (
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="img" href="plate.png" media-type="image/png"/>'
            )
            opf = _opf(manifest, '<itemref idref="c1"/>')
            a = build_epub(
                Path(td) / "a.epub", opf, {"c1.xhtml": _doc(), "plate.png": PNG}
            )
            b = build_epub(Path(td) / "b.epub", opf, {"c1.xhtml": _doc()})
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["verdict"], "loss")
            self.assertEqual(report["assets"]["missing_total"], 1)
            rc = cli.main(["verify", str(a), str(b), "--strict"])
            self.assertEqual(rc, 1)

    def test_cover_resize_is_reported_not_gated(self):
        # The issue's "identical cover resize": a changed cover image is a
        # reviewable change, not a strict-gate loss.
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub", cover=True)
            b = _book(Path(td) / "b.epub", cover=True)
            # Swap in a different cover payload by rebuilding b's zip.
            with zipfile.ZipFile(b) as z:
                names = z.namelist()
                payload = {n: z.read(n) for n in names}
            payload["cover.png"] = PNG_ALT
            with zipfile.ZipFile(b, "w") as z:
                for n, data in payload.items():
                    z.writestr(n, data)
            report = compare_books(a, b, strict=True)
            self.assertNotEqual(report["verdict"], "loss")
            self.assertEqual(report["assets"]["changed_total"], 1)
            self.assertIn("cover.png", report["assets"]["cover_entries"])
            rc = cli.main(["verify", str(a), str(b), "--strict"])
            self.assertEqual(rc, 0)

    def test_metadata_differences_are_reported(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = (
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            )
            opf_a = (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" '
                'version="3.0" unique-identifier="id"><metadata>'
                "<dc:title>One</dc:title></metadata>"
                f"<manifest>{manifest}</manifest>"
                '<spine><itemref idref="c1"/></spine></package>'
            )
            opf_b = opf_a.replace(
                "<dc:title>One</dc:title>", "<dc:title>Two</dc:title>"
            )
            a = build_epub(Path(td) / "a.epub", opf_a, {"c1.xhtml": _doc()})
            b = build_epub(Path(td) / "b.epub", opf_b, {"c1.xhtml": _doc()})
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["verdict"], "changed")
            self.assertFalse(report["metadata"]["identical"])
            rc = cli.main(["verify", str(a), str(b), "--strict"])
            self.assertEqual(rc, 0)


class TestStrictGateAndSurface(unittest.TestCase):
    def test_approved_candidate_digest_passes_strict(self):
        # The issue's "approved watermark vs unexpected loss": the pass
        # binds to one exact candidate digest, not to a story about it.
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            b = _book(Path(td) / "b.epub", body="<p>alpha one.</p>")
            digest = hashlib.sha256(b.read_bytes()).hexdigest()
            rc = cli.main(
                ["verify", str(a), str(b), "--strict", "--approve-candidate", digest]
            )
            self.assertEqual(rc, 0)
            # A different candidate with the same claims still refuses.
            c = _book(Path(td) / "c.epub", body="<p>REPLACED.</p>")
            rc = cli.main(
                ["verify", str(a), str(c), "--strict", "--approve-candidate", digest]
            )
            self.assertEqual(rc, 1)

    def test_usage_and_refusal_exits(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            self.assertEqual(cli.main(["verify", str(a), str(td)]), 2)
            self.assertEqual(cli.main(["verify", str(td), str(a)]), 2)
            raw = Path(td) / "raw.bin"
            raw.write_bytes(b"not a zip")
            self.assertEqual(cli.main(["verify", str(a), str(raw)]), 1)

    def test_json_report_is_digest_bound_and_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub")
            b = _book(Path(td) / "b.epub", body="<p>alpha one.</p>")
            out = Path(td) / "report.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["verify", str(a), str(b), "--json", str(out)])
            self.assertEqual(rc, 0)
            envelope = json.loads(out.read_text(encoding="utf-8"))
            report = envelope["report"]
            self.assertEqual(envelope["tool"], "bindery")
            self.assertEqual(
                report["candidate"]["sha256"],
                hashlib.sha256(b.read_bytes()).hexdigest(),
            )
            self.assertTrue(report["text"]["coverage"]["markup_not_compared"])
            self.assertTrue(report["text"]["coverage"]["rendering_not_compared"])
            # The human summary stays bounded on stdout.
            self.assertIn("verdict:", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
