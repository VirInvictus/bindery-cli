"""`bindery listings` (#322): what counts as code, what is only a guess, the
digests and notes, companion files and links, and that nothing leaks or runs."""

import hashlib
import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bindery import cli
from tests.corpus import CORPUS, Page, Sample, chapter_entries, write_archive


class ListingsCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "book.epub"

    def run_cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["listings", *map(str, argv)])
        self.assertNotIn("Traceback", err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def inventory(self) -> dict:
        before = self.path.read_bytes()
        target = self.root / "out.json"
        with mock.patch.object(socket, "socket", side_effect=AssertionError):
            code, self.out, err = self.run_cli(self.path, "--json", target)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.path.read_bytes(), before)
        self.raw = target.read_text()
        return json.loads(self.raw)["result"]

    def read(self, body: str, css: str = "", **extra) -> dict:
        sample = Sample(
            [Page("c1.xhtml", '<h1 id="ch1">One</h1>' + body)],
            nav=chapter_entries(1),
            extra={"OEBPS/style.css": css, **extra},
        )
        sample.write(self.path)
        return self.inventory()

    def one(self, body: str, css: str = "") -> dict:
        (row,) = self.read(body, css)["listings"]["records"]
        return row


class TestKinds(ListingsCase):
    def test_what_the_markup_states(self):
        for body, kind, language in (
            ('<pre><code class="language-python">x</code></pre>', "code", "python"),
            ('<pre class="brush: js">x</pre>', "code", "js"),
            (
                '<div class="highlight"><pre data-lang="C++">x</pre></div>',
                "code",
                "C++",
            ),
            ('<pre class="programlisting">x</pre>', "code", None),
            ("<pre><code>x</code></pre>", "code", None),
            ("<pre>$ ls\na.txt</pre>", "transcript", None),
            ("<pre>&gt;&gt;&gt; 1 + 1\n2</pre>", "transcript", None),
            ("<pre><kbd>ls</kbd> <samp>a</samp></pre>", "transcript", None),
            ('<pre class="console">x</pre>', "transcript", None),
            ("<pre><samp>done</samp></pre>", "output", None),
            ('<pre class="algorithm">x</pre>', "pseudocode", None),
            ('<pre class="poem">x</pre>', "verse", None),
            ('<pre class="equation">x</pre>', "math", None),
            ("<p>Listing 1. A test</p><pre>x</pre>", "code", None),
        ):
            with self.subTest(body):
                row = self.one(body)
                self.assertEqual((row["kind"], row["language"]), (kind, language))
                self.assertFalse(row["uncertain"])

    def test_what_only_looks_like_code_is_uncertain(self):
        css = "p.cmd, .x { font-family: 'Courier New', monospace }"
        for body, kind in (
            ("<pre>  *  \n *** </pre>", "preformatted"),
            ('<p class="cmd">a = 1</p>', "monospace"),
            ('<p style="font-family: Consolas">a = 1</p>', "monospace"),
            (
                '<figure><img src="i.png" alt=""/><figcaption>Listing 2</figcaption>'
                "</figure>",
                "image",
            ),
            ('<p>Listing 3: main</p><p><img src="i.png" alt=""/></p>', "image"),
            ('<p><img src="i.png" alt="Code 1-2"/></p>', "image"),
        ):
            with self.subTest(body):
                row = self.one(body, css)
                self.assertEqual((row["kind"], row["uncertain"]), (kind, True))

    def test_ordinary_pictures_and_prose_are_not_listings(self):
        result = self.read(
            '<figure><img src="i.png" alt="A boat"/><figcaption>Figure 1</figcaption>'
            "</figure><p>For example 3 boats left.</p><p>Plain.</p>"
            '<p>Example 4.6 Take two boats.</p><p><img src="i.png" alt=""/></p>'
        )
        self.assertEqual(result["listings"]["count"], 0)
        self.assertIn("0 listing(s)", self.out)

    def test_inline_code_is_counted_apart(self):
        result = self.read(
            "<h2>The <code>run</code> call</h2><p>Type <kbd>q</kbd>; it says "
            "<samp>bye</samp>.</p><p><code>a = 1<br/>b = 2</code></p>"
        )
        self.assertEqual(
            [(row["id"], row["kind"]) for row in result["inline"]["records"]],
            [("C1", "code"), ("C2", "input"), ("C3", "output")],
        )
        (row,) = result["listings"]["records"]
        self.assertEqual((row["lines"], row["heading"]), (2, "The run call"))
        self.assertIn("line breaks come from <br>", row["notes"])


class TestFacts(ListingsCase):
    def test_the_digest_covers_the_exact_text(self):
        text = "if a:\n\treturn\u00a0b &amp; <b>c</b>\n"
        row = self.one(f"<pre>{text}</pre>")
        exact = "if a:\n\treturn\u00a0b & c\n"
        self.assertEqual(row["text_sha256"], hashlib.sha256(exact.encode()).hexdigest())
        self.assertEqual((row["lines"], row["indentation"]), (2, "tabs"))
        self.assertIn("has no-break spaces", row["notes"])
        other = self.one(f"<pre>{text}</pre>".replace("\t", "    "))
        self.assertNotEqual(other["text_sha256"], row["text_sha256"])

    def test_notes(self):
        for body, note in (
            ("<pre>a\n\tb\n  c</pre>", "mixes tabs and spaces"),
            ("<pre>a\u200bb</pre>", "has invisible characters"),
            ("<pre>print(\u201chi\u201d)</pre>", "has curly quotes"),
            ("<pre>1 a\n2 b\n3 c</pre>", "line numbers are part of the text"),
            (
                '<pre><span class="lineno">9</span>a</pre>',
                "line numbers are part of the text",
            ),
            ("<pre>long \u21b5\n line</pre>", "has marks for wrapped lines"),
            ('<pre class="w">a</pre>', "long lines wrap on screen"),
            ("<pre><div>a</div><div>b</div></pre>", "line breaks come from elements"),
        ):
            with self.subTest(note):
                row = self.one(body, ".w { white-space: pre-wrap }")
                self.assertIn(note, row["notes"])
        self.assertEqual(self.one("<pre>1 a\n7 b\n3 c</pre>")["notes"], [])

    def test_monospace_paragraphs_are_one_listing(self):
        line = '<p class="cmd">{}</p>'
        body = line.format("a = 1") + line.format("b = 2") + "<p>Then:</p>"
        result = self.read(body + line.format("c = 3"), ".cmd{font-family:monospace}")
        rows = result["listings"]["records"]
        self.assertEqual([row["lines"] for row in rows], [2, 1])

    def test_captions_and_file_names_are_stated_never_guessed(self):
        for body, caption, filename in (
            (
                "<figure><figcaption>Listing 2.1: src/main.rs</figcaption><pre>x</pre>"
                "</figure>",
                "Listing 2.1: src/main.rs",
                "src/main.rs",
            ),
            ("<pre>x</pre><p>Example 4. Run it</p>", "Example 4. Run it", None),
            ('<pre data-filename="a.py">x</pre>', None, "a.py"),
            ("<p>See main.py below.</p><pre>x</pre>", None, None),
            (f"<p>Example 4.6 {'word ' * 40}</p><pre>x</pre>", None, None),
        ):
            with self.subTest(body):
                row = self.one(body)
                self.assertEqual((row["caption"], row["filename"]), (caption, filename))

    def test_repeats_and_damage(self):
        result = self.read("<pre>same</pre><p>x</p><pre>same</pre>")
        rows = result["listings"]["records"]
        self.assertEqual([row["same_text_as"] for row in rows], [None, "L1"])
        row = self.one("<div><pre>never closed</div>")
        self.assertIn("its element is not closed correctly", row["notes"])
        for name in ("damaged-entries", "truly-missing-content", "clean-epub3"):
            if name in CORPUS:
                CORPUS[name](self.path)
                self.inventory()


class TestPrivacyAndSafety(ListingsCase):
    def test_code_appears_only_when_chosen(self):
        self.read("<pre>SECRET = 1\nNEXT\x85 \u202e</pre><p><code>INLINE</code></p>")
        for text in (self.out, self.raw):
            self.assertNotIn("SECRET", text)
            self.assertNotIn("INLINE", text)
        code, out, _err = self.run_cli(self.path, "--show", "l1")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("SECRET = 1\nNEXT"))
        self.assertNotIn("\u202e", out)
        code, out, _err = self.run_cli(self.path, "--show", "C1")
        self.assertEqual(out, "INLINE\n")
        code, _out, err = self.run_cli(self.path, "--show", "L9")
        self.assertEqual(code, 2)
        self.assertIn("no listing has the id", err)

    def test_a_shown_listing_is_bounded(self):
        self.read("<pre>" + "line\n" * 500 + "</pre>")
        code, out, err = self.run_cli(self.path, "--show", "L1")
        self.assertEqual((code, len(out.splitlines())), (0, 200))
        self.assertIn("cut short", err)

    def test_companion_files_and_links(self):
        targets = (
            "code/a.py",
            "code/gone.zip",
            "../../etc/passwd",
            "/etc/passwd",
            "file:///etc/passwd",
            "javascript:run()",
            "C:\\temp\\x.py",
            "https://github.com/a/b",
            "https://example.org/x.tar.gz",
            "https://example.org/about",
            "https://github.com.example.org/",
        )
        body = "".join(f'<p><a href="{t}">x</a></p>' for t in targets)
        sample = Sample([Page("c1.xhtml", body)], nav=[("One", "c1.xhtml")])
        files = sample.entries() | {"OEBPS/code/a.py": "x", "OEBPS/b.csv": "1,2"}
        write_archive(self.path, files)
        result = self.inventory()
        self.assertEqual(
            [(r["path"], r["linked_from"]) for r in result["companions"]["records"]],
            [("OEBPS/b.csv", []), ("OEBPS/code/a.py", ["OEBPS/c1.xhtml"])],
        )
        found = {row["target"]: row["status"] for row in result["links"]["records"]}
        self.assertEqual(
            found,
            dict.fromkeys(targets[2:7], "unsafe")
            | dict.fromkeys(targets[7:9], "external")
            | {"code/gone.zip": "missing"},
        )
        self.assertEqual(result["links"]["external_total"], 4)

    def test_scripts_are_not_read_as_code(self):
        result = self.read("<script>var a = 1;</script><pre>x</pre>")
        self.assertEqual(result["listings"]["count"], 1)


if __name__ == "__main__":
    unittest.main()
