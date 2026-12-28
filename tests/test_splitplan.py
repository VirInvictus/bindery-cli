"""The reviewed split contract (#290) and execution engine (#291):
plan authoring, strict validation refusals, and the engine's
mechanics -- whole-element cuts, byte-exact untouched entries, OPF
fan-out, fragment remapping -- over synthetic monolith fixtures."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from bindery._audit_book import load_book
from bindery._splitengine import split_book
from bindery._splitplan import (
    PlanError,
    draft_plan,
    load_plan,
    scan_heading_anchors,
    validate_plan,
)
from tests.helpers import build_epub

XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def _monolith(path: Path, *, chapters: int = 3) -> Path:
    """One spine document holding several h1 chapters, plus a second
    document that links into it by fragment."""
    body = "".join(
        f'<h1 id="ch{i}">Chapter {i}</h1><p>Body of chapter {i} with real prose.</p>'
        for i in range(1, chapters + 1)
    )
    other = (
        f"<html {XHTML_NS}><head><title>other</title></head><body>"
        f"<p>See <a href='book.xhtml#ch2'>chapter two</a>.</p></body></html>"
    )
    opf = (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        'version="3.0" unique-identifier="id"><metadata/><manifest>'
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        '<item id="book" href="book.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="other" href="other.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="css" href="styles.css" media-type="text/css"/>'
        '</manifest><spine><itemref idref="nav"/><itemref idref="book"/>'
        '<itemref idref="other"/></spine></package>'
    )
    nav = (
        f"<html {XHTML_NS}><head><title>t</title></head><body>"
        "<nav epub:type='toc'><ol><li><a href='book.xhtml#ch1'>Chapter 1</a></li></ol></nav>"
        "</body></html>"
    )
    return build_epub(
        path,
        opf,
        {
            "book.xhtml": f"<html {XHTML_NS}><head><title>t</title></head><body>{body}</body></html>",
            "other.xhtml": other,
            "nav.xhtml": nav.replace(
                "<nav ", f"<nav xmlns:epub='http://www.idpf.org/2007/ops' "
            ),
            "styles.css": "body { margin: 0; }",
        },
        opf_path="book.opf",
    )


def _file_sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _approved_plan(
    path: Path, *, drop: int | None = None, approve: bool = True
) -> tuple[dict, Path]:
    book = load_book(path)
    draft = draft_plan(book, doc="book.xhtml", reviewer="tester")
    boundaries = draft["splits"][0]["boundaries"]
    if drop is not None:
        boundaries = boundaries[:drop]
    draft["splits"][0]["boundaries"] = boundaries
    for b in boundaries:
        b["approved"] = approve
        b["approver"] = "tester" if approve else ""
    draft["source_sha256"] = _file_sha(path)
    return draft, path


class TestAuthoring(unittest.TestCase):
    def test_draft_offers_unapproved_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            path = _monolith(Path(td) / "a.epub")
            book = load_book(path)
            draft = draft_plan(book, doc="book.xhtml")
            boundaries = draft["splits"][0]["boundaries"]
        # The document's first heading is its START, not a split point
        # (a boundary there would cut an empty first chapter), so three
        # chapters offer two boundaries.
        self.assertEqual(len(boundaries), 2)
        self.assertTrue(all(b["approved"] is False for b in boundaries))
        self.assertTrue(all(b["context"] for b in boundaries))

    def test_scanner_offsets_point_at_heading_starts(self):
        with tempfile.TemporaryDirectory() as td:
            path = _monolith(Path(td) / "a.epub")
            book = load_book(path)
            text = book.docs["book.xhtml"]
            anchors, partial = scan_heading_anchors(text)
        self.assertFalse(partial)
        for anchor in anchors:
            self.assertTrue(text[anchor.offset :].lower().startswith("<h1"))

    def test_draft_refuses_a_non_spine_doc(self):
        with tempfile.TemporaryDirectory() as td:
            path = _monolith(Path(td) / "a.epub")
            book = load_book(path)
            with self.assertRaises(PlanError):
                draft_plan(book, doc="not-there.xhtml")


class TestValidation(unittest.TestCase):
    def test_sha_binding_refuses_other_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            path = _monolith(Path(td) / "a.epub")
            plan, _ = _approved_plan(path)
            book = load_book(path)
            with self.assertRaises(PlanError):
                validate_plan(plan, source_sha256="deadbeef" * 8, book=book)
            validate_plan(plan, source_sha256=_file_sha(path), book=book)

    def test_unapproved_boundary_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            path = _monolith(Path(td) / "a.epub")
            plan, _ = _approved_plan(path, approve=False)
            book = load_book(path)
            with self.assertRaises(PlanError):
                validate_plan(plan, source_sha256=_file_sha(path), book=book)

    def test_hand_edited_context_fingerprint_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            path = _monolith(Path(td) / "a.epub")
            plan, _ = _approved_plan(path)
            plan["splits"][0]["boundaries"][0]["context"] = "<h1 id='lied'>"
            book = load_book(path)
            with self.assertRaises(PlanError):
                validate_plan(plan, source_sha256=_file_sha(path), book=book)

    def test_multi_doc_plan_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            path = _monolith(Path(td) / "a.epub")
            plan, _ = _approved_plan(path)
            book = load_book(path)
            plan["splits"].append(dict(plan["splits"][0]))
            with self.assertRaises(PlanError):
                validate_plan(plan, source_sha256=_file_sha(path), book=book)

    def test_bad_stem_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            path = _monolith(Path(td) / "a.epub")
            plan, _ = _approved_plan(path)
            plan["splits"][0]["output_stem"] = "bad stem!"
            book = load_book(path)
            with self.assertRaises(PlanError):
                validate_plan(plan, source_sha256=_file_sha(path), book=book)


class TestExecution(unittest.TestCase):
    def _run(self, td: str) -> tuple[Path, Path, object, object]:
        path = _monolith(Path(td) / "src.epub")
        plan, _ = _approved_plan(path)
        book = load_book(path)
        doc = validate_plan(plan, source_sha256=_file_sha(path), book=book)
        out = Path(td) / "candidate.epub"
        result = split_book(path, plan, doc=doc, output=out)
        return path, out, plan, result

    def test_candidate_exists_and_carries_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            source, out, _plan, result = self._run(td)
            self.assertTrue(out.is_file())
            self.assertGreaterEqual(len(result.outputs), 3)
            self.assertTrue(result.candidate_sha256)
            with zipfile.ZipFile(out) as z:
                names = z.namelist()
            for output in result.outputs:
                self.assertIn(output["path"], names)

    def test_original_document_gone_outputs_present(self):
        with tempfile.TemporaryDirectory() as td:
            source, out, _plan, result = self._run(td)
            with zipfile.ZipFile(out) as z:
                names = set(z.namelist())
        self.assertNotIn("book.xhtml", names)
        self.assertIn("nav.xhtml", names)
        self.assertIn("other.xhtml", names)

    def test_text_content_preserved_across_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            source, out, _plan, result = self._run(td)
            with zipfile.ZipFile(source) as z:
                original = z.read("book.xhtml").decode("utf-8")
            with zipfile.ZipFile(out) as z:
                joined = "".join(
                    z.read(o["path"]).decode("utf-8") for o in result.outputs
                )
            from bindery._audit_book import load_book

            original_book = load_book(source)
            candidate_book = load_book(out)
            for i in range(1, 4):
                self.assertIn(f"Chapter {i}", joined)
                self.assertIn(f"Body of chapter {i}", joined)
            # The visible reading surface is preserved exactly: the
            # outputs' concatenated visible text equals the original's.
            original_visible = original_book.docs.get("book.xhtml", "")
            import re as _re

            def body(text: str) -> str:
                lower = text.lower()
                start = lower.find("<body")
                start = lower.find(">", start) + 1
                end = lower.rfind("</body>")
                return _re.sub(r"<[^>]+>", "", text[start:end])

            candidate_visible = "".join(
                body(candidate_book.docs.get(o["path"], ""))
                for o in result.outputs
            )
            self.assertEqual(body(original_visible), candidate_visible)

    def test_cross_document_fragment_remap(self):
        with tempfile.TemporaryDirectory() as td:
            source, out, plan, result = self._run(td)
            with zipfile.ZipFile(out) as z:
                other = z.read("other.xhtml").decode("utf-8")
        # the 'book.xhtml#ch2' link must now name an output file, not book.xhtml
        self.assertNotIn("book.xhtml#ch2", other)
        self.assertIn("#ch2", other)

    def test_opf_fans_out_manifest_and_spine(self):
        with tempfile.TemporaryDirectory() as td:
            source, out, _plan, result = self._run(td)
            with zipfile.ZipFile(out) as z:
                opf = z.read("book.opf").decode("utf-8")
        self.assertNotIn('id="book"', opf)
        self.assertIn("book-s001", opf)
        self.assertIn("book-s002", opf)
        self.assertNotIn('idref="book"', opf)
        self.assertIn('idref="book-s001"', opf)

    def test_untouched_entries_are_byte_identical(self):
        with tempfile.TemporaryDirectory() as td:
            source, out, _plan, result = self._run(td)
            with zipfile.ZipFile(source) as zs, zipfile.ZipFile(out) as zo:
                for name in ("mimetype", "styles.css"):
                    self.assertEqual(zs.read(name), zo.read(name))
            # other.xhtml is NOT byte-identical: the fragment remap
            # rewrote its link to the output holding chapter two.
            with zipfile.ZipFile(source) as zs, zipfile.ZipFile(out) as zo:
                self.assertNotEqual(zs.read("other.xhtml"), zo.read("other.xhtml"))

    def test_existing_output_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            source, out, plan, _result = self._run(td)
            with self.assertRaises(ValueError):
                split_book(source, plan, doc="book.xhtml", output=out)


if __name__ == "__main__":
    unittest.main()
