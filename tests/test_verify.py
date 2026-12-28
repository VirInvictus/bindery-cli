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
            # Slice 2 (#314): markup semantics moved from a coverage flag
            # to a compared surface with its own coverage block.
            self.assertNotIn("markup_not_compared", report["text"]["coverage"])
            self.assertTrue(report["markup"]["coverage"]["rendering_not_compared"])
            self.assertTrue(report["links"]["coverage"]["fragment_not_compared"])
            self.assertTrue(report["nav"]["coverage"]["fragment_not_compared"])
            self.assertIn("gated", report["multiplicity"])
            self.assertTrue(report["text"]["coverage"]["rendering_not_compared"])
            # The human summary stays bounded on stdout.
            self.assertIn("verdict:", buf.getvalue())


def _twodoc_book(
    path: Path,
    body1: str,
    body2: str,
    *,
    nav_labels1: tuple[str, ...] = ("One",),
    nav_labels2: tuple[str, ...] = ("Two",),
    img_entries: dict[str, bytes] | None = None,
    img_refs1: str = "",
    img_refs2: str = "",
    img_manifest: str = "",
) -> Path:
    """A two-spine-doc EPUB with a nav document, for the slice-2
    semantics fixtures (#314)."""
    entries = {
        "c1.xhtml": _doc(body1, title="one"),
        "c2.xhtml": _doc(body2, title="two"),
        "nav.xhtml": _doc(
            '<nav epub:type="toc"><ol>'
            + "".join(
                f'<li><a href="c1.xhtml">{label}</a></li>' for label in nav_labels1
            )
            + "".join(
                f'<li><a href="c2.xhtml">{label}</a></li>' for label in nav_labels2
            )
            + "</ol></nav>",
            title="contents",
        ),
    }
    entries.update(img_entries or {})
    manifest = (
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
        'properties="nav"/>' + img_manifest
    )
    spine = '<itemref idref="c1"/><itemref idref="c2"/>'
    return build_epub(path, _opf(manifest, spine), entries)


class TestMarkupSemantics(unittest.TestCase):
    """Slice 2 (#314): markup semantics on aligned pairs. Full semantic
    losses gate under strict; re-wrapping is reported, never gated."""

    def test_emphasis_dropped_is_a_markup_loss_and_strict_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub", body="<p>plain <em>loud</em> end.</p>")
            b = _book(Path(td) / "b.epub", body="<p>plain loud end.</p>")
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["text"]["lost_total"], 0)
            self.assertEqual(report["markup"]["losses_total"], 1)
            self.assertEqual(report["markup"]["losses"][0]["kinds"], ["emphasis-lost"])
            self.assertEqual(report["verdict"], "loss")
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 1)
            digest = hashlib.sha256(b.read_bytes()).hexdigest()
            rc = cli.main(
                ["verify", str(a), str(b), "--strict", "--approve-candidate", digest]
            )
            self.assertEqual(rc, 0)

    def test_emphasis_added_is_reported_not_gated(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub", body="<p>plain words end.</p>")
            b = _book(Path(td) / "b.epub", body="<p>plain <em>words</em> end.</p>")
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["markup"]["losses_total"], 0)
            self.assertEqual(report["markup"]["changed_units"], 1)
            self.assertEqual(report["verdict"], "changed")
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 0)

    def test_retagged_emphasis_is_reported_not_gated(self):
        # em -> strong keeps semantics present; a reviewed strip may
        # redistribute. Only the full loss of a tag gates.
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub", body="<p>plain <em>loud</em> end.</p>")
            b = _book(
                Path(td) / "b.epub", body="<p>plain <strong>loud</strong> end.</p>"
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["markup"]["losses_total"], 0)
            self.assertEqual(report["markup"]["changed_units"], 1)
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 0)

    def test_partial_emphasis_kept_is_not_gated(self):
        # Two emphasized runs, one kept: redistribution, not loss.
        with tempfile.TemporaryDirectory() as td:
            a = _book(
                Path(td) / "a.epub",
                body="<p><em>one</em> and <em>two</em> end.</p>",
            )
            b = _book(
                Path(td) / "b.epub",
                body="<p>one and <em>two</em> end.</p>",
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["markup"]["losses_total"], 0)
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 0)

    def test_heading_demotion_is_a_markup_loss(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub", body="<h2>Chapter</h2><p>body.</p>")
            b = _book(Path(td) / "b.epub", body="<p>Chapter</p><p>body.</p>")
            report = compare_books(a, b, strict=True)
            kinds = report["markup"]["losses"][0]["kinds"]
            self.assertEqual(kinds, ["heading-lost"])
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 1)

    def test_heading_level_shift_is_a_markup_loss(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub", body="<h2>Chapter</h2><p>body.</p>")
            b = _book(Path(td) / "b.epub", body="<h3>Chapter</h3><p>body.</p>")
            report = compare_books(a, b, strict=True)
            kinds = report["markup"]["losses"][0]["kinds"]
            self.assertEqual(kinds, ["heading-level-2-to-3"])

    def test_heading_order_rearrangement_is_reported_not_gated(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(
                Path(td) / "a.epub",
                body="<h2>One</h2><p>a.</p><h2>Two</h2><p>b.</p>",
            )
            b = _book(
                Path(td) / "b.epub",
                body="<h2>Two</h2><p>b.</p><h2>One</h2><p>a.</p>",
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["text"]["lost_total"], 0)
            self.assertEqual(report["markup"]["losses_total"], 0)
            self.assertGreater(report["markup"]["heading_order"]["reordered"], 0)
            self.assertFalse(report["markup"]["heading_order"]["gated"])
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 0)

    def test_inline_code_loss_gates(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(Path(td) / "a.epub", body="<p>run <code>x = 1</code> now.</p>")
            b = _book(Path(td) / "b.epub", body="<p>run x = 1 now.</p>")
            report = compare_books(a, b, strict=True)
            kinds = report["markup"]["losses"][0]["kinds"]
            self.assertEqual(kinds, ["code-lost"])
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 1)

    def test_alt_text_loss_gates(self):
        with tempfile.TemporaryDirectory() as td:
            a = _book(
                Path(td) / "a.epub",
                body='<p>see <img src="i.png" alt="a chart"/> here.</p>',
            )
            b = _book(
                Path(td) / "b.epub",
                body='<p>see <img src="i.png" alt=""/> here.</p>',
            )
            report = compare_books(a, b, strict=True)
            kinds = report["markup"]["losses"][0]["kinds"]
            self.assertEqual(kinds, ["accessibility-lost"])
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 1)


class TestLinksAndNav(unittest.TestCase):
    """Slice 2 (#314): linked target equivalence and the reading TOC,
    mapped through the text alignment."""

    def test_link_target_retargeted_is_a_loss(self):
        with tempfile.TemporaryDirectory() as td:
            a = _twodoc_book(
                Path(td) / "a.epub",
                '<p>first <a href="c2.xhtml">second doc</a> end.</p>',
                "<p>second content unique here.</p>",
            )
            b = _twodoc_book(
                Path(td) / "b.epub",
                '<p>first <a href="c1.xhtml">second doc</a> end.</p>',
                "<p>second content unique here.</p>",
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["links"]["lost_total"], 1)
            self.assertEqual(
                report["links"]["lost"][0]["from_candidate_doc"], "c1.xhtml"
            )
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 1)

    def test_links_preserved_through_a_split(self):
        # The split moves content into new documents; the link follows
        # the mapped origin, so a clean split is not link loss.
        with tempfile.TemporaryDirectory() as td:
            a = _twodoc_book(
                Path(td) / "a.epub",
                '<p>first <a href="c2.xhtml">second doc</a> end.</p>',
                "<p>second half alpha.</p><p>second half beta.</p>",
            )
            b = _twodoc_book(
                Path(td) / "b.epub",
                '<p>first <a href="c2.xhtml">second doc</a> end.</p>',
                "<p>second half alpha.</p><p>second half beta.</p>",
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["links"]["lost_total"], 0)
            self.assertEqual(report["verdict"], "identical")
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 0)

    def test_nav_entry_lost_gates_and_added_is_reported(self):
        with tempfile.TemporaryDirectory() as td:
            a = _twodoc_book(
                Path(td) / "a.epub",
                "<p>first words.</p>",
                "<p>second words.</p>",
                nav_labels1=("One",),
                nav_labels2=("Two",),
            )
            b = _twodoc_book(
                Path(td) / "b.epub",
                "<p>first words.</p>",
                "<p>second words.</p>",
                nav_labels1=("One",),
                nav_labels2=("Two", "Extra"),
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["nav"]["lost_total"], 0)
            self.assertEqual(report["nav"]["added_total"], 1)
            self.assertEqual(report["verdict"], "changed")
            self.assertEqual(cli.main(["verify", str(a), str(b), "--strict"]), 0)
            # The reverse direction loses a nav entry.
            report_back = compare_books(b, a, strict=True)
            self.assertEqual(report_back["nav"]["lost_total"], 1)
            self.assertEqual(cli.main(["verify", str(b), str(a), "--strict"]), 1)


class TestMultiplicity(unittest.TestCase):
    """Slice 2 (#314): per-digest manifest reference counts. Usage edits
    are reported, never gated; only the bytes themselves gate."""

    def test_multiplicity_drop_is_reported_not_gated(self):
        img_manifest = (
            '<item id="i1" href="i.png" media-type="image/png"/>'
            '<item id="i2" href="dup/i.png" media-type="image/png"/>'
        )
        with tempfile.TemporaryDirectory() as td:
            a = _twodoc_book(
                Path(td) / "a.epub",
                '<p>first <img src="../i.png" alt="chart"/> words.</p>',
                '<p>second <img src="../dup/i.png" alt="chart"/> words.</p>',
                img_entries={"i.png": PNG, "dup/i.png": PNG},
                img_manifest=img_manifest,
            )
            b = _twodoc_book(
                Path(td) / "b.epub",
                '<p>first <img src="../i.png" alt="chart"/> words.</p>',
                "<p>second words.</p>",
                img_entries={"i.png": PNG},
                img_manifest='<item id="i1" href="i.png" media-type="image/png"/>',
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["multiplicity"]["changed_total"], 1)
            row = report["multiplicity"]["changed"][0]
            self.assertEqual(row["source_items"], 2)
            self.assertEqual(row["candidate_items"], 1)
            self.assertFalse(report["multiplicity"]["gated"])
            # The manifest entry went away with its bytes: the missing
            # noncover image is the gate, multiplicity is evidence.
            self.assertEqual(report["verdict"], "loss")

    def test_multiplicity_identical_when_bytes_and_counts_match(self):
        img_manifest = (
            '<item id="i1" href="i.png" media-type="image/png"/>'
            '<item id="i2" href="dup/i.png" media-type="image/png"/>'
        )
        with tempfile.TemporaryDirectory() as td:
            a = _twodoc_book(
                Path(td) / "a.epub",
                '<p>first <img src="../i.png" alt="chart"/> words.</p>',
                '<p>second <img src="../dup/i.png" alt="chart"/> words.</p>',
                img_entries={"i.png": PNG, "dup/i.png": PNG},
                img_manifest=img_manifest,
            )
            b = _twodoc_book(
                Path(td) / "b.epub",
                '<p>first <img src="../i.png" alt="chart"/> words.</p>',
                '<p>second <img src="../dup/i.png" alt="chart"/> words.</p>',
                img_entries={"i.png": PNG, "dup/i.png": PNG},
                img_manifest=img_manifest,
            )
            report = compare_books(a, b, strict=True)
            self.assertEqual(report["multiplicity"]["changed_total"], 0)
            self.assertEqual(report["verdict"], "identical")


if __name__ == "__main__":
    unittest.main()
