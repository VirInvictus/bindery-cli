"""Tests to ensure version numbers are synchronized across the repository.

v0.19.1 exists because `__init__.py` drifted to 0.18.0 while pyproject said
0.19.0; this pin is the Phase 7 guard so that class of drift fails a test
instead of shipping.
"""

import ast
import datetime
import re
import unittest
from pathlib import Path

from bindery import VERSION as CODE_VERSION
from scripts.build_plugin import VENDOR_MODULES


class TestVersionSync(unittest.TestCase):
    def test_versions_match(self):
        """Ensure pyproject.toml's version mirrors the code's VERSION.

        `__init__.py` is the declared single source (there is no VERSION
        file by design); pyproject.toml must repeat it exactly.
        """
        root_dir = Path(__file__).parent.parent

        pyproject_path = root_dir / "pyproject.toml"
        pyproject_version = None
        if pyproject_path.exists():
            with open(pyproject_path, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("version = "):
                        pyproject_version = line.split("=")[1].strip().strip('"')
                        break

        self.assertIsNotNone(
            pyproject_version, "Could not find version in pyproject.toml"
        )
        self.assertEqual(
            pyproject_version,
            CODE_VERSION,
            f"pyproject.toml ({pyproject_version}) does not match code VERSION ({CODE_VERSION})",
        )

    def test_uv_lock_root_version_matches(self):
        """Ensure uv.lock's root package entry mirrors the code's VERSION.

        v0.46.1 shipped with the lock still reading 0.46.0: the lock's root
        version only catches up on the next `uv run`, and no test looked at
        it (the release auditor found the drift post-hoc, 2026-10-06). The
        lock is hand-parsed rather than tomllib-parsed for the same reason
        the pyproject pin is: the shape this guard cares about is one line.
        """
        root_dir = Path(__file__).parent.parent
        lock_path = root_dir / "uv.lock"
        self.assertTrue(lock_path.exists(), "uv.lock missing")

        lock_version = None
        in_root_package = False
        with open(lock_path, encoding="utf-8") as f:
            for line in f:
                if line.strip() == "[[package]]":
                    in_root_package = False  # a new package block starts
                    continue
                if line.strip() == 'name = "bindery-cli"' and not lock_version:
                    in_root_package = True
                    continue
                if in_root_package and line.startswith('version = "'):
                    lock_version = line.split("=")[1].strip().strip('"')
                    break

        self.assertIsNotNone(lock_version, "Could not find bindery-cli in uv.lock")
        self.assertEqual(
            lock_version,
            CODE_VERSION,
            f"uv.lock ({lock_version}) does not match code VERSION ({CODE_VERSION}); "
            "run `uv run` so the lock catches up before releasing",
        )


class TestSyntaxFloor(unittest.TestCase):
    """The Python floor is a package contract, enforced by parse, not trust.

    v0.39.0 shipped the PEP 758 unparenthesized except form; the Calibre
    plugin vendors those modules, so the plugin failed to load with a bare
    SyntaxError on every released Calibre (7.x/8.x embed Python 3.11, 9.x
    embeds 3.14) and CI could not see it because the suite only ever ran
    under 3.14. This guard parses every module in the repo's Python roots
    under a pinned grammar level, so interpreter-only syntax fails a test
    instead of shipping. The pinned level is a deliberate contract point:
    update it together with pyproject's requires-python and the CI
    interpreter legs.
    """

    GRAMMAR_FLOOR = (3, 12)
    ROOTS = ("src", "plugin", "tests", "scripts")

    def test_tree_parses_under_the_declared_grammar(self):
        repo = Path(__file__).parent.parent
        checked = 0
        for root in self.ROOTS:
            for path in sorted((repo / root).rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                try:
                    ast.parse(
                        path.read_text(encoding="utf-8"),
                        filename=str(path),
                        feature_version=self.GRAMMAR_FLOOR,
                    )
                except SyntaxError as e:
                    self.fail(f"{path.relative_to(repo)}: {e}")
                checked += 1
        # the tree has dozens of modules; a broken path glob must not
        # let the guard pass vacuously
        self.assertGreaterEqual(checked, 20)

    def test_vendored_plugin_parses_under_calibre_grammar(self):
        repo = Path(__file__).resolve().parents[1]
        sources = [repo / "plugin" / "__init__.py"]
        sources.extend(repo / "src" / "bindery" / name for name in VENDOR_MODULES)
        for source in sources:
            with self.subTest(path=source.relative_to(repo)):
                ast.parse(
                    source.read_text(encoding="utf-8"),
                    filename=str(source),
                    feature_version=(3, 11),
                )

    def test_patchnotes_newest_heading_matches(self):
        # the docs-audit lesson: the release log's newest heading is a
        # version carrier like any other
        patchnotes = (
            Path(__file__).resolve().parent.parent / "patchnotes.md"
        ).read_text()
        heading = next(
            line.strip() for line in patchnotes.splitlines() if line.startswith("## v")
        )
        self.assertIn(CODE_VERSION, heading)


class TestCoreCompatJob(unittest.TestCase):
    """Issue #378: six stack-free modules had never run on 3.12 or 3.13,
    because nothing noticed they were missing from the CI job's list."""

    NEEDS_STACK = {
        "test_audit",
        "test_chapters",
        "test_cli",
        "test_contamination",
        "test_library",
        "test_review",
        "test_workflow",
    }

    def test_every_test_module_is_listed_or_needs_the_calibre_stack(self):
        repo = Path(__file__).resolve().parent.parent
        workflow = (repo / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        listed = set(re.findall(r"\btests\.(test_\w+)", workflow))
        modules = {path.stem for path in (repo / "tests").glob("test_*.py")}
        # the integration job names one helper module that is listed anyway
        self.assertEqual(modules - listed, self.NEEDS_STACK)
        self.assertEqual(listed - modules, set())


class TestPatchnotesEntryShape(unittest.TestCase):
    """The newest patchnotes entry follows the house pattern. The tag message
    IS the entry (verbatim), so a malformed entry ships to every release page.

    The pattern was unwritten until the 2026-11-24 docs audit and was not
    always followed: 23 entries before v0.24.0 carry no `###` headline, six
    carry several. Published entries are frozen with their tags, so only the
    entry that can still change is pinned.
    """

    HEADING = re.compile(r"^## (v\d+\.\d+\.\d+) \((\d{4}-\d{2}-\d{2})\): (\S.*)$")

    def _newest_entry(self):
        lines = (
            (Path(__file__).resolve().parent.parent / "patchnotes.md")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        start = next(i for i, line in enumerate(lines) if line.startswith("## v"))
        end = next(
            i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")
        )
        return lines[start], lines[start + 1 : end]

    def test_heading_carries_the_version_date_and_title(self):
        heading, _ = self._newest_entry()
        m = self.HEADING.match(heading)
        self.assertIsNotNone(
            m, f"{heading!r} does not carry a version, date, and title"
        )
        self.assertEqual(m.group(1), "v" + CODE_VERSION)
        datetime.date.fromisoformat(m.group(2))  # raises on an impossible date

    def test_entry_closes_with_the_suite_count(self):
        _, body = self._newest_entry()
        last = next(line for line in reversed(body) if line.strip())
        self.assertRegex(last, r"^Suite: \d+ tests\.$")

    def test_entry_has_no_em_dash(self):
        heading, body = self._newest_entry()
        self.assertNotIn("\u2014", "\n".join([heading, *body]))
