"""Tests for the authoritative inspection graph (#312): manifest, spine,
navigation trees, document outlines, references, orphans/unlisted/
duplicates, the coverage accounting, and the digest-bound `inspect` verb
surface. The graph is pure evidence: unresolved and unparseable states
are named, never guessed around, and nothing here writes."""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from bindery import cli
from bindery._audit_book import load_book
from bindery._graph import build_graph
from tests.helpers import build_epub

XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def _doc(body: str, title: str = "t") -> str:
    return f"<html {XHTML_NS}><head><title>{title}</title></head><body>{body}</body></html>"


def _opf(manifest: str, spine: str, guide: str = "") -> str:
    return (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        'version="3.0" unique-identifier="id"><metadata/><manifest>'
        f"{manifest}</manifest><spine>{spine}</spine>{guide}</package>"
    )


NAV_ITEM = (
    '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
    'properties="nav"/>'
)


def _nav(entries: str) -> str:
    return (
        f'<html {XHTML_NS} xmlns:epub="http://www.idpf.org/2007/ops"><head/>'
        f'<body><nav epub:type="toc"><ol>{entries}</ol></nav></body></html>'
    )


class TestManifestAndSpine(unittest.TestCase):
    def test_manifest_rows_carry_declared_and_resolved_evidence(self):
        opf = _opf(
            NAV_ITEM
            + '<item id="c1" href="text/c1.xhtml" media-type="application/xhtml+xml"/>'
            + '<item id="img" href="img/c.png" media-type="image/png"/>'
            + '<item id="gone" href="text/missing.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        with tempfile.TemporaryDirectory() as td:
            path = build_epub(
                Path(td) / "t.epub",
                opf,
                {
                    "nav.xhtml": _nav('<li><a href="text/c1.xhtml">One</a></li>'),
                    "text/c1.xhtml": _doc("<p>x</p>"),
                    "img/c.png": b"\x89PNG",
                },
            )
            g = build_graph(load_book(path))
        by_id = {row["id"]: row for row in g["manifest"]["records"]}
        self.assertEqual(by_id["c1"]["path"], "text/c1.xhtml")
        self.assertTrue(by_id["c1"]["in_archive"])
        self.assertEqual(by_id["c1"]["media_type"], "application/xhtml+xml")
        self.assertEqual(by_id["nav"]["properties"], "nav")
        self.assertFalse(by_id["gone"]["in_archive"])

    def test_spine_rows_carry_linear_flags_and_resolution(self):
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1" linear="no"/><itemref idref="c2"/>'
            '<itemref idref="dangling"/>',
        )
        with tempfile.TemporaryDirectory() as td:
            path = build_epub(
                Path(td) / "t.epub",
                opf,
                {"c1.xhtml": _doc("<p>x</p>"), "c2.xhtml": _doc("<p>y</p>")},
            )
            g = build_graph(load_book(path))
        rows = g["spine"]
        self.assertEqual(len(rows), 3)
        self.assertFalse(rows[0]["linear"])  # declared linear="no"
        self.assertTrue(rows[1]["linear"])  # the OPF default is linear
        self.assertTrue(rows[1]["resolved"])
        self.assertFalse(rows[2]["resolved"])
        self.assertIsNone(rows[2]["path"])
        self.assertEqual(g["coverage"]["unresolved_itemrefs"], 1)

    def test_multiple_rootfiles_listed_first_used(self):
        container = (
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>'
            '<rootfile full-path="alt.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>"
        )
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        with tempfile.TemporaryDirectory() as td:
            path = build_epub(
                Path(td) / "t.epub",
                opf,
                {"c1.xhtml": _doc("<p>x</p>")},
            )
            # rebuild with the two-rootfile container
            import zipfile

            with zipfile.ZipFile(path, "a") as z:
                z.writestr("META-INF/container.xml", container)
            g = build_graph(load_book(path))
        self.assertEqual(g["rootfiles"], ["content.opf", "alt.opf"])
        self.assertEqual(g["opf_path"], "content.opf")


class TestGraphEvidence(unittest.TestCase):
    def _graph(self, opf, entries):
        with tempfile.TemporaryDirectory() as td:
            path = build_epub(Path(td) / "t.epub", opf, entries)
            return build_graph(load_book(path))

    def test_orphans_unlisted_and_duplicates(self):
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        g = self._graph(
            opf,
            {
                "c1.xhtml": _doc('<p id="dup">a</p><p id="dup">b</p>'),
                "c2.xhtml": _doc("<p>off spine</p>"),
                "stray.dat": b"no manifest row",
            },
        )
        self.assertEqual(g["orphans"]["records"], ["c2.xhtml"])
        self.assertEqual(g["orphans"]["count"], 1)
        self.assertEqual(g["unlisted"]["records"], ["stray.dat"])
        self.assertEqual(
            g["duplicates"]["html_ids"]["records"],
            [{"doc": "c1.xhtml", "id": "dup", "count": 2}],
        )

    def test_duplicate_archive_names_and_manifest_ids(self):
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "t.epub"
            from tests.helpers import write_zip

            write_zip(
                path,
                (
                    ("mimetype", "application/epub+zip"),
                    (
                        "META-INF/container.xml",
                        '<?xml version="1.0"?><container version="1.0" '
                        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                        "<rootfiles>"
                        '<rootfile full-path="content.opf" '
                        'media-type="application/oebps-package+xml"/>'
                        "</rootfiles></container>",
                    ),
                    ("content.opf", opf),
                    ("c1.xhtml", _doc("<p>x</p>")),
                    ("c1.xhtml", _doc("<p>shadow</p>")),
                ),
            )
            g = build_graph(load_book(path))
        self.assertEqual(g["duplicates"]["archive_names"]["records"], ["c1.xhtml"])
        self.assertEqual(g["duplicates"]["manifest_ids"]["records"], ["c1"])

    def test_extensionless_content_doc_is_readable_orphan(self):
        opf = _opf(
            '<item id="c1" href="c1" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="c2" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        g = self._graph(opf, {"c1": _doc("<p>x</p>"), "c2": _doc("<p>y</p>")})
        self.assertEqual(g["orphans"]["records"], ["c2"])
        docs = {row["path"]: row for row in g["documents"]}
        self.assertTrue(docs["c2"]["readable"])

    def test_outlines_carry_headings_with_levels_text_and_ids(self):
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        doc = _doc(
            "<h1 id='top'>Part One</h1><h2 id='ch1'>Chapter 1</h2>"
            "<h3>subsection</h3><p>prose</p>"
        )
        g = self._graph(opf, {"c1.xhtml": doc})
        row = g["documents"][0]
        self.assertEqual(
            row["outline"],
            [
                {"level": 1, "text": "Part One", "id": "top"},
                {"level": 2, "text": "Chapter 1", "id": "ch1"},
                {"level": 3, "text": "subsection", "id": None},
            ],
        )
        self.assertGreater(row["visible_chars"], 0)

    def test_references_evidence_classes(self):
        guide = '<guide><reference type="toc" title="t" href="c2.xhtml"/></guide>'
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
            guide,
        )
        doc = (
            "<html><body>"
            '<a href="https://example.com">ext</a>'
            '<a href="c2.xhtml#real">found</a>'
            '<a href="c2.xhtml#absent">missing fragment</a>'
            '<a href="nowhere.xhtml">unresolved</a>'
            '<img src="img.png"/>'
            "</body></html>"
        )
        g = self._graph(
            opf,
            {
                "c1.xhtml": doc,
                "c2.xhtml": '<html id="real"><body>p</body></html>',
                "img.png": b"\x89PNG",
            },
        )
        refs = g["references"]
        kinds: dict[str, list[dict]] = {}
        for row in refs["records"]:
            kinds.setdefault(row["kind"], []).append(row)
        self.assertTrue(kinds["a"][0]["external"])
        by_target = {row["target"]: row for row in kinds["a"]}
        self.assertTrue(by_target["c2.xhtml#real"]["resolves"])
        self.assertTrue(by_target["c2.xhtml#real"]["fragment_found"])
        self.assertTrue(by_target["c2.xhtml#absent"]["resolves"])
        self.assertFalse(by_target["c2.xhtml#absent"]["fragment_found"])
        self.assertFalse(by_target["nowhere.xhtml"]["resolves"])
        self.assertEqual(refs["unresolved"], 1)
        self.assertEqual(refs["external"], 1)
        guide_rows = kinds["guide"]
        self.assertEqual(guide_rows[0]["path"], "c2.xhtml")

    def test_fragment_unknown_when_target_unreadable(self):
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        doc = '<html><body><a href="off.xhtml#frag">x</a></body></html>'
        g = self._graph(opf, {"c1.xhtml": doc})
        refs = g["references"]["records"]
        self.assertEqual(refs[0]["fragment_found"], None)

    def test_unparseable_nav_named_not_guessed(self):
        opf = _opf(
            NAV_ITEM
            + '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        g = self._graph(
            opf,
            {"nav.xhtml": "<html><nav this is not xml", "c1.xhtml": _doc("<p>x</p>")},
        )
        self.assertIs(g["nav"]["parsed"], False)

    def test_nested_nav_tree_depth(self):
        entries = '<li><a href="c1.xhtml">One</a><ol><li><a href="c1.xhtml#s">Sub</a></li></ol></li>'
        opf = _opf(
            NAV_ITEM
            + '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        g = self._graph(
            opf, {"nav.xhtml": _nav(entries), "c1.xhtml": _doc('<p id="s">x</p>')}
        )
        top = g["nav"]["toc"]
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0]["children"][0]["href"], "c1.xhtml#s")

    def test_list_sections_truncate_with_truthful_counts(self):
        import bindery._graph as graph_mod

        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        doc = (
            "<html><body>"
            + "".join(f'<a href="t{i}.xhtml">x</a>' for i in range(6))
            + "</body></html>"
        )
        original = graph_mod._MAX_REFERENCES
        graph_mod._MAX_REFERENCES = 3
        try:
            g = self._graph(opf, {"c1.xhtml": doc})
        finally:
            graph_mod._MAX_REFERENCES = original
        self.assertEqual(len(g["references"]["records"]), 3)
        self.assertTrue(g["references"]["truncated"])
        self.assertEqual(g["references"]["count"], 6)


class TestGraphFixes(unittest.TestCase):
    """Regression pins for the review findings: in-page anchors, SVG
    references, the navigation depth bound, and the loader-matching
    duplicate-manifest-id resolution."""

    def _graph(self, opf, entries):
        with tempfile.TemporaryDirectory() as td:
            path = build_epub(Path(td) / "t.epub", opf, entries)
            return build_graph(load_book(path))

    def test_in_page_anchors_are_not_unresolved(self):
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        doc = (
            '<html><body><p id="fn1">note</p>'
            '<a href="#fn1">back-link</a>'
            '<a href="#nowhere">dangling in-page</a>'
            "</body></html>"
        )
        g = self._graph(opf, {"c1.xhtml": doc})
        refs = g["references"]
        rows = refs["records"]
        in_page = [row for row in rows if row.get("in_page")]
        self.assertEqual(len(in_page), 2)
        self.assertTrue(in_page[0]["fragment_found"])
        self.assertFalse(in_page[1]["fragment_found"])
        self.assertEqual(refs["unresolved"], 0)
        self.assertEqual(refs["in_page"], 2)
        self.assertNotIn("", refs["by_target"])

    def test_whitespace_and_encoded_fragments_keep_the_original_target(self):
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/><itemref idref="c2"/>',
        )
        c1 = (
            '<html><body><p id="café">note</p>'
            '<a href=" #café ">padded</a>'
            '<a href="#caf%C3%A9">encoded</a>'
            '<a href="c2.xhtml#caf%C3%A9">cross-document</a>'
            '<a href="c2.xhtml#literal%20id">literal percent</a>'
            '<a href="c2.xhtml#caf%25C3%25A9">double encoded</a>'
            "</body></html>"
        )
        c2 = '<html><body><p id="café"/><p id="literal%20id"/></body></html>'
        refs = self._graph(opf, {"c1.xhtml": c1, "c2.xhtml": c2})["references"]
        rows = {row["target"]: row for row in refs["records"]}
        self.assertEqual(refs["in_page"], 2)
        self.assertEqual(refs["unresolved"], 0)
        self.assertTrue(rows[" #café "]["in_page"])
        self.assertTrue(rows[" #café "]["fragment_found"])
        self.assertTrue(rows["#caf%C3%A9"]["fragment_found"])
        self.assertTrue(rows["c2.xhtml#caf%C3%A9"]["fragment_found"])
        self.assertEqual(rows["c2.xhtml#caf%C3%A9"]["fragment"], "caf%C3%A9")
        self.assertTrue(rows["c2.xhtml#literal%20id"]["fragment_found"])
        self.assertIs(rows["c2.xhtml#caf%25C3%25A9"]["fragment_found"], False)

    def test_svg_references_are_collected(self):
        opf = _opf(
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        doc = (
            '<html xmlns:xlink="http://www.w3.org/1999/xlink"><body><svg>'
            '<image xlink:href="page1.png"/>'
            '<use xlink:href="symbols.svg#mark"/>'
            '<a xlink:href="c2.xhtml"><text>link</text></a>'
            "</svg></body></html>"
        )
        g = self._graph(
            opf,
            {"c1.xhtml": doc, "page1.png": b"\x89PNG", "symbols.svg": "<svg/>"},
        )
        kinds = {row["kind"] for row in g["references"]["records"]}
        self.assertIn("svg_image", kinds)
        self.assertIn("svg_use", kinds)
        by_kind = {row["kind"]: row for row in g["references"]["records"]}
        self.assertEqual(by_kind["svg_image"]["path"], "page1.png")
        self.assertTrue(by_kind["svg_image"]["resolves"])

    def test_deep_navigation_stops_at_the_depth_bound(self):
        depth = 150
        inner = '<li><a href="c1.xhtml">deep</a></li>'
        entries = inner
        for _ in range(depth):
            entries = f'<li><a href="c1.xhtml">level</a><ol>{entries}</ol></li>'
        opf = _opf(
            NAV_ITEM
            + '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        g = self._graph(opf, {"nav.xhtml": _nav(entries), "c1.xhtml": _doc("<p>x</p>")})
        # the builder bounded the tree: no recursion error, the truncation
        # flag names it, and downstream walkers stay shallow
        self.assertTrue(g["nav"]["truncated"])

    def test_duplicate_manifest_id_resolves_like_the_loader(self):
        opf = _opf(
            '<item id="c1" href="a.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c1" href="b.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        g = self._graph(opf, {"a.xhtml": _doc("<p>a</p>"), "b.xhtml": _doc("<p>b</p>")})
        # the loader keeps the LAST declaration (dict overwrite); the
        # graph's spine row must agree, and both declarations stay listed
        self.assertEqual(g["spine"][0]["path"], "b.xhtml")
        self.assertTrue(g["spine"][0]["resolved"])
        self.assertEqual(g["duplicates"]["manifest_ids"]["records"], ["c1"])
        self.assertEqual(len(g["manifest"]["records"]), 2)

    def test_manifest_section_carries_count_and_flag(self):
        import bindery._graph as graph_mod

        original = graph_mod._MAX_MANIFEST_ROWS
        graph_mod._MAX_MANIFEST_ROWS = 2
        try:
            opf_many = _opf(
                "".join(
                    f'<item id="i{n}" href="c1.xhtml" '
                    'media-type="application/xhtml+xml"/>'
                    for n in range(4)
                ),
                '<itemref idref="c1"/>',
            )
            g = self._graph(opf_many, {"c1.xhtml": _doc("<p>x</p>")})
        finally:
            graph_mod._MAX_MANIFEST_ROWS = original
        self.assertEqual(len(g["manifest"]["records"]), 2)
        self.assertEqual(g["manifest"]["count"], 4)
        self.assertTrue(g["manifest"]["truncated"])


class TestInspectVerb(unittest.TestCase):
    def _epub(self, td):
        opf = _opf(
            NAV_ITEM
            + '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        )
        return build_epub(
            Path(td) / "t.epub",
            opf,
            {
                "nav.xhtml": _nav('<li><a href="c1.xhtml">One</a></li>'),
                "c1.xhtml": _doc("<p>x</p>"),
            },
        )

    def _run(self, *argv):
        parser = cli.build_parser()
        args = parser.parse_args(["inspect", *argv])
        return args, cli.run_inspect(args)

    def test_json_envelope_is_digest_bound(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            path = self._epub(td)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                _args, rc = self._run(str(path), "--json")
            self.assertEqual(rc, 0)
            envelope = json.loads(buf.getvalue())
            self.assertEqual(envelope["tool"], "bindery")
            self.assertEqual(
                envelope["source"]["sha256"],
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            self.assertEqual(envelope["source"]["bytes"], path.stat().st_size)
            self.assertIn("graph", envelope)

    def test_human_tree_smoke(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            path = self._epub(td)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                args, rc = self._run(str(path))
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("rootfiles: content.opf", out)
        self.assertIn("spine: 1 itemref(s), 1 resolved", out)
        self.assertIn("nav: nav.xhtml", out)

    def test_doc_selection_prints_outline(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            path = self._epub(td)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                args, rc = self._run(str(path), "--doc", "c1.xhtml")
        self.assertEqual(rc, 0)
        self.assertIn("document c1.xhtml", buf.getvalue())

    def test_usage_and_invocation_exits(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._epub(td)
            args, rc = self._run(str(path), "--doc", "nope.xhtml")
            self.assertEqual(rc, 2)
            args, rc = self._run(str(Path(td) / "absent.epub"))
            self.assertEqual(rc, 2)
            bad = Path(td) / "bad.epub"
            bad.write_bytes(b"not a zip")
            args, rc = self._run(str(bad))
            self.assertEqual(rc, 1)

    def test_help_json_carries_the_inspect_contract(self):
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as caught:
                cli.main(["--help-json"])
        self.assertEqual(caught.exception.code, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("inspect", data["exit_contract"]["per_verb"])
        inspect = next(s for s in data["subcommands"] if s["name"] == "inspect")
        self.assertIn("--json", [f["flags"][0] for f in inspect["flags"] if f["flags"]])


_HAS_CQUARRY = importlib.util.find_spec("cquarry") is not None


class TestSidecarCalibreId(unittest.TestCase):
    """The sidecar's declared Calibre book id (issue #211) rides the book
    and the graph evidence, read through cquarry's OPF grammar."""

    def _epub_with_id(self, td, identifier_xml):
        opf = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:opf="http://www.idpf.org/2007/opf" '
            'version="3.0" unique-identifier="id"><metadata>'
            '<dc:identifier id="id">urn:isbn:0000000000000</dc:identifier>'
            f"{identifier_xml}</metadata><manifest>"
            + NAV_ITEM
            + '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>'
        )
        return build_epub(
            Path(td) / "t.epub",
            opf,
            {
                "nav.xhtml": _nav('<li><a href="c1.xhtml">One</a></li>'),
                "c1.xhtml": _doc("<p>x</p>"),
            },
        )

    @unittest.skipIf(
        _HAS_CQUARRY is False, "the identity signal needs the cquarry stack"
    )
    def test_declared_id_rides_the_book_and_graph(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._epub_with_id(
                td, '<dc:identifier opf:scheme="calibre">1234</dc:identifier>'
            )
            book = load_book(path)
            self.assertEqual(book.calibre_book_id, "1234")
            self.assertEqual(build_graph(book)["calibre_book_id"], "1234")

    def test_undeclared_id_is_none(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._epub_with_id(td, "")
            book = load_book(path)
            self.assertIsNone(book.calibre_book_id)
            self.assertIsNone(build_graph(book)["calibre_book_id"])


if __name__ == "__main__":
    unittest.main()
