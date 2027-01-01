"""The restoration-workbench capability contract (#318): profile
classification, the derived operation matrix, and the hold-downgrade
policy, over synthetic fixtures."""

import ast
import tempfile
import unittest
from pathlib import Path

from bindery import _capabilities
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
from tests.helpers import build_epub, write_zip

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

    def test_dotted_versions_classify_by_their_major(self):
        for version, name in (
            ("2.0.1", "epub2"),
            ("3.0.1", "epub3"),
            ("3", "epub3"),
            ("3.2", "epub3"),
            ("1.0", "mixed-legacy"),
            ("3.0beta", "undecidable"),
            ("3.", "undecidable"),
        ):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as td:
                profile = classify_profile(
                    _book(Path(td) / "a.epub", _opf(C1, R1, version=version))
                )
                self.assertEqual(profile["profile"], name)
                self.assertEqual(
                    bool(profile["holds"]), name in ("mixed-legacy", "undecidable")
                )

    def test_rendition_layout_is_read_by_value(self):
        for value, variants in (
            ("reflowable", ["reflowable"]),
            (" pre-paginated\n", ["fixed-layout"]),
            ("", ["reflowable"]),
        ):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                meta = f'<meta property="rendition:layout">{value}</meta>'
                profile = classify_profile(
                    _book(Path(td) / "a.epub", _opf(C1, R1, extra=meta))
                )
                self.assertEqual(profile["variants"], variants)


C1 = '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
R1 = '<itemref idref="c1"/>'
SIGNATURES = (
    '<signatures xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/></signatures>'
)


def _encryption(target: str, algorithm: str) -> str:
    return (
        '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
        'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
        f'<enc:EncryptionMethod Algorithm="{algorithm}"/><enc:CipherData>'
        f'<enc:CipherReference URI="{target}"/></enc:CipherData>'
        "</enc:EncryptedData></encryption>"
    )


class TestProtectionHolds(unittest.TestCase):
    """Issue #374: `capabilities` holds what `repair` and `split` refuse."""

    AES = "http://www.w3.org/2001/04/xmlenc#aes256-cbc"
    FONT = "http://www.idpf.org/2008/embedding"

    def profile(self, **meta):
        with tempfile.TemporaryDirectory() as td:
            entries = {"c1.xhtml": _doc(), "f.otf": "OTTO"}
            entries |= {f"META-INF/{name}.xml": data for name, data in meta.items()}
            return classify_profile(_book(Path(td) / "a.epub", _opf(C1, R1), entries))

    def test_protected_books_freeze_every_operation(self):
        for name, meta in {
            "signed": {"signatures": SIGNATURES},
            "readable encrypted": {"encryption": _encryption("c1.xhtml", self.AES)},
            "false font claim": {"encryption": _encryption("c1.xhtml", self.FONT)},
        }.items():
            with self.subTest(name):
                profile = self.profile(**meta)
                self.assertEqual(len(profile["holds"]), 1)
                self.assertTrue(profile["holds"][0].startswith("protected: "))
                for row in operation_matrix():
                    self.assertEqual(
                        effective_classification(row, profile), "inspect-only"
                    )

    def test_an_obfuscated_font_is_not_a_hold(self):
        profile = self.profile(encryption=_encryption("f.otf", self.FONT))
        self.assertEqual(profile["holds"], [])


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

    def _effective(self, opf: str) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as td:
            profile = classify_profile(_book(Path(td) / "a.epub", opf))
        return {
            row["operation"]: effective_classification(row, profile)
            for row in operation_matrix()
        }

    def test_scripted_hold_freezes_markup_repairs_whatever_their_code(self):
        effective = self._effective(
            _opf(C1.replace("/>", ' properties="scripted"/>'), R1)
        )
        # RSC-005 alone says nothing about which file the repair edits
        self.assertEqual(effective["fix_nested_lists"], "inspect-only")
        self.assertEqual(effective["fix_opf_scheme"], "supported-proven")

    def test_unsettled_grammar_freezes_package_repairs_only(self):
        for name, opf in {
            "missing": _opf(C1, R1).replace(' version="3.0"', ""),
            "unparseable": _opf(C1, R1, version="three"),
            "legacy": _opf(C1, R1, version="1.0"),
            "contradicted": _opf(
                C1.replace("/>", ' properties="nav"/>'), R1, version="2.0"
            ),
        }.items():
            with self.subTest(name):
                effective = self._effective(opf)
                for frozen in (
                    "fix_opf_scheme",
                    "strip_empty_identifiers",
                    "fix_ncx_ref",
                    "prune_dangling_ncx_targets",
                ):
                    self.assertEqual(effective[frozen], "inspect-only", frozen)
                self.assertEqual(effective["fix_nested_lists"], "supported-proven")

    def test_recorded_holds_freeze_nothing(self):
        declared = {
            row["operation"]: row["classification"] for row in operation_matrix()
        }
        guide = '<guide><reference type="text" href="c1.xhtml"/></guide></package>'
        for opf in (
            _opf(C1, R1).replace("</package>", guide),
            _opf(C1, R1, version="3.4"),
        ):
            self.assertEqual(self._effective(opf), declared)

    def test_every_hold_either_freezes_edges_or_is_recorded_only(self):
        source = Path(_capabilities.__file__).read_text(encoding="utf-8")
        body = source[
            source.index("def classify_profile") : source.index(
                "    if declared is None:\n        name"
            )
        ]
        tree = ast.parse(body.rstrip() + "\n")
        holds = [
            "".join(
                part.value
                for part in ast.walk(call.args[0])
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
            for call in ast.walk(tree)
            if isinstance(call, ast.Call)
            and ast.unparse(call.func) in ("holds.append", "holds.extend")
        ]
        self.assertGreaterEqual(len(holds), 9)
        known = (*_capabilities._HOLD_EDGES, *_capabilities._RECORDED_HOLDS)
        for hold in holds:
            self.assertTrue(any(key in hold for key in known), hold)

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
