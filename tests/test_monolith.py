"""Splitting a long document without usable headings (#292): the evidence, cuts
at any block, continuations, the wrapper, and leaving a book as it is."""

import json
import unittest
import zipfile

from bindery._audit_book import load_book
from bindery._splitplan import scan_document
from bindery._verify import compare_books
from tests.corpus import CORPUS, Page, Sample, chapter_entries
from tests.test_structure import StructureCase


def prose(name: str, count: int = 3) -> str:
    return "".join(
        f'<p class="body">{name} paragraph {n} ends here.</p>' for n in range(count)
    )


class MonolithCase(StructureCase):
    def book(self, body: str, **options) -> None:
        options.setdefault("nav", [("Start", "all.xhtml")])
        Sample([Page("all.xhtml", body, "All")], **options).write(self.source)
        self.text = load_book(self.source).docs["OEBPS/all.xhtml"]

    def draft_blocks(self) -> dict:
        code, self.drafted, err = self.run_cli(
            *("plan", "draft", self.source, "--doc", "OEBPS/all.xhtml", "--blocks"),
            *("--json", self.plan_path),
        )
        self.assertEqual(code, 0, err)
        return json.loads(self.plan_path.read_text())

    def cut(self, marker: str, **values) -> dict:
        """An approved boundary at the block that `marker` opens."""
        offset = self.text.index(marker)
        row = {"offset": offset, "context": self.text[offset : offset + 40]}
        return row | {"title": "", "approved": True, "approver": "Sam"} | values

    def plan(self, *boundaries: dict, **values) -> None:
        plan = self.draft_blocks()
        plan["splits"][0] |= {"boundaries": list(boundaries), **values}
        self.plan_path.write_text(json.dumps(plan))

    def split(self, *boundaries: dict) -> dict:
        self.plan(*boundaries)
        code, self.checked, err = self.run_cli(
            "plan", "check", self.plan_path, self.source
        )
        self.assertEqual(code, 0, err)
        receipt = self.root / "receipt.json"
        code, _out, err = self.run_cli(
            *("split", "--plan", self.plan_path, self.source),
            *("--output", self.output, "--json", receipt),
        )
        self.assertEqual(code, 0, err)
        with zipfile.ZipFile(self.output) as archive:
            self.files = {
                name: archive.read(name).decode("utf-8", "replace")
                for name in archive.namelist()
            }
        report = compare_books(self.source, self.output, strict=True)
        self.assertEqual(report["text"]["lost_total"], 0)
        self.assertNotEqual(report["verdict"], "loss", report)
        self.assert_valid()
        return json.loads(receipt.read_text())["result"]

    def denied(self, reason: str) -> None:
        for argv in (
            ("plan", "check", self.plan_path, self.source),
            ("split", "--plan", self.plan_path, self.source, "--output", self.output),
        ):
            code, _out, err = self.run_cli(*argv)
            self.assertEqual(code, 1)
            self.assertIn(reason, err)
        self.assertFalse(self.output.exists())


class TestCuts(MonolithCase):
    def test_chapters_and_continuations_without_headings(self):
        self.book(
            '<p class="big">ONE</p>'
            + prose("First", 4)
            + '<p class="big" id="two">TWO</p>'
            + prose("Second"),
            nav=[("One", "all.xhtml"), ("Two", "all.xhtml#two")],
        )
        draft = self.draft_blocks()
        self.assertEqual(draft["splits"][0]["boundaries"], [])
        evidence = draft["evidence"]
        self.assertEqual(
            evidence["patterns"],
            [{"element": "p.body", "count": 7}, {"element": "p.big", "count": 2}],
        )
        self.assertFalse(evidence["blocks"][0]["can_cut"])
        self.assertEqual(evidence["blocks"][5]["contents_entries"], ["Two"])
        self.assertIn("contents entry", self.drafted)
        result = self.split(
            self.cut('<p class="body">First paragraph 2', kind="continuation"),
            self.cut('<p class="big" id="two"', title="Two"),
        )
        self.assertEqual(
            [(row["title"], row["continues"]) for row in result["outputs"]],
            [("Part 1", None), ("", "OEBPS/all-001.xhtml"), ("Two", None)],
        )
        self.assertIn("all-002.xhtml  (continues)", self.checked)
        self.assertIn("contents: Two", self.checked)
        self.assertIn('href="all-003.xhtml#two"', self.files["OEBPS/nav.xhtml"])

    def test_the_wrapper_is_repeated(self):
        self.book(
            '\n<div class="book" id="w">\n<!-- all -->\n<div><h2 id="a">A</h2>'
            + prose("A")
            + '</div>\n<div id="b">'
            + prose("B")
            + "</div>\n</div>\n"
        )
        self.split(self.cut('<div id="b"', title="B"))
        second = self.files["OEBPS/all-002.xhtml"]
        self.assertIn('<div class="book" id="w"><div id="b">', second.replace("\n", ""))
        self.assertEqual(second.count("</div>"), 2)

    def test_what_counts_as_the_wrapper(self):
        for body, tags in (
            ("<div><p>a</p><p>b</p></div>", ["p", "p"]),
            ("<div><div><p>a</p><hr/></div></div>", ["p", "hr"]),
            ("text<div><p>a</p></div>", ["div"]),
            ("<div>text<p>a</p></div>", ["p"]),
            ("<div>only text</div>", ["div"]),
            ('<div role="doc-chapter"><p>a</p></div>', ["div"]),
            ("<section><p>a</p></section>", ["section"]),
            ("<div><p>a</p></div><p>b</p>", ["div", "p"]),
            ("<div><p>never closed</div>", ["div"]),
        ):
            with self.subTest(body):
                scan = scan_document(f"<html><body>{body}</body></html>")
                self.assertEqual([block.tag for block in scan.blocks], tags)

    def test_the_contents_can_follow_in_a_structure_plan(self):
        self.book('<p id="x">ONE</p>' + prose("A") + "<p>TWO</p>" + prose("B"))
        self.split(self.cut("<p>TWO", title="Two"))
        self.output.replace(self.source)
        plan = self.draft()
        entry = plan["contents"]["entries"][0]
        new = {"source": None, "level": 1, "label": "Two", "change": "add"}
        new |= {"target": "OEBPS/all-002.xhtml", "approved": True, "approver": "Sam"}
        plan["contents"]["entries"] = [entry, new]
        self.plan_path.write_text(json.dumps(plan))
        code, _out, err = self.run_cli(
            *("restructure", "--plan", self.plan_path, self.source),
            *("--output", self.output),
        )
        self.assertEqual(code, 0, err)
        self.assert_valid()


class TestRefusals(MonolithCase):
    def test_places_that_cannot_be_cut(self):
        self.book(
            "<p>One.</p>loose <em>words</em><section><p>In.</p></section>"
            + prose("Later")
        )
        for marker, reason in (
            ("<em>", "start tag of a block"),
            ("<p>In.", "start tag of a block"),
            ("<p>One", "empty first chapter"),
        ):
            with self.subTest(marker):
                self.plan(self.cut(marker, title="T"))
                self.denied(reason)

    def test_titles_belong_to_chapters(self):
        self.book(prose("A"))
        marker = '<p class="body">A paragraph 1'
        for values, reason in (
            ({}, "names the output chapter title"),
            ({"kind": "continuation", "title": "T"}, "no title of its own"),
            ({"kind": "part", "title": "T"}, "must be"),
            ({"title": "T", "approved": False}, "is not approved"),
        ):
            with self.subTest(reason):
                self.plan(self.cut(marker, **values))
                self.denied(reason)

    def test_elements_that_depend_on_each_other_stay_together(self):
        last = '<p id="last">End.</p>'
        for dependent in (
            '<p aria-describedby="x last">A.</p>',
            '<p><img src="a.png" alt="" usemap="#last"/></p>',
            '<p style="fill: url(#last)">A.</p>',
            '<div><svg><use xlink:href="#last"/></svg></div>',
        ):
            with self.subTest(dependent):
                self.book(f"{dependent}<p>Middle.</p>{last}")
                self.plan(
                    self.cut("<p>Middle", title="M"),
                    self.cut('<p id="last"', title="L"),
                )
                self.denied("boundaries[1]: the cut would separate id 'last'")
                self.plan(self.cut(last, title="L"))
                self.denied("separate id 'last'")
        self.book(f'<p>Say aria-describedby="last" aloud.</p><p>B.</p>{last}')
        self.split(self.cut("<p>B.", title="B"))

    def test_leaving_the_document_as_it_is(self):
        CORPUS["clean-epub3"](self.source)
        self.book(prose("Poem"))
        for decision, words in (
            ("keep", "stays whole: one long poem [Sam]"),
            ("re-source", "needs another copy: one long poem [Sam]"),
        ):
            with self.subTest(decision):
                approval = {"approved": True, "approver": "Sam"}
                self.plan(decision=decision, note="one long poem", **approval)
                code, out, err = self.run_cli(
                    "plan", "check", self.plan_path, self.source
                )
                self.assertEqual(code, 0, err)
                self.assertIn("every document stays whole", out)
                self.assertIn(words, out)
                code, _out, err = self.run_cli(
                    *("split", "--plan", self.plan_path, self.source),
                    *("--output", self.output),
                )
                self.assertEqual(code, 1)
                self.assertIn("nothing to split", err)
                self.plan(decision=decision, **approval)
                self.denied("must say why")
                self.plan(decision=decision, note="n")
                self.denied("is not approved")

    def test_one_document_stays_while_another_is_split(self):
        pages = [
            Page("all.xhtml", "<p>A.</p><p>B.</p>"),
            Page("c1.xhtml", '<h1 id="ch1">1</h1>'),
        ]
        Sample(pages, nav=chapter_entries(1)).write(self.source)
        self.text = load_book(self.source).docs["OEBPS/all.xhtml"]
        plan = self.draft_blocks()
        plan["splits"][0]["boundaries"] = [self.cut("<p>B.", title="B")]
        keep = {"doc": "OEBPS/c1.xhtml", "output_stem": "c1", "boundaries": []}
        keep |= {"decision": "keep", "note": "short", "approved": True, "approver": "S"}
        plan["splits"].append(keep)
        self.plan_path.write_text(json.dumps(plan))
        code, _out, err = self.run_cli(
            *("split", "--plan", self.plan_path, self.source),
            *("--output", self.output),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.spine(), ["all-001.xhtml", "all-002.xhtml", "c1.xhtml"])


if __name__ == "__main__":
    unittest.main()
