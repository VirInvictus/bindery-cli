"""The profile-aware quality grade (#288): profiles, fatal overrides,
unknown-not-zero conformance, determinism, and the acceptance fixtures
the issue names -- over synthetic EPUBs."""

import tempfile
import unittest
from pathlib import Path

from bindery._audit_book import load_book
from bindery._quality import (
    PROFILES,
    RUBRIC_VERSION,
    grade_quality,
    load_validator_record,
)
from tests.helpers import build_epub

XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def _doc(body: str, title: str = "Chapter") -> str:
    return (
        f"<html {XHTML_NS}><head><title>{title}</title></head>"
        f"<body><h1>{title}</h1>{body}</body></html>"
    )


def _opf(manifest: str, spine: str, *, version: str = "3.0") -> str:
    return (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        f'version="{version}" unique-identifier="id"><metadata/><manifest>'
        f"{manifest}</manifest><spine>{spine}</spine></package>"
    )


def _chaptered(path: Path, *, chapters: int = 6, version: str = "3.0"):
    """The pristine chaptered control: several headed documents, a nav."""
    manifest_items = [
        f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>'
        for i in range(1, chapters + 1)
    ]
    manifest_items.insert(
        0,
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
        'properties="nav"/>',
    )
    entries = {
        "nav.xhtml": _doc("<p><a href='c1.xhtml'>one</a></p>", "Contents"),
        **{
            f"c{i}.xhtml": _doc(
                f"<p>Chapter {i} body text with plenty of prose.</p>", f"Chapter {i}"
            )
            for i in range(1, chapters + 1)
        },
    }
    spine = "".join(f'<itemref idref="c{i}"/>' for i in range(1, chapters + 1))
    return load_book(
        build_epub(path, _opf("".join(manifest_items), spine, version=version), entries)
    )


class TestProfiles(unittest.TestCase):
    def test_pristine_chaptered_book_is_an_a(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
            result = grade_quality(book)
        self.assertEqual(result["grade"], "A")
        self.assertEqual(result["profile"], "reflowable")
        self.assertEqual(result["rubric_version"], RUBRIC_VERSION)

    def test_epub2_declares_legacy_profile_not_a_penalty(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub", version="2.0")
            result = grade_quality(book)
        self.assertEqual(result["profile"], "epub2-legacy")
        # An EPUB 2 with an NCX is not downgraded for lacking a nav doc:
        # the chaptered fixture carries no nav, and the grade stays A.
        self.assertEqual(result["grade"], "A")

    def test_prose_monolith_override_suppresses_the_monolith_penalty(self):
        def big_monolith():
            body = "<p>" + ("word " * 90_000) + "</p>"
            manifest = (
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            )
            return build_epub(
                Path(td) / "m.epub",
                _opf(manifest, '<itemref idref="c1"/>'),
                {"c1.xhtml": _doc(body, "Whole Book")},
            )

        with tempfile.TemporaryDirectory() as td:
            book = load_book(big_monolith())
            reflow = grade_quality(book)
            poetry = grade_quality(book, profile_override="prose-monolith")
        self.assertIn("monolithic", reflow["dimensions"]["structure"]["evidence"])
        self.assertNotIn("monolithic", poetry["dimensions"]["structure"]["evidence"])
        self.assertIn(
            "monolithic-advisory", poetry["dimensions"]["structure"]["evidence"]
        )
        self.assertGreater(poetry["score"], reflow["score"])
        self.assertEqual(poetry["profile_source"], "override")

    def test_unknown_profile_is_a_strict_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
            with self.assertRaises(ValueError):
                grade_quality(book, profile_override="literary")
        self.assertIn("prose-monolith", PROFILES)


class TestHeadingStructure(unittest.TestCase):
    def _structure(self, *bodies: str, toc: str = "") -> dict:
        manifest = ""
        spine = ""
        entries = {}
        for i, body in enumerate(bodies):
            manifest += f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>'
            spine += f'<itemref idref="c{i}"/>'
            entries[f"c{i}.xhtml"] = (
                f"<html {XHTML_NS}><head/><body>{body}</body></html>"
            )
        if toc:
            manifest += (
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
                'properties="nav"/>'
            )
            entries["nav.xhtml"] = (
                f'<html {XHTML_NS} xmlns:epub="http://www.idpf.org/2007/ops"><head/>'
                f'<body><nav epub:type="toc"><h1>Contents</h1><ol>{toc}</ol></nav></body></html>'
            )
        with tempfile.TemporaryDirectory() as td:
            path = build_epub(Path(td) / "a.epub", _opf(manifest, spine), entries)
            return grade_quality(load_book(path))["dimensions"]["structure"]

    def test_completing_the_toc_preserves_the_structure_score(self):
        body = "".join(f'<h1 id="ch{i}">Chapter {i}</h1>' for i in range(1, 4))
        for listed in (2, 3):
            with self.subTest(listed=listed):
                toc = "".join(
                    f'<li><a href="c0.xhtml#ch{i}">Chapter {i}</a></li>'
                    for i in range(1, listed + 1)
                )
                structure = self._structure(body, toc=toc)
                self.assertEqual(structure["score"], 95, structure)
                self.assertEqual(structure["evidence"], ["multi-chapter-docs"])

    def test_off_spine_nav_heading_does_not_count(self):
        structure = self._structure(
            "<p>Plain text.</p>", toc='<li><a href="c0.xhtml">Start</a></li>'
        )
        self.assertEqual(structure["score"], 95)
        self.assertEqual(structure["evidence"], ["no-chapter-structure"])

    def test_any_heading_in_a_later_spine_document_counts(self):
        structure = self._structure("<p>Plain text.</p>", "<h6>The Garden</h6>")
        self.assertEqual(structure["score"], 100)
        self.assertEqual(structure["evidence"], [])

    def test_empty_spine_has_no_heading_penalty(self):
        self.assertNotIn("no-chapter-structure", self._structure()["evidence"])


class TestFatalOverrides(unittest.TestCase):
    def test_stub_flood_is_fatal_even_with_clean_structure(self):
        with tempfile.TemporaryDirectory() as td:
            chapters = 8
            manifest_items = [
                f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>'
                for i in range(1, chapters + 1)
            ]
            stub = "Content unavailable."
            plain = (
                f"<html {XHTML_NS}><head><title>t</title></head>"
                f"<body><p>{stub}</p></body></html>"
            )
            entries = {f"c{i}.xhtml": plain for i in range(1, chapters + 1)}
            book = load_book(
                build_epub(
                    Path(td) / "a.epub",
                    _opf(
                        "".join(manifest_items),
                        "".join(
                            f'<itemref idref="c{i}"/>' for i in range(1, chapters + 1)
                        ),
                    ),
                    entries,
                )
            )
            result = grade_quality(book)
        self.assertEqual(result["grade"], "F")
        self.assertTrue(result["dimensions"]["content"]["fatal"])

    def test_missing_validator_report_is_unknown_not_clean(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
            result = grade_quality(book)
        conf = result["dimensions"]["conformance"]
        self.assertFalse(conf["known"])
        self.assertLess(result["confidence"], 1.0)
        self.assertTrue(any("UNKNOWN" in r for r in conf["reasons"]))

    def test_validator_record_with_fatals_overrides_to_f(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
            result = grade_quality(
                book,
                validator_record={"messages": [{"severity": "fatal"}]},
            )
        self.assertEqual(result["grade"], "F")
        self.assertTrue(result["dimensions"]["conformance"]["fatal"])

    def test_clean_validator_record_scores_known(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
            result = grade_quality(
                book, validator_record={"fatal": 0, "errors": 0, "warnings": 0}
            )
        self.assertTrue(result["dimensions"]["conformance"]["known"])
        self.assertEqual(result["confidence"], 1.0)


class TestDeterminism(unittest.TestCase):
    def test_same_book_grades_identically(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
            one = grade_quality(book)
            two = grade_quality(book)
        self.assertEqual(one, two)

    def test_losing_content_cannot_improve_the_grade(self):
        with tempfile.TemporaryDirectory() as td:
            good = _chaptered(Path(td) / "good.epub")
            damaged = load_book(
                build_epub(
                    Path(td) / "bad.epub",
                    _opf(
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                        '<itemref idref="c1"/><itemref idref="ghost"/>',
                    ),
                    {"c1.xhtml": _doc("<p>only.</p>", "One")},
                )
            )
            a = grade_quality(good)
            b = grade_quality(damaged)
        self.assertLess(b["score"], a["score"])


class TestValidatorRecordLoading(unittest.TestCase):
    def test_unparseable_record_is_a_strict_error(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "rec.json"
            path.write_text("not json", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_validator_record(str(path))

    def test_none_record_is_none(self):
        self.assertIsNone(load_validator_record(None))


if __name__ == "__main__":
    unittest.main()
