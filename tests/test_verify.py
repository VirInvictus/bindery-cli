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
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import _archive, _verify, cli
from bindery._audit_book import load_book
from bindery._graph import build_graph
from bindery._verify import VerifyRefused, compare_books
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


NCX_NS = 'xmlns="http://www.daisy.org/z3986/2005/ncx/"'


def _package(
    path: Path,
    docs: dict[str, str],
    *,
    ncx: str | None = None,
    nav: list[tuple[str, str]] | None = None,
    images: dict[str, bytes] | None = None,
) -> Path:
    """A book whose package, navigation, and documents sit in different
    folders. `docs` maps paths under OEBPS to bodies, in spine order."""
    entries: dict[str, str | bytes] = {
        f"OEBPS/{name}": _doc(body) for name, body in docs.items()
    }
    manifest = "".join(
        f'<item id="d{i}" href="{name}" media-type="application/xhtml+xml"/>'
        for i, name in enumerate(docs)
    )
    if ncx is not None:
        manifest += (
            '<item id="ncx" href="nav/toc.ncx" media-type="application/x-dtbncx+xml"/>'
        )
        entries["OEBPS/nav/toc.ncx"] = ncx
    if nav is not None:
        manifest += (
            '<item id="nav" href="nav/nav.xhtml" properties="nav" '
            'media-type="application/xhtml+xml"/>'
        )
        items = "".join(f'<li><a href="{h}">{label}</a></li>' for label, h in nav)
        entries["OEBPS/nav/nav.xhtml"] = _doc(
            f'<nav epub:type="toc"><ol>{items}</ol></nav>'
        )
    for i, (name, data) in enumerate((images or {}).items()):
        manifest += f'<item id="i{i}" href="{name}" media-type="image/png"/>'
        entries[f"OEBPS/{name}"] = data
    spine = "".join(f'<itemref idref="d{i}"/>' for i in range(len(docs)))
    version = "3.0" if nav is not None else "2.0"
    return build_epub(
        path,
        _opf(manifest, spine, version=version),
        entries,
        opf_path="OEBPS/content.opf",
    )


def _ncx(points: str, prefix: str = "") -> str:
    ns = f'xmlns:{prefix}="http://www.daisy.org/z3986/2005/ncx/"' if prefix else NCX_NS
    p = f"{prefix}:" if prefix else ""
    return (
        f'<?xml version="1.0"?><{p}ncx {ns} version="2005-1"><{p}head/>'
        f"<{p}docTitle><{p}text>Book</{p}text></{p}docTitle>"
        f"<{p}navMap>{points}</{p}navMap>"
        f"<{p}pageList><{p}pageTarget><{p}navLabel><{p}text>1</{p}text></{p}navLabel>"
        f'<{p}content src="../ch1.xhtml#p1"/></{p}pageTarget></{p}pageList></{p}ncx>'
    )


def _point(label: str, src: str, inner: str = "", prefix: str = "") -> str:
    p = f"{prefix}:" if prefix else ""
    return (
        f"<{p}navPoint><{p}navLabel><{p}text>{label}</{p}text></{p}navLabel>"
        f'<{p}content src="{src}"/>{inner}</{p}navPoint>'
    )


class _PairCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def strict(self, a: Path, b: Path) -> tuple[int, dict]:
        """The verify verb's exit code and report for one pair."""
        report = self.root / "report.json"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = cli.main(["verify", str(a), str(b), "--strict", "--json", str(report)])
        return rc, json.loads(report.read_text(encoding="utf-8"))["report"]


class TestTextOutsideBlocks(unittest.TestCase):
    """Text straight inside a container is a unit, as in a flattened book."""

    def units(self, body: str) -> list[tuple[str, str]]:
        page = f"<html><head><title>T</title></head><body>{body}</body></html>"
        collector = _verify._BlockCollector("a.xhtml", [100])
        collector.feed(page)
        collector.close()
        return [(unit.tag, unit.text) for unit in collector.units]

    def test_containers_bound_the_text(self):
        for body, expected in (
            ("<div>One <b>two</b><br/>three</div>", [("div", "One two three")]),
            ("<div>a<div>b</div>c</div>", [("div", t) for t in "abc"]),
            ("loose<p>in</p>after", [("div", "loose"), ("p", "in"), ("div", "after")]),
            ("<div><span>a</span> <span>b</span></div>", [("div", "a b")]),
            ("<p>one</p> <div> </div>", [("p", "one")]),
            ("<script>x()</script><style>p{}</style>", []),
            ("<li>a<p>b</p></li>", [("p", "b"), ("li", "a")]),
        ):
            with self.subTest(body):
                self.assertEqual(self.units(body.replace("<br/>", " ")), expected)

    def test_a_lost_passage_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            source, edited = (Path(directory) / name for name in ("a.epub", "b.epub"))
            kept, gone = "<div>The tide <i>turned</i>.</div>", "<div>Nobody saw.</div>"
            _package(source, {"ch1.xhtml": kept + gone})
            _package(edited, {"ch1.xhtml": kept.replace("<i>", "").replace("</i>", "")})
            report = _verify.compare_books(source, edited, strict=True)
        self.assertEqual(report["text"]["lost_total"], 1)
        self.assertEqual(report["markup"]["losses_total"], 1)


class TestNcxNavigation(_PairCase):
    """Issue #367: the EPUB 2 table of contents was never compared."""

    DOCS = {"ch1.xhtml": "<p>first words.</p>", "ch2.xhtml": "<p>second words.</p>"}
    TARGETS = [
        ("Chapter One", "OEBPS/ch1.xhtml"),
        ("Section", "OEBPS/ch1.xhtml"),
        ("Chapter Two", "OEBPS/ch2.xhtml"),
    ]

    def _points(self, prefix: str = "") -> str:
        section = _point("Section", "../ch1.xhtml#s", prefix=prefix)
        return _point("Chapter  One", "../ch1.xhtml", section, prefix) + _point(
            "Chapter Two", "../ch2.xhtml", prefix=prefix
        )

    def test_entries_pair_each_label_with_its_own_target(self):
        for prefix in ("", "ncx"):
            with self.subTest(prefix=prefix):
                book = _package(
                    self.root / f"a{prefix}.epub",
                    self.DOCS,
                    ncx=_ncx(self._points(prefix), prefix),
                )
                rows = _verify._nav_entries(load_book(book), "ncx")
                self.assertEqual([row[:2] for row in rows], self.TARGETS)
                self.assertEqual([row[2] for row in rows], [1, 2, 1])

    def test_a_dropped_or_retargeted_entry_gates(self):
        a = _package(self.root / "a.epub", self.DOCS, ncx=_ncx(self._points()))
        rc, report = self.strict(a, a)
        self.assertEqual((rc, report["verdict"]), (0, "identical"))
        self.assertEqual(report["nav"]["source_entries"], 3)
        for name, points in {
            "dropped": _point("Chapter One", "../ch1.xhtml")
            + _point("Chapter Two", "../ch2.xhtml"),
            "retargeted": self._points().replace("ch2.xhtml", "ch1.xhtml"),
        }.items():
            with self.subTest(name=name):
                b = _package(self.root / f"{name}.epub", self.DOCS, ncx=_ncx(points))
                rc, report = self.strict(a, b)
                self.assertEqual((rc, report["nav"]["lost_total"]), (1, 1))
        rc, report = self.strict(a, _package(self.root / "none.epub", self.DOCS))
        self.assertEqual((rc, report["nav"]["lost_total"]), (1, 3))

    def test_a_damaged_source_reads_like_its_repaired_copy(self):
        # Issue #385: the strict navigation trees report a document with a bare
        # "&" as unparsed, which would hide every entry a repair then lost.
        points = self._points().replace("Chapter Two", "Salt & Two")
        ncx = _ncx(points)
        nav = [("One", "../ch1.xhtml"), ("Salt & Two", "../ch2.xhtml")]
        for kind, damaged, fixed in (
            ("ncx", {"ncx": ncx}, {"ncx": ncx.replace(" & ", " &amp; ")}),
            (
                "nav",
                {"nav": nav},
                {"nav": [(label.replace("&", "&amp;"), href) for label, href in nav]},
            ),
        ):
            with self.subTest(kind=kind):
                a = _package(self.root / f"{kind}-a.epub", self.DOCS, **damaged)
                b = _package(self.root / f"{kind}-b.epub", self.DOCS, **fixed)
                self.assertFalse(build_graph(load_book(a))[kind]["parsed"])
                entries = _verify._nav_entries(load_book(a), kind)
                self.assertIn(("Salt & Two", "OEBPS/ch2.xhtml", 1), entries)
                self.assertEqual(_verify._nav_entries(load_book(b), kind), entries)
                rc, report = self.strict(a, b)
                self.assertEqual((rc, report["nav"]["lost_total"]), (0, 0))

    def test_a_textless_page_keeps_its_own_identity(self):
        # A plate has no text to align, so nothing maps it but its name.
        docs = {**self.DOCS, "plate.xhtml": '<div><img src="p.png" alt=""/></div>'}
        docs["ch1.xhtml"] = '<p>first words, <a href="plate.xhtml">plate</a>.</p>'
        a = _package(
            self.root / "a.epub", docs, ncx=_ncx(_point("Plate", "../plate.xhtml"))
        )
        rc, report = self.strict(a, a)
        self.assertEqual((rc, report["verdict"]), (0, "identical"))


class TestSplitBooks(_PairCase):
    """Issue #367: a clean split was reported as lost links."""

    SOURCE = {
        "intro.xhtml": '<p>Opening, <a href="text/ch1.xhtml#two">jump</a>.</p>',
        "text/ch1.xhtml": (
            '<h1>One</h1><p>First, <a href="../intro.xhtml">back</a>.</p>'
            '<h1 id="two">Two</h1><p>Second, <a href="../intro.xhtml">back again</a>.</p>'
            "<h1>Three</h1><p>Third.</p>"
        ),
    }

    def _split(self, **changes: str) -> dict[str, str]:
        return {
            "intro.xhtml": '<p>Opening, <a href="text/ch1-002.xhtml#two">jump</a>.</p>',
            "text/ch1-001.xhtml": (
                '<h1>One</h1><p>First, <a href="../intro.xhtml">back</a>.</p>'
            ),
            "text/ch1-002.xhtml": (
                '<h1 id="two">Two</h1>'
                '<p>Second, <a href="../intro.xhtml">back again</a>.</p>'
            ),
            "text/ch1-003.xhtml": "<h1>Three</h1><p>Third.</p>",
            **changes,
        }

    def _candidate(self, name: str, docs: dict[str, str]) -> Path:
        nav = [("Opening", "../intro.xhtml"), ("Two", "../text/ch1-002.xhtml")]
        return _package(self.root / name, docs, nav=nav)

    def setUp(self):
        super().setUp()
        nav = [("Opening", "../intro.xhtml"), ("Two", "../text/ch1.xhtml#two")]
        self.source = _package(self.root / "a.epub", self.SOURCE, nav=nav)

    def test_links_into_and_out_of_every_piece_are_preserved(self):
        rc, report = self.strict(self.source, self._candidate("b.epub", self._split()))
        self.assertEqual(rc, 0, report["links"])
        self.assertEqual(report["links"]["lost"], [])
        self.assertEqual(report["links"]["source_internal"], 3)
        self.assertEqual(report["nav"]["lost"], [])

    def test_links_the_split_really_broke_still_gate(self):
        for name, changes, source_doc in (
            (
                "outbound from a later piece",
                {
                    "text/ch1-002.xhtml": (
                        '<h1 id="two">Two</h1><p>Second, <a>back again</a>.</p>'
                    )
                },
                "OEBPS/text/ch1.xhtml",
            ),
            (
                "inbound to a missing file",
                {
                    "intro.xhtml": (
                        '<p>Opening, <a href="text/ch1.xhtml#two">jump</a>.</p>'
                    )
                },
                "OEBPS/intro.xhtml",
            ),
        ):
            with self.subTest(name=name):
                docs = self._split(**changes)
                rc, report = self.strict(self.source, self._candidate("b.epub", docs))
                self.assertEqual(rc, 1)
                (row,) = report["links"]["lost"]
                self.assertEqual(row["from_source_doc"], source_doc)

    def test_a_piece_without_text_belongs_to_the_page_it_was_cut_from(self):
        plate = '<div id="top"><img src="p.png" alt=""/></div>'
        link = '<p>See <a href="{}#top">the plate</a>.</p>'
        a = _package(
            self.root / "p1.epub",
            {
                "intro.xhtml": link.format("ch1.xhtml"),
                "ch1.xhtml": f"{plate}<h1>One</h1><p>First.</p>{plate}",
            },
        )
        pieces = {"ch1-1.xhtml": plate, "ch1-2.xhtml": "<h1>One</h1><p>First.</p>"}
        for target in ("ch1-1.xhtml", "ch1-3.xhtml"):
            docs = {"intro.xhtml": link.format(target), **pieces, "ch1-3.xhtml": plate}
            with self.subTest(target=target):
                rc, report = self.strict(a, _package(self.root / "p2.epub", docs))
                self.assertEqual((rc, report["links"]["lost"]), (0, []))
        # A page with no text beside a chapter that is still there is new.
        docs = {
            "intro.xhtml": link.format("new.xhtml"),
            "new.xhtml": plate,
            "ch1.xhtml": "<h1>One</h1><p>First.</p>",
        }
        rc, report = self.strict(a, _package(self.root / "p3.epub", docs))
        self.assertEqual((rc, report["links"]["lost_total"]), (1, 1))

    def test_a_document_that_only_moved_in_the_spine_is_still_mapped(self):
        docs = {
            "a.xhtml": '<p>Alpha <a href="b.xhtml">b</a>.</p><p>More alpha.</p>',
            "b.xhtml": '<p>Beta <a href="a.xhtml">a</a>.</p>',
        }
        a = _package(self.root / "m1.epub", docs)
        b = _package(self.root / "m2.epub", dict(reversed(docs.items())))
        rc, report = self.strict(a, b)
        self.assertEqual((rc, report["links"]["unmapped_links"]), (0, 0))


class TestMarkupScope(_PairCase):
    """Issue #367: void tags, nested formatting, and image-only blocks."""

    def _pair(self, before: str, after: str) -> tuple[int, dict]:
        a = _book(self.root / "a.epub", body=before)
        return self.strict(a, _book(self.root / "b.epub", body=after))

    def test_closing_a_void_tag_is_not_a_verse_loss(self):
        body = (
            '<section epub:type="verse"><p>one{0}two</p>{1}</section>'
            "<p>prose after.</p>"
        )
        for before in (("<br>", "<hr>"), ("<br></br>", "<img src='i.png' alt=''>")):
            after = ("<br/>", before[1].replace(">", "/>"))
            with self.subTest(before=before):
                rc, report = self._pair(body.format(*before), body.format(*after))
                self.assertEqual((rc, report["markup"]["losses"]), (0, []))
                self.assertEqual(report["markup"]["changed_units"], 0)

    def test_verse_survives_deep_nesting_and_real_loss_gates(self):
        deep = "<div>" * 80 + "<p>a line</p>" + "</div>" * 80
        verse = f'<section epub:type="z3998:verse">{deep}<p>last</p></section>'
        rc, report = self._pair(verse, verse.replace("z3998:verse", "chapter"))
        self.assertEqual(rc, 1)
        kinds = [row["kinds"] for row in report["markup"]["losses"]]
        self.assertEqual(kinds, [["verse-lost"], ["verse-lost"]])

    def test_losing_an_outer_tag_of_a_nested_pair_gates(self):
        for before, after, kind in (
            ("<code><em>x</em></code>", "<em>x</em>", "code-lost"),
            ("<code><em>x</em></code>", "<code>x</code>", "emphasis-lost"),
            ("<sup><i>x</i></sup>", "<i>x</i>", "sup-lost"),
        ):
            with self.subTest(before=before, after=after):
                rc, report = self._pair(f"<p>a {before}</p>", f"<p>a {after}</p>")
                self.assertEqual(rc, 1)
                self.assertEqual(report["markup"]["losses"][0]["kinds"], [kind])

    def test_alt_text_of_an_image_only_paragraph_gates(self):
        image = '<p>text</p><p><img src="i.png" alt="a  chart"/></p>'
        rc, report = self._pair(image, image)
        self.assertEqual((rc, report["verdict"]), (0, "identical"))
        rc, report = self._pair(image, image.replace("a  chart", ""))
        self.assertEqual(rc, 1)
        (row,) = report["text"]["lost"]
        self.assertEqual((row["kind"], row["text"]), ("image", "a chart"))

    def test_cover_alt_text_may_go_with_the_cover(self):
        # Cover changes are reported, never gated, and so is their alt text.
        def book(name: str, *pages: str, cover: str = "") -> Path:
            manifest = '<item id="p" href="p.png" media-type="image/png"/>'
            entries: dict[str, str | bytes] = {"p.png": PNG}
            for i, page in enumerate(pages):
                manifest += (
                    f'<item id="c{i}" href="c{i}.xhtml" '
                    'media-type="application/xhtml+xml"/>'
                )
                entries[f"c{i}.xhtml"] = _doc(page)
            spine = "".join(f'<itemref idref="c{i}"/>' for i in range(len(pages)))
            opf = _opf(manifest, spine, cover_meta=cover)
            return build_epub(self.root / name, opf, entries)

        page = '<p><img src="p.png" alt="Cover"/></p>'
        meta = '<meta name="cover" content="p"/>'
        for cover, expected in ((meta, (0, 0, 1)), ("", (1, 1, 0))):
            with self.subTest(cover=cover):
                a = book("a.epub", "<p>words.</p>", page, cover=cover)
                b = book("b.epub", "<p>words.</p>", cover=cover)
                rc, report = self.strict(a, b)
                text = report["text"]
                self.assertEqual(
                    (rc, text["lost_total"], text["cover_alt_lost"]), expected
                )
                self.assertEqual(report["verdict"], "loss" if rc else "changed")


class TestUnreadableImages(_PairCase):
    """Issue #367: a damaged image ended the compare in a traceback."""

    DOCS = {"ch1.xhtml": "<p>first words.</p>"}

    def _refusal(self, a: Path, b: Path) -> str:
        with self.assertRaises(VerifyRefused):
            compare_books(a, b)
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(cli.main(["verify", str(a), str(b)]), 1)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
        return err.getvalue()

    def test_a_corrupt_image_is_a_clean_refusal(self):
        data = bytes(range(256)) * 40
        good = _package(self.root / "a.epub", self.DOCS, images={"i.png": data})
        bad = self.root / "b.epub"
        with zipfile.ZipFile(good) as z:
            info = z.getinfo("OEBPS/i.png")
        blob = bytearray(good.read_bytes())
        start = info.header_offset + 30 + len(info.filename)
        blob[start : start + 24] = b"\xff" * 24
        bad.write_bytes(blob)
        for a, b in ((good, bad), (bad, good)):
            message = self._refusal(a, b)
            self.assertIn("OEBPS/i.png", message)
            self.assertIn("b.epub", message)

    def test_an_oversized_image_is_refused_unread(self):
        book = _package(self.root / "a.epub", self.DOCS, images={"i.png": PNG})
        with mock.patch.object(_archive, "MAX_BINARY_BYTES", len(PNG) - 1):
            self.assertIn("for one file of its kind", self._refusal(book, book))

    def test_multiplicity_reads_the_declared_package(self):
        # A stray package document stored first must not be the one counted.
        images = {"i.png": PNG, "j.png": PNG}
        a = _package(self.root / "a.epub", self.DOCS, images=images)
        b = self.root / "b.epub"
        with zipfile.ZipFile(a) as src, zipfile.ZipFile(b, "w") as dst:
            dst.writestr("mimetype", src.read("mimetype"))
            dst.writestr("old.opf", "<package/>")
            for name in src.namelist()[1:]:
                dst.writestr(name, src.read(name))
        report = compare_books(a, b)
        self.assertEqual(report["multiplicity"]["candidate_digests"], 1)
        self.assertEqual(report["multiplicity"]["changed_total"], 0)


if __name__ == "__main__":
    unittest.main()
