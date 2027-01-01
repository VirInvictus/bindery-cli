"""The spine-resolution guard (issue #10): the manifest prune's existence
check must read the package in the spelling its own text carries (the pre-
rename layout when --encode-url-spaces renames entries), the prune's spine
protection must describe the text as the prune reads it (fix_manifest_ids
renames ids ahead of it in the OPF pipeline), and process_book must veto any
candidate whose spine (itemref -> item -> archive) dangles more than the
source's — the collapse that used to measure as an error reduction.

The half-spine arm (issue #35) completes the guard for the prune class the
dangle count cannot see: pruning removes the dangling declarations with the
rest, so an amputation lowers the dangle count while epubcheck measures an
error win on the smaller book."""

import re
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from bindery.cli import process_book
from bindery.epub import (
    RepairFlags,
    RepairReport,
    fix_manifest_ids,
    prune_missing_manifest_items,
    repair_epub,
    spine_resolution,
)
from bindery.validate import CheckResult

CONTAINER = (
    '<?xml version="1.0"?><container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)

DOC = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
    "<title>p</title></head><body><p>word word word word</p></body></html>"
)


def _opf(items: str, refs: str) -> str:
    return (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" '
        'unique-identifier="id">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>t</dc:title><dc:language>en</dc:language>"
        '<dc:identifier id="id">u</dc:identifier></metadata>'
        f"<manifest>{items}</manifest>"
        f"<spine>{refs}</spine></package>"
    )


def spine_dangles(src: Path) -> int | None:
    resolution = spine_resolution(src)
    return None if resolution is None else resolution.dangles


class _TempBook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bindery_spine_")
        self.addCleanup(self.tmp.cleanup)

    def _path(self, name):
        return Path(self.tmp.name) / name

    def _build(self, name, entries):
        path = self._path(name)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
            for entry, data in entries.items():
                z.writestr(entry, data)
        return path

    def _run(self, src, candidate, fixes, before, after, write_candidate=True):
        """process_book wiring: real files for the probe, mocked oracle counts."""
        work = self._path("work")
        work.mkdir(exist_ok=True)

        def fake_repair(epub, dst, flags=None):
            if write_candidate:
                shutil.copyfile(candidate, dst)
            else:
                dst.write_bytes(b"unreadable")
            return RepairReport(fixes=fixes)

        with (
            mock.patch("bindery.cli.repair_epub", side_effect=fake_repair),
            mock.patch("bindery.cli.run_epubcheck", side_effect=[before, after]),
        ):
            return process_book(src, work, validate=True)

    def _fan_book(self, splits=3):
        """The issue #10 shape: fan-conversion filenames with raw spaces and
        manifest ids carrying commas and brackets (invalid XML names)."""
        names = [
            f"Author, Anne - [Series 1] - Title_split_{i:03d}.htm"
            for i in range(splits)
        ]
        items = "".join(
            f'<item href="{n}" id="Author,_Anne_-_[Series_1]_-_Title_split_{i:03d}0" '
            'media-type="application/xhtml+xml"/>'
            for i, n in enumerate(names)
        )
        items += '<item href="titlepage.xhtml" id="titlepage" media-type="application/xhtml+xml"/>'
        refs = '<itemref idref="titlepage"/>' + "".join(
            f'<itemref idref="Author,_Anne_-_[Series_1]_-_Title_split_{i:03d}0"/>'
            for i in range(splits)
        )
        entries = {
            "META-INF/container.xml": CONTAINER,
            "OEBPS/content.opf": _opf(items, refs),
            "OEBPS/titlepage.xhtml": DOC,
        }
        for n in names:
            entries[f"OEBPS/{n}"] = DOC
        return self._build("fan.epub", entries)


class SpineDanglesTests(_TempBook):
    def test_healthy_spine_dangles_nothing(self):
        self.assertEqual(spine_dangles(self._fan_book()), 0)

    def test_pruned_manifest_item_orphans_its_itemref(self):
        # The issue's post-repair shape: the item is gone, the itemref stays.
        src = self._fan_book()
        broken = self._path("broken.epub")
        with (
            zipfile.ZipFile(src) as zin,
            zipfile.ZipFile(broken, "w", zipfile.ZIP_DEFLATED) as zout,
        ):
            for item in zin.infolist():
                data = zin.read(item)
                if item.filename == "OEBPS/content.opf":
                    text = data.decode()
                    start = text.index("<item ", text.index("split_000"))
                    end = text.index("/>", start) + 2
                    text = text[:start] + text[end:]
                    data = text.encode()
                zout.writestr(item, data)
        self.assertEqual(spine_dangles(broken), 1)

    def test_item_whose_file_is_missing_dangles(self):
        src = self._fan_book()
        broken = self._path("missing.epub")
        with (
            zipfile.ZipFile(src) as zin,
            zipfile.ZipFile(broken, "w", zipfile.ZIP_DEFLATED) as zout,
        ):
            for item in zin.infolist():
                if item.filename.endswith("split_001.htm"):
                    continue
                zout.writestr(item, zin.read(item))
        self.assertEqual(spine_dangles(broken), 1)

    def test_unreadable_archive_probes_none(self):
        # The veto needs evidence: an unreadable package answers None and
        # never fires the guard.
        self.assertIsNone(spine_dangles(self._path("nope.epub")))


class SpineResolutionTests(_TempBook):
    """The three-count probe (issue #35): total, resolved, dangles."""

    def test_healthy_book_counts_every_itemref(self):
        r = spine_resolution(self._fan_book())
        self.assertEqual(r.total, 4)
        self.assertEqual(r.resolved, 4)
        self.assertEqual(r.dangles, 0)

    def test_missing_file_dangles_but_still_counts(self):
        src = self._fan_book()
        broken = self._path("missing.epub")
        with (
            zipfile.ZipFile(src) as zin,
            zipfile.ZipFile(broken, "w", zipfile.ZIP_DEFLATED) as zout,
        ):
            for item in zin.infolist():
                if item.filename.endswith("split_001.htm"):
                    continue
                zout.writestr(item, zin.read(item))
        r = spine_resolution(broken)
        self.assertEqual((r.total, r.resolved, r.dangles), (4, 3, 1))

    def test_unreadable_archive_probes_none(self):
        self.assertIsNone(spine_resolution(self._path("nope.epub")))


class PruneManifestGuardTests(unittest.TestCase):
    def test_spine_item_survives_renamed_ids(self):
        # The regression: fix_manifest_ids renames item ids and idrefs before
        # the prune runs; a spine snapshot taken from the pre-rename spelling
        # missed every renamed idref and spine documents were pruned. The
        # guard is derived from the text the prune reads, so the renamed
        # spine item is protected even with every file "missing".
        text = _opf(
            '<item href="gone1.htm" id="a,1" media-type="application/xhtml+xml"/>'
            '<item href="gone2.htm" id="b,2" media-type="application/xhtml+xml"/>',
            '<itemref idref="a,1"/>',
        )
        text, n = fix_manifest_ids(text)
        self.assertEqual(n, 2)
        out, pruned, pruned_ids = prune_missing_manifest_items(text, "", frozenset())
        self.assertEqual(pruned, 1)
        self.assertEqual(len(pruned_ids), 1)
        # The spine document's item tag survives whatever its id is spelled
        # like now; only the orphaned non-spine declaration goes.
        self.assertIn("gone1.htm", out)
        self.assertNotIn("gone2.htm", out)

    def test_non_spine_item_with_absent_file_is_pruned(self):
        text = _opf(
            '<item href="font.woff" id="f1" media-type="application/font-woff"/>',
            "",
        )
        out, pruned, pruned_ids = prune_missing_manifest_items(
            text, "", frozenset({"content.opf"})
        )
        self.assertEqual(pruned, 1)
        self.assertEqual(pruned_ids, {"f1"})


class RawSpaceManifestRepairTests(_TempBook):
    def test_repair_renames_instead_of_pruning_the_spine(self):
        src = self._fan_book()
        dst = self._path("out.epub")
        report = repair_epub(
            src, dst, RepairFlags(fix_ids=True, prune_missing=True, url_spaces=True)
        )
        self.assertIsNone(report.fixes.get("manifest_items_pruned"))
        self.assertEqual(report.fixes.get("entries_renamed"), 3)
        with zipfile.ZipFile(dst) as z:
            names = set(z.namelist())
            self.assertNotIn(
                "OEBPS/Author, Anne - [Series 1] - Title_split_000.htm", names
            )
            self.assertIn(
                "OEBPS/Author,_Anne_-_[Series_1]_-_Title_split_000.htm", names
            )
            opf = z.read("OEBPS/content.opf").decode()
        # The manifest hrefs follow the entries to the renamed spelling, and
        # every itemref still walks item -> file in the output archive. The
        # brackets are percent-encoded in the reference (issue #19: epubcheck
        # answers RSC-020 for raw '[' in a URL path) while the ENTRY keeps
        # them raw; epubcheck decodes before lookup, so both spellings meet.
        self.assertIn('href="Author,_Anne_-_%5BSeries_1%5D_-_Title_split_000.htm"', opf)
        self.assertNotIn("manifest_items_pruned", opf)
        self.assertEqual(spine_dangles(dst), 0)


class SpineVetoTests(_TempBook):
    def test_spine_collapse_rejects_improving_counts(self):
        # The issue's verdict shape: 0f/17e/8w -> 0f/10e/0w measures as a
        # gain while the spine has been pruned to the title page. The veto
        # must override the counts and the entries_renamed promotion.
        src = self._fan_book()
        collapse = self._path("collapse.epub")
        with (
            zipfile.ZipFile(src) as zin,
            zipfile.ZipFile(collapse, "w", zipfile.ZIP_DEFLATED) as zout,
        ):
            for item in zin.infolist():
                data = zin.read(item)
                if item.filename == "OEBPS/content.opf":
                    text = data.decode()
                    for _ in range(3):
                        start = text.index("<item ", text.index("split_"))
                        end = text.index("/>", start) + 2
                        text = text[:start] + text[end:]
                    data = text.encode()
                zout.writestr(item, data)
        o = self._run(
            src,
            collapse,
            {"entries_renamed": 1},
            CheckResult(0, 17, 8),
            CheckResult(0, 10, 0),
        )
        self.assertEqual(o.status, "reject")
        self.assertIn("(spine collapse)", o.summary)

    def test_intact_spine_keeps_the_normal_verdict(self):
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"entries_renamed": 1},
            CheckResult(0, 17, 8),
            CheckResult(0, 10, 0),
        )
        self.assertEqual(o.status, "accept")
        self.assertNotIn("spine collapse", o.summary)

    def test_probe_failure_vetoes_nothing(self):
        # A candidate the probe cannot read carries no evidence: the counts
        # alone decide (fail-open, like the probe's contract).
        src = self._fan_book()
        o = self._run(
            src,
            None,
            {"entries_renamed": 1},
            CheckResult(0, 17, 8),
            CheckResult(0, 10, 0),
            write_candidate=False,
        )
        self.assertEqual(o.status, "accept")


class SpineHalvedVetoTests(_TempBook):
    """The half-spine veto (issue #35, the Flux specimen): a
    dead_spine_items_pruned candidate whose spine resolves to less than
    half of what resolved before is an amputation epubcheck cannot see
    (the dangle count falls with the pruned declarations), so it rejects
    regardless of the counts or the promotion. The genuine shell --
    only never-resolving positions dropped -- keeps sailing."""

    _SPLIT_ITEM_RE = re.compile(r'<item [^>]*href="[^"]*split_[0-9]+\.htm"[^>]*/>')
    _SPLIT_REF_RE = re.compile(r'<itemref idref="[^"]*split_[0-9]+0"/>')

    def _strip_split_declarations(self, src, out_name):
        out = self._path(out_name)
        with (
            zipfile.ZipFile(src) as zin,
            zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout,
        ):
            for item in zin.infolist():
                data = zin.read(item)
                if item.filename == "OEBPS/content.opf":
                    text = data.decode()
                    text = self._SPLIT_ITEM_RE.sub("", text)
                    text = self._SPLIT_REF_RE.sub("", text)
                    data = text.encode()
                zout.writestr(item, data)
        return out

    def _halved_candidate(self, src):
        # The Flux shape: every split item AND its itemref pruned; the
        # candidate spine is the title page alone. Dangles stay 0 -> the
        # #10 veto is blind; resolved drops 4 -> 1 -> the halved veto fires.
        return self._strip_split_declarations(src, "halved.epub")

    def _shell_book_and_candidate(self, src):
        # The genuine-shell parity shape (the Wandering Inn contract):
        # the split FILES are absent from the source (three never-resolving
        # positions), and the candidate prunes exactly those declarations.
        # Resolution is unchanged, so no veto.
        shell_src = self._path("shell-src.epub")
        with (
            zipfile.ZipFile(src) as zin,
            zipfile.ZipFile(shell_src, "w", zipfile.ZIP_DEFLATED) as zout,
        ):
            for item in zin.infolist():
                if re.search(r"split_00[0-2]\.htm$", item.filename):
                    continue
                zout.writestr(item, zin.read(item))
        return shell_src, self._strip_split_declarations(shell_src, "shell.epub")

    def _run(self, src, candidate, fixes, before, after):
        work = self._path("work")
        work.mkdir(exist_ok=True)

        def fake_repair(epub, dst, flags=None):
            if candidate is not None:
                shutil.copyfile(candidate, dst)
            else:
                dst.write_bytes(b"unreadable")
            return RepairReport(fixes=fixes)

        with (
            mock.patch("bindery.cli.repair_epub", side_effect=fake_repair),
            mock.patch("bindery.cli.run_epubcheck", side_effect=[before, after]),
        ):
            return process_book(src, work, validate=True)

    def test_amputating_prune_rejects_improving_counts(self):
        # The Flux verdict shape: 0f/38e/31w -> 0f/30e/0w measures as a
        # win while 31 of 32 spine documents are gone behind the title page.
        src = self._fan_book()
        o = self._run(
            src,
            self._halved_candidate(src),
            {"dead_spine_items_pruned": 3, "entries_renamed": 3},
            CheckResult(0, 38, 31),
            CheckResult(0, 30, 0),
        )
        self.assertEqual(o.status, "reject")
        self.assertIn("(spine halved)", o.summary)

    def test_veto_overrides_the_delim_mask_promotion(self):
        # "regardless of the epubcheck delta" covers the promotions: the
        # missing-file mask's accept never outranks the amputation.
        src = self._fan_book()
        o = self._run(
            src,
            self._halved_candidate(src),
            {"dead_spine_items_pruned": 3, "refs_delim_encoded": 36},
            CheckResult(0, 3, 0),
            CheckResult(0, 6, 0),
        )
        self.assertEqual(o.status, "reject")
        self.assertIn("(spine halved)", o.summary)

    def test_half_exactly_keeps_the_normal_verdict(self):
        # "less than half" is strict: a prune that leaves exactly half the
        # resolution is not the amputation class.
        src = self._fan_book()
        out = self._path("half.epub")
        with (
            zipfile.ZipFile(src) as zin,
            zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout,
        ):
            for item in zin.infolist():
                data = zin.read(item)
                if item.filename == "OEBPS/content.opf":
                    text = data.decode()
                    text = self._SPLIT_ITEM_RE.sub("", text, count=2)
                    text = self._SPLIT_REF_RE.sub("", text, count=2)
                    data = text.encode()
                zout.writestr(item, data)
        o = self._run(
            src,
            out,
            {"dead_spine_items_pruned": 2},
            CheckResult(0, 38, 31),
            CheckResult(0, 30, 0),
        )
        self.assertEqual(o.status, "accept")
        self.assertNotIn("(spine halved)", o.summary)

    def test_genuine_shell_prune_sails(self):
        # The v0.64.0 contract: the shell prune drops only never-resolving
        # positions, so the same documents resolve before and after. No
        # veto; the improving counts accept.
        shell_src, shell_cand = self._shell_book_and_candidate(self._fan_book())
        o = self._run(
            shell_src,
            shell_cand,
            {"dead_spine_items_pruned": 3},
            CheckResult(0, 742, 0),
            CheckResult(0, 5, 0),
        )
        self.assertEqual(o.status, "accept")
        self.assertNotIn("(spine halved)", o.summary)

    def test_prune_counter_absent_no_veto(self):
        # The rule is keyed on the prune: a rename-only candidate with an
        # intact spine never reads halved.
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"entries_renamed": 3},
            CheckResult(0, 17, 8),
            CheckResult(0, 10, 0),
        )
        self.assertEqual(o.status, "accept")

    def test_probe_failure_vetoes_nothing(self):
        # Same fail-open contract as the #10 veto: an unreadable candidate
        # carries no evidence.
        src = self._fan_book()
        o = self._run(
            src,
            None,
            {"dead_spine_items_pruned": 3},
            CheckResult(0, 17, 8),
            CheckResult(0, 10, 0),
        )
        self.assertEqual(o.status, "accept")


try:
    _FIXTURE = Path(__file__).resolve().parent.parent / (
        "testing_facility/books_to_fix/my-enemy-my-ally-raw-space-href-manifest-prune.epub"
    )
    HAVE_FIXTURE = _FIXTURE.exists()
except OSError:
    HAVE_FIXTURE = False


@unittest.skipUnless(HAVE_FIXTURE, "local issue fixture not present")
class FixtureRegressionTests(_TempBook):
    def test_fixture_spine_survives_the_rename_pipeline(self):
        # The real pre-repair bytes from the 2026-10-21 re-source wave.
        src = self._path("fixture.epub")
        shutil.copyfile(_FIXTURE, src)
        dst = self._path("fixed.epub")
        report = repair_epub(
            src, dst, RepairFlags(fix_ids=True, prune_missing=True, url_spaces=True)
        )
        self.assertIsNone(report.fixes.get("manifest_items_pruned"))
        self.assertEqual(report.fixes.get("entries_renamed"), 8)
        self.assertEqual(spine_dangles(dst), 0)


class DelimPromotionTests(_TempBook):
    """The missing-file mask bar (issue #26): when refs_delim_encoded
    fires, a rising error count is the mask lifting (documents epubcheck
    never parsed now surfacing their latent damage), not a regression --
    the error-cleanup branch would read it as one and the spine-amputating
    prune would win the gate fight. Net-new fatals still reject; a
    still-fatal candidate stays partial."""

    def _run(self, src, candidate, fixes, before, after):
        work = self._path("work")
        work.mkdir(exist_ok=True)

        def fake_repair(epub, dst, flags=None):
            if candidate is not None:
                shutil.copyfile(candidate, dst)
            return RepairReport(fixes=fixes)

        with (
            mock.patch("bindery.cli.repair_epub", side_effect=fake_repair),
            mock.patch("bindery.cli.run_epubcheck", side_effect=[before, after]),
        ):
            return process_book(src, work, validate=True)

    def test_unmasking_rise_accepts(self):
        # the Elminster shape: 0f/3e -> 0f/6e. The plain gate reads reject
        # (strict error decrease demanded); the mask bar reads accept.
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"refs_delim_encoded": 36},
            CheckResult(0, 3, 0),
            CheckResult(0, 6, 0),
        )
        self.assertEqual(o.status, "accept")

    def test_net_new_fatals_reject(self):
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"refs_delim_encoded": 36},
            CheckResult(0, 3, 0),
            CheckResult(1, 2, 0),
        )
        self.assertEqual(o.status, "reject")

    def test_still_fatal_stays_partial(self):
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"refs_delim_encoded": 36},
            CheckResult(2, 3, 0),
            CheckResult(1, 6, 0),
        )
        self.assertEqual(o.status, "partial")

    def test_spine_veto_still_overrides(self):
        # the promotion never outranks the #10 veto: a candidate that
        # orphans live itemrefs rejects even under the mask bar
        src = self._fan_book()
        collapse = self._path("collapse.epub")
        with (
            zipfile.ZipFile(src) as zin,
            zipfile.ZipFile(collapse, "w", zipfile.ZIP_DEFLATED) as zout,
        ):
            for item in zin.infolist():
                data = zin.read(item)
                if item.filename == "OEBPS/content.opf":
                    text = data.decode()
                    for _ in range(3):
                        start = text.index("<item ", text.index("split_"))
                        end = text.index("/>", start) + 2
                        text = text[:start] + text[end:]
                    data = text.encode()
                zout.writestr(item, data)
        o = self._run(
            src,
            collapse,
            {"refs_delim_encoded": 36},
            CheckResult(0, 3, 0),
            CheckResult(0, 6, 0),
        )
        self.assertEqual(o.status, "reject")
        self.assertIn("(spine collapse)", o.summary)


try:
    _DELIM_FIXTURE = Path(__file__).resolve().parent.parent / (
        "testing_facility/books_to_fix/elminster-hash-in-href-broken.epub"
    )
    HAVE_DELIM_FIXTURE = _DELIM_FIXTURE.exists()
except OSError:
    HAVE_DELIM_FIXTURE = False


@unittest.skipUnless(HAVE_DELIM_FIXTURE, "local issue fixture not present")
class DelimFixtureRegressionTests(_TempBook):
    def test_fixture_no_amputation_and_encode_fires(self):
        # The issue #26 shape at full scale: 36 of 38 manifest hrefs defeat
        # their own resolution on raw '#'. The census guard must keep every
        # recoverable item out of the dead set (the shell signature never
        # fires, no amputation) and the delim encode rewrites the manifest.
        src = self._path("fixture.epub")
        shutil.copyfile(_DELIM_FIXTURE, src)
        dst = self._path("fixed.epub")
        report = repair_epub(
            src, dst, RepairFlags(encode_ref_delims=True, prune_dead_spine=True)
        )
        self.assertIsNone(report.fixes.get("dead_spine_items_pruned"))
        self.assertEqual(report.fixes.get("refs_delim_encoded"), 36)
        self.assertEqual(spine_dangles(dst), 0)


try:
    _FLUX_FIXTURE = Path(__file__).resolve().parent.parent / (
        "testing_facility/books_to_fix/flux-space-rename-prune-amputation.epub"
    )
    HAVE_FLUX_FIXTURE = _FLUX_FIXTURE.exists()
except OSError:
    HAVE_FLUX_FIXTURE = False


@unittest.skipUnless(HAVE_FLUX_FIXTURE, "local issue fixture not present")
class FluxFixtureRegressionTests(_TempBook):
    def test_fixture_census_reads_the_raw_layout(self):
        # The issue #35 specimen at full scale: 31 raw-space entries, 31
        # raw-space hrefs, all present. The census must read the layout its
        # hrefs are written in and judge none of them dead (the space
        # rename is their repair class), so no fake 97% shell signature, no
        # amputation; the rename pass lands a clean candidate whose spine
        # still resolves end to end.
        src = self._path("fixture.epub")
        shutil.copyfile(_FLUX_FIXTURE, src)
        dst = self._path("fixed.epub")
        report = repair_epub(
            src, dst, RepairFlags(url_spaces=True, prune_dead_spine=True)
        )
        self.assertIsNone(report.fixes.get("dead_spine_items_pruned"))
        self.assertEqual(report.fixes.get("entries_renamed"), 31)
        resolution = spine_resolution(dst)
        self.assertIsNotNone(resolution)
        self.assertEqual(resolution.dangles, 0)
        self.assertEqual(resolution.total, 32)


class DelimsBarPrecedenceTests(_TempBook):
    """issue #68: the refs_delim_encoded bar ran last and unconditionally, so
    a fired no_worse bar's rejection (a strip's measured error rise) was
    overwritten to accept. The bar keeps its sanctioned override of the
    gate's own error-rise rejection (the missing-file mask promotion,
    issue #26) but never a strip bar's."""

    def _copy(self, src, name):
        dst = self._path(name)
        shutil.copyfile(src, dst)
        return dst

    def test_delims_never_overwrites_a_no_worse_rejection(self):
        src = self._fan_book()
        o = self._run(
            src,
            self._copy(src, "candidate.epub"),
            {"stripped_pagination": 1, "refs_delim_encoded": 1},
            CheckResult(0, 3, 0),
            CheckResult(0, 6, 0),
        )
        # errors regressed on a fatal-free book: the strip bar's no_worse
        # rejection stands; the delims bar's unmasking license covers only
        # the gate's own error-rise rejection
        self.assertEqual(o.status, "reject")

    def test_delims_still_overrides_the_gate_error_rise(self):
        # the issue #26 promotion intact: no strip fired, the gate itself
        # rejected the error rise, and the delims bar accepts the unmasking
        src = self._fan_book()
        o = self._run(
            src,
            self._copy(src, "candidate2.epub"),
            {"refs_delim_encoded": 1},
            CheckResult(0, 3, 0),
            CheckResult(0, 6, 0),
        )
        self.assertEqual(o.status, "accept")


class OpfHygienePromotionTests(_TempBook):
    """The OPF-hygiene flags' gains (issue #70 item 4) sit on axes epubcheck
    does not score: a wired toc=, a deduped manifest, an empty identifier
    gone, and a corrected spine media-type fire alone and answer 'equal'
    from the improvement gate. Same no_worse bar as the cover wiring:
    net-new fatals reject, a still-fatal candidate stays partial, and the
    spine veto still overrides everything."""

    def _run(self, src, candidate, fixes, before, after):
        work = self._path("work")
        work.mkdir(exist_ok=True)

        def fake_repair(epub, dst, flags=None):
            if candidate is not None:
                shutil.copyfile(candidate, dst)
            return RepairReport(fixes=fixes)

        with (
            mock.patch("bindery.cli.repair_epub", side_effect=fake_repair),
            mock.patch("bindery.cli.run_epubcheck", side_effect=[before, after]),
        ):
            return process_book(src, work, validate=True)

    def test_equal_counts_accept(self):
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"spine_toc_wired": 1},
            CheckResult(0, 3, 0),
            CheckResult(0, 3, 0),
        )
        self.assertEqual(o.status, "accept")

    def test_dedupe_counter_promotes_alone(self):
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"manifest_dupes_removed": 2, "spine_dupes_removed": 1},
            CheckResult(0, 0, 2),
            CheckResult(0, 0, 2),
        )
        self.assertEqual(o.status, "accept")

    def test_each_no_worse_counter_promotes_independently(self):
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        counts = CheckResult(0, 3, 0)
        for counter in (
            "stripped_pagination",
            "stripped_broken_tags",
            "stripped_watermarks",
            "dropped_marker",
            "stub_docs_dropped",
            "cover_meta_repointed",
            "cover_meta_removed",
            "cover_nook_reordered",
            "spine_toc_wired",
            "manifest_dupes_removed",
            "spine_dupes_removed",
            "empty_identifiers_stripped",
            "spine_mimes_normalized",
            "media_types_normalized",
            "verified_media_types_normalized",
            "reserved_manifest_items_pruned",
            "empty_zip_dirs_removed",
            "container_rootfile_paths_fixed",
            "legacy_css_normalized",
            "svg_names_restored",
            "viewport_meta_cased",
            "empty_lang_removed",
            "lang_attrs_synced",
            "dir_values_lowercased",
            "legacy_target_attrs_removed",
            "invalid_is_attrs_removed",
            "xsi_attrs_removed",
            "adept_meta_attrs_fixed",
            "epub2_wbr_removed",
            "legacy_body_link_attrs_removed",
            "css_transcoded_utf8",
            "xhtml_charset_reconciled",
            "epub2_text_nfc_normalized",
            "epub2_meta_nfc_normalized",
            "uri_path_chars_encoded",
            "external_links_recovered",
            "entries_renamed",
        ):
            with self.subTest(counter=counter):
                outcome = self._run(src, fine, {counter: 1}, counts, counts)
                self.assertEqual(outcome.status, "accept")

    def test_net_new_fatals_reject(self):
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"empty_identifiers_stripped": 1},
            CheckResult(0, 3, 0),
            CheckResult(1, 0, 0),
        )
        self.assertEqual(o.status, "reject")

    def test_still_fatal_stays_partial(self):
        src = self._fan_book()
        fine = self._path("fine.epub")
        shutil.copyfile(src, fine)
        o = self._run(
            src,
            fine,
            {"spine_mimes_normalized": 1},
            CheckResult(2, 3, 0),
            CheckResult(1, 3, 0),
        )
        self.assertEqual(o.status, "partial")


if __name__ == "__main__":
    unittest.main()
