"""The reviewed table of contents in a structure plan (#316): the draft's
evidence, the checks, both written tables, and what `verify` says of them."""

import json
import unittest
import zipfile

from bindery._audit_book import load_book
from bindery._verify import compare_books
from tests.corpus import (
    CORPUS,
    Page,
    Sample,
    chapter,
    chapter_pages,
    write_archive,
)
from tests.test_structure import StructureCase


def chapter_entries(count: int) -> list[tuple[str, str]]:
    return [(f"Chapter {n}", f"c{n}.xhtml#ch{n}") for n in range(1, count + 1)]


PARTS = [
    (
        "Part One",
        "c1.xhtml",
        [("Chapter 1", "c1.xhtml#ch1"), ("Chapter 2", "c2.xhtml")],
    ),
    ("Chapter 3", "c3.xhtml"),
]


class ContentsCase(StructureCase):
    def entry(self, source, change="", **values) -> dict:
        """The drafted row `source`, or a new one, with these changes."""
        row = dict(self.plan["contents"]["entries"][source - 1]) if source else {}
        row |= {"source": source, "change": change, **values}
        if change:
            row |= {"approved": True, "approver": "Sam"}
        return row

    def add(self, level: int, label: str, target: str) -> dict:
        return self.entry(None, "add", level=level, label=label, target=target)

    def write(self, entries=None, mappings=None, spine=None) -> dict:
        """The receipt of an edit that must be accepted everywhere."""
        plan = dict(self.plan)
        if entries is not None:
            plan["contents"] = {"entries": entries}
        if mappings is not None:
            plan["mappings"] = mappings
        if spine is not None:
            plan["spine"] = spine
        self.plan_path.write_text(json.dumps(plan))
        code, self.checked, err = self.run_cli(
            "plan", "check", self.plan_path, self.source
        )
        self.assertEqual(code, 0, err)
        receipt = self.root / "receipt.json"
        self.output.unlink(missing_ok=True)
        code, self.printed, err = self.run_cli(
            *("restructure", "--plan", self.plan_path, self.source),
            *("--output", self.output, "--json", receipt),
        )
        self.assertEqual(code, 0, err)
        with zipfile.ZipFile(self.output) as archive:
            self.files = {
                name: archive.read(name).decode("utf-8", "replace")
                for name in archive.namelist()
            }
        return json.loads(receipt.read_text())["result"]

    def deny(self, entries, reason: str, **changes) -> None:
        plan = {**self.plan, "contents": {"entries": entries}, **changes}
        self.plan_path.write_text(json.dumps(plan))
        code, _out, err = self.run_cli("plan", "check", self.plan_path, self.source)
        self.assertEqual(code, 1)
        self.assertIn(reason, err)

    def rows_of(self, path) -> list[tuple[int, str, str]]:
        """What a second draft reads back from the written book."""
        target = self.root / "again.json"
        code, _out, err = self.run_cli("plan", "structure", path, "--json", target)
        self.assertEqual(code, 0, err)
        rows = json.loads(target.read_text())["contents"]["entries"]
        return [(row["level"], row["label"], row["target"]) for row in rows]


class TestHierarchy(ContentsCase):
    def test_one_approved_list_writes_both_tables(self):
        Sample(chapter_pages(3), nav=chapter_entries(3), ncx=chapter_entries(3)).write(
            self.source
        )
        self.plan = self.draft()
        result = self.write(
            [
                self.add(1, "Part One & Two", "OEBPS/c1.xhtml"),
                self.entry(1, "edit", level=2),
                self.entry(2, "edit", level=2, label="Chapter Two"),
                self.entry(3),
            ]
        )
        self.assertEqual(
            self.rows_of(self.output),
            [
                (1, "Part One & Two", "OEBPS/c1.xhtml"),
                (2, "Chapter 1", "OEBPS/c1.xhtml#ch1"),
                (2, "Chapter Two", "OEBPS/c2.xhtml#ch2"),
                (1, "Chapter 3", "OEBPS/c3.xhtml#ch3"),
            ],
        )
        ncx = self.files["OEBPS/toc.ncx"]
        self.assertIn('<meta name="dtb:depth" content="2"/>', ncx)
        self.assertIn(
            '<navPoint id="contents-1" playOrder="1"><navLabel><text>Part One &amp; '
            'Two</text></navLabel><content src="c1.xhtml"/>',
            ncx,
        )
        self.assertIn('<navPoint id="np2" playOrder="3">', ncx)
        self.assertEqual(result["contents"]["changed"], True)
        self.assertIn(
            "*   Part One & Two -> OEBPS/c1.xhtml (added) [Sam]", self.checked
        )
        self.assert_valid()
        report = compare_books(self.source, self.output, strict=True)
        self.assertEqual(report["nav"]["added_total"], report["ncx"]["added_total"])
        self.assertEqual(report["ncx"]["lost_total"], 1)  # the old label

    def test_nesting_alone_is_not_identical(self):
        Sample(chapter_pages(2), nav=chapter_entries(2)).write(self.source)
        self.plan = self.draft()
        self.write([self.entry(1), self.entry(2, "edit", level=2)])
        report = compare_books(self.source, self.output, strict=True)
        self.assertEqual(report["verdict"], "changed")
        self.assertTrue(report["nav"]["rearranged"])

    def test_untouched_markup_survives(self):
        files = Sample(
            chapter_pages(2), nav=chapter_entries(2), ncx=chapter_entries(2)
        ).entries()
        files["OEBPS/nav.xhtml"] = files["OEBPS/nav.xhtml"].replace(
            '<ol><li><a href="c1.xhtml#ch1">Chapter 1</a></li>',
            '<ol class="plain"><li class="é"><a class="x" href="c1.xhtml#ch1">'
            "<i>Chapter</i> 1</a></li>",
        )
        files["OEBPS/toc.ncx"] = files["OEBPS/toc.ncx"].replace(
            "<text>Chapter 1</text>", "<text>1. Chapter</text>"
        )
        write_archive(self.source, files)
        self.plan = self.draft()
        self.write([self.entry(1), self.entry(2, "edit", label="Zwei <2>")])
        nav = self.files["OEBPS/nav.xhtml"]
        self.assertIn(
            '<ol class="plain">\n  <li class="é"><a class="x" href="c1.xhtml#ch1">'
            "<i>Chapter</i> 1</a></li>",
            nav,
        )
        self.assertIn('<a href="c2.xhtml#ch2">Zwei &lt;2&gt;</a>', nav)
        ncx = self.files["OEBPS/toc.ncx"]
        self.assertIn("1. Chapter", ncx)
        self.assertIn("Zwei &lt;2&gt;", ncx)
        self.assert_valid()

    def test_a_group_has_no_target_of_its_own(self):
        Sample(chapter_pages(2), nav=chapter_entries(2), ncx=chapter_entries(2)).write(
            self.source
        )
        self.plan = self.draft()
        group = self.add(1, "Part One", "")
        self.write([group, self.entry(1, "edit", level=2), self.entry(2)])
        self.assertIn("<li><span>Part One</span><ol>", self.files["OEBPS/nav.xhtml"])
        self.assertIn('<content src="c1.xhtml#ch1"/>', self.files["OEBPS/toc.ncx"])
        self.assert_valid()
        self.deny([self.entry(1), self.entry(2), group], "can have no target")

    def test_a_removed_group_keeps_its_children(self):
        Sample(chapter_pages(3), nav=PARTS, ncx=PARTS).write(self.source)
        self.plan = self.draft()
        self.write(
            [
                self.entry(1, "remove"),
                self.entry(2, "edit", level=1),
                self.entry(3, "edit", level=1),
                self.entry(4),
            ]
        )
        self.assertEqual([row[0] for row in self.rows_of(self.output)], [1, 1, 1])
        self.assertIn("-   Part One -> OEBPS/c1.xhtml [Sam]", self.checked)
        self.assert_valid()
        # the reviewer chose it, and a comparison still says so
        report = compare_books(self.source, self.output)
        self.assertEqual((report["nav"]["lost_total"], report["verdict"]), (1, "loss"))


class TestMissingTables(ContentsCase):
    def test_a_book_without_a_navigation_document_gets_one(self):
        CORPUS["missing-nav-content-present"](self.source)
        self.plan = self.draft()
        self.assertIn('heading without an entry: "Chapter 2"', self.drafted)
        spine = [
            self.row("c1.xhtml"),
            self.row("c2.xhtml", change="restore"),
            self.row("c3.xhtml"),
        ]
        entries = [
            self.add(1, f"Chapter {n}", f"OEBPS/c{n}.xhtml#ch{n}") for n in (1, 2, 3)
        ]
        self.write(entries, spine=spine)
        self.assertEqual(len(self.rows_of(self.output)), 3)
        self.assertNotIn("was not changed", self.printed)
        self.assertIn('properties="nav"', self.files["OEBPS/content.opf"])
        self.assertEqual(load_book(self.output).nav, "OEBPS/nav.xhtml")
        self.assert_valid()

    def test_an_epub2_without_an_ncx_gets_one(self):
        Sample(chapter_pages(2), version="2.0", nav=None, ncx=None).write(self.source)
        self.plan = self.draft()
        self.write([self.add(1, "Chapter 1", "OEBPS/c1.xhtml")])
        self.assertIn('<spine toc="toc">', self.files["OEBPS/content.opf"])
        self.assertEqual(
            self.rows_of(self.output), [(1, "Chapter 1", "OEBPS/c1.xhtml")]
        )
        self.assert_valid()

    def test_an_empty_ncx_is_filled(self):
        files = Sample(chapter_pages(2), version="2.0", nav=None, ncx=[]).entries()
        files["OEBPS/toc.ncx"] = files["OEBPS/toc.ncx"].replace(
            "<navMap></navMap>", '<navMap id="m" />'
        )
        write_archive(self.source, files)
        self.plan = self.draft()
        self.write([self.add(1, "Chapter 1", "OEBPS/c1.xhtml")])
        self.assertIn('<navMap id="m">\n', self.files["OEBPS/toc.ncx"])
        self.assert_valid()


class TestTargets(ContentsCase):
    def book(self):
        pages = (
            '<pageList><pageTarget id="pg1" type="normal" value="1" playOrder="3">'
            '<navLabel><text>1</text></navLabel><content src="c2.xhtml#gone"/>'
            "</pageTarget></pageList>"
        )
        Sample(
            chapter_pages(2),
            version="2.0",
            nav=None,
            ncx=[("Chapter 1", "c1.xhtml#ch1"), ("Chapter 2", "lost.xhtml")],
            page_targets=pages,
            guide='<guide><reference type="text" title="Start" href="old.xhtml"/></guide>',
        ).write(self.source)
        self.plan = self.draft()

    def test_broken_references_are_listed_and_repaired(self):
        self.book()
        self.assertIn("broken entry: Chapter 2 -> OEBPS/lost.xhtml", self.drafted)
        found = {row["where"]: row for row in self.plan["mappings"]}
        self.assertEqual(found["guide"]["problem"], "the file is not in the book")
        self.assertEqual(found["page-list"]["problem"], "the file has no such id")
        approval = {"approved": True, "approver": "Sam"}
        result = self.write(
            [self.entry(1), self.entry(2, "edit", target="OEBPS/c2.xhtml#ch2")],
            [
                {**found["guide"], "to": "OEBPS/c1.xhtml", **approval},
                {**found["page-list"], "to": "OEBPS/c2.xhtml#ch2", **approval},
            ],
        )
        self.assertIn('href="c1.xhtml"/></guide>', self.files["OEBPS/content.opf"])
        ncx = self.files["OEBPS/toc.ncx"]
        self.assertEqual(ncx.count('src="c2.xhtml#ch2"'), 2)
        self.assertEqual(len(result["contents"]["mappings"]), 2)
        self.assert_valid()

    def test_a_reference_left_alone_or_unapproved(self):
        self.book()
        row = self.plan["mappings"][0]
        self.plan["spine"] = [self.row("c2.xhtml", change="move"), self.row("c1.xhtml")]
        for change, reason in (
            ({"to": "OEBPS/c1.xhtml"}, "is not approved"),
            ({"approved": True, "approver": "Sam"}, "names no target"),
            ({"to": "x.xhtml", "approved": True, "approver": "S"}, "reading order"),
            ({"from": "no", "to": "OEBPS/c1.xhtml"}, "does not point to"),
        ):
            with self.subTest(reason):
                self.plan["mappings"] = [{**row, **change}]
                self.deny(self.plan["contents"]["entries"], reason)
        self.write(mappings=[row])
        self.assertIn('href="old.xhtml"', self.files["OEBPS/content.opf"])

    def test_landmarks_and_the_ncx_beside_a_navigation_document(self):
        extra = (
            '<nav epub:type="landmarks"><ol><li><a epub:type="bodymatter" '
            'href="c9.xhtml">Start</a></li></ol></nav>'
        )
        Sample(
            chapter_pages(2),
            nav=chapter_entries(2),
            nav_extra=extra,
            ncx=[("Chapter 1", "c1.xhtml#ch1"), ("Chapter 2", "c2.xhtml#old")],
        ).write(self.source)
        self.plan = self.draft()
        targets = {"landmarks": "OEBPS/c1.xhtml", "ncx": "OEBPS/c2.xhtml#ch2"}
        mappings = [
            {**row, "to": targets[row["where"]], "approved": True, "approver": "Sam"}
            for row in self.plan["mappings"]
        ]
        self.assertEqual(len(mappings), 2)
        nav = self.write(mappings=mappings) and self.files["OEBPS/nav.xhtml"]
        self.assertIn('<a epub:type="bodymatter" href="c1.xhtml">', nav)
        self.assertIn('src="c2.xhtml#ch2"', self.files["OEBPS/toc.ncx"])
        self.assert_valid()
        # with the entries changed too, the repaired entry is found again
        self.write([self.entry(1), self.entry(2, "edit", label="Two")], mappings)
        self.assertIn('<navPoint id="np2"', self.files["OEBPS/toc.ncx"])
        self.assert_valid()

    def test_a_joined_document_is_reached_by_id(self):
        pages = [
            Page("c1.xhtml", chapter(1)),
            Page("c1b.xhtml", '<p id="mid">More rain.</p>'),
            Page("c2.xhtml", chapter(2)),
        ]
        Sample(pages, nav=chapter_entries(2)).write(self.source)
        self.plan = self.draft()
        spine = [
            self.row("c1.xhtml", merge=["OEBPS/c1b.xhtml"]),
            self.row("c2.xhtml"),
        ]
        entries = [self.entry(1), self.add(2, "Later", "OEBPS/c1b.xhtml#mid")]
        entries.append(self.entry(2))
        self.write(entries, spine=spine)
        self.assertIn('href="c1.xhtml#mid">Later', self.files["OEBPS/nav.xhtml"])
        self.assert_valid()
        entries[1] = self.add(2, "Later", "OEBPS/c1b.xhtml")
        self.deny(entries, "is joined into", spine=spine)


class TestRefusals(ContentsCase):
    def setUp(self):
        super().setUp()
        Sample(
            chapter_pages(3),
            nav=chapter_entries(2),
            ncx=chapter_entries(3),
        ).write(self.source)
        self.plan = self.draft()

    def test_every_difference_is_marked_and_approved(self):
        one, two = self.entry(1), self.entry(2)
        three = self.add(1, "Chapter 3", "OEBPS/c3.xhtml#ch3")
        self.assertEqual(
            self.plan["contents"]["only_in_ncx"],
            [{"label": "Chapter 3", "target": "OEBPS/c3.xhtml#ch3"}],
        )
        self.assertIn("only in the NCX: Chapter 3", self.drafted)
        edit = self.entry(2, "edit", label="Two")
        for entries, reason in (
            ([one, edit], "the NCX also lists 'Chapter 3'"),
            ([one, three], "leaves out contents entry 2"),
            ([two, one, three], "differs from the source"),
            ([one, {**two, "label": "Two"}, three], "differs from the source"),
            ([one, two, {**three, "change": ""}], 'needs "change": "add"'),
            ([one, two, {**three, "approved": False}], "is not approved"),
            ([one, two, {**three, "approver": ""}], "must name who approved"),
            ([one, two, {**three, "level": 3}], "is at level 3"),
            ([one, two, {**three, "level": 0}], "must be 1 or more"),
            ([one, two, {**three, "label": " "}], "label is empty"),
            ([one, two, {**three, "target": "OEBPS/c3.xhtml#x"}], "no such id"),
            ([one, two, {**three, "target": "OEBPS/nav.xhtml"}], "reading order"),
            ([one, one, two, three], "unknown or repeated"),
            ([one, two, {**three, "change": "drop"}], "must be"),
        ):
            with self.subTest(reason):
                self.deny(entries, reason)

    def test_an_ncx_entry_can_be_removed_by_name(self):
        gone = self.entry(
            None, "remove", level=1, label="Chapter 3", target="OEBPS/c3.xhtml#ch3"
        )
        self.write([self.entry(1), self.entry(2, "edit", label="Two"), gone])
        self.assertNotIn("Chapter 3", self.files["OEBPS/toc.ncx"])

    def test_entries_out_of_reading_order_are_pointed_out(self):
        self.write(
            [
                self.entry(2, "edit"),
                self.entry(1),
                self.add(1, "Chapter 3", "OEBPS/c3.xhtml#ch3"),
            ]
        )
        self.assertIn("1 contents entry is not in reading order", self.checked)

    def test_a_table_that_does_not_parse_is_left_alone(self):
        files = Sample(chapter_pages(2), nav=chapter_entries(2)).entries()
        files["OEBPS/nav.xhtml"] = files["OEBPS/nav.xhtml"].replace("</ol></nav>", "")
        write_archive(self.source, files)
        self.plan = self.draft()
        self.assertFalse(self.plan["contents"]["readable"])
        self.deny([self.add(1, "One", "OEBPS/c1.xhtml")], "cannot be read")


class TestPairing(ContentsCase):
    def test_the_same_entry_spelled_two_ways(self):
        Sample(
            chapter_pages(2),
            nav=[("Chapter 1", "c1.xhtml"), ("Chapter 2", "c2.xhtml#ch2")],
            ncx=[("Chapter 1", "c1.xhtml#ch1"), ("2", "c2.xhtml#ch2")],
        ).write(self.source)
        self.plan = self.draft()
        self.assertEqual(self.plan["contents"]["only_in_ncx"], [])
        self.write([self.entry(1), self.entry(2, "edit", level=2)])
        ncx = self.files["OEBPS/toc.ncx"]
        # the NCX keeps its own target and label for entries that keep theirs
        self.assertIn('src="c1.xhtml#ch1"', ncx)
        self.assertIn("<text>2</text>", ncx)
        self.assert_valid()


class TestVerifyTables(ContentsCase):
    def test_losses_in_the_ncx_and_the_page_list_count(self):
        def page_list(*names: str) -> str:
            rows = "".join(f'<li><a href="{n}">{n[1]}</a></li>' for n in names)
            return f'<nav epub:type="page-list"><ol>{rows}</ol></nav>'

        def book(path, ncx, pages):
            Sample(
                chapter_pages(3), nav=chapter_entries(3), ncx=ncx, nav_extra=pages
            ).write(path)

        pages = page_list("c1.xhtml", "c2.xhtml")
        book(self.source, chapter_entries(3), pages)
        for ncx, listed, lost in (
            (chapter_entries(3), pages, (0, 0)),
            (chapter_entries(2), pages, (1, 0)),
            (chapter_entries(3), page_list("c1.xhtml"), (0, 1)),
            (None, pages, (None, 0)),
        ):
            with self.subTest(lost):
                book(self.output, ncx, listed)
                report = compare_books(self.source, self.output)
                found = report["ncx"] and report["ncx"]["lost_total"]
                self.assertEqual((found, report["pages"]["lost_total"]), lost)
                self.assertEqual(report["verdict"] == "loss", any(lost))


if __name__ == "__main__":
    unittest.main()
