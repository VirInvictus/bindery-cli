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
    def _picture_book(self, *, declared=False, caption=""):
        opf = _opf(
            '<item id="page" href="page.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="page"/>',
        )
        if declared:
            opf = opf.replace(
                "<metadata/>",
                '<metadata><meta property="rendition:layout">pre-paginated</meta></metadata>',
            )
        page = (
            f"<html {XHTML_NS}><head/><body>"
            f'<img src="page.jpg" alt="View"/>{caption}</body></html>'
        )
        with tempfile.TemporaryDirectory() as td:
            return load_book(
                build_epub(Path(td) / "book.epub", opf, {"page.xhtml": page})
            )

    def test_declared_fixed_layout_does_not_lose_points_for_empty_pages(self):
        book = self._picture_book(declared=True)
        result = grade_quality(book)
        self.assertEqual(result["profile"], "fixed-layout")
        content = result["dimensions"]["content"]
        self.assertEqual(content["score"], 100.0)
        self.assertEqual(content["evidence"], [])
        self.assertEqual(content["reasons"], [])

    def test_profile_override_controls_image_and_text_penalties_but_keeps_ads(self):
        book = self._picture_book(caption="Download your favorite novels today")
        regular = grade_quality(book)["dimensions"]
        self.assertIn("thin-text", regular["content"]["evidence"])
        self.assertIn("scanned-images", regular["presentation"]["evidence"])
        fixed = grade_quality(book, profile_override="fixed-layout")["dimensions"]
        self.assertNotIn("scanned-images", fixed["presentation"]["evidence"])
        self.assertEqual(fixed["content"]["score"], 95.0)
        self.assertEqual(fixed["content"]["evidence"], ["contamination-ads"])
        self.assertEqual(len(fixed["content"]["reasons"]), 1)

    def test_a_short_picture_caption_is_not_a_placeholder(self):
        book = self._picture_book(
            declared=True, caption="The coast seen from the ridge"
        )
        content = grade_quality(book)["dimensions"]["content"]
        self.assertEqual(content["score"], 100.0)
        self.assertEqual(content["evidence"], [])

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
        self.assertFalse(
            any(r.startswith("repair:") for r in poetry["recommendations"])
        )
        self.assertTrue(any(r.startswith("repair:") for r in reflow["recommendations"]))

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
        fixed = grade_quality(book, profile_override="fixed-layout")
        self.assertTrue(fixed["dimensions"]["content"]["fatal"])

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

    def test_repair_counts_prefer_after_and_accept_before_if_unmeasured(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
        failed = {"fatals": 3, "errors": 12}
        clean = {"fatals": 0, "errors": 0, "warnings": 0}
        for record in (
            {"before": clean, "after": failed},
            {"before": failed, "after": None},
            {**failed, "warnings": 0},
        ):
            with self.subTest(record=record):
                result = grade_quality(book, validator_record=record)
                self.assertEqual(result["grade"], "F")
                self.assertEqual(
                    result["dimensions"]["conformance"]["evidence"],
                    ["validator-errors", "validator-fatal"],
                )

    def test_epubveri_findings_are_counted(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
        for record in (
            {"items": [{"type": "finding", "severity": "warning"}]},
            {
                "tool": "epubveri",
                "inputs": [{"summary": {"fatal": 0, "error": 0, "warning": 1}}],
            },
        ):
            with self.subTest(record=record):
                result = grade_quality(book, validator_record=record)
                conf = result["dimensions"]["conformance"]
                self.assertEqual(conf["score"], 95.0)
                self.assertEqual(conf["evidence"], ["validator-warnings"])

    def test_epubveri_summary_must_agree_with_the_report(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
        summary = {"fatal": 0, "error": 0, "warning": 0, "suppressed": ["usage"]}
        entry = {"status": "ok", "summary": summary}
        report = {
            "tool": "epubveri",
            "convention": "0.7",
            "status": "ok",
            "inputs": [entry],
        }
        result = grade_quality(book, validator_record=report)
        self.assertEqual(result["dimensions"]["conformance"]["score"], 100.0)
        for change in (
            {"convention": "0.8"},
            {"status": "problems"},
            {"inputs": [{**entry, "status": "problems"}]},
            {"inputs": [{"summary": {**summary, "error": 1}}]},
            {"inputs": [{"summary": {**summary, "suppressed": ["error"]}}]},
            {"inputs": [{"summary": {**summary, "suppressed": "info"}}]},
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "validator"),
            ):
                grade_quality(book, validator_record={**report, **change})

    def test_unrecognized_or_malformed_records_are_not_clean(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
        for record in (
            {},
            {"messages": [None]},
            {"messages": [{"severity": "unrecognized"}]},
            {"items": [{}]},
            {"tool": "epubveri", "inputs": []},
            {"after": {}, "before": {"fatal": 0, "errors": 0, "warnings": 0}},
            {"fatal": -1, "errors": 0, "warnings": 0},
            {"fatal": 0, "errors": "0", "warnings": 0},
            {"fatal": 0, "errors": 0, "warnings": False},
        ):
            with (
                self.subTest(record=record),
                self.assertRaisesRegex(ValueError, "validator"),
            ):
                grade_quality(book, validator_record=record)

    def test_foreign_empty_arrays_and_conflicting_records_are_refused(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
        zero = {"fatal": 0, "error": 0, "warning": 0}
        finding = {"type": "finding", "severity": "error"}
        for record in (
            {"items": []},
            {"messages": []},
            {"messages": [{"severity": "suppressed"}]},
            {"items": [{"type": "notice", "severity": "info"}]},
            {"tool": "other", "messages": [{"severity": "info"}]},
            {"messages": [], "checker": {"nFatal": 0, "nError": 1, "nWarning": 0}},
            {"messages": [], "after": {"fatals": 3, "errors": 12}},
            {"tool": "epubveri", "convention": "0.8", "items": [finding]},
            {"tool": "epubveri", "status": "ok", "items": [finding]},
            {"tool": "epubveri", "inputs": [{"summary": zero, "items": [finding]}]},
            {"tool": "epubveri", "inputs": [{"summary": zero}], "items": [finding]},
            {"tool": "epubveri", "items": [finding], "summary": zero},
        ):
            with (
                self.subTest(record=record),
                self.assertRaisesRegex(ValueError, "validator"),
            ):
                grade_quality(book, validator_record=record)

    def test_epubcheck_checker_disambiguates_empty_and_counts_real_messages(self):
        with tempfile.TemporaryDirectory() as td:
            book = _chaptered(Path(td) / "a.epub")
        checker = {"nFatal": 0, "nError": 0, "nWarning": 0}
        # EPUBCheck uses `items` for manifest resources, not findings.
        record = {"checker": checker, "messages": [], "items": [{"id": "c1"}]}
        clean = grade_quality(book, validator_record=record)["dimensions"][
            "conformance"
        ]
        self.assertTrue(clean["known"])
        self.assertEqual(clean["score"], 100.0)
        record = {
            **record,
            "checker": {**checker, "nError": 1},
            "messages": [{"severity": "ERROR", "ID": "RSC-005"}],
        }
        error = grade_quality(book, validator_record=record)["dimensions"][
            "conformance"
        ]
        self.assertEqual(error["evidence"], ["validator-errors"])

    def test_fixed_layout_preserves_placeholder_signature_without_short_stub(self):
        book = TestProfiles()._picture_book(
            declared=True, caption="Content unavailable. " + "A very long notice. " * 50
        )
        content = grade_quality(book)["dimensions"]["content"]
        self.assertIn("placeholder-stubs", content["evidence"])
        self.assertLess(content["score"], 100)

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
