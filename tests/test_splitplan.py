"""The reviewed split contract (#290) and execution engine (#291):
plan authoring, strict validation refusals, and the engine's
mechanics -- whole-element cuts, byte-exact untouched entries, OPF
fan-out, fragment remapping -- over synthetic monolith fixtures."""

import copy
import io
import json
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import _splitengine, cli
from bindery._audit_book import load_book
from bindery._protection import ProtectedBook
from bindery._splitengine import split_book
from bindery._splitplan import (
    PlanError,
    draft_plan,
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
                "<nav ", "<nav xmlns:epub='http://www.idpf.org/2007/ops' "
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
        result = split_book(path, plan, docs=[doc], output=out)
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
                body(candidate_book.docs.get(o["path"], "")) for o in result.outputs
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
                split_book(source, plan, docs=["book.xhtml"], output=out)


class TestMultiDocumentPlans(unittest.TestCase):
    """The #292/#316 slice: a plan may name SEVERAL spine documents;
    reordering and duplicate docs stay refused."""

    def _two_flat_docs(self, path: Path) -> Path:
        body_a = "".join(
            f'<h1 id="a-ch{i}">Part {i}</h1><p>Doc one section {i} prose.</p>'
            for i in range(1, 3)
        )
        body_b = "".join(
            f'<h1 id="b-ch{i}">Appendix {i}</h1><p>Doc two section {i} prose.</p>'
            for i in range(1, 3)
        )
        opf = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
            'version="3.0" unique-identifier="id"><metadata/><manifest>'
            '<item id="d1" href="d1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="d2" href="d2.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="d1"/><itemref idref="d2"/></spine></package>'
        )
        return build_epub(
            path,
            opf,
            {
                "d1.xhtml": f"<html {XHTML_NS}><head><title>d1</title></head><body>{body_a}</body></html>",
                "d2.xhtml": f"<html {XHTML_NS}><head><title>d2</title></head><body>{body_b}</body></html>",
            },
            opf_path="book.opf",
        )

    def _plan_for(self, path: Path, docs: list[str]) -> dict:
        book = load_book(path)
        plan = {
            "plan_version": 1,
            "source_sha256": _file_sha(path),
            "created": "",
            "reviewer": "tester",
            "splits": [],
        }
        for n, doc in enumerate(docs):
            text = book.docs.get(doc, "")
            anchors, _partial = scan_heading_anchors(text)
            body = text.index("<body>") + len("<body>")
            boundaries = [
                {
                    "offset": a.offset,
                    "level": a.level,
                    "context": text[a.offset : a.offset + 60],
                    "title": a.text,
                    "approved": True,
                    "approver": "tester",
                    "note": "",
                }
                for a in anchors
                if a.level == 1 and a.offset > body
            ]
            plan["splits"].append(
                {
                    "doc": doc,
                    "output_stem": f"part{n + 1}",
                    "boundaries": boundaries,
                }
            )
        return plan

    def test_multi_doc_plan_validates_and_executes(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._two_flat_docs(Path(td) / "src.epub")
            plan = self._plan_for(path, ["d1.xhtml", "d2.xhtml"])
            book = load_book(path)
            docs = validate_plan(plan, source_sha256=_file_sha(path), book=book)
            self.assertEqual(docs, ["d1.xhtml", "d2.xhtml"])
            out = Path(td) / "candidate.epub"
            result = split_book(path, plan, docs=docs, output=out)
            # Two chapters per document: the second starts at the boundary.
            self.assertEqual(
                [o["title"] for o in result.outputs],
                ["Part 1", "Part 2", "Appendix 1", "Appendix 2"],
            )
            with zipfile.ZipFile(out) as z:
                names = set(z.namelist())
        self.assertNotIn("d1.xhtml", names)
        self.assertNotIn("d2.xhtml", names)
        self.assertIn("part1-001.xhtml", names)
        self.assertIn("part2-001.xhtml", names)

    def test_reordered_plan_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._two_flat_docs(Path(td) / "src.epub")
            plan = self._plan_for(path, ["d2.xhtml", "d1.xhtml"])
            book = load_book(path)
            with self.assertRaises(PlanError):
                validate_plan(plan, source_sha256=_file_sha(path), book=book)

    def test_duplicate_doc_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._two_flat_docs(Path(td) / "src.epub")
            plan = self._plan_for(path, ["d1.xhtml"])
            plan["splits"].append(dict(plan["splits"][0]))
            book = load_book(path)
            with self.assertRaises(PlanError):
                validate_plan(plan, source_sha256=_file_sha(path), book=book)

    def test_multi_doc_cross_references_remap(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._two_flat_docs(Path(td) / "src.epub")
            plan = self._plan_for(path, ["d1.xhtml", "d2.xhtml"])
            book = load_book(path)
            docs = validate_plan(plan, source_sha256=_file_sha(path), book=book)
            out = Path(td) / "candidate.epub"
            split_book(path, plan, docs=docs, output=out)
            with zipfile.ZipFile(out) as z:
                opf = z.read("book.opf").decode("utf-8")
        self.assertIn("d1-s001", opf)
        self.assertIn("d2-s001", opf)
        self.assertNotIn('idref="d1"', opf)
        self.assertNotIn('idref="d2"', opf)
        self.assertIn('href="part1-001.xhtml"', opf)
        self.assertIn('href="part2-001.xhtml"', opf)


def _page(body: str, head: str = "") -> str:
    return (
        f'<html {XHTML_NS} xmlns:epub="http://www.idpf.org/2007/ops">'
        f"<head><title>t</title>{head}</head><body>{body}</body></html>"
    )


class _SplitCase(unittest.TestCase):
    """Issue #368, driven through draft, check, split, and verify."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source.epub"
        self.output = self.root / "candidate.epub"

    def book(
        self,
        docs: dict[str, str],
        extra: dict[str, str | bytes] | None = None,
        *,
        package: str = "",
        opf_path: str = "OEBPS/content.opf",
    ) -> None:
        """`docs` are spine pages under OEBPS. `extra` members are stored
        and, when under OEBPS, declared by extension."""
        types = {
            ".ncx": "application/x-dtbncx+xml",
            ".css": "text/css",
            ".png": "image/png",
            ".otf": "font/otf",
        }
        manifest = "".join(
            f'<item id="d{i}" href="{name}" media-type="application/xhtml+xml"/>'
            for i, name in enumerate(docs)
        )
        for i, name in enumerate(extra or {}):
            if name.startswith("OEBPS/"):
                kind = types[os.path.splitext(name)[1]]
                manifest += f'<item id="x{i}" href="{name[6:]}" media-type="{kind}"/>'
        spine = "".join(f'<itemref idref="d{i}"/>' for i in range(len(docs)))
        opf = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
            'version="2.0" unique-identifier="id"><metadata/>'
            f"<manifest>{manifest}</manifest><spine>{spine}</spine>{package}</package>"
        )
        entries = {f"OEBPS/{name}": text for name, text in docs.items()}
        build_epub(self.source, opf, {**entries, **(extra or {})}, opf_path=opf_path)

    def plan(self, *docs: str) -> dict:
        """An approved plan with every boundary `plan draft` offers."""
        book = load_book(self.source)
        plan = None
        for doc in docs:
            draft = draft_plan(book, doc=doc, reviewer="tester")
            if plan is None:
                plan = draft
            else:
                plan["splits"] += draft["splits"]
        plan["source_sha256"] = _file_sha(self.source)
        for split in plan["splits"]:
            for boundary in split["boundaries"]:
                boundary.update(approved=True, approver="tester")
        return plan

    def split(self, *docs: str):
        plan = self.plan(*docs)
        planned = validate_plan(
            plan, source_sha256=_file_sha(self.source), book=load_book(self.source)
        )
        result = split_book(self.source, plan, docs=planned, output=self.output)
        with zipfile.ZipFile(self.output) as z:
            members = {
                name: z.read(name).decode("utf-8", "replace") for name in z.namelist()
            }
        return result, members

    def assert_verifies(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            rc = cli.main(["verify", str(self.source), str(self.output), "--strict"])
        self.assertEqual(rc, 0, out.getvalue())


class TestReferenceRemapping(_SplitCase):
    CHAPTER = (
        '<h1 id="sec1">One</h1><p><a href="ch1.xhtml#sec2">a</a> '
        '<a href="ch1.xhtml#sec1">b</a> <a href="#sec2">c</a> '
        '<a href="#sec1">d</a> <a href="#missing">e</a> '
        '<a href="ch1.xhtml#gone">f</a> <a href="../intro.xhtml">g</a></p>'
        '<h2 id="sec2">Two</h2><p><a href="ch1.xhtml#sec1">h</a> '
        '<a href="ch1.xhtml">i</a></p>'
    )

    def hrefs(self, text: str) -> list[str]:
        body = text[text.index("<body") :]
        return [part.split('"')[0] for part in body.split('href="')[1:]]

    def test_links_are_relative_to_the_file_that_holds_them(self):
        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            "<navPoint><navLabel><text>One</text></navLabel>"
            '<content src="../text/ch1.xhtml"/></navPoint>'
            "<navPoint><navLabel><text>Two</text></navLabel>"
            '<content src="../text/ch1.xhtml#sec2"/></navPoint></navMap></ncx>'
        )
        self.book(
            {
                "intro.xhtml": _page(
                    '<p><a href="text/ch1.xhtml#sec2">x</a> '
                    '<a href="text/other-ch1.xhtml#sec2">y</a></p>'
                ),
                "text/ch1.xhtml": _page(self.CHAPTER),
                "text/other-ch1.xhtml": _page(
                    '<p id="sec2"><a href="ch1.xhtml#sec2">z</a></p>'
                ),
            },
            {"OEBPS/nav/toc.ncx": ncx},
            package='<guide><reference type="text" href="text/ch1.xhtml#sec2"/></guide>',
        )
        result, members = self.split("OEBPS/text/ch1.xhtml")
        self.assertEqual(
            self.hrefs(members["OEBPS/intro.xhtml"]),
            ["text/ch1-002.xhtml#sec2", "text/other-ch1.xhtml#sec2"],
        )
        self.assertEqual(
            self.hrefs(members["OEBPS/text/other-ch1.xhtml"]), ["ch1-002.xhtml#sec2"]
        )
        self.assertEqual(
            self.hrefs(members["OEBPS/text/ch1-001.xhtml"]),
            [
                "ch1-002.xhtml#sec2",
                "ch1-001.xhtml#sec1",
                "ch1-002.xhtml#sec2",
                "#sec1",
                "#missing",
                "ch1-001.xhtml#gone",
                "../intro.xhtml",
            ],
        )
        self.assertEqual(
            self.hrefs(members["OEBPS/text/ch1-002.xhtml"]),
            ["ch1-001.xhtml#sec1", "ch1-001.xhtml"],
        )
        self.assertIn('src="../text/ch1-001.xhtml"', members["OEBPS/nav/toc.ncx"])
        self.assertIn('src="../text/ch1-002.xhtml#sec2"', members["OEBPS/nav/toc.ncx"])
        self.assertIn('href="text/ch1-002.xhtml#sec2"', members["OEBPS/content.opf"])
        # intro 1, other-ch1 1, first output 4, second output 2, ncx 2, guide 1
        self.assertEqual(result.references_rewritten, 11)
        self.assert_verifies()

    def test_two_planned_documents_may_share_an_id(self):
        body = (
            '<h1 id="top">{0} one</h1><p><a href="{1}.xhtml#mid">x</a> '
            '<a href="#mid">y</a></p><h1 id="mid">{0} two</h1>'
            '<p><a href="{1}.xhtml#top">z</a></p>'
        )
        self.book(
            {
                "a.xhtml": _page(body.format("Alpha", "b")),
                "b.xhtml": _page(body.format("Beta", "a")),
            }
        )
        result, members = self.split("OEBPS/a.xhtml", "OEBPS/b.xhtml")
        for here, there in (("a", "b"), ("b", "a")):
            self.assertEqual(
                self.hrefs(members[f"OEBPS/{here}-001.xhtml"]),
                [f"{there}-002.xhtml#mid", f"{here}-002.xhtml#mid"],
            )
            self.assertEqual(
                self.hrefs(members[f"OEBPS/{here}-002.xhtml"]),
                [f"{there}-001.xhtml#top"],
            )
        self.assertEqual(result.references_rewritten, 6)
        self.assert_verifies()

    def test_the_rest_of_the_package_keeps_its_bytes(self):
        page = _page("<h1>One</h1><p>a</p><h1>Two</h1><p>b</p>")
        opf = (
            "\ufeff<?xml version='1.0' encoding='utf-8'?>\n"
            '<opf:package xmlns:opf="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="id">\n <opf:metadata '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:creator opf:role="aut" opf:file-as="B, A">A B</dc:creator>'
            '<dc:identifier id="id" opf:scheme="ISBN">1</dc:identifier>'
            "</opf:metadata>\n <opf:manifest>\n"
            '  <!-- <opf:item id="c" href="c.xhtml"/> -->\n{0}'
            '  <opf:item id="c-s001" href="n.xhtml" '
            'media-type="application/xhtml+xml"/>\n'
            " </opf:manifest>\n <opf:spine>\n{1}"
            '  <opf:itemref idref="c-s001"/>\n </opf:spine>\n'
            ' <opf:guide><opf:reference type="text" title="T" href="{2}"/>'
            "</opf:guide>\n</opf:package>\n"
        )
        item = (
            "  <opf:item href='{1}' id='{0}' fallback=\"c-s001\" "
            'media-type="application/xhtml+xml"></opf:item>\n'
        )
        ref = '  <opf:itemref id="r" linear="no" idref="{}" properties="x"/>\n'
        build_epub(
            self.source,
            opf.format(item.format("c", "c.xhtml"), ref.format("c"), "c.xhtml"),
            {"c.xhtml": page, "n.xhtml": _page("<p>n</p>")},
        )
        _result, members = self.split("c.xhtml")
        items = item.format("c-s001x", "c-001.xhtml") + item.format(
            "c-s002", "c-002.xhtml"
        )
        refs = ref.format("c-s001x") + ref.format("c-s002").replace(
            ' id="r"', " "
        ).replace('properties="x"', "")
        self.assertEqual(members["content.opf"], opf.format(items, refs, "c-001.xhtml"))
        self.assert_verifies()

    def test_only_real_ids_and_real_links_count(self):
        self.book(
            {
                "ch1.xhtml": _page(
                    "<h1>One</h1><p data-id='two'>x <!-- <a id='two'/> --></p>"
                    '<script type="text/template">var s = \'<a id="two" href="ch1.xhtml#two">\';</script>'
                    "<p><a href='#two'>x</a> <a href='#a&amp;b'>y</a>"
                    " <a href='#caf%C3%A9'>z</a></p>"
                    "<h1>Two</h1><p xml:id='two'>y</p><p id='a&amp;b'>z</p>"
                    "<p><a name='caf\u00e9'></a>w <!-- href='#two' --></p>"
                )
            }
        )
        result, members = self.split("OEBPS/ch1.xhtml")
        first = members["OEBPS/ch1-001.xhtml"]
        for link in ("#two", "#a&amp;b", "#caf%C3%A9"):
            self.assertIn(f"<a href='ch1-002.xhtml{link}'>", first)
        self.assertIn('href="ch1.xhtml#two">\';</script>', first)
        self.assertEqual(result.references_rewritten, 3)

    def test_awkward_folder_names_stay_valid_urls(self):
        # The package folder is a prefix of the document's folder name.
        self.book(
            {
                "../OEBPS more/ch 1.xhtml": _page(
                    "<h1>One</h1><p>a</p><h1 id='t'>Two</h1><p>b</p>"
                ),
                "intro.xhtml": _page(
                    '<p><a href="../OEBPS%20more/ch%201.xhtml#t">x</a></p>'
                ),
            }
        )
        # build_epub stores the literal key, so give it its archive name.
        renamed = self.root / "renamed.epub"
        with zipfile.ZipFile(self.source) as a, zipfile.ZipFile(renamed, "w") as b:
            for name in a.namelist():
                b.writestr(name.replace("OEBPS/../", ""), a.read(name))
        os.replace(renamed, self.source)
        plan = self.plan("OEBPS more/ch 1.xhtml")
        self.assertEqual(plan["splits"][0]["output_stem"], "ch-1")
        split_book(self.source, plan, docs=[], output=self.output)
        with zipfile.ZipFile(self.output) as z:
            self.assertIn("OEBPS more/ch-1-002.xhtml", z.namelist())
            intro = z.read("OEBPS/intro.xhtml").decode()
            opf = z.read("OEBPS/content.opf").decode()
        self.assertEqual(self.hrefs(intro), ["../OEBPS%20more/ch-1-002.xhtml#t"])
        self.assertIn('href="../OEBPS%20more/ch-1-001.xhtml"', opf)
        self.assert_verifies()


class TestSplitSafety(_SplitCase):
    PAGE = _page("<h1>One</h1><p>a</p><h1>Two</h1><p>b</p>")
    ENCRYPTION = (
        '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
        'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
        '<enc:EncryptionMethod Algorithm="{}"/><enc:CipherData>'
        '<enc:CipherReference URI="{}"/></enc:CipherData></enc:EncryptedData>'
        "</encryption>"
    )
    SIGNATURE = (
        '<signatures xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/></signatures>'
    )

    def leftovers(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if p != self.source)

    def test_signed_and_encrypted_books_are_refused(self):
        aes = self.ENCRYPTION.format(
            "http://www.w3.org/2001/04/xmlenc#aes256-cbc", "OEBPS/ch1.xhtml"
        )
        for name, text in (
            ("META-INF/encryption.xml", aes),
            ("META-INF/signatures.xml", self.SIGNATURE),
        ):
            with self.subTest(name=name):
                self.book({"ch1.xhtml": self.PAGE}, {name: text})
                plan = self.plan("OEBPS/ch1.xhtml")
                with self.assertRaises(ProtectedBook):
                    split_book(self.source, plan, docs=[], output=self.output)
                self.assertEqual(self.leftovers(), [])

    def test_obfuscated_fonts_do_not_block_a_split(self):
        fonts = self.ENCRYPTION.format(
            "http://www.idpf.org/2008/embedding", "OEBPS/f.otf"
        )
        self.book(
            {"ch1.xhtml": self.PAGE},
            {"OEBPS/f.otf": b"\x00font", "META-INF/encryption.xml": fonts},
        )
        _result, members = self.split("OEBPS/ch1.xhtml")
        self.assertEqual(members["OEBPS/f.otf"], "\x00font")

    def test_a_failed_write_leaves_nothing_behind(self):
        self.book({"ch1.xhtml": self.PAGE})
        plan = self.plan("OEBPS/ch1.xhtml")
        for target in ("shutil.copyfileobj", "os.replace"):
            with (
                self.subTest(target=target),
                mock.patch.object(
                    getattr(_splitengine, target.split(".")[0]),
                    target.split(".")[1],
                    side_effect=OSError("disk full"),
                ),
                self.assertRaises(OSError),
            ):
                split_book(self.source, plan, docs=[], output=self.output)
            self.assertEqual(self.leftovers(), [])
        split_book(self.source, plan, docs=[], output=self.output)
        self.assertEqual(self.leftovers(), ["candidate.epub"])

    def test_the_same_split_writes_the_same_bytes(self):
        self.book({"ch1.xhtml": self.PAGE}, {"OEBPS/p.png": b"\x89PNG" * 9})
        first, _members = self.split("OEBPS/ch1.xhtml")
        digest = _file_sha(self.output)
        self.output.unlink()
        second, _members = self.split("OEBPS/ch1.xhtml")
        self.assertEqual(_file_sha(self.output), digest)
        self.assertEqual(
            (first.candidate_sha256, second.candidate_sha256), (digest,) * 2
        )
        self.assertEqual(first.untouched_entries, 3)

    def test_the_command_refuses_in_one_line(self):
        self.book({"ch1.xhtml": self.PAGE}, {"META-INF/signatures.xml": self.SIGNATURE})
        plan = self.root / "plan.json"
        plan.write_text(json.dumps(self.plan("OEBPS/ch1.xhtml")), encoding="utf-8")
        err = io.StringIO()
        argv = ["split", "--plan", str(plan), str(self.source)]
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = cli.main(
                [
                    *argv,
                    "--output",
                    str(self.output),
                    "--json",
                    str(self.root / "r.json"),
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1, err.getvalue())
        self.assertIn("signed", err.getvalue())
        self.assertFalse(self.output.exists())


class TestBoundaryPlacement(_SplitCase):
    def check(self, plan: dict) -> None:
        validate_plan(
            plan, source_sha256=_file_sha(self.source), book=load_book(self.source)
        )

    def boundary(self, plan: dict, offset: object) -> dict:
        changed = copy.deepcopy(plan)
        text = load_book(self.source).docs["OEBPS/ch1.xhtml"]
        row = changed["splits"][0]["boundaries"][0]
        row.update(offset=offset, context=text[int(offset) : int(offset) + 8])
        return changed

    def test_uppercase_headings_draft_check_and_split(self):
        self.book({"ch1.xhtml": _page("<H1>Start</H1><p>1</p><H2>Second</H2><p>2</p>")})
        result, members = self.split("OEBPS/ch1.xhtml")
        self.assertEqual([o["title"] for o in result.outputs], ["Start", "Second"])
        self.assertIn("<body><H2>Second</H2>", members["OEBPS/ch1-002.xhtml"])

    def test_boundaries_outside_or_at_the_start_of_the_body_are_refused(self):
        page = _page("<!-- c --> <h1>One</h1><p>a <b>c</b></p><h1>Two</h1><p>b</p>")
        page += "<!-- <h1>After</h1> -->"
        self.book({"ch1.xhtml": page.replace("<title>t", "<title>\u0130")})
        plan = self.plan("OEBPS/ch1.xhtml")
        self.check(plan)
        text = load_book(self.source).docs["OEBPS/ch1.xhtml"]
        for offset, reason in (
            (text.index("<h1>One"), "empty first chapter"),
            (0, "outside the document body"),
            (text.index("<h1>After"), "outside the document body"),
            (text.index("<b>c"), "start tag of a block"),
            (True, "positive integer"),
        ):
            with (
                self.subTest(offset=offset),
                self.assertRaisesRegex(PlanError, reason),
            ):
                self.check(self.boundary(plan, offset))

    def test_the_navigation_document_is_never_split(self):
        source = _monolith(self.source)
        book = load_book(source)
        with self.assertRaisesRegex(PlanError, "navigation document"):
            draft_plan(book, doc="nav.xhtml")
        plan, _ = _approved_plan(source)
        plan["splits"][0]["doc"] = "nav.xhtml"
        with self.assertRaisesRegex(PlanError, "navigation document"):
            validate_plan(plan, source_sha256=_file_sha(source), book=book)

    def test_nested_headings_are_left_out_and_refused(self):
        self.book(
            {
                "ch1.xhtml": _page(
                    "<h1>One</h1><p>a<br/>b</p><h1>Two</h1>"
                    '<div class="chapter"><h2>Inner</h2><p>c</p></div>'
                    "<section><h2>Also inner</h2></section><h1>Three</h1><p>d</p>"
                )
            }
        )
        plan = self.plan("OEBPS/ch1.xhtml")
        titles = [b["title"] for b in plan["splits"][0]["boundaries"]]
        self.assertEqual(titles, ["Two", "Three"])
        self.assertEqual(plan["nested_headings_skipped"], 2)
        text = load_book(self.source).docs["OEBPS/ch1.xhtml"]
        with self.assertRaisesRegex(PlanError, "inside a <div>"):
            self.check(self.boundary(plan, text.index("<h2>Inner")))
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(
                ["plan", "draft", str(self.source), "--doc", "OEBPS/ch1.xhtml"]
                + ["--json", str(self.root / "plan.json")]
            )
        self.assertEqual(rc, 0)
        self.assertIn("2 heading(s) skipped", out.getvalue())


if __name__ == "__main__":
    unittest.main()
