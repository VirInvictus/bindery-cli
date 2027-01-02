"""Reviewed reading-order plans (#316): `plan structure`, `plan check`, and
`restructure`, driven through the command line on the corpus books."""

import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from bindery import cli
from bindery._audit_book import load_book
from bindery._verify import compare_books, location_map
from bindery.validate import run_epubcheck
from tests.corpus import (
    CORPUS,
    Page,
    Sample,
    chapter,
    chapter_entries,
    chapter_pages,
    write_archive,
)
from tests.helpers import epubcheck_usable


class StructureCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "source.epub"
        self.output = self.root / "new.epub"
        self.plan_path = self.root / "plan.json"

    def run_cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([str(arg) for arg in argv])
        self.assertNotIn("Traceback", err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def draft(self) -> dict:
        code, self.drafted, err = self.run_cli(
            "plan", "structure", self.source, "--json", self.plan_path
        )
        self.assertEqual(code, 0, err)
        return json.loads(self.plan_path.read_text())

    def row(self, name: str, **changes) -> dict:
        approved = bool(changes)
        row = {"path": f"OEBPS/{name}", "linear": True, "change": "", "merge": []}
        return {
            **row,
            **changes,
            "approved": approved,
            "approver": "Sam" if approved else "",
        }

    def apply(self, rows: list[dict]) -> dict:
        """The receipt of a plan that must be accepted everywhere."""
        plan = self.draft()
        # a v1.51.0 plan: nothing about the table of contents
        del plan["contents"], plan["mappings"]
        plan["spine"] = rows
        self.plan_path.write_text(json.dumps(plan))
        code, self.checked, err = self.run_cli(
            "plan", "check", self.plan_path, self.source
        )
        self.assertEqual(code, 0, err)
        before = self.source.read_bytes()
        receipt = self.root / "receipt.json"
        code, self.printed, err = self.run_cli(
            "restructure",
            "--plan",
            self.plan_path,
            self.source,
            "--output",
            self.output,
            "--json",
            receipt,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.source.read_bytes(), before)
        return json.loads(receipt.read_text())["result"]

    def refused(self, rows: list[dict], reason: str, **plan_changes) -> None:
        plan = {**self.draft(), "spine": rows, **plan_changes}
        self.plan_path.write_text(json.dumps(plan))
        for argv in (
            ("plan", "check", self.plan_path, self.source),
            ("restructure", "--plan", self.plan_path, self.source)
            + ("--output", self.output),
        ):
            code, _out, err = self.run_cli(*argv)
            self.assertEqual(code, 1)
            self.assertIn(reason, err)
            self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertFalse(self.output.exists())

    def spine(self) -> list[str]:
        return [path.removeprefix("OEBPS/") for path in load_book(self.output).spine]

    def assert_valid(self, *, errors: int = 0) -> None:
        if epubcheck_usable():
            result = run_epubcheck(self.output, evidence=True)
            self.assertEqual(
                (result.fatals, result.errors), (0, errors), result.finding
            )


class TestRestore(StructureCase):
    def test_an_unlisted_chapter_goes_back_where_the_reviewer_says(self):
        CORPUS["missing-nav-content-present"](self.source)
        draft = self.draft()
        (found,) = draft["unlisted"]
        self.assertEqual(found["path"], "OEBPS/c2.xhtml")
        self.assertEqual(found["heading"], "Chapter 2")
        self.assertTrue(found["declared"])
        self.assertIn('not listed: OEBPS/c2.xhtml "Chapter 2"', self.drafted)
        result = self.apply(
            [
                self.row("c1.xhtml"),
                self.row("c2.xhtml", change="restore"),
                self.row("c3.xhtml"),
            ]
        )
        self.assertEqual(self.spine(), ["c1.xhtml", "c2.xhtml", "c3.xhtml"])
        self.assertIn("*   2. OEBPS/c2.xhtml (restored) [Sam]", self.checked)
        self.assertIn("table of contents was not changed", self.printed)
        # chapter 3 moved down one place: a position in it no longer holds
        self.assertEqual(result["positions_changed"], 1)
        report = compare_books(self.source, self.output)
        self.assertEqual(report["verdict"], "changed")
        self.assertEqual(report["text"]["lost_total"], 0)
        # the sample has no contents; that one error stays
        self.assert_valid(errors=1)

    def test_an_undeclared_document_is_declared(self):
        sample = Sample(chapter_pages(2), nav=chapter_entries(2))
        files = sample.entries()
        svg = '<svg xmlns="http://www.w3.org/2000/svg"><title>Buoy</title></svg>'
        from tests.corpus import xhtml

        files["OEBPS/a b.xhtml"] = xhtml(chapter(9) + svg, "Nine")
        write_archive(self.source, files)
        self.assertFalse(self.draft()["unlisted"][0]["declared"])
        self.apply(
            [
                self.row("c1.xhtml"),
                self.row("c2.xhtml"),
                self.row("a b.xhtml", change="restore", linear=False),
            ]
        )
        with zipfile.ZipFile(self.output) as archive:
            package = archive.read("OEBPS/content.opf").decode()
        self.assertIn('href="a%20b.xhtml"', package)
        self.assertIn('properties="svg"', package)
        self.assertIn('linear="no"', package)
        self.assertEqual(self.spine(), ["c1.xhtml", "c2.xhtml", "a b.xhtml"])

    def test_evidence_names_the_contents_and_the_links(self):
        pages = chapter_pages(3)
        pages[1].spine = None
        pages[0].body += '<p><a href="c2.xhtml#ch2">next</a></p>'
        Sample(pages, nav=chapter_entries(3)).write(self.source)
        (found,) = self.draft()["unlisted"]
        self.assertEqual(
            found["contents_neighbours"], ["OEBPS/c1.xhtml", "OEBPS/c3.xhtml"]
        )
        self.assertIn("OEBPS/c1.xhtml", found["linked_from"])
        self.assertIn("lists it between OEBPS/c1.xhtml and OEBPS/c3", self.drafted)

    def test_copies_and_missing_text_are_refused(self):
        pages = chapter_pages(2)
        copy = Page("copy.xhtml", chapter(1), "Copy", spine=None)
        relabelled = Page(
            "other.xhtml", "<h1>Chapter 1</h1><p>Different.</p>", "Other", spine=None
        )
        Sample([*pages, copy, relabelled], nav=chapter_entries(2)).write(self.source)
        evidence = {row["path"]: row for row in self.draft()["unlisted"]}
        self.assertEqual(evidence["OEBPS/copy.xhtml"]["same_text_as"], "OEBPS/c1.xhtml")
        self.assertEqual(
            evidence["OEBPS/other.xhtml"]["same_heading_as"], "OEBPS/c1.xhtml"
        )
        kept = [self.row("c1.xhtml"), self.row("c2.xhtml")]
        self.refused(
            [*kept, self.row("copy.xhtml", change="restore")], "repeats the text"
        )
        self.refused(
            [*kept, self.row("gone.xhtml", change="restore")],
            "Missing text cannot be restored",
        )
        self.refused(
            [*kept, self.row("nav.xhtml", change="restore")], "navigation document"
        )
        self.refused([*kept, self.row("other.xhtml")], 'needs "change": "restore"')
        script = Page("s.xhtml", "<h1>S</h1><script>run()</script>", spine=None)
        Sample([*pages, script], nav=chapter_entries(2)).write(self.source)
        self.refused(
            [*kept, self.row("s.xhtml", change="restore")], "contains a script"
        )

    def test_a_reading_order_that_names_a_missing_file_is_refused(self):
        CORPUS["truly-missing-content"](self.source)
        code, _out, err = self.run_cli(
            "plan", "structure", self.source, "--json", self.plan_path
        )
        self.assertEqual(code, 1)
        self.assertIn("repair the reading order first", err)


class TestMove(StructureCase):
    def test_a_moved_chapter(self):
        CORPUS["clean-epub2"](self.source)
        with zipfile.ZipFile(self.source) as archive:
            before = {name: archive.read(name) for name in archive.namelist()}
        self.apply(
            [
                self.row("c3.xhtml", change="move"),
                self.row("c1.xhtml"),
                self.row("c2.xhtml", change="linear", linear=False),
            ]
        )
        self.assertEqual(self.spine(), ["c3.xhtml", "c1.xhtml", "c2.xhtml"])
        self.assertIn("moved from 3", self.checked)
        self.assertIn("now outside the main reading order", self.checked)
        with zipfile.ZipFile(self.output) as archive:
            after = {name: archive.read(name) for name in archive.namelist()}
        changed = {name for name in before if before[name] != after[name]}
        self.assertEqual(changed, {"OEBPS/content.opf"})
        self.assertEqual(list(before), list(after))
        self.assertEqual(
            after["OEBPS/content.opf"].decode(),
            before["OEBPS/content.opf"]
            .decode()
            .replace(
                '<itemref idref="p1"/><itemref idref="p2"/><itemref idref="p3"/>',
                '<itemref idref="p3"/><itemref idref="p1"/>'
                '<itemref idref="p2" linear="no"/>',
            ),
        )
        report = compare_books(self.source, self.output, strict=True)
        self.assertEqual(report["verdict"], "changed")
        self.assertGreater(report["text"]["reordered"], 0)
        self.assert_valid()

    def test_a_title_repeated_as_plain_text_is_not_a_lost_heading(self):
        pages = [
            Page("half.xhtml", "<p>TIDE</p>"),
            Page("title.xhtml", "<h1>TIDE</h1>"),
            *chapter_pages(2),
        ]
        Sample(pages, nav=chapter_entries(2)).write(self.source)
        self.apply(
            [
                self.row("title.xhtml", change="move"),
                self.row("half.xhtml"),
                self.row("c1.xhtml"),
                self.row("c2.xhtml"),
            ]
        )
        report = compare_books(self.source, self.output, strict=True)
        self.assertEqual(report["verdict"], "changed")
        pages[1].body = "<p>TIDE</p>"
        Sample(pages, nav=chapter_entries(2)).write(self.output)
        lost = compare_books(self.source, self.output)["markup"]["losses"]
        self.assertEqual([row["kinds"] for row in lost], [["heading-lost"]])

    def test_unmarked_or_unapproved_changes_are_refused(self):
        CORPUS["clean-epub3"](self.source)
        one, two, three = (self.row(f"c{i}.xhtml") for i in (1, 2, 3))
        self.refused([two, one, three], "out of its original order")
        self.refused([one, two], "leaves out 'OEBPS/c3.xhtml'")
        self.refused([one, two, three], "changes nothing")
        self.refused([one, one, two, three], "placed twice")
        self.refused([one, two, self.row("c3.xhtml", change="move")], "has not moved")
        self.refused([one, two, {**three, "linear": False}], 'needs "change": "linear"')
        self.refused([one, two, {**three, "change": "drop"}], "must be")
        moved = self.row("c3.xhtml", change="move")
        self.refused([{**moved, "approved": False}, one, two], "is not approved")
        self.refused([{**moved, "approver": " "}, one, two], "must name who approved")
        self.refused([moved, one, two], "exact bytes", source_sha256="0" * 64)

    def test_comments_and_attributes_in_the_package_survive(self):
        sample = Sample(
            chapter_pages(3),
            nav=chapter_entries(3),
            spine_attrs=' page-progression-direction="ltr"',
        )
        files = sample.entries()
        files["OEBPS/content.opf"] = (
            files["OEBPS/content.opf"]
            .replace(
                '<itemref idref="p1"/><itemref idref="p2"/>',
                '\n  <!-- <itemref idref="p9"/> -->\n  <itemref id="first" idref="p1"/>'
                '\n  <itemref properties="page-spread-left" idref="p2"></itemref>\n  ',
            )
            .replace("</spine>", "\n</spine>")
        )
        write_archive(self.source, files)
        self.apply(
            [
                self.row("c2.xhtml", change="move"),
                self.row("c1.xhtml"),
                self.row("c3.xhtml"),
            ]
        )
        with zipfile.ZipFile(self.output) as archive:
            package = archive.read("OEBPS/content.opf").decode()
        self.assertIn(
            '\n  <!-- <itemref idref="p9"/> -->'
            '\n  <itemref properties="page-spread-left" idref="p2"></itemref>'
            '\n  <itemref id="first" idref="p1"/>\n  <itemref idref="p3"/>\n</spine>',
            package,
        )
        self.assert_valid()

    def test_a_file_declared_twice_keeps_its_own_entry(self):
        again = '<item id="zz" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        Sample(chapter_pages(2), nav=chapter_entries(2), items=again).write(self.source)
        self.apply([self.row("c2.xhtml", change="move"), self.row("c1.xhtml")])
        with zipfile.ZipFile(self.output) as archive:
            package = archive.read("OEBPS/content.opf").decode()
        self.assertIn('<itemref idref="p2"/><itemref idref="p1"/></spine>', package)


class TestJoin(StructureCase):
    def test_fragments_of_one_chapter(self):
        pages = [
            Page(
                "c1.xhtml",
                chapter(1) + '<p>On to <a href="c1b.xhtml#mid">the quay</a>.</p>',
                "Chapter 1",
            ),
            Page(
                "c1b.xhtml",
                '<p id="mid">Still raining, as <a href="c1.xhtml#ch1">before</a> '
                'and <a href="#mid">now</a>.</p>',
                "1 b",
            ),
            Page("c1c.xhtml", "<p>Then it stopped.</p>", "1 c"),
            Page(
                "c2.xhtml",
                chapter(2) + '<p><a href="c1b.xhtml#mid">Back</a></p>',
                "Chapter 2",
            ),
        ]
        Sample(pages, nav=chapter_entries(2), ncx=chapter_entries(2)).write(self.source)
        result = self.apply(
            [
                self.row("c1.xhtml", merge=["OEBPS/c1b.xhtml", "OEBPS/c1c.xhtml"]),
                self.row("c2.xhtml"),
            ]
        )
        self.assertEqual(self.spine(), ["c1.xhtml", "c2.xhtml"])
        book = load_book(self.output)
        joined = book.docs["OEBPS/c1.xhtml"]
        self.assertEqual(joined.count("<body>"), 1)
        self.assertIn('href="c1.xhtml#mid">the quay', joined)
        self.assertIn('href="#mid">now', joined)
        self.assertIn('href="c1.xhtml#mid">Back', book.docs["OEBPS/c2.xhtml"])
        self.assertEqual(book.extra_docs.keys(), {"OEBPS/nav.xhtml"})
        self.assertEqual(
            [row["status"] for row in result["locations"]],
            ["kept", "merged", "merged", "kept"],
        )
        report = compare_books(self.source, self.output, strict=True)
        # every block, link and contents entry is still there, in order
        self.assertEqual(report["verdict"], "identical", report["links"])
        self.assert_valid()

    def test_a_link_lost_from_a_joined_document_is_still_a_loss(self):
        CORPUS["clean-epub3"](self.source)
        pages = [
            Page("c1.xhtml", chapter(1), "1"),
            Page("c1b.xhtml", '<p>More. <a href="c2.xhtml#ch2">On</a></p>', "1b"),
            Page("c2.xhtml", chapter(2), "2"),
        ]
        Sample(pages, nav=chapter_entries(2)).write(self.source)
        pages[0].body += "<p>More. On</p>"
        del pages[1]
        Sample(pages, nav=chapter_entries(2)).write(self.output)
        report = compare_books(self.source, self.output)
        self.assertEqual(report["text"]["lost_total"], 0)
        self.assertEqual(report["links"]["lost_total"], 1)

    def test_files_that_are_not_provably_one_unit_are_refused(self):
        base = [Page("c1.xhtml", chapter(1)), Page("c2.xhtml", chapter(2))]
        plain = "<p>It went on.</p>"
        cases = {
            "has a heading of its own": Page("x.xhtml", "<h4>Later</h4>" + plain),
            "different head": Page("x.xhtml", plain, attrs=' lang="fr" xml:lang="fr"'),
            "shares the id 'ch1'": Page("x.xhtml", '<p id="ch1">Again.</p>'),
            'different "linear"': Page("x.xhtml", plain, spine="no"),
            "another folder": Page("sub/x.xhtml", plain),
            "declares features": Page("x.xhtml", plain, properties="svg"),
        }
        for reason, page in cases.items():
            with self.subTest(reason):
                Sample([base[0], page, base[1]], nav=chapter_entries(2)).write(
                    self.source
                )
                self.refused(
                    [
                        self.row("c1.xhtml", merge=[f"OEBPS/{page.name}"]),
                        self.row("c2.xhtml"),
                    ],
                    reason.replace("different head", "different head, language"),
                )
        page = Page("x.xhtml", plain)
        Sample(
            [base[0], page, base[1]],
            nav=[*chapter_entries(1), ("Extra", "x.xhtml"), ("2", "c2.xhtml")],
        ).write(self.source)
        joined = self.row("c1.xhtml", merge=["OEBPS/x.xhtml"])
        self.refused([joined, self.row("c2.xhtml")], "a destination of its own")
        self.refused(
            [self.row("c1.xhtml", merge=["OEBPS/c2.xhtml"]), self.row("x.xhtml")],
            "directly follow",
        )


class TestUnsafeBooks(StructureCase):
    def test_held_books_are_refused_by_every_planning_command(self):
        for name, phrase in {
            "scripted-item": "scripted content declared",
            "smil-overlays": "media overlays",
            "multiple-rootfiles": "multiple rootfiles",
            "version-grammar-contradiction": "a nav document is present",
            "encryption-descriptor": "declared encrypted",
        }.items():
            with self.subTest(name):
                CORPUS[name](self.source)
                code, _out, err = self.run_cli(
                    "plan", "structure", self.source, "--json", self.plan_path
                )
                self.assertEqual(code, 1)
                self.assertIn(phrase, err)
                self.assertFalse(self.plan_path.exists())

    def test_split_refuses_scripts_audio_and_second_packages(self):
        for name in ("scripted-item", "smil-overlays", "multiple-rootfiles"):
            with self.subTest(name):
                CORPUS[name](self.source)
                code, _out, err = self.run_cli(
                    "plan",
                    "draft",
                    self.source,
                    "--doc",
                    "OEBPS/c1.xhtml",
                    "--json",
                    self.plan_path,
                )
                self.assertEqual(code, 2)
                self.assertIn("cannot be split", err)

    def test_a_script_nobody_declared_counts(self):
        running = '<script type="text/javascript">var a = 1;</script>'
        data = '<script type="application/ld+json">{}</script>'
        for body, held in ((running, True), (data, False), (f"<!-- {running} -->", 0)):
            with self.subTest(body):
                pages = [Page("c1.xhtml", chapter(1) + body)]
                Sample(pages, version="2.0", nav=None, ncx=chapter_entries(1)).write(
                    self.source
                )
                code, out, _err = self.run_cli("capabilities", self.source)
                self.assertEqual(code, 0)
                self.assertEqual("scripted content found" in out, bool(held))

    def test_a_split_plan_and_a_structure_plan_are_told_apart(self):
        CORPUS["clean-epub3"](self.source)
        self.draft()
        code, _out, err = self.run_cli(
            "split", "--plan", self.plan_path, self.source, "--output", self.output
        )
        self.assertEqual(code, 1)
        self.assertIn("bindery restructure", err)
        self.plan_path.write_text('{"plan_version": 1, "splits": []}')
        code, _out, err = self.run_cli(
            "restructure",
            "--plan",
            self.plan_path,
            self.source,
            "--output",
            self.output,
        )
        self.assertEqual(code, 1)
        self.assertIn("not a structure plan", err)


class TestLocations(StructureCase):
    """`verify --locations` carries positions, and never guesses one."""

    def map_of(self, old: str, new: str) -> dict:
        Sample([Page("c1.xhtml", old)], nav=chapter_entries(1)).write(self.source)
        Sample([Page("c1.xhtml", new)], nav=chapter_entries(1)).write(self.output)
        return location_map(self.source, self.output)

    def test_moved_repeated_and_missing_text(self):
        found = self.map_of(
            "<p>First.</p><p>Echo.</p><p>Gone.</p><p>Echo.</p><p>Last one.</p>",
            "<p>Last one.</p><p>Echo.</p><p>New.</p><p>Other.</p><p>First.</p>",
        )
        status = {(row["source"]["block"]): row["status"] for row in found["blocks"]}
        self.assertEqual(status[0], "relocated")
        self.assertEqual(status[2], "unmapped")
        self.assertEqual(status[4], "relocated")
        self.assertIn("ambiguous", status.values())

    def test_offsets_are_utf16_across_a_joined_paragraph(self):
        found = self.map_of(
            "<p>Salt \U0001f30a air e\u0301</p><p>and rope.</p><p>End.</p>",
            "<p>Salt \U0001f30a air e\u0301 and rope.</p><p>End.</p>",
        )
        second = found["blocks"][1]
        self.assertEqual(second["status"], "relocated")
        (target,) = second["candidate"]
        self.assertEqual((target["block"], target["source_offset"]), (0, 0))
        text = "Salt \U0001f30a air e\u0301 and rope.".encode("utf-16-le")
        self.assertTrue(
            text[target["offset"] * 2 :].decode("utf-16-le").startswith("and rope")
        )

    def test_one_paragraph_cut_in_two_has_two_targets(self):
        found = self.map_of("<p>One two three.</p>", "<p>One</p><p>two three.</p>")
        (row,) = found["blocks"]
        self.assertEqual(
            [(t["block"], t["source_offset"], t["offset"]) for t in row["candidate"]],
            [(0, 0, 0), (1, 4, 0)],
        )

    def test_the_command_writes_the_map(self):
        CORPUS["clean-epub3"](self.source)
        CORPUS["clean-epub3"](self.output)
        target = self.root / "map.json"
        code, out, err = self.run_cli(
            "verify", self.source, self.output, "--locations", target
        )
        self.assertEqual(code, 0, err)
        record = json.loads(target.read_text())
        self.assertEqual(record["counts"]["same"], len(record["blocks"]))
        self.assertIn("locations written", out)
        code, _out, err = self.run_cli(
            "verify", self.source, self.output, "--locations", self.source
        )
        self.assertEqual(code, 2)
        self.assertIn("would overwrite", err)


if __name__ == "__main__":
    unittest.main()
