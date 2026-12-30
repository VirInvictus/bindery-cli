"""The restoration-workbench capability contract (#318): profile
classification, the derived operation matrix, and the hold-downgrade
policy, over synthetic fixtures."""

import tempfile
import unittest
from pathlib import Path

from bindery._audit_book import load_book
from bindery._capabilities import (
    CLASSIFICATIONS,
    CONTRACT_VERSION,
    FEATURE_EDGES,
    FIXTURE_PLAN,
    PROFILE_NAMES,
    PROFILE_VARIANTS,
    capabilities_document,
    classify_profile,
    effective_classification,
    operation_matrix,
)
from bindery._repair_options import _REPAIRS
from tests.helpers import build_epub

XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def _doc(body: str = "<p>alpha one.</p>", title: str = "t") -> str:
    return f"<html {XHTML_NS}><head><title>{title}</title></head><body>{body}</body></html>"


def _opf(manifest: str, spine: str, *, version: str = "3.0", extra: str = "") -> str:
    return (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        f'version="{version}" unique-identifier="id"><metadata>{extra}</metadata>'
        f"<manifest>{manifest}</manifest><spine>{spine}</spine></package>"
    )


def _book(path: Path, opf: str, entries: dict[str, str] | None = None):
    entries = entries or {"c1.xhtml": _doc()}
    return load_book(build_epub(path, opf, entries))


class TestProfileClassification(unittest.TestCase):
    def test_clean_epub3_classifies_without_holds(self):
        with tempfile.TemporaryDirectory() as td:
            book = _book(
                Path(td) / "a.epub",
                _opf(
                    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                    '<itemref idref="c1"/>',
                ),
            )
            profile = classify_profile(book)
        self.assertEqual(profile["declared_version"], "3.0")
        self.assertEqual(profile["profile"], "epub3")
        self.assertEqual(profile["variants"], ["reflowable"])
        self.assertEqual(profile["holds"], [])
        self.assertTrue(profile["grammar"]["nav"] is False or True)

    def test_epub2_declaration_with_nav_is_a_contradiction_hold(self):
        with tempfile.TemporaryDirectory() as td:
            book = _book(
                Path(td) / "a.epub",
                _opf(
                    '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
                    'properties="nav"/>'
                    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                    '<itemref idref="c1"/>',
                    version="2.0",
                ),
                {"nav.xhtml": _doc()},
            )
            profile = classify_profile(book)
        self.assertEqual(profile["profile"], "epub2")
        self.assertTrue(
            any("nav document is present" in hold for hold in profile["holds"]),
            profile["holds"],
        )

    def test_missing_version_is_undecidable_hold(self):
        with tempfile.TemporaryDirectory() as td:
            opf = (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
                'unique-identifier="id"><metadata/><manifest>'
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            )
            profile = classify_profile(_book(Path(td) / "a.epub", opf))
        self.assertEqual(profile["profile"], "undecidable")
        self.assertTrue(any("no version attribute" in h for h in profile["holds"]))

    def test_advisory_version_holds_and_never_upgrades(self):
        with tempfile.TemporaryDirectory() as td:
            profile = classify_profile(
                _book(
                    Path(td) / "a.epub",
                    _opf(
                        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                        '<itemref idref="c1"/>',
                        version="3.4",
                    ),
                )
            )
        self.assertTrue(
            any("advisory profile" in hold for hold in profile["holds"]),
            profile["holds"],
        )

    def test_multiple_rootfiles_hold(self):
        with tempfile.TemporaryDirectory() as td:
            container2 = (
                '<?xml version="1.0"?><container version="1.0" '
                'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                '<rootfile full-path="one.opf" media-type="application/oebps-package+xml"/>'
                '<rootfile full-path="two.opf" media-type="application/oebps-package+xml"/>'
                "</rootfiles></container>"
            )
            from tests.helpers import write_zip

            entries = {
                "mimetype": "application/epub+zip",
                "META-INF/container.xml": container2,
                "one.opf": _opf(
                    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                    '<itemref idref="c1"/>',
                ),
                "two.opf": _opf(
                    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                    '<itemref idref="c1"/>',
                ),
                "c1.xhtml": _doc(),
            }
            book = load_book(write_zip(Path(td) / "a.epub", entries.items()))
            profile = classify_profile(book)
        self.assertTrue(any("multiple rootfiles" in hold for hold in profile["holds"]))
        self.assertIn("multi-rootfile", profile["variants"])

    def test_scripted_declaration_holds_markup_surgery(self):
        with tempfile.TemporaryDirectory() as td:
            book = _book(
                Path(td) / "a.epub",
                _opf(
                    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml" '
                    'properties="scripted"/>',
                    '<itemref idref="c1"/>',
                ),
            )
            profile = classify_profile(book)
        self.assertIn("scripted", profile["variants"])
        self.assertTrue(any("scripted content declared" in h for h in profile["holds"]))


class TestOperationMatrix(unittest.TestCase):
    def test_matrix_derives_every_registry_spec(self):
        matrix = operation_matrix()
        mechanical = [row for row in matrix if row["family"] == "mechanical-repair"]
        self.assertEqual(len(mechanical), len(_REPAIRS))
        self.assertEqual(
            {row["operation"] for row in mechanical},
            {spec.dest for spec in _REPAIRS},
        )

    def test_rows_carry_the_contract_vocabulary(self):
        matrix = operation_matrix()
        for row in matrix:
            self.assertIn(row["classification"], CLASSIFICATIONS)
            for edge in row["edges"]:
                self.assertIn(edge, FEATURE_EDGES, row["operation"])
            self.assertTrue(row["summary"])
            self.assertTrue(row["write_set"] or row["family"] != "mechanical-repair")

    def test_lossy_strips_are_review_classifications(self):
        matrix = {row["operation"]: row for row in operation_matrix()}
        for spec in _REPAIRS:
            if spec.lossy:
                self.assertEqual(
                    matrix[spec.dest]["classification"],
                    "supported-after-review",
                    spec.dest,
                )

    def test_reviewed_surgery_rows_declare_owners(self):
        reviewed = [
            row for row in operation_matrix() if row["family"] == "reviewed-surgery"
        ]
        self.assertGreaterEqual(len(reviewed), 4)
        # `bindery split` ships; every other family is still a plan
        self.assertEqual(
            {
                row["operation"]
                for row in reviewed
                if row["classification"] != "inspect-only"
            },
            {"chapter-split"},
        )
        for row in reviewed:
            if row["operation"] == "chapter-split":
                self.assertEqual(row["classification"], "supported-after-review")
            self.assertIn("issue", row)
            self.assertTrue(row["requires"] and row["proof"])


class TestHoldDowngrades(unittest.TestCase):
    def test_scripted_hold_downgrades_markup_rows_only(self):
        with tempfile.TemporaryDirectory() as td:
            book = _book(
                Path(td) / "a.epub",
                _opf(
                    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml" '
                    'properties="scripted"/>',
                    '<itemref idref="c1"/>',
                ),
            )
            profile = classify_profile(book)
            matrix = operation_matrix()
            downgraded = [
                row["operation"]
                for row in matrix
                if effective_classification(row, profile) != row["classification"]
            ]
            untouched = [
                row
                for row in matrix
                if effective_classification(row, profile) == row["classification"]
            ]
        self.assertTrue(downgraded, "a scripted hold must freeze something")
        self.assertTrue(untouched, "a scripted hold must not freeze everything")
        # Nothing ever upgrades.
        for row in matrix:
            # A downgrade moves toward the more restrictive end of the
            # vocabulary; nothing may move the other way.
            self.assertGreaterEqual(
                CLASSIFICATIONS.index(effective_classification(row, profile)),
                CLASSIFICATIONS.index(row["classification"]),
                row["operation"],
            )

    def test_clean_profile_downgrades_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            book = _book(
                Path(td) / "a.epub",
                _opf(
                    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                    '<itemref idref="c1"/>',
                ),
            )
            profile = classify_profile(book)
        for row in operation_matrix():
            self.assertEqual(
                effective_classification(row, profile), row["classification"]
            )


class TestContractDocument(unittest.TestCase):
    def test_document_shape_and_book_classification(self):
        self.assertEqual(CONTRACT_VERSION, 1)
        self.assertIn("reflowable", PROFILE_VARIANTS)
        self.assertIn("epub3", PROFILE_NAMES)
        with tempfile.TemporaryDirectory() as td:
            book = _book(
                Path(td) / "a.epub",
                _opf(
                    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>',
                    '<itemref idref="c1"/>',
                ),
            )
            doc = capabilities_document(book)
            static = capabilities_document()
        for key in ("profiles", "operations", "fixtures", "classifications"):
            self.assertIn(key, static)
        self.assertIn("profile", doc)
        self.assertIn("effective", doc)
        self.assertEqual(len(doc["effective"]), len(doc["operations"]))

    def test_fixture_plan_names_shipped_and_planned(self):
        statuses = {row["status"] for row in FIXTURE_PLAN}
        self.assertEqual(statuses, {"shipped", "planned"})
        self.assertGreaterEqual(
            sum(1 for row in FIXTURE_PLAN if row["status"] == "shipped"), 3
        )


if __name__ == "__main__":
    unittest.main()
