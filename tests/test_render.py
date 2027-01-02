"""`bindery render` (#321): edits that keep every word and change how it looks,
edits that should pass, and the browser's isolation. The tests that lay out
pages are skipped when no Chrome or Chromium is installed."""

import io
import json
import socket
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import _browser, _render, cli
from tests.corpus import Page, Sample, fixed_layout, write_archive

HAS_BROWSER = _browser.find_browser() is not None
CSS = "OEBPS/style.css"
LINK = '<link rel="stylesheet" type="text/css" href="style.css"/>'
PNG = (
    b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\0\x01\0\0\0\x01\x08\x06\0\0\0\x1f\x15\xc4\x89"
    b"\0\0\0\rIDATx\x9cc\xf8\xff\xff?\0\x05\xfe\x02\xfe\xa7\x9a\xa0\xa0\0\0\0\0IEND\xaeB`\x82"
)


class RenderCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.before, self.after = self.root / "a.epub", self.root / "b.epub"

    def book(self, path: Path, bodies, css: str = "", **extra) -> None:
        bodies = [bodies] if isinstance(bodies, str) else bodies
        pages = [Page(f"c{i}.xhtml", b, head=LINK) for i, b in enumerate(bodies, 1)]
        files = {CSS: css} | {f"OEBPS/{k}": v for k, v in extra.items()}
        Sample(pages, nav=[("One", "c1.xhtml")], extra=files).write(path)

    def run_cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(
                ["render", str(self.before), str(self.after), *map(str, argv)]
            )
        self.assertNotIn("Traceback", err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def result(self, *argv, code: int = 0) -> dict:
        target = self.root / "out.json"
        got, self.out, err = self.run_cli("--json", target, *argv)
        self.assertEqual(got, code, err + self.out)
        return json.loads(target.read_text())["result"]

    def kinds(self, result: dict) -> set[str]:
        return {c["kind"] for r in result["changes"]["records"] for c in r["changes"]}


class TestWithoutABrowser(RenderCase):
    def setUp(self):
        super().setUp()
        self.book(self.before, "<p>One</p>")
        self.book(self.after, "<p>One</p>", "p { color: red }")

    def test_it_says_it_was_skipped(self):
        with mock.patch.object(_render, "find_browser", return_value=None):
            result = self.result(code=3)
            _code, out, err = self.run_cli("--strict")
        self.assertEqual((result["status"], result["verdict"]), ("skipped", "unproven"))
        self.assertEqual(out, "")
        self.assertIn("Nothing was compared", err)

    @unittest.skipIf(_browser.sys.platform == "win32", "needs POSIX pipes")
    def test_a_program_that_is_not_a_browser(self):
        for body in ("exit 0", "echo no >&4; sleep 60"):
            fake = self.root / "chrome"
            fake.write_text(f"#!/bin/sh\n{body}\n")
            fake.chmod(0o755)
            with (
                self.subTest(body),
                mock.patch.object(_browser, "_START_SECONDS", 1),
            ):
                result = self.result("--browser", fake, code=3)
                self.assertEqual(result["status"], "skipped")

    def test_usage(self):
        full = self.root / "full"
        full.mkdir()
        (full / "x").touch()
        for argv, words in (
            (["--expect", "colour"], "does not know colour"),
            (["--viewport", "big"], "--viewport"),
            (["--max-documents", "0"], "--max-documents"),
            (["--screenshots", full], "not an empty folder"),
            (["--json", self.before], "--json"),
        ):
            with self.subTest(argv):
                code, _out, err = self.run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn(words, err)
        self.after.write_bytes(b"junk")
        self.assertEqual(self.run_cli()[0], 1)
        self.after.unlink()
        self.assertEqual(self.run_cli()[0], 2)


@unittest.skipUnless(HAS_BROWSER, "no Chrome or Chromium")
class TestComparison(RenderCase):
    def compare(self, before, after, css="", css_after=None, *argv, **extra) -> dict:
        self.book(self.before, before, css, **extra)
        self.book(self.after, after, css if css_after is None else css_after, **extra)
        return self.result(*argv)

    def test_a_cut_that_changes_nothing_visible(self):
        result = self.compare(
            "<p>One <b>two</b></p><p>Three</p>",
            ["<p>One <b>two</b></p>", "<p>Three</p>"],
        )
        self.assertEqual(result["verdict"], "same")
        self.assertEqual(result["passages"]["compared"], 2)

    def test_the_same_words_that_look_different(self):
        paragraphs = ["<p>One</p>", "<p>Two</p>"]
        whole = "".join(paragraphs)
        for name, before, after, css, css_after, kind in (
            (
                "a cut changes :first-child",
                whole,
                paragraphs,
                "p { text-indent: 2em } p:first-child { text-indent: 0 }",
                None,
                "text-indent",
            ),
            (
                "a cut restarts a counter",
                whole,
                paragraphs,
                "p { counter-increment: n } p::before { content: counter(n) '. ' }",
                None,
                "generated-text",
            ),
            (
                "a cut restarts a list",
                "<ol><li>One</li><li>Two</li></ol>",
                ["<ol><li>One</li></ol>", "<ol><li>Two</li></ol>"],
                "",
                None,
                "generated-text",
            ),
            (
                "a lost font",
                whole,
                whole,
                "p { font-family: monospace }",
                "",
                "font-used",
            ),
            (
                "a lost direction",
                '<p dir="rtl">One</p>',
                "<p>One</p>",
                "",
                None,
                "direction",
            ),
            (
                "vertical text",
                whole,
                whole,
                "p { writing-mode: vertical-rl }",
                "",
                "writing-mode",
            ),
            (
                "verse that now wraps",
                "<p>One\n two</p>",
                "<p>One\n two</p>",
                "p { white-space: pre }",
                "",
                "white-space-collapse",
            ),
            (
                "a table column",
                "<table><tr><td>One</td><td>Two</td></tr></table>",
                '<table><tr><td>One</td><td style="text-align:right">Two</td></tr></table>',
                "",
                None,
                "text-align",
            ),
            (
                "one styled word",
                "<p>One <i>two</i> three</p>",
                "<p>One two three</p>",
                "",
                None,
                "font-style",
            ),
            (
                "a superscript",
                "<p>One<sup>2</sup></p>",
                "<p>One<span>2</span></p>",
                "",
                None,
                "vertical-align",
            ),
            (
                "ruby size",
                "<p><ruby>One<rt>two</rt></ruby></p>",
                "<p><ruby>One<rt>two</rt></ruby></p>",
                "",
                "rt { font-size: 200% }",
                "font-size",
            ),
            (
                "a resized picture",
                '<p>One <img src="i.png" alt="" width="50" height="50"/></p>',
                '<p>One <img src="i.png" alt="" width="90" height="50"/></p>',
                "",
                None,
                "image-size",
            ),
        ):
            with self.subTest(name):
                result = self.compare(before, after, css, css_after, **{"i.png": PNG})
                self.assertEqual(result["verdict"], "changed")
                self.assertIn(kind, self.kinds(result))
                self.assertIn(kind, _render.KINDS)
                self.assertEqual(self.run_cli("--strict")[0], 1)

    def test_pictures_and_drawings(self):
        drawing = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="{}" height="40"></svg>'
        )
        result = self.compare(
            f"<p>One {drawing.format(40)}</p>", f"<p>One {drawing.format(80)}</p>"
        )
        self.assertEqual(result["verdict"], "changed")
        image = '<p>One <img src="{}" alt=""/></p>'
        result = self.compare(
            image.format("i.png"), image.format("gone.png"), **{"i.png": PNG}
        )
        self.assertLessEqual({"image", "missing-file"}, self.kinds(result))

    def test_an_intended_change(self):
        css = "p {{ font-size: {} }}"
        args = ("<p>One</p>", "<p>One</p>", css.format("16px"), css.format("20px"))
        result = self.compare(
            *args, "--strict", "--expect", "font-size,margin-top,margin-bottom"
        )
        self.assertEqual(result["verdict"], "expected")
        self.assertEqual(self.run_cli("--strict", "--expect", "color")[0], 1)

    def test_what_was_not_compared_is_unproven(self):
        result = self.compare("<p>One</p><p>Two</p>", "<p>One</p><p>New</p>")
        self.assertEqual(result["verdict"], "unproven")
        self.assertEqual(result["passages"]["only_in_source"]["count"], 1)
        self.assertEqual(self.run_cli("--strict")[0], 1)
        result = self.compare("<p>One</p>", "<p>One<br></p>")
        self.assertEqual(result["verdict"], "unproven")
        self.assertIn("OEBPS/c1.xhtml", result["documents"]["failures"])
        result = self.compare(
            ["<p>One</p>", "<p>Two</p>"], ["<p>One</p>", "<p>Two</p>"], "", "p{margin-top:1px}",
            "--max-documents", "1", "--expect", "margin-top",
        )  # fmt: skip
        self.assertEqual(result["verdict"], "unproven")

    def test_unchanged_documents_are_not_rendered(self):
        result = self.compare(["<p>One</p>", "<p>Two</p>"], ["<p>One</p>", "<p>2</p>"])
        documents = result["documents"]
        self.assertEqual((documents["unchanged"], documents["source_rendered"]), (1, 1))

    def test_fixed_layout(self):
        fixed_layout(self.before)
        import zipfile

        with zipfile.ZipFile(self.before) as z:
            files = {n: z.read(n) for n in z.namelist() if n != "mimetype"}
        package = next(n for n in files if n.endswith(".opf"))
        first, second = [
            line
            for line in files[package].decode().replace("><", ">\n<").split("\n")
            if "<itemref" in line
        ][:2]
        text = files[package].decode().replace(first, "@").replace(second, first)
        write_archive(self.after, files | {package: text.replace("@", second)})
        result = self.result()
        self.assertEqual(result["layout"], "fixed")
        self.assertIn("page-order", self.kinds(result))

    def test_the_summary_counts_every_passage(self):
        text = "<p>One</p>" * 30
        with mock.patch.object(_render, "MAX_RECORDS", 5):
            result = self.compare(text, text, "", "p { color: red; text-align: left }")
        self.assertEqual(len(result["changes"]["records"]), 5)
        (row,) = result["summary"]["records"]  # left is where it was already
        self.assertEqual((row["kind"], row["count"]), ("color", 30))
        self.assertIn("30 x color", self.out)

    def test_screenshots(self):
        folder = self.root / "shots"
        result = self.compare(
            "<p>One</p>", "<p>One</p>", "", "p { color: red }", "--screenshots", folder
        )
        self.assertEqual(result["screenshots"], ["001-after.png", "001-before.png"])
        for name in result["screenshots"]:
            self.assertTrue((folder / name).read_bytes().startswith(b"\x89PNG"))

    def test_it_is_isolated(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        reached = []

        def listen():
            try:
                server.accept()
                reached.append(True)
            except OSError:
                pass

        threading.Thread(target=listen, daemon=True).start()
        here = f"http://127.0.0.1:{server.getsockname()[1]}/"
        secret = self.root / "secret.css"
        secret.write_text("p { color: rgb(1, 2, 3) }")
        body = (
            f'<p>One <img src="{here}x.png" alt=""/></p><p id="t">Two</p>'
            f'<iframe src="{here}"></iframe>'
            '<script>document.getElementById("t").textContent = "RAN"</script>'
        )
        css = f'@import "{here}a.css"; @import "{secret.as_uri()}";'
        css += f"@font-face {{ font-family: F; src: url({here}f.woff) }} p {{ font-family: F }}"
        temporary = self.root / "tmp"
        temporary.mkdir()
        with mock.patch.object(tempfile, "tempdir", str(temporary)):
            result = self.compare(body, body + "<p>Three</p>", css)
        self.assertEqual(reached, [])
        self.assertIn(f"{here}a.css", result["addresses_refused"])
        raw = (self.root / "out.json").read_text()
        self.assertNotIn("RAN", raw)
        self.assertNotIn("rgb(1, 2, 3)", raw)
        self.assertEqual(list(temporary.iterdir()), [])
        self.assertTrue(any("scripts are off" in n for n in result["coverage"]))

    def test_a_page_cannot_lead_elsewhere(self):
        for target in ("c2.xhtml", "https://example.org/", "file:///etc/hostname"):
            head = f'<meta http-equiv="refresh" content="0;url={target}"/>'
            for path, text in ((self.before, "Two"), (self.after, "2")):
                pages = [
                    Page("c1.xhtml", f"<p>One</p><p>{text}</p>", head=head),
                    Page("c2.xhtml", "<p>ELSEWHERE</p>"),
                ]
                Sample(pages, nav=[("One", "c1.xhtml")]).write(path)
            with self.subTest(target):
                result = self.result()
                self.assertEqual(result["passages"]["compared"], 1)
                self.assertNotIn("ELSEWHERE", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
