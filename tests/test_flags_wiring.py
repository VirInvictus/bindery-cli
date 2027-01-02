"""The RepairFlags wiring invariants (added after the v0.46.0 refactor,
from the 2026-10-02 test-gap sweep): the flag inventory lives in three
places that must never drift apart silently -- the RepairFlags dataclass
fields, the argparse dests in cli._add_repair_flags, and the
dest-to-field mapping in cli._flags_from_args. Before this module, no
test failed when a flag was added without a field, a field without a
flag, or a mapping line was forgotten; a disconnected flag shipped
silently. The dest-to-field pairs are spelled here on purpose: an
intentional remap updates both copies, and an accidental one fails
here."""

import re
import tempfile
import unittest
from argparse import ArgumentParser, _StoreTrueAction, _SubParsersAction
from dataclasses import fields
from pathlib import Path
from unittest import mock

from bindery import cli
from bindery._repair_options import _REPAIR_SPECS
from bindery.epub import RepairFlags, RepairReport

# argparse dest on the left, RepairFlags field on the right.
DEST_TO_FIELD = {
    "fix_ids": "fix_ids",
    "add_img_alt": "img_alt",
    "reserialize": "reserialize",
    "strip_bad_attrs": "strip_attrs",
    "escape_unknown_entities": "escape_entities",
    "fix_empty_body": "empty_body",
    "fix_missing_title": "missing_title",
    "fix_id_colons": "id_colons",
    "unwrap_block_in_inline": "block_in_inline",
    "strip_invalid_value": "invalid_value",
    "unwrap_illegal_tags": "illegal_tags",
    "fix_page_map": "page_map",
    "strip_epub3_attrs": "strip_epub3_attrs",
    "downgrade_epub3_tags": "downgrade_epub3",
    "wrap_blockquote_inline": "wrap_blockquote_inline",
    "relocate_table_filepos": "relocate_table_filepos",
    "wrap_body_inline": "wrap_body_inline",
    "strip_empty_body_anchors": "strip_empty_anchors",
    "fix_nested_anchors": "nested_anchors",
    "convert_legacy_markup": "legacy_markup",
    "fix_opf_dates": "opf_dates",
    "dedupe_landmarks": "landmark_dupes",
    "prune_empty_nav": "prune_empty_nav",
    "fix_body_role": "body_role",
    "fix_nav_aria_name": "nav_aria_name",
    "prune_missing_resources": "prune_missing",
    "declare_missing_items": "declare_missing",
    "strip_broken_anchors": "strip_anchors",
    "repoint_missing_paths": "repoint_missing_paths",
    "repoint_moved_fragments": "repoint_moved_fragments",
    "prune_dangling_ncx_targets": "prune_ncx_targets",
    "encode_url_spaces": "url_spaces",
    "fix_container": "fix_container",
    "normalize_zip_compression": "normalize_zip_compression",
    "transcode_xml_utf8": "transcode_xml_utf8",
    "fix_container_version": "fix_container_version",
    "dedupe_guides": "dedupe_guides",
    "fix_media_types": "fix_media_types",
    "fix_cover": "fix_cover",
    "fix_comment_double_hyphen": "comment_double_hyphens",
    "fix_svg_dup_ids": "svg_dup_ids",
    "fix_duplicate_ids": "duplicate_ids",
    "fix_cdata_terminator": "cdata_terminator",
    "fix_misnested_inline": "misnested_inline",
    "fix_stray_close": "stray_close",
    "fix_unterminated_attr": "unterminated_attr",
    "fix_unclosed_inline": "unclosed_inline",
    "wrap_bare_xhtml": "bare_xhtml",
    "fix_unbound_prefix": "unbound_prefix",
    "rewire_package_uid": "rewire_package_uid",
    "recover_uid_from_ncx": "recover_uid_from_ncx",
    "fix_ncx_structure": "fix_ncx_structure",
    "fix_opf_metadata": "fix_opf_metadata",
    "normalize_media_types": "normalize_media_types",
    "fix_ocf_hygiene": "fix_ocf_hygiene",
    "fix_version_grammar": "fix_version_grammar",
    "prune_package_self_refs": "prune_package_self_refs",
    "fix_unique_identifier": "unique_identifier",
    "fix_opf_scheme": "fix_opf_scheme",
    "fix_package_version": "package_version",
    "fix_doctype": "doctype",
    "prune_invalid_guide_refs": "prune_guide_refs",
    "fix_item_properties": "item_properties",
    "prune_stale_scripted": "prune_stale_scripted",
    "fix_svg_xlink": "fix_svg_xlink",
    "fix_double_colon_tags": "double_colon_tags",
    "fix_ncx_ref": "fix_ncx_ref",
    "dedupe_opf_entries": "dedupe_opf_entries",
    "strip_empty_identifiers": "strip_empty_identifiers",
    "fix_spine_mimes": "fix_spine_mimes",
    "strip_presentational_attrs": "presentational_attrs",
    "encode_ref_brackets": "encode_ref_brackets",
    "encode_ref_delims": "encode_ref_delims",
    "strip_dead_font_faces": "strip_dead_font_faces",
    "prune_missing_css_imports": "prune_missing_css_imports",
    "fix_css_syntax": "fix_css_syntax",
    "fix_legacy_css": "fix_legacy_css",
    "fix_css_images": "fix_css_images",
    "fix_svg_casing": "fix_svg_casing",
    "fix_lang_dir": "fix_lang_dir",
    "fix_nested_lists": "fix_nested_lists",
    "fix_legacy_attrs": "fix_legacy_attrs",
    "fix_missing_scripts": "fix_missing_scripts",
    "fix_charset_encoding": "fix_charset_encoding",
    "fix_unterminated_entities": "fix_unterminated_entities",
    "normalize_epub2_nfc": "normalize_epub2_nfc",
    "fix_uri_refs": "fix_uri_refs",
    "rename_case_collisions": "rename_case_collisions",
    "prune_dead_spine": "prune_dead_spine",
    "recover_auxiliary_spine": "recover_auxiliary_spine",
    "prune_orphaned_spine": "prune_orphaned_spine",
    "strip_pagination": "strip_pagination",
    "strip_broken_tags": "strip_brokentags",
    "strip_watermarks": "strip_watermarks",
    "strip_stub_docs": "strip_stub_docs",
}

# The two store_true dests in _add_repair_flags that are not repair flags.
NON_SELECTION_DESTS = {"all", "no_validate"}


def _repair_flag_dests() -> set[str]:
    """The dests cli._add_repair_flags defines: every flag it registers is
    a store_true opt-in (the two non-selection dests are filtered by the
    caller). Checked by action class, not the .action attribute: 3.14's
    argparse actions do not carry it."""
    dummy = ArgumentParser(add_help=False)
    cli._add_repair_flags(dummy)
    return {
        a.dest
        for a in dummy._actions
        if isinstance(a, _StoreTrueAction) and a.dest != "help"
    }


class DefaultsTests(unittest.TestCase):
    def test_every_field_defaults_false(self):
        # The all-off instance IS the default pass, and the plugin's bare
        # repair_epub(src, dst) call constructs exactly it: one field
        # defaulting True would ship an ungated fix inside Calibre.
        wrong = [
            f.name
            for f in fields(RepairFlags)
            if getattr(RepairFlags(), f.name) is not False
        ]
        self.assertEqual(wrong, [])


class WiringTests(unittest.TestCase):
    def _flags_for_argv(self, *option_flags: str) -> RepairFlags:
        """The RepairFlags object repair_epub receives for the given argv
        (repair_epub mocked to a falsy report, so process_book stops
        before the epubcheck leg)."""
        args = cli.build_parser().parse_args(["repair", "x.epub", *option_flags])
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch(
                "bindery.cli.repair_epub", return_value=RepairReport()
            ) as repair,
        ):
            book = Path(directory) / "x.epub"
            book.write_bytes(b"book")
            cli.process_book(
                book,
                Path(directory),
                validate=False,
                flags=cli._flags_from_args(args),
            )
        return repair.call_args.kwargs["flags"]

    def test_dest_inventory_matches_the_dataclass(self):
        self.assertEqual(_repair_flag_dests() - NON_SELECTION_DESTS, set(DEST_TO_FIELD))

    def test_each_dest_maps_to_its_pinned_field(self):
        for dest, field in sorted(DEST_TO_FIELD.items()):
            flags = self._flags_for_argv(f"--{dest.replace('_', '-')}")
            truthy = [f.name for f in fields(RepairFlags) if getattr(flags, f.name)]
            self.assertEqual(truthy, [field], f"--{dest.replace('_', '-')}")

    def test_all_enables_every_field(self):
        flags = self._flags_for_argv("--all")
        self.assertTrue(all(getattr(flags, f.name) for f in fields(RepairFlags)))


class DocInventoryTests(unittest.TestCase):
    """The flag inventory also lives in prose: spec.md names every opt-in
    flag, and README states the per-group counts. Nothing tied either to the
    table before the 2026-11-24 docs audit, so both lagged behind it (seven
    flags missing from the README and four from spec.md at v0.62.0). The
    reference page needs no pin here: tests/test_repairs_doc.py pins it to
    the table byte for byte."""

    # (CLI group title prefix, the README phrase that states its count)
    README_COUNTS = (
        ("safe opt-ins", r"\*\*Safe opt-ins\*\* \((\d+)\)"),
        (
            "structural repairs: markup and nesting",
            r"\*\*Structural repairs: markup and nesting\*\* \((\d+)\)",
        ),
        (
            "structural repairs: references and resources",
            r"\*\*Structural repairs: references and resources\*\* \((\d+)\)",
        ),
        (
            "structural repairs: package wiring",
            r"\*\*Structural repairs: package wiring\*\* \((\d+)\)",
        ),
        ("lossy strips", r"\*\*Lossy strips\*\* \((\d+)\)"),
    )

    @classmethod
    def _doc(cls, name):
        return (Path(__file__).resolve().parent.parent / name).read_text(
            encoding="utf-8"
        )

    def test_spec_names_every_opt_in_flag(self):
        spec = self._doc("spec.md")
        for _title, rows in cli._REPAIR_FLAG_TABLE.items():
            for dest, _short, _long in rows:
                flag = "--" + dest.replace("_", "-")
                # a whole token: `--fix-page-maps` must not answer for
                # `--fix-page-map`
                named = re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", spec)
                self.assertIsNotNone(named, f"spec.md does not name {flag}")

    def test_readme_total_matches_the_table(self):
        readme = self._doc("README.md")
        total = sum(len(rows) for rows in cli._REPAIR_FLAG_TABLE.values())
        m = re.search(r"remaining (\d+) fixes are opt-in", readme)
        self.assertIsNotNone(m, "README no longer states the opt-in total")
        self.assertEqual(int(m.group(1)), total)

    def test_readme_group_counts_match_the_table(self):
        readme = self._doc("README.md")
        for prefix, phrase in self.README_COUNTS:
            groups = [t for t in cli._REPAIR_FLAG_TABLE if t.startswith(prefix)]
            self.assertEqual(len(groups), 1, f"no CLI group starts with {prefix!r}")
            m = re.search(phrase, readme)
            self.assertIsNotNone(m, f"README no longer states a count for {prefix!r}")
            self.assertEqual(
                int(m.group(1)), len(cli._REPAIR_FLAG_TABLE[groups[0]]), prefix
            )

    def test_no_worse_lists_match_the_registry(self):
        readme = self._doc("README.md")
        readme = readme.split("## The safety contract", 1)[1].split("\n## ", 1)[0]
        spec = self._doc("spec.md")
        spec = spec.split("- **`no_worse(before, after)`**", 1)[1]
        spec = spec.split("- **the delimiter bar**", 1)[0]
        for rows in _REPAIR_SPECS.values():
            for row in rows:
                if row.acceptance != "no_worse" or row.lossy:
                    continue
                flag = f"`--{row.dest.replace('_', '-')}`"
                self.assertIn(flag, readme, "README's safety contract")
                self.assertIn(flag, spec, "spec.md's no_worse bar")

    def test_every_verb_has_a_readme_exit_row(self):
        table = self._doc("README.md").split("## Exit codes", 1)[1]
        table = table.split("\n\n", 2)[1]
        sub = next(
            action
            for action in cli.build_parser()._actions
            if isinstance(action, _SubParsersAction)
        )
        for verb in sub.choices:
            self.assertRegex(table, rf"`{re.escape(verb)}[` ]", verb)

    def test_agents_names_every_module_and_test(self):
        root = Path(__file__).resolve().parent.parent
        agents = self._doc("AGENTS.md")
        for path in (root / "src/bindery").glob("*.py"):
            self.assertIn(f"`src/bindery/{path.name}`", agents)
        for path in (root / "tests").glob("test_*.py"):
            self.assertIn(f"`{path.name}`", agents)


if __name__ == "__main__":
    unittest.main()
