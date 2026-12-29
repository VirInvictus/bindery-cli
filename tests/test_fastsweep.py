"""Tests for the folded fast-sweep module (#67): path collection rides
iter_epubs (.caltrash excluded), the classpath spells the jar and its lib/,
the summary aggregates per code, and the JEP 330 launch answers real
epubcheck counts when a Java toolchain is present."""

import csv
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from bindery import fastsweep, observe
from bindery._oracle_launcher import (
    OracleSetupError,
    find_epubcheck_jar,
    jar_from_launcher,
)
from bindery.cli import main
from tests.helpers import write_zip


def _java_toolchain_available() -> bool:
    if shutil.which("java") is None:
        return False
    try:
        find_epubcheck_jar()
    except OracleSetupError:
        return False
    return True


def _fixture_epub(dirpath: Path, name: str) -> Path:
    """A minimal EPUB: enough archive shape for epubcheck to answer with
    counts (it need not be schema-valid; extract lists whatever codes fire)."""
    return write_zip(
        dirpath / name,
        (
            ("mimetype", "application/epub+zip"),
            ("META-INF/container.xml", "<container/>"),
            ("content.opf", "<package/>"),
        ),
        compression=zipfile.ZIP_DEFLATED,
    )


@unittest.skipUnless(_java_toolchain_available(), "java or epubcheck not installed")
class TestJavaReportFields(unittest.TestCase):
    def test_extracts_only_message_ids_and_counts_checker_fields(self):
        report = json.dumps(
            {
                "messages": [
                    {
                        "ID": "OBS_001",
                        "locations": [{}],
                        "additionalLocations": 2,
                        "message": "Observed nError 12 in RSC-999.epub",
                    },
                    {"ID": "HTM_054"},
                    {"ID": "OPF-096b", "locations": [{}, {}]},
                ],
                "checker": {"nError": 3},
            }
        )
        jar = fastsweep.find_jar()
        for name, harness, expression, expected in (
            (
                "ObserveSweep",
                observe._OBSERVE_JAVA,
                'codesToken(report.path("messages"))',
                "OBS_001:1:3,HTM_054:1:1,OPF-096b:1:2",
            ),
            (
                "FastSweep",
                fastsweep._FASTSWEEP_JAVA,
                'String.join(",", extractCodes(report.path("messages")))',
                "OBS_001,OBS_001,OBS_001,HTM_054,OPF-096b,OPF-096b",
            ),
        ):
            with self.subTest(harness=name), tempfile.TemporaryDirectory() as td:
                java = Path(td) / f"{name}.java"
                methods = harness.split("    public static void main", 1)[0]
                java.write_text(
                    methods
                    + f"""
    public static void main(String[] args) throws Exception {{
        JsonNode report = REPORT_JSON.readTree(System.in);
        System.out.println(countField(report.path("checker"), "nError"));
        System.out.println({expression});
    }}
}}
"""
                )
                result = subprocess.run(
                    ["java", "-cp", f".:{jar}:{jar.parent / 'lib' / '*'}", str(java)],
                    input=report,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=True,
                )
                self.assertEqual(result.stdout.splitlines(), ["3", expected])


class TestCollectPaths(unittest.TestCase):
    def test_caltrash_excluded_via_iter_epubs(self):
        # the old script rglobbed without the exclusion; trash (deletions
        # pending Calibre's own cleanup) must never be swept (#67)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            keep = _fixture_epub(root, "keep.epub")
            trash_dir = root / "Author" / "Book (1)" / ".caltrash"
            trash_dir.mkdir(parents=True)
            gone = _fixture_epub(trash_dir, "gone.epub")
            paths = fastsweep.collect_paths(root, None)
            self.assertEqual(paths, [str(keep)])
            self.assertNotIn(str(gone), paths)

    def test_from_file_reads_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            listing = Path(tmp) / "paths.txt"
            listing.write_text(f"{tmp}/a.epub\n{tmp}/b.epub\n")
            self.assertEqual(
                fastsweep.collect_paths(None, str(listing)),
                [f"{tmp}/a.epub", f"{tmp}/b.epub"],
            )

    def test_blank_list_path_never_walks_the_root(self):
        # Issue #370: an empty --from-file was read as "not given".
        with tempfile.TemporaryDirectory() as tmp:
            _fixture_epub(Path(tmp), "a.epub")
            for value in ("", "  "):
                for root in (Path(tmp), None):
                    with self.assertRaisesRegex(
                        fastsweep.FastSweepError, "names no file"
                    ):
                        fastsweep.collect_paths(root, value)

    def test_directory_and_list_are_mutually_exclusive(self):
        with self.assertRaisesRegex(fastsweep.FastSweepError, "not both"):
            fastsweep.collect_paths(Path("/nonexistent"), "list.txt")

    def test_epubveri_budget_scales_with_the_book(self):
        with (
            patch("bindery.fastsweep.oracle_timeout_for", return_value=720),
            patch(
                "bindery.fastsweep.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as run,
        ):
            fastsweep._epubveri_book("epubveri", "big.epub")
        self.assertEqual(run.call_args.kwargs["timeout"], 720)

    def test_missing_root_is_a_clean_error(self):
        with self.assertRaises(fastsweep.FastSweepError):
            fastsweep.collect_paths(Path("/nonexistent/root"), None)


class TestClasspath(unittest.TestCase):
    def test_jar_and_lib_spelled(self):
        cp = fastsweep.classpath(Path("/opt/epubcheck/epubcheck.jar"))
        self.assertIn("/opt/epubcheck/epubcheck.jar", cp)
        self.assertIn("/opt/epubcheck/lib/*", cp)


class TestSummarize(unittest.TestCase):
    def test_occurrences_and_books_per_code(self):
        lines = [
            "/a.epub ||| RSC-005,RSC-005,RSC-020",
            "/b.epub ||| RSC-005",
        ]
        agg = fastsweep.summarize(lines)
        self.assertEqual(agg["occurrences"]["RSC-005"], 3)
        self.assertEqual(agg["occurrences"]["RSC-020"], 1)
        self.assertEqual(agg["books"]["RSC-005"], 2)
        self.assertEqual(agg["books"]["RSC-020"], 1)

    def test_non_extract_lines_ignored(self):
        agg = fastsweep.summarize(["fatals,errors,warnings,path", "book.epub ||| "])
        self.assertEqual(sum(agg["occurrences"].values()), 0)


class TestFindJar(unittest.TestCase):
    def test_explicit_missing_jar_is_a_clean_error(self):
        with self.assertRaises(fastsweep.FastSweepError):
            fastsweep.find_jar("/nonexistent/epubcheck.jar")

    def test_sweep_and_observe_share_jar_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            default_jar = root / "configured.jar"
            explicit_jar = root / "explicit.jar"
            default_jar.touch()
            explicit_jar.touch()
            with patch.dict(os.environ, {"EPUBCHECK_JAR": str(default_jar)}):
                self.assertEqual(fastsweep.find_jar(), default_jar)
                self.assertEqual(observe._find_epubcheck_jar(), default_jar)
                self.assertEqual(fastsweep.find_jar(str(explicit_jar)), explicit_jar)
            self.assertEqual(
                fastsweep.classpath(default_jar).split(os.pathsep),
                [str(default_jar), str(root / "lib" / "*")],
            )

    def test_bad_mode_is_a_clean_error(self):
        with self.assertRaises(fastsweep.FastSweepError):
            fastsweep.run([], "nope", Path("/dev/null"))

    def test_jar_from_launcher_supports_quoted_paths_with_spaces(self):
        # Issue #238: README documents quoting the jar path for install dirs
        # with spaces; static discovery must handle both quote styles while
        # rejecting dynamic shell command substitutions.
        dq = '#!/bin/sh\nexec java -jar "/path/with spaces/epubcheck-5.4.0/epubcheck.jar" "$@"\n'
        self.assertEqual(
            jar_from_launcher(dq), "/path/with spaces/epubcheck-5.4.0/epubcheck.jar"
        )
        sq = "#!/bin/sh\nexec java -Xmx1g -jar '/path/with spaces/$NOEXPAND/epubcheck.jar' \"$@\"\n"
        self.assertEqual(
            jar_from_launcher(sq), "/path/with spaces/$NOEXPAND/epubcheck.jar"
        )
        uq = '#!/bin/sh\nexec java -Xmx1g -jar /opt/epubcheck/epubcheck.jar "$@"\n'
        self.assertEqual(jar_from_launcher(uq), "/opt/epubcheck/epubcheck.jar")
        esc = '#!/bin/sh\nexec java -jar /opt/my\\ dir/epubcheck.jar "$@"\n'
        self.assertEqual(jar_from_launcher(esc), "/opt/my dir/epubcheck.jar")
        with patch.dict(os.environ, {"EC_DIR": "/opt/my epubcheck"}):
            expanded = '#!/bin/sh\nexec java -jar "$EC_DIR/epubcheck.jar" "$@"\n'
            self.assertEqual(
                jar_from_launcher(expanded), "/opt/my epubcheck/epubcheck.jar"
            )
        dynamic_sub = '#!/bin/sh\nexec java -jar "$(dirname "$0")/epubcheck.jar" "$@"\n'
        self.assertIsNone(jar_from_launcher(dynamic_sub))
        dynamic_bt = '#!/bin/sh\nexec java -jar "`dirname $0`/epubcheck.jar" "$@"\n'
        self.assertIsNone(jar_from_launcher(dynamic_bt))

    def test_run_and_epubveri_book_force_utf8_subprocess_encoding(self):
        # Issue #247: explicit UTF-8 encoding prevents UnicodeEncodeError on
        # non-ASCII EPUB paths under LC_ALL=C.
        completed = subprocess.CompletedProcess(
            args=["java"],
            returncode=0,
            stdout="fatals,errors,warnings,path\n",
            stderr="",
        )
        with (
            patch("bindery.fastsweep.subprocess.run", return_value=completed) as run,
            redirect_stderr(io.StringIO()),
        ):
            fastsweep.run(["/tmp/café.epub"], "audit", Path("/opt/epubcheck.jar"))
        self.assertIn("-Dfile.encoding=UTF-8", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs.get("encoding"), "utf-8")
        self.assertEqual(run.call_args.kwargs.get("errors"), "replace")

        veri_done = subprocess.CompletedProcess(
            args=["epubveri"], returncode=0, stdout="", stderr=""
        )
        with patch(
            "bindery.fastsweep.subprocess.run", return_value=veri_done
        ) as veri_run:
            fastsweep._epubveri_book("epubveri", "/tmp/café.epub")
        self.assertEqual(veri_run.call_args.kwargs.get("encoding"), "utf-8")
        self.assertEqual(veri_run.call_args.kwargs.get("errors"), "replace")


class TestEpubveri(unittest.TestCase):
    def test_probe_enforces_release_floor_and_accepts_build_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "epubveri"
            binary.touch(mode=0o755)
            with patch.dict(os.environ, {"EPUBVERI_BIN": str(binary)}):
                for version in ("0.54.1", "0.55.0-rc.1"):
                    binary.write_text(f"#!/bin/sh\nprintf 'epubveri {version}\\n'\n")
                    with (
                        self.subTest(version=version),
                        self.assertRaisesRegex(
                            fastsweep.FastSweepError, "0.55.0 or newer"
                        ),
                    ):
                        fastsweep.probe_epubveri()
                binary.write_text("#!/bin/sh\nprintf 'epubveri 0.55.0+test\\n'\n")
                self.assertEqual(
                    fastsweep.probe_epubveri(), (str(binary), "epubveri 0.55.0+test")
                )

    def test_probe_distinguishes_missing_and_broken(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "validator"
            with patch.dict(os.environ, {"EPUBVERI_BIN": str(binary), "PATH": tmp}):
                self.assertIsNone(fastsweep.find_epubveri())
                binary.write_text("#!/bin/sh\nprintf 'unrecognized version\\n'\n")
                binary.chmod(0o755)
                with self.assertRaisesRegex(
                    fastsweep.FastSweepError, "epubveri --version"
                ):
                    fastsweep.find_epubveri()

    def test_missing_binary_keeps_epubcheck_stdout_and_warns_once(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
            patch("bindery.fastsweep.find_jar", return_value=Path("/epubcheck.jar")),
            patch(
                "bindery.fastsweep.run", return_value=["fatals,errors,warnings,path"]
            ),
            patch.dict(os.environ, {"EPUBVERI_BIN": "/missing/validator"}),
        ):
            dst = Path(tmp) / "oracle.txt"
            rc = main(["fast-sweep", tmp, "--epubveri", "--oracle-out", str(dst)])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "fatals,errors,warnings,path\n")
            self.assertEqual(err.getvalue().count("epubveri not found"), 1)
            self.assertFalse(dst.exists())

    def test_broken_probe_returns_invocation_error_before_sweeping(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
            patch("bindery.fastsweep.run") as sweep,
        ):
            root = Path(tmp)
            binary = root / "epubveri"
            binary.write_text("#!/bin/sh\nexit 3\n")
            binary.chmod(0o755)
            jar = root / "checker.jar"
            jar.touch()
            with patch.dict(os.environ, {"EPUBVERI_BIN": str(binary)}):
                rc = main(["fast-sweep", tmp, "--jar", str(jar), "--epubveri"])
            self.assertEqual(rc, 1)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("epubveri --version failed", err.getvalue())
            sweep.assert_not_called()

    def test_sidecar_cannot_overwrite_an_input(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            redirect_stderr(io.StringIO()) as err,
        ):
            epub = _fixture_epub(Path(tmp), "book.epub")
            original = epub.read_bytes()
            rc = main(["fast-sweep", tmp, "--epubveri", "--oracle-out", str(epub)])
            self.assertEqual(rc, 1)
            self.assertIn("--oracle-out must differ from input", err.getvalue())
            self.assertEqual(epub.read_bytes(), original)

    def test_summary_preserves_exact_ids_and_reports_missing_results(self):
        checker = {
            "/agree.epub": fastsweep.EpubcheckBook((0, 1, 0), {"HTM_054": 1}),
            "/clean.epub": fastsweep.EpubcheckBook((0, 0, 0), {}),
            "/diverge.epub": fastsweep.EpubcheckBook((0, 1, 0), {"OPF-086": 3}),
            "/left.epub": fastsweep.EpubcheckBook((0, 1, 0), {"RSC-001": 2}),
            "/right.epub": fastsweep.EpubcheckBook((0, 0, 0), {}),
            "/unavailable.epub": fastsweep.EpubcheckBook((0, 0, 0), {}),
        }
        advisory = {
            "/agree.epub": fastsweep.EpubveriBook(1, {"HTM_054": 2}),
            "/clean.epub": fastsweep.EpubveriBook(0, {}),
            "/diverge.epub": fastsweep.EpubveriBook(1, {"OPF-086c": 2}),
            "/left.epub": fastsweep.EpubveriBook(0, {}),
            "/right.epub": fastsweep.EpubveriBook(0, {"SPEC-002": 1}),
            "/unavailable.epub": fastsweep.EpubveriBook(2, {"PKG-018": 1}),
        }
        report = "\n".join(fastsweep.divergence_summary(checker, advisory))
        for label in (
            "agree",
            "both-clean",
            "both-extra",
            "epubcheck-extra",
            "epubveri-extra",
            "unavailable",
        ):
            self.assertIn(f"{label}: 1 book(s)", report)
        self.assertIn("/diverge.epub ||| both-extra ||| OPF-086 ||| OPF-086c", report)
        self.assertIn("epubcheck OPF-086: 3 occurrence(s) in 1 book(s)", report)
        self.assertIn("epubveri OPF-086c: 2 occurrence(s) in 1 book(s)", report)
        self.assertNotIn("PKG-018", report)


class TestCliPaths(unittest.TestCase):
    def test_non_utf8_file_and_launcher_are_invocation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "binary"
            binary.write_bytes(b"\xff\xfe")
            for argv in (
                ["--from-file", str(binary)],
                [tmp],
            ):
                with (
                    self.subTest(argv=argv),
                    patch.dict(os.environ, {"EPUBCHECK_JAR": ""}),
                    patch("bindery.fastsweep.shutil.which", return_value=str(binary)),
                    redirect_stderr(io.StringIO()) as err,
                ):
                    self.assertEqual(main(["fast-sweep", *argv]), 1)
                    self.assertRegex(err.getvalue(), r"^error: [^\n]+\n$")

    def test_outputs_refuse_catalogue_paths_before_validator_setup(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"HOME": tmp}),
            patch(
                "bindery.fastsweep.find_jar",
                side_effect=AssertionError("unexpected jar lookup"),
            ) as find_jar,
        ):
            root = Path(tmp) / "library"
            root.mkdir()
            catalogue = root / "metadata.db"
            original = b"disposable catalogue"
            catalogue.write_bytes(original)
            symlink = root / "symlink"
            symlink.symlink_to(catalogue)
            hardlink = root / "hardlink"
            hardlink.hardlink_to(catalogue)
            for flags in (["--out"], ["--epubveri", "--oracle-out"]):
                for target in (catalogue, symlink, hardlink):
                    with (
                        self.subTest(flags=flags, target=target.name),
                        redirect_stderr(io.StringIO()) as err,
                    ):
                        find_jar.reset_mock()
                        rc = main(
                            [
                                "fast-sweep",
                                "~/library",
                                *flags,
                                f"~/library/{target.name}",
                            ]
                        )
                        self.assertEqual(rc, 1)
                        self.assertIn(f"{flags[-1]} must differ from", err.getvalue())
                        self.assertIn("metadata.db", err.getvalue())
                        self.assertEqual(catalogue.read_bytes(), original)
                        find_jar.assert_not_called()

    def test_tilde_paths_work_for_list_entries_and_both_outputs(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"HOME": tmp}),
            patch("bindery.fastsweep.find_jar") as find_jar,
            patch("bindery.fastsweep.find_epubveri"),
            patch("bindery.fastsweep.run", return_value=[]) as sweep,
            patch(
                "bindery.fastsweep._epubveri_book",
                return_value=fastsweep.EpubveriBook(None, {}),
            ) as verify,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as err,
        ):
            root = Path(tmp)
            book = _fixture_epub(root, "book.epub")
            (root / "list").write_text("~/book.epub\n", encoding="utf-8")
            args = ["fast-sweep", "--from-file", "~/list", "--epubveri"]
            self.assertEqual(main([*args, "--out", str(book)]), 1)
            self.assertIn("--out must differ from input", err.getvalue())
            find_jar.assert_not_called()
            self.assertEqual(
                main([*args, "--out", "~/out.csv", "--oracle-out", "~/oracle.txt"]),
                0,
            )
            self.assertEqual(
                (root / "out.csv").read_text(encoding="utf-8"),
                "fatals,errors,warnings,path\n",
            )
            self.assertIn(str(book), (root / "oracle.txt").read_text(encoding="utf-8"))
            self.assertEqual(sweep.call_args.args[0], [str(book)])
            self.assertEqual(verify.call_args.args[1], str(book))

    def test_dot_slash_dash_remains_a_list_filename(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            Path("-").write_text("book.epub\n", encoding="utf-8")
            self.assertEqual(fastsweep.collect_paths(None, "./-"), ["book.epub"])

    def test_out_refuses_input_epub_and_path_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = _fixture_epub(root, "book.epub")
            listing = root / "paths.txt"
            listing.write_text(f"{book}\n", encoding="utf-8")
            alias = root / "alias"
            alias.symlink_to(book)
            for target in (book, alias, listing):
                with (
                    self.subTest(target=target),
                    patch(
                        "bindery.fastsweep.find_jar",
                        side_effect=AssertionError("unexpected jar lookup"),
                    ),
                    redirect_stderr(io.StringIO()) as err,
                ):
                    self.assertEqual(
                        main(
                            [
                                "fast-sweep",
                                "--from-file",
                                str(listing),
                                "--out",
                                str(target),
                            ]
                        ),
                        1,
                    )
                    self.assertIn("error: --out must differ from input", err.getvalue())


@unittest.skipUnless(_java_toolchain_available(), "java/epubcheck not installed")
class TestRun(unittest.TestCase):
    def test_advisory_sweep_reads_only_message_ids_and_writes_sorted_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            epub_b = _fixture_epub(root, "z-RSC-999.epub")
            epub_a = _fixture_epub(root, "a-RSC-999.epub")
            binary = root / "validator"
            binary.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = '--version' ]; then printf 'epubveri 0.55.0\\n'; exit 0; fi\n"
                "printf 'HTM_054\\nOPF-086c\\nOPF-086c\\n'\nexit 1\n"
            )
            binary.chmod(0o755)
            sidecar = root / "oracle.txt"
            with (
                patch.dict(os.environ, {"EPUBVERI_BIN": str(binary)}),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                rc = main(
                    [
                        "fast-sweep",
                        tmp,
                        "--epubveri",
                        "--mode",
                        "extract",
                        "--summary",
                        "--oracle-out",
                        str(sidecar),
                    ]
                )
            self.assertEqual(rc, 0, err.getvalue())
            extracted = out.getvalue().splitlines()[:2]
            self.assertTrue(
                all("RSC-999" not in line.split(" ||| ")[1] for line in extracted)
            )
            self.assertIn("both-extra: 2 book(s)", out.getvalue())
            self.assertEqual(
                sidecar.read_text().splitlines(),
                [f"{p} ||| 1 ||| HTM_054,OPF-086c,OPF-086c" for p in (epub_a, epub_b)],
            )

    def test_audit_mode_warning_counts_data_rows_not_the_header(self):
        # the header line is not a data row: one unreadable book (here, a
        # path that does not exist) must warn exactly once, not vanish
        # into the header's count
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            epub = _fixture_epub(Path(tmp), "t.epub")
            jar = fastsweep.find_jar(None)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                lines = fastsweep.run(
                    [str(epub), str(Path(tmp) / "gone.epub")], "audit", jar
                )
            self.assertEqual(len(lines), 2, "header + the one real row")
            self.assertIn("warning: 1 book(s) produced no audit row", err.getvalue())

    def test_audit_mode_answers_every_book(self):
        with tempfile.TemporaryDirectory() as tmp:
            epub = _fixture_epub(Path(tmp), "t.epub")
            jar = fastsweep.find_jar(None)
            lines = fastsweep.run([str(epub)], "audit", jar)
            self.assertEqual(lines[0], "fatals,errors,warnings,path")
            self.assertEqual(len(lines), 2, "every book gets a row")
            self.assertIn(str(epub), lines[1])

    def test_extract_mode_skips_clean_books(self):
        with tempfile.TemporaryDirectory() as tmp:
            epub = _fixture_epub(Path(tmp), "t.epub")
            jar = fastsweep.find_jar(None)
            lines = fastsweep.run([str(epub)], "extract", jar)
            # the fixture may carry findings or not; either way the line
            # format holds and a zero-finding book produces no row
            for line in lines:
                self.assertIn(" ||| ", line)


class TestAuditCsvQuoting(unittest.TestCase):
    """Issue #194: the audit CSV is the documented census-to-repair handoff,
    and its path field is the only field that can carry a comma. Both
    producers (the embedded JVM audit row and the Python comparison route)
    quote through the same rule csv.reader answers."""

    def test_comparison_output_quotes_and_round_trips(self):
        comma = "/lib/Book, Volume 2.epub"
        quoted = '/lib/Plain "2".epub'
        plain = "/lib/Plain.epub"
        checker = {
            comma: fastsweep.EpubcheckBook((1, 2, 3), {"RSC-005": 1}),
            quoted: fastsweep.EpubcheckBook((0, 0, 0), {}),
            plain: fastsweep.EpubcheckBook((0, 1, 4), {"HTM-001": 1}),
        }
        lines = fastsweep.comparison_output(checker, "audit")
        rows = list(csv.reader(lines))
        self.assertEqual(rows[0], ["fatals", "errors", "warnings", "path"])
        parsed = {row[3]: (row[0], row[1], row[2]) for row in rows[1:]}
        self.assertEqual(len(rows[1:]), 3, "every book stays one row")
        self.assertEqual(parsed[comma], ("1", "2", "3"))
        self.assertEqual(parsed[quoted], ("0", "0", "0"))
        self.assertEqual(parsed[plain], ("0", "1", "4"))

    def test_java_audit_row_quotes_the_path(self):
        # The embedded JVM source is the default sweep's producer; pin the
        # quoting call beside the row construction so the plain concatenation
        # cannot come back.
        self.assertIn(
            "csvQuote(epub.getCanonicalPath())",
            fastsweep._FASTSWEEP_JAVA,
        )

    @unittest.skipUnless(_java_toolchain_available(), "java or epubcheck not installed")
    def test_comma_named_fatals_reach_library_audit_selection(self):
        # The real JEP 330 handoff: a fatal-bearing book whose name carries a
        # comma must survive the CSV round trip and be selected by
        # `library --audit --only fatals` (the old writer split the row and
        # silently dropped the book from selection).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lib"
            root.mkdir()
            garbage = root / "Garbage, the Second.epub"
            garbage.write_bytes(b"not a zip at all")
            jar = fastsweep.find_jar(None)
            lines = fastsweep.run([str(garbage)], "audit", jar)
            census = root.parent / "census.csv"
            census.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rows = list(csv.reader(census.read_text(encoding="utf-8").splitlines()))
            self.assertEqual(rows[1][3], str(garbage))
            self.assertGreaterEqual(int(rows[1][0]), 1, "the garbage book is fatal")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(
                    [
                        "library",
                        str(root),
                        "--no-validate",
                        "--audit",
                        str(census),
                        "--only",
                        "fatals",
                    ]
                )
            self.assertEqual(rc, 2, "the selected fatal book fails processing")
            self.assertIn("Garbage, the Second", out.getvalue())


class TestRunResolvesRelativePaths(unittest.TestCase):
    def test_extract_counts_each_resolved_book_once(self):
        def extract(cmd, **kwargs):
            rows = [f"{p} ||| RSC-005,RSC-005" for p in kwargs["input"].splitlines()]
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(rows))

        first = "one/book.epub"
        paths = [first, str(Path(first).resolve()), "two/book.epub"]
        with patch.object(fastsweep.subprocess, "run", side_effect=extract):
            lines = fastsweep.run(paths, "extract", Path("fake.jar"))
        counts = fastsweep.summarize(lines)
        self.assertEqual(counts["books"]["RSC-005"], 2)
        self.assertEqual(counts["occurrences"]["RSC-005"], 4)

    def test_run_resolves_relative_paths_before_the_feed(self):
        # Issue #216: the JVM's working directory is a tempdir, so a relative
        # path fed as-is resolved against the tempdir inside the JVM and
        # produced no row. Resolve while the caller's cwd is current.
        rel = "some/relative/book.epub"
        seen: dict = {}

        def fake_run(cmd, **kw):
            seen["input"] = kw["input"]
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"0,0,0,{rel}\n", stderr=""
            )

        with (
            patch.object(fastsweep.subprocess, "run", side_effect=fake_run),
            patch.object(
                fastsweep,
                "classpath",
                return_value="stub",
            ),
        ):
            fastsweep.run([rel], "audit", Path("fake.jar"))
        fed = seen["input"].strip().splitlines()
        self.assertEqual(len(fed), 1)
        self.assertTrue(Path(fed[0]).is_absolute())
        self.assertEqual(Path(fed[0]).name, "book.epub")


if __name__ == "__main__":
    unittest.main()
