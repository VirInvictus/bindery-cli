"""Tests for the in-place library replacement: it must be atomic, preserve the path
and mode, and back up when asked."""

import contextlib
import hashlib
import io
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bindery.library import (
    CalibreIdResolver,
    DigestMismatch,
    FormatInstallError,
    atomic_replace,
    backup_path,
    guess_calibre_id,
    install_format,
    iter_epubs,
    make_backup,
)


class TestIterEpubs(unittest.TestCase):
    def test_uppercase_suffix_found(self):
        # rglob is case-sensitive by default; Calibre emits lowercase, but a
        # hand-added Book.EPUB must not be invisible to the scan.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.epub").write_bytes(b"x")
            (root / "b.EPUB").write_bytes(b"x")
            names = [p.name for p in iter_epubs(root)]
        self.assertEqual(names, ["a.epub", "b.EPUB"])

    def test_caltrash_is_not_a_candidate(self):
        # .caltrash holds deletions pending Calibre's own cleanup: a sweep
        # that walks it wastes work on removed books and an --apply could in
        # principle write into the trash (the 2026-10-24 census finding).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.epub").write_bytes(b"x")
            trash = root / ".caltrash" / "b" / "1234"
            trash.mkdir(parents=True)
            (trash / "removed.epub").write_bytes(b"x")
            names = [p.name for p in iter_epubs(root)]
        self.assertEqual(names, ["a.epub"])


class TestAtomicReplace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.target = self.d / "book.epub"
        self.target.write_bytes(b"OLD CONTENT")
        os.chmod(self.target, 0o640)
        self.new = self.d / "new.epub"
        self.new.write_bytes(b"NEW REPAIRED CONTENT")

    def tearDown(self):
        self.tmp.cleanup()

    def test_replaces_contents_in_place(self):
        atomic_replace(self.target, self.new)
        self.assertEqual(self.target.read_bytes(), b"NEW REPAIRED CONTENT")
        # no stray temp file left behind
        self.assertEqual(
            sorted(p.name for p in self.d.iterdir()), ["book.epub", "new.epub"]
        )

    def test_preserves_mode(self):
        atomic_replace(self.target, self.new)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o640)

    def test_long_name_temp_stays_within_name_max(self):
        # issue #266: a 244-byte book name plus the 12-byte ".bindery.tmp"
        # suffix is 256 bytes, over NAME_MAX (255), so the copy fails with
        # Errno 36 and a repair can never land. The temp path must stay in
        # the target's directory and fit a 255-byte filename.
        long_name = "a" * 239 + ".epub"
        self.assertEqual(len(long_name), 244)
        target = self.d / long_name
        seen = []

        with (
            mock.patch(
                "bindery.library.shutil.copyfile",
                side_effect=lambda src, dst: seen.append(Path(dst)),
            ),
            mock.patch("bindery.library.os.chmod"),
            mock.patch("bindery.library.open", mock.mock_open(), create=True),
            mock.patch("bindery.library.os.fsync"),
            mock.patch("bindery.library.os.replace"),
            mock.patch(
                "bindery.library.os.open",
                side_effect=OSError(95, "Operation not supported"),
            ),
        ):
            atomic_replace(target, self.new)
        self.assertEqual(len(seen), 1)
        tmp = seen[0]
        self.assertEqual(tmp.parent, target.parent)
        self.assertNotEqual(tmp.name, target.name)
        self.assertLessEqual(len(os.fsencode(tmp.name)), 255)

    @unittest.skipIf(
        os.name == "nt", "long file names need long-path support on Windows"
    )
    def test_long_name_replaces_on_disk(self):
        # End-to-end form of the issue #266 case on a filesystem that
        # enforces the 255-byte NAME_MAX.
        long_name = "a" * 239 + ".epub"
        target = self.d / long_name
        target.write_bytes(b"OLD CONTENT")
        os.chmod(target, 0o640)
        atomic_replace(target, self.new)
        self.assertEqual(target.read_bytes(), b"NEW REPAIRED CONTENT")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertEqual(
            sorted(p.name for p in self.d.iterdir()),
            sorted([long_name, "book.epub", "new.epub"]),
        )

    def test_backup_inplace(self):
        dst = make_backup(self.target, None)
        self.assertEqual(dst, self.target.with_suffix(".epub.bak"))
        self.assertEqual(dst.read_bytes(), b"OLD CONTENT")

    def test_backup_never_clobbers_the_original(self):
        # reported 2026-09-08: make_backup clobbered an existing backup, so a
        # second --apply destroyed the only copy of the author original
        first = make_backup(self.target, None)
        self.target.write_bytes(b"REPAIRED ONCE")
        second = make_backup(self.target, None)
        self.assertEqual(second, first.with_name(first.name + "2"))
        # the first backup still holds the author original
        self.assertEqual(first.read_bytes(), b"OLD CONTENT")
        self.assertEqual(second.read_bytes(), b"REPAIRED ONCE")
        third = make_backup(self.target, None)
        self.assertEqual(third, first.with_name(first.name + "3"))

    def test_backup_mirrored_dir(self):
        bdir = self.d / "backups"
        dst = backup_path(self.target, bdir)
        # The directory keeps the book directory's name and appends the
        # source path's digest: readable, and unique per source file.
        self.assertTrue(dst.parent.name.startswith(f"{self.target.parent.name}--"))
        self.assertEqual(dst.name, "book.epub")
        made = make_backup(self.target, bdir)
        self.assertTrue(made.exists())
        self.assertEqual(made.read_bytes(), b"OLD CONTENT")

    def test_mirrored_rotation_is_source_keyed(self):
        # issue #59: the old key (immediate parent + basename) gave two
        # same-named books in different subtrees ONE rotation, so re-backing
        # either up could delete the other's only original. Each source now
        # owns its slots; a backup directory reused between input roots is
        # equally safe (the key is the resolved source path).
        bdir = self.d / "backups"
        one = self.d / "incoming" / "Author One" / "Book" / "Book.epub"
        two = self.d / "incoming" / "Author Two" / "Book" / "Book.epub"
        one.parent.mkdir(parents=True, exist_ok=True)
        two.parent.mkdir(parents=True, exist_ok=True)
        one.write_bytes(b"first-original")
        two.write_bytes(b"second-original")
        self.assertNotEqual(
            backup_path(one, bdir).parent, backup_path(two, bdir).parent
        )
        make_backup(one, bdir, keep=2)
        make_backup(two, bdir, keep=2)
        one.write_bytes(b"first-repaired")
        make_backup(one, bdir, keep=2)
        # three slots across two source-keyed directories: slot 1 of each
        # source survives, and the rotation only advanced the first book's
        slots = [p for p in bdir.rglob("*") if p.is_file() and ".part" not in p.name]
        self.assertEqual(len(slots), 3)
        originals = {p.read_bytes() for p in slots}
        self.assertIn(b"first-original", originals)
        self.assertIn(b"second-original", originals)
        self.assertIn(b"first-repaired", originals)

    def test_mirrored_rotation_follows_one_file_through_symlinks(self):
        # resolve() keys the digest, so one file reached through a symlinked
        # library root and by its real path shares one rotation instead of
        # splitting it (and a second root's spelling of the same book keeps
        # the same slots).
        real_dir = self.d / "real"
        real_dir.mkdir()
        real = real_dir / "book.epub"
        real.write_bytes(b"OLD CONTENT")
        link_dir = self.d / "link"
        link_dir.symlink_to(real_dir)
        self.assertEqual(
            backup_path(real, self.d / "b"),
            backup_path(link_dir / "book.epub", self.d / "b"),
        )

    def test_backup_leaves_no_scratch_part_file(self):
        # the copy lands via a .part scratch name + os.replace, so an
        # interrupted copy can never leave a truncated file at the final
        # .bak name (the author original); a successful run leaves no .part
        made = make_backup(self.target, None)
        self.assertTrue(made.exists())
        self.assertEqual(made.read_bytes(), b"OLD CONTENT")
        self.assertEqual([p.name for p in self.d.iterdir() if ".part" in p.name], [])

    def test_backup_keep_bounds_the_rotation_and_keeps_the_original(self):
        # the audit's slow-burn finding: .bak/.bak2/.bak3... rotate unbounded
        # across thousands of books; --backup-keep N rings the .bak2+ slots
        # and never deletes the author original
        def bak_names():
            return sorted(p.name for p in self.d.iterdir() if ".bak" in p.name)

        make_backup(self.target, None)  # .bak holds OLD CONTENT
        self.target.write_bytes(b"V2")
        make_backup(self.target, None, keep=2)  # .bak2 = V2
        self.target.write_bytes(b"V3")
        make_backup(self.target, None, keep=2)  # at cap: ring, .bak2 = V3
        self.target.write_bytes(b"V4")
        make_backup(self.target, None, keep=2)
        self.assertEqual(bak_names(), ["book.epub.bak", "book.epub.bak2"])
        # the author original is untouched by the cap
        self.assertEqual((self.d / "book.epub.bak").read_bytes(), b"OLD CONTENT")
        # the newest rotation holds the newest state
        self.assertEqual((self.d / "book.epub.bak2").read_bytes(), b"V4")

    def test_backup_keep_three_rings_the_middle_slots(self):
        def bak_names():
            return sorted(p.name for p in self.d.iterdir() if ".bak" in p.name)

        make_backup(self.target, None)  # .bak = original
        for content in ("V2", "V3", "V4"):
            self.target.write_bytes(content.encode())
            make_backup(self.target, None, keep=3)
        self.assertEqual(
            bak_names(),
            ["book.epub.bak", "book.epub.bak2", "book.epub.bak3"],
        )
        # ring order: the newest content sits at the highest name
        self.assertEqual((self.d / "book.epub.bak2").read_bytes(), b"V3")
        self.assertEqual((self.d / "book.epub.bak3").read_bytes(), b"V4")
        self.assertEqual((self.d / "book.epub.bak").read_bytes(), b"OLD CONTENT")

    def test_backup_keep_without_cap_stays_unbounded(self):
        # opt-in: the default behavior is unchanged
        def bak_names():
            return sorted(p.name for p in self.d.iterdir() if ".bak" in p.name)

        make_backup(self.target, None)
        for content in ("V2", "V3", "V4", "V5"):
            self.target.write_bytes(content.encode())
            make_backup(self.target, None)
        self.assertEqual(
            bak_names(),
            [
                "book.epub.bak",
                "book.epub.bak2",
                "book.epub.bak3",
                "book.epub.bak4",
                "book.epub.bak5",
            ],
        )

    def test_backup_keep_trims_preexisting_backups_to_the_cap(self):
        # issue #56: a book that accumulated more than keep backups under
        # earlier unlimited runs never shrank; the cap must trim down to it
        def bak_names():
            return sorted(p.name for p in self.d.iterdir() if ".bak" in p.name)

        make_backup(self.target, None)  # .bak = OLD CONTENT
        for content in ("V2", "V3", "V4", "V5"):
            self.target.write_bytes(content.encode())
            make_backup(self.target, None)
        self.assertEqual(len(bak_names()), 5)
        self.target.write_bytes(b"V6")
        make_backup(self.target, None, keep=3)
        self.assertEqual(
            bak_names(), ["book.epub.bak", "book.epub.bak2", "book.epub.bak3"]
        )
        # the author original is untouched and the ring holds the newest
        self.assertEqual((self.d / "book.epub.bak").read_bytes(), b"OLD CONTENT")
        self.assertEqual((self.d / "book.epub.bak2").read_bytes(), b"V5")
        self.assertEqual((self.d / "book.epub.bak3").read_bytes(), b"V6")

    def test_backup_failed_copy_leaves_every_backup_intact(self):
        # issue #56: the rotation deleted the oldest backup before the copy,
        # so a disk-full during the copy destroyed a backup and wrote nothing;
        # the copy now runs first and a failure touches nothing on disk
        make_backup(self.target, None)  # .bak = OLD CONTENT
        self.target.write_bytes(b"V2")
        make_backup(self.target, None)
        before = {p.name: p.read_bytes() for p in self.d.iterdir()}
        with mock.patch(
            "bindery.library.shutil.copy2",
            side_effect=OSError(28, "No space left on device"),
        ):
            with self.assertRaises(OSError):
                make_backup(self.target, None, keep=2)
        after = {p.name: p.read_bytes() for p in self.d.iterdir()}
        self.assertEqual(before, after)


def make_library(root: Path, dir_id: int = 1) -> Path:
    """A minimal real metadata.db plus one catalogued EPUB (book id 1).

    `dir_id` is the number that appears in the physical directory name, so
    tests can prove the id comes from metadata.db rather than the directory
    fragment (set dir_id=9 and the legacy regex guesses the WRONG book).
    """
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "metadata.db")
    conn.executescript(
        """
        CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
            author_sort TEXT, timestamp TEXT, pubdate TEXT, has_cover INT,
            last_modified TEXT, series_index REAL DEFAULT 1.0, path TEXT, uuid TEXT);
        CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
        CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
        CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
        CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
        CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
        CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
        CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, link TEXT);
        CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
        CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT, link TEXT);
        CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT);
        CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT, link TEXT DEFAULT '');
        CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
        CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT,
            name TEXT, uncompressed_size INT);
        CREATE TABLE identifiers (book INT, type TEXT, val TEXT);
        CREATE TABLE metadata_dirtied (book INTEGER UNIQUE);
        CREATE TABLE library_id (id INTEGER PRIMARY KEY, uuid TEXT NOT NULL);
        """
    )
    conn.execute(
        "INSERT INTO books (id,title,sort,path,uuid) "
        "VALUES (1,'Title','Title',?,'book-uuid-1')",
        (f"Author/Title ({dir_id})",),
    )
    conn.execute("INSERT INTO library_id (uuid) VALUES ('library-uuid')")
    conn.execute("INSERT INTO authors (id,name,sort) VALUES (1,'Author','Author')")
    conn.execute("INSERT INTO books_authors_link (book,author) VALUES (1,1)")
    conn.execute(
        "INSERT INTO data (book,format,name,uncompressed_size) "
        "VALUES (1,'EPUB','Title - Author',10)"
    )
    conn.commit()
    conn.close()
    book_dir = root / "Author" / f"Title ({dir_id})"
    book_dir.mkdir(parents=True, exist_ok=True)
    (book_dir / "Title - Author.epub").write_bytes(b"EPUB")
    return root


class TestCalibreIdResolver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_library(Path(self.tmp.name))
        self.epub = self.root / "Author" / "Title (1)" / "Title - Author.epub"

    def tearDown(self):
        self.tmp.cleanup()

    def test_resolves_catalogued_epub(self):
        self.assertEqual(CalibreIdResolver(self.root).id_for(self.epub), 1)

    def test_id_comes_from_db_not_directory_name(self):
        # Catalogued as book 1 but living in a "(9)" directory: the resolver
        # answers 1 where the legacy regex would have guessed 9.
        root = make_library(Path(self.tmp.name + "_9"), dir_id=9)
        epub = root / "Author" / "Title (9)" / "Title - Author.epub"
        self.assertEqual(CalibreIdResolver(root).id_for(epub), 1)
        self.assertEqual(guess_calibre_id(epub), "9")  # the wrong answer

    def test_unknown_file_is_none(self):
        stray = self.root / "not-in-library.epub"
        stray.write_bytes(b"x")
        self.assertIsNone(CalibreIdResolver(self.root).id_for(stray))

    def test_missing_metadata_db_is_none(self):
        with tempfile.TemporaryDirectory() as td:
            stray = Path(td) / "book.epub"
            stray.write_bytes(b"x")
            self.assertIsNone(CalibreIdResolver(Path(td)).id_for(stray))


class TestGuessCalibreId(unittest.TestCase):
    def test_extracts_directory_id(self):
        self.assertEqual(guess_calibre_id(Path("/lib/A/Title (12)/t.epub")), "12")

    def test_no_directory_id_is_none(self):
        self.assertIsNone(guess_calibre_id(Path("/lib/loose.epub")))


class TestInstallFormat(unittest.TestCase):
    """install_format replaces a book's EPUB through cquarry's write module:
    the file lands atomically at the catalogued path, the data row follows
    (same name, truthful size, OPF-resync queue), and the id comes from the
    resolver — never the directory name. No external calibredb process."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_library(Path(self.tmp.name), dir_id=9)
        self.epub = self.root / "Author" / "Title (9)" / "Title - Author.epub"
        self.new = self.root / "repaired.epub"
        self.new.write_bytes(b"REPAIRED")

    def tearDown(self):
        self.tmp.cleanup()

    def _rows(self, root=None):
        con = sqlite3.connect((root or self.root) / "metadata.db")
        try:
            return con.execute(
                "SELECT format, name, uncompressed_size FROM data"
            ).fetchall()
        finally:
            con.close()

    def _dirtied(self, root=None):
        con = sqlite3.connect((root or self.root) / "metadata.db")
        try:
            return [r[0] for r in con.execute("SELECT book FROM metadata_dirtied")]
        finally:
            con.close()

    def test_resolver_id_wins_and_row_follows(self):
        # the DB says book 1 even though the directory screams (9)
        self.epub.chmod(0o640)
        install_format(self.epub, self.new, CalibreIdResolver(self.root))
        self.assertEqual(self.epub.read_bytes(), b"REPAIRED")
        self.assertEqual(stat.S_IMODE(self.epub.stat().st_mode), 0o640)
        # same data.name, truthful size, still exactly one EPUB row
        self.assertEqual(self._rows(), [("EPUB", "Title - Author", len(b"REPAIRED"))])
        self.assertEqual(self._dirtied(), [1])

    def test_commit_failure_restores_the_catalogued_file_and_leaves_candidate(self):
        from cquarry.write import WritableCalibreDB

        at_commit = []

        def deny_commit(action, operation, *_):
            if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                at_commit.append(self.epub.read_bytes())
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        class CommitFailingDB(WritableCalibreDB):
            def __enter__(self):
                self.conn.set_authorizer(deny_commit)
                return super().__enter__()

        with (
            mock.patch("cquarry.write.WritableCalibreDB", CommitFailingDB),
            self.assertRaises(OSError),
        ):
            install_format(self.epub, self.new, CalibreIdResolver(self.root))
        self.assertEqual(at_commit, [b"REPAIRED"])
        self.assertEqual(self.epub.read_bytes(), b"EPUB")
        self.assertEqual(self.new.read_bytes(), b"REPAIRED")
        self.assertEqual(self._rows(), [("EPUB", "Title - Author", 10)])
        self.assertEqual(self._dirtied(), [])
        self.assertEqual(list(self.epub.parent.glob(".cquarry-format-*")), [])

    def test_digest_mismatches_leave_the_catalogue_and_file_alone(self):
        # Issues #319 and #324: the catalogued route, with the reviewed
        # source gone and with the candidate altered.
        source = hashlib.sha256(b"EPUB").hexdigest()
        candidate = hashlib.sha256(b"REPAIRED").hexdigest()
        resolver = CalibreIdResolver(self.root)
        for on_disk, staged in ((b"SWAP", b"REPAIRED"), (b"EPUB", b"ALTERED!")):
            with self.subTest(on_disk=on_disk, staged=staged):
                self.epub.write_bytes(on_disk)
                self.new.write_bytes(staged)
                with self.assertRaises(FormatInstallError):
                    install_format(
                        self.epub,
                        self.new,
                        resolver,
                        expected_target=source,
                        expected_source=candidate,
                    )
                self.assertEqual(self.epub.read_bytes(), on_disk)
                self.assertEqual(self.new.read_bytes(), staged)
                self.assertEqual(self._rows(), [("EPUB", "Title - Author", 10)])
                self.assertEqual(self._dirtied(), [])
        self.epub.write_bytes(b"EPUB")
        self.new.write_bytes(b"REPAIRED")
        install_format(
            self.epub,
            self.new,
            resolver,
            expected_target=source,
            expected_source=candidate,
        )
        self.assertEqual(self.epub.read_bytes(), b"REPAIRED")

    def test_digest_mismatches_refuse_an_adopted_stray(self):
        # The adoption route: a book row, a file, and no EPUB row. The second
        # name diverges from the one cquarry derives, which is the two-step.
        source = hashlib.sha256(b"EPUB").hexdigest()
        candidate = hashlib.sha256(b"REPAIRED").hexdigest()
        for number, name in enumerate(("Title - Author", "Odd name")):
            for on_disk, staged in ((b"SWAP", b"REPAIRED"), (b"EPUB", b"ALTERED!")):
                with self.subTest(name=name, on_disk=on_disk):
                    root = make_library(
                        Path(self.tmp.name) / f"adopt{number}-{on_disk.decode()}"
                    )
                    con = sqlite3.connect(root / "metadata.db")
                    con.execute("DELETE FROM data")
                    con.commit()
                    con.close()
                    book_dir = root / "Author" / "Title (1)"
                    stray = book_dir / f"{name}.epub"
                    (book_dir / "Title - Author.epub").rename(stray)
                    stray.write_bytes(on_disk)
                    self.new.write_bytes(staged)
                    with (
                        mock.patch.dict(os.environ, {"CALIBRE_DBPATH": str(root)}),
                        contextlib.redirect_stderr(io.StringIO()),
                        self.assertRaises(DigestMismatch),
                    ):
                        install_format(
                            stray,
                            self.new,
                            expected_target=source,
                            expected_source=candidate,
                        )
                    self.assertEqual(stray.read_bytes(), on_disk)
                    self.assertEqual(self._rows(root), [])
                    self.assertEqual(
                        [p.name for p in book_dir.glob("*.epub")], [stray.name]
                    )

    def test_guess_fallback_uses_calibre_dbpath(self):
        # No resolver: the legacy (id) guess plus CALIBRE_DBPATH (the old
        # calibredb contract) still installs natively when they agree.
        import os

        root = make_library(Path(self.tmp.name) / "lib2", dir_id=1)
        epub = root / "Author" / "Title (1)" / "Title - Author.epub"
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        with mock.patch.dict(os.environ, {"CALIBRE_DBPATH": str(root)}):
            install_format(epub, new)
        self.assertEqual(epub.read_bytes(), b"REPAIRED")
        self.assertEqual(
            self._rows(root), [("EPUB", "Title - Author", len(b"REPAIRED"))]
        )

    def test_guess_degrades_to_in_place_without_a_library(self):
        # No resolver, no CALIBRE_DBPATH: do not guess where to write; save
        # the repair in place and leave every database untouched.
        import contextlib
        import io
        import os

        root = make_library(Path(self.tmp.name) / "lib3", dir_id=1)
        epub = root / "Author" / "Title (1)" / "Title - Author.epub"
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()):
                install_format(epub, new)
        self.assertEqual(epub.read_bytes(), b"REPAIRED")
        # the row was not touched (size still the fixture's 10)
        self.assertEqual(self._rows(root), [("EPUB", "Title - Author", 10)])

    def test_wrong_guess_degrades_to_in_place(self):
        # The guess finds book 9, which does not exist; the repair is saved
        # in place rather than crashing the sweep.
        import contextlib
        import io
        import os

        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()):
                install_format(self.epub, self.new)
        self.assertEqual(self.epub.read_bytes(), b"REPAIRED")
        self.assertEqual(self._rows(), [("EPUB", "Title - Author", 10)])

    def test_no_id_falls_back_to_atomic_replace(self):
        import contextlib
        import io

        loose = self.root / "loose.epub"
        loose.write_bytes(b"OLD")
        with contextlib.redirect_stderr(io.StringIO()):
            install_format(loose, self.new)
        self.assertEqual(loose.read_bytes(), b"REPAIRED")
        # no (id) directory fragment: no book id, no database write
        self.assertEqual(self._dirtied(), [])

    def test_fresh_format_added_when_none_catalogued(self):
        # A book with no catalogued EPUB row: the resolver cannot see it (its
        # map IS the format rows), so the legacy guess plus CALIBRE_DBPATH
        # carries the id; the repaired file is placed in the book's directory
        # under the catalogued file's own name and registered fresh (v0.33.0:
        # it used to register under the temp file's throwaway stem
        # "repaired").
        import os

        root = make_library(Path(self.tmp.name) / "lib4", dir_id=1)
        epub = root / "Author" / "Title (1)" / "Title - Author.epub"
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with mock.patch.dict(os.environ, env, clear=True):
            install_format(epub, new)
        placed = root / "Author" / "Title (1)" / "Title - Author.epub"
        self.assertEqual(placed.read_bytes(), b"REPAIRED")
        self.assertEqual(
            self._rows(root), [("EPUB", "Title - Author", len(b"REPAIRED"))]
        )
        self.assertEqual(self._dirtied(root), [1])

    def test_unsafe_stem_refused_before_placement_saves_in_place(self):
        # cquarry 2.10.1 refuses a format stem that is not a single safe
        # path component (its read side also refuses any colon spelling,
        # and "Bad: Name" passes the component check alone). The refusal
        # must happen before the file is placed: place-then-register lets
        # a refused stem reach the copy (issue #182).
        import contextlib
        import io
        import os

        root = make_library(Path(self.tmp.name) / "lib7", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        odd = book_dir / "Bad: Name.epub"
        odd.write_bytes(b"ODD")
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                install_format(odd, new)
        self.assertEqual(odd.read_bytes(), b"REPAIRED")
        # the refusal fired before placement: no copy beyond the target
        # itself, no row registered, nothing queued dirty
        self.assertEqual(
            sorted(p.name for p in book_dir.glob("*.epub")),
            ["Bad: Name.epub", "Title - Author.epub"],
        )
        self.assertEqual(self._rows(root), [])
        self.assertEqual(self._dirtied(root), [])
        self.assertEqual(list(book_dir.glob(".cquarry-format-*")), [])
        self.assertIn("not registrable as a Calibre format name", err.getvalue())

    def test_refused_stem_never_reaches_the_writer(self):
        # The ordering pin: the refusal fires before the writer is ever
        # asked to register the stem. Reverting the preflight sends the
        # same stem through place-then-add_format, and the writer's
        # post-placement refusal is what leaves the unregistered copy
        # behind (issue #182).
        import contextlib
        import io
        import os

        from cquarry.write import WritableCalibreDB

        add_calls = []

        class SpyDB(WritableCalibreDB):
            def add_format(self, *args, **kwargs):
                add_calls.append(args)
                return super().add_format(*args, **kwargs)

        root = make_library(Path(self.tmp.name) / "lib9", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        odd = book_dir / "Bad: Name.epub"
        odd.write_bytes(b"ODD")
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with (
            mock.patch("cquarry.write.WritableCalibreDB", SpyDB),
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            install_format(odd, new)
        self.assertEqual(add_calls, [])
        self.assertEqual(odd.read_bytes(), b"REPAIRED")
        self.assertEqual(self._rows(root), [])
        self.assertEqual(self._dirtied(root), [])
        self.assertIn("not registrable as a Calibre format name", err.getvalue())

    def test_whitespace_padded_stem_refused(self):
        # add_format strips the stem before it checks anything, so a
        # padded stem would register under the stripped name while the
        # file places under the raw one: the row then names a file that
        # does not exist. A stem whose stripped form differs refuses.
        import contextlib
        import io
        import os

        root = make_library(Path(self.tmp.name) / "lib10", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        padded = book_dir / "Bad Name .epub"
        padded.write_bytes(b"OLD")
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                install_format(padded, new)
        self.assertEqual(padded.read_bytes(), b"REPAIRED")
        self.assertFalse((book_dir / "Bad Name.epub").exists())
        self.assertEqual(self._rows(root), [])
        self.assertIn("not registrable as a Calibre format name", err.getvalue())

    def test_own_extension_stem_refused_before_placement(self):
        # The stem mirror also refuses a stem carrying the format's own
        # extension ("Book.epub" from "Book.epub.epub"): add_format would
        # reject the row after the copy, so the preflight refuses first.
        import contextlib
        import io
        import os

        root = make_library(Path(self.tmp.name) / "lib8", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        doubled = book_dir / "Book.epub.epub"
        doubled.write_bytes(b"OLD")
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                install_format(doubled, new)
        self.assertEqual(doubled.read_bytes(), b"REPAIRED")
        self.assertEqual(
            sorted(p.name for p in book_dir.glob("*.epub")),
            ["Book.epub.epub", "Title - Author.epub"],
        )
        self.assertEqual(self._rows(root), [])
        self.assertEqual(self._dirtied(root), [])
        self.assertIn("not registrable as a Calibre format name", err.getvalue())

    def test_stray_file_in_book_dir_leaves_row_alone(self):
        # The 2026-09-08 stray-size incident: an uncatalogued stray .epub inside
        # a book directory guessed the book id from the (id) fragment, and the
        # row update wrote the stray's size over the catalogued EPUB's entry.
        # The guess is now verified against metadata.db: the repair is saved
        # over the stray, and the catalog row is left untouched.
        import contextlib
        import io
        import os

        root = make_library(Path(self.tmp.name) / "lib5", dir_id=1)
        stray = root / "Author" / "Title (1)" / "stray.epub"
        stray.write_bytes(b"STRAY" * 2000)
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                install_format(stray, new)
        self.assertEqual(stray.read_bytes(), b"REPAIRED")
        # same name, still the catalogued file's size, nothing queued dirty
        self.assertEqual(self._rows(root), [("EPUB", "Title - Author", 10)])
        self.assertEqual(self._dirtied(root), [])
        self.assertIn("not the catalogued EPUB", err.getvalue())

    def test_stale_id_directory_saves_in_place(self):
        # A (5) directory whose book no longer exists in metadata.db: the guess
        # used to crash the sweep on the missing books row (TypeError); now the
        # repair is saved in place and the catalog is untouched.
        import contextlib
        import io
        import os

        root = make_library(Path(self.tmp.name) / "lib6", dir_id=1)
        stale_dir = root / "Author" / "Title (5)"
        stale_dir.mkdir(parents=True)
        stale = stale_dir / "whatever.epub"
        stale.write_bytes(b"OLD")
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                install_format(stale, new)
        self.assertEqual(stale.read_bytes(), b"REPAIRED")
        self.assertEqual(self._rows(root), [("EPUB", "Title - Author", 10)])
        self.assertIn("does not exist in metadata.db", err.getvalue())

    def test_case_variant_stray_never_touches_the_row(self):
        # issue #60: the resolver's index keys are lowercased, so a stray EPUB
        # whose name differs only by case resolved to the catalogued book, and
        # install_format wrote the stray's size over the catalogued row. On a
        # case-sensitive filesystem the two files are distinct: the stray gets
        # the ordinary in-place repair and the catalog row stands.
        import contextlib
        import io

        root = make_library(Path(self.tmp.name) / "lib7", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        catalogued = book_dir / "Title - Author.epub"
        stray = book_dir / "title - author.epub"
        stray.write_bytes(b"x" * 99)
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        self.assertFalse(stray.samefile(catalogued))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            install_format(stray, new, CalibreIdResolver(root))
        self.assertEqual(stray.read_bytes(), b"REPAIRED")
        self.assertEqual(catalogued.read_bytes(), b"EPUB")
        self.assertEqual(self._rows(root), [("EPUB", "Title - Author", 10)])
        self.assertEqual(self._dirtied(root), [])
        self.assertIn("distinct file", err.getvalue())

    def test_case_variant_stray_through_the_guess_never_touches_the_row(self):
        # issue #60 through the fallback: _verify_guess's name check was
        # case-insensitive, so a case-variant stray passed it and the row
        # took the stray's size. The write-side identity guard below the
        # guess check is what refuses it now (samefile is the identity test).
        import contextlib
        import io
        import os

        root = make_library(Path(self.tmp.name) / "lib9", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        catalogued = book_dir / "Title - Author.epub"
        stray = book_dir / "title - author.epub"
        stray.write_bytes(b"y" * 55)
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                install_format(stray, new)
        self.assertEqual(stray.read_bytes(), b"REPAIRED")
        self.assertEqual(catalogued.read_bytes(), b"EPUB")
        self.assertEqual(self._rows(root), [("EPUB", "Title - Author", 10)])
        self.assertEqual(self._dirtied(root), [])
        self.assertIn("distinct file", err.getvalue())

    def test_same_file_spelling_of_the_real_file_still_installs(self):
        # A path that names the SAME file (a symlinked book directory, or a
        # case-variant spelling on a case-insensitive volume) keeps
        # installing: samefile is the identity test, not the name shape.
        root = make_library(Path(self.tmp.name) / "lib8", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        catalogued = book_dir / "Title - Author.epub"
        link_dir = root / "Author" / "link-to-book"
        link_dir.symlink_to(book_dir, target_is_directory=True)
        odd = link_dir / "Title - Author.epub"
        self.assertTrue(odd.samefile(catalogued))
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        install_format(odd, new, CalibreIdResolver(root))
        self.assertEqual(catalogued.read_bytes(), b"REPAIRED")

    def test_file_symlink_target_installs_through_the_catalogued_name(self):
        # A target that IS a file symlink to the catalogued EPUB: placement
        # goes through the catalogued path, so the repaired bytes land where
        # the row points and the symlink survives as a symlink (replacing
        # through the alias would swap the link for a regular file and leave
        # the catalogued name holding the old bytes).
        root = make_library(Path(self.tmp.name) / "lib10", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        catalogued = book_dir / "Title - Author.epub"
        alias = book_dir / "alias.epub"
        alias.symlink_to(catalogued)
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        install_format(alias, new, CalibreIdResolver(root))
        self.assertEqual(catalogued.read_bytes(), b"REPAIRED")
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.read_bytes(), b"REPAIRED")
        self.assertEqual(self._rows(root), [("EPUB", "Title - Author", 8)])
        self.assertEqual(self._dirtied(root), [1])
        self.assertEqual(self._rows(root), [("EPUB", "Title - Author", 8)])
        self.assertEqual(self._dirtied(root), [1])

    def test_registration_adopts_transactionally_without_hand_placement(self):
        # issue #169: a stray whose row was lost registers through cquarry's
        # adopt-untracked mode, so the row and the placed file commit in one
        # batch; bindery never hand-places with atomic_replace + add_format.
        import os

        from cquarry.write import WritableCalibreDB

        adopt_calls = []

        class SpyDB(WritableCalibreDB):
            def add_format_file(self, *args, **kwargs):
                adopt_calls.append(kwargs.get("adopt_untracked"))
                return super().add_format_file(*args, **kwargs)

        root = make_library(Path(self.tmp.name) / "lib11", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        stray = book_dir / "Title - Author.epub"
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with (
            mock.patch("cquarry.write.WritableCalibreDB", SpyDB),
            mock.patch("bindery.library.atomic_replace") as hand_place,
            mock.patch.dict(os.environ, env, clear=True),
        ):
            install_format(stray, new)
        self.assertEqual(adopt_calls, [True])
        self.assertEqual(hand_place.call_args_list, [])
        self.assertEqual(stray.read_bytes(), b"REPAIRED")
        self.assertEqual(
            self._rows(root), [("EPUB", "Title - Author", len(b"REPAIRED"))]
        )
        self.assertEqual(self._dirtied(root), [1])

    def test_registration_falls_back_when_the_derived_name_diverges(self):
        # cquarry derives a registration name from the book's own metadata
        # (constructed from its title and author here); a stray named anything
        # else would come out of the adopt as a second file under the derived
        # name with the stray left unregistered. The batch aborts and the
        # guarded two-step registers the file under its own name, as this
        # branch always has.
        import contextlib
        import io
        import os

        root = make_library(Path(self.tmp.name) / "lib12", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        stray = book_dir / "Hand Named.epub"
        stray.write_bytes(b"STRAY")
        derived = book_dir / "Title - Author.epub"
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stderr(io.StringIO()):
                install_format(stray, new)
        self.assertEqual(stray.read_bytes(), b"REPAIRED")
        # the abort restored the untracked neighbor and the two-step placed
        # the repair under the stray's own name, registered as such
        self.assertEqual(derived.read_bytes(), b"EPUB")
        self.assertEqual(
            sorted(p.name for p in book_dir.glob("*.epub")),
            ["Hand Named.epub", "Title - Author.epub"],
        )
        self.assertEqual(list(book_dir.glob(".cquarry-format-*")), [])
        self.assertEqual(self._rows(root), [("EPUB", "Hand Named", len(b"REPAIRED"))])
        self.assertEqual(self._dirtied(root), [1])

    def test_adopt_commit_failure_rolls_back_and_saves_in_place(self):
        # The adopt's transactional guarantee (issue #169): a failure at
        # commit rolls the registration AND the staged file back, so the
        # stray keeps no half-written bytes and no row lands; the repair is
        # then saved in place by the registering failure handler. (The
        # assertions pin the end state the handler produces; cquarry's own
        # suite pins the undo of the staged file itself.)
        import contextlib
        import io
        import os

        from cquarry.write import WritableCalibreDB

        def deny_commit(action, operation, *_):
            if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        class CommitFailingDB(WritableCalibreDB):
            def __enter__(self):
                self.conn.set_authorizer(deny_commit)
                return super().__enter__()

        root = make_library(Path(self.tmp.name) / "lib13", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        stray = book_dir / "Title - Author.epub"
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with (
            mock.patch("cquarry.write.WritableCalibreDB", CommitFailingDB),
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            install_format(stray, new)
        self.assertEqual(stray.read_bytes(), b"REPAIRED")
        self.assertEqual(self._rows(root), [])
        self.assertEqual(self._dirtied(root), [])
        self.assertEqual(list(book_dir.glob(".cquarry-format-*")), [])
        self.assertIn("catalog was not updated", err.getvalue())

    def test_epub_row_in_the_retry_window_is_never_stomped(self):
        # The fallback re-locks metadata.db in a second batch, and the window
        # between the aborted adopt batch and that lock is not linearizable:
        # a concurrent writer can register the book's EPUB there. The
        # two-step then refuses rather than place and add_format over the new
        # row (that would write this file's size over another writer's
        # registration, the 2026-09-08 stray-size rule); the repair is saved
        # in place and the concurrent row stands untouched.
        import contextlib
        import io
        import os

        from cquarry.write import WritableCalibreDB

        locks = {"n": 0}

        class ConcurrentWriterDB(WritableCalibreDB):
            def __enter__(self):
                locks["n"] += 1
                if locks["n"] == 2:
                    # the concurrent writer's registration lands just before
                    # the fallback's lock; size 10, not this file's 8
                    con = sqlite3.connect(Path(self.db_path))
                    try:
                        con.execute(
                            "INSERT INTO data (book, format, name, "
                            "uncompressed_size) VALUES (1, 'EPUB', "
                            "'Title - Author', 10)"
                        )
                        con.commit()
                    finally:
                        con.close()
                return super().__enter__()

        root = make_library(Path(self.tmp.name) / "lib14", dir_id=1)
        book_dir = root / "Author" / "Title (1)"
        stray = book_dir / "Hand Named.epub"
        stray.write_bytes(b"STRAY")
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        con = sqlite3.connect(root / "metadata.db")
        try:
            con.execute("DELETE FROM data")
            con.commit()
        finally:
            con.close()
        env = {k: v for k, v in os.environ.items() if k != "CALIBRE_DBPATH"}
        env["CALIBRE_DBPATH"] = str(root)
        with (
            mock.patch("cquarry.write.WritableCalibreDB", ConcurrentWriterDB),
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            install_format(stray, new)
        self.assertEqual(stray.read_bytes(), b"REPAIRED")
        self.assertEqual(self._rows(root), [("EPUB", "Title - Author", 10)])
        self.assertEqual(self._dirtied(root), [])
        self.assertIn("leaving the catalog row untouched", err.getvalue())


class TestAtomicReplaceFailure(unittest.TestCase):
    """atomic_replace's failure path: temp cleaned, target untouched, and the
    exception re-raised (failure-injection test demanded by the 2026-09-08
    sweep)."""

    def test_failure_removes_temp_and_preserves_target(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            target = d / "book.epub"
            target.write_bytes(b"ORIGINAL")
            new = d / "new.epub"
            new.write_bytes(b"REPAIRED")
            real_replace = os.replace
            calls = []

            def failing_replace(src, dst):
                calls.append(dst)
                if str(dst).endswith("book.epub"):  # the real replace, not the copy
                    raise OSError(28, "No space left on device")
                return real_replace(src, dst)

            with mock.patch("bindery.library.os.replace", side_effect=failing_replace):
                with contextlib.redirect_stderr(io.StringIO()):
                    try:
                        atomic_replace(target, new)
                    except OSError as e:
                        self.assertIn("No space", str(e))
                    else:
                        self.fail("OSError did not propagate")
            self.assertEqual(target.read_bytes(), b"ORIGINAL")
            # no half-written temp left in the library directory
            self.assertEqual(
                sorted(p.name for p in d.iterdir()), ["book.epub", "new.epub"]
            )
            self.assertEqual(len(calls), 1)

    def test_directory_fsync_failure_does_not_fail_the_replace(self):
        # Filesystems that reject a directory fsync (FUSE/sshfs shapes) must
        # not turn a completed rename into a reported failure: the file holds
        # the new bytes either way.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            target = d / "book.epub"
            target.write_bytes(b"ORIGINAL")
            new = d / "new.epub"
            new.write_bytes(b"REPAIRED")
            with mock.patch(
                "bindery.library.os.open",
                side_effect=OSError(95, "Operation not supported"),
            ):
                atomic_replace(target, new)
            self.assertEqual(target.read_bytes(), b"REPAIRED")
            self.assertEqual(
                sorted(p.name for p in d.iterdir()), ["book.epub", "new.epub"]
            )


class TestInstallToCalibreWiring(unittest.TestCase):
    def test_flag_exists_and_defaults_off(self):
        from bindery.cli import build_parser

        args = build_parser().parse_args(["library", "/tmp"])
        self.assertFalse(args.install_to_calibre)
        args = build_parser().parse_args(["library", "/tmp", "--install-to-calibre"])
        self.assertTrue(args.install_to_calibre)


class TestRecoveryRefusal(unittest.TestCase):
    """A write cquarry refuses over an unresolved recovery journal is a
    diagnosed FormatInstallError, never a traceback and never a fallback
    write (#352): the journal holds deferred file operations for the book,
    and saving bytes underneath one could desync the replay."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_library(Path(self.tmp.name))
        self.epub = self.root / "Author" / "Title (1)" / "Title - Author.epub"
        self.new = self.root / "repaired.epub"
        self.new.write_bytes(b"REPAIRED")

    def tearDown(self):
        self.tmp.cleanup()

    def _rows(self, root=None):
        con = sqlite3.connect((root or self.root) / "metadata.db")
        try:
            return con.execute(
                "SELECT format, name, uncompressed_size FROM data"
            ).fetchall()
        finally:
            con.close()

    def _plan(self):
        return [
            {
                "tx_id": "abc123",
                "verdict": "held",
                "reasons": ["no committed marker"],
            }
        ]

    def test_replace_path_refuses_with_diagnosis(self):
        from cquarry import write as cq_write
        from cquarry.write import RecoveryPendingError

        def refuse(*a, **k):
            raise RecoveryPendingError(
                "unresolved write journal names book 1 "
                "(recover_interrupted() first, or acknowledge_held() for a "
                "held record)"
            )

        with (
            mock.patch.object(
                cq_write.WritableCalibreDB, "replace_format_file", refuse
            ),
            mock.patch("bindery.library.recovery_plan", return_value=self._plan()),
            self.assertRaises(FormatInstallError) as ctx,
        ):
            install_format(self.epub, self.new, CalibreIdResolver(self.root))
        message = str(ctx.exception)
        self.assertIn("unresolved write journal", message)
        self.assertIn("tx abc123 held: no committed marker", message)
        self.assertIn("bindery library --recover", message)
        self.assertIn("--acknowledge-held", message)
        # No fallback write: the catalogued file and its row are untouched.
        self.assertEqual(self.epub.read_bytes(), b"EPUB")
        self.assertEqual(self._rows(), [("EPUB", "Title - Author", 10)])
        # The candidate stays with the caller.
        self.assertEqual(self.new.read_bytes(), b"REPAIRED")

    def test_registering_path_refuses(self):
        from cquarry import write as cq_write
        from cquarry.write import RecoveryPendingError

        # The book row lives at id 1 (the directory fragment is decoration),
        # so after the EPUB row is deleted the guess resolves book 1 and the
        # install reaches the registering branch.
        con = sqlite3.connect(self.root / "metadata.db")
        con.execute("DELETE FROM data")
        con.commit()
        con.close()

        def refuse(*a, **k):
            raise RecoveryPendingError("unresolved write journal names book 1")

        with (
            mock.patch.object(cq_write.WritableCalibreDB, "add_format_file", refuse),
            mock.patch("bindery.library.recovery_plan", return_value=self._plan()),
            self.assertRaises(FormatInstallError) as ctx,
        ):
            install_format(self.epub, self.new, CalibreIdResolver(self.root))
        self.assertIn("unresolved write journal", str(ctx.exception))
        self.assertIn("--recover", str(ctx.exception))
        self.assertEqual(self.epub.read_bytes(), b"EPUB")
        self.assertEqual(self._rows(), [])

    def test_two_step_refuses(self):
        # A journal refusing the guarded two-step's row write refuses the
        # install loudly: silent continuation could collide with the
        # journal's replay around the placed file. add_format is called
        # once INSIDE the first batch (cquarry's add_format_file rides it),
        # so the refusal must key on the second, direct call to reach the
        # nested two-step handler.
        from cquarry import write as cq_write
        from cquarry.write import RecoveryPendingError

        root = make_library(Path(self.tmp.name) / "twostep")
        con = sqlite3.connect(root / "metadata.db")
        con.execute("DELETE FROM data")
        con.commit()
        con.close()
        book_dir = root / "Author" / "Title (1)"
        stray = book_dir / "Odd name.epub"
        (book_dir / "Title - Author.epub").rename(stray)
        stray.write_bytes(b"EPUB")
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")

        calls = []
        real_add_format = cq_write.WritableCalibreDB.add_format

        def refuse_on_second(db_self, *a, **k):
            calls.append(1)
            if len(calls) >= 2:
                raise RecoveryPendingError("unresolved write journal names book 1")
            return real_add_format(db_self, *a, **k)

        with (
            mock.patch.object(
                cq_write.WritableCalibreDB, "add_format", refuse_on_second
            ),
            mock.patch("bindery.library.recovery_plan", return_value=self._plan()),
            self.assertRaises(FormatInstallError) as ctx,
        ):
            install_format(stray, new, CalibreIdResolver(root))
        self.assertEqual(len(calls), 2)
        message = str(ctx.exception)
        self.assertIn("unresolved write journal", message)
        # The placement precedes the row write in the two-step: the
        # refusal names the placed-but-unregistered state.
        self.assertIn("placed at the catalog destination", message)
        self.assertIn("--recover", message)
        con = sqlite3.connect(root / "metadata.db")
        try:
            self.assertEqual(con.execute("SELECT format FROM data").fetchall(), [])
        finally:
            con.close()

    def test_without_a_pending_plan_the_refusal_keeps_cquarrys_message(self):
        from cquarry import write as cq_write
        from cquarry.write import RecoveryPendingError

        def refuse(*a, **k):
            raise RecoveryPendingError("unresolved write journal names book 1")

        with (
            mock.patch.object(
                cq_write.WritableCalibreDB, "replace_format_file", refuse
            ),
            self.assertRaises(FormatInstallError) as ctx,
        ):
            install_format(self.epub, self.new, CalibreIdResolver(self.root))
        # The real read side runs over the fixture (no journals planted):
        # the advice section is absent, the refusal is not.
        self.assertNotIn("--recover", str(ctx.exception))
        self.assertIn("unresolved write journal", str(ctx.exception))
        self.assertEqual(self.epub.read_bytes(), b"EPUB")


class TestRecoveryHelpers(unittest.TestCase):
    """The recovery surface helpers: the pure plan formatter and the
    advice text's shape (the cquarry verbs' own behavior is cquarry's
    suite's to pin)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_plan_formatting(self):
        from bindery.library import _format_recovery_plan

        self.assertEqual(_format_recovery_plan([]), "")
        self.assertEqual(
            _format_recovery_plan(
                [{"tx_id": "a", "verdict": "converged_after", "reasons": []}]
            ),
            "tx a converged_after",
        )
        self.assertEqual(
            _format_recovery_plan(
                [
                    {"tx_id": "a", "verdict": "held", "reasons": ["r1"]},
                    {"tx_id": "b", "verdict": "held", "reasons": ["r2", "r3"]},
                ]
            ),
            "tx a held: r1; tx b held: r2",
        )

    def test_advice_text_names_the_surface(self):
        from bindery.library import _recovery_advice

        with mock.patch(
            "bindery.library.recovery_plan",
            return_value=[{"tx_id": "t", "verdict": "held", "reasons": []}],
        ):
            text = _recovery_advice(Path(self.tmp.name) / "metadata.db")
        self.assertIn("tx t held", text)
        self.assertIn("bindery library --recover", text)
        self.assertIn("--acknowledge-held", text)

    def test_advice_is_empty_when_the_read_side_fails(self):
        from bindery.library import _recovery_advice

        with mock.patch(
            "bindery.library.recovery_plan", side_effect=RuntimeError("boom")
        ):
            self.assertEqual(_recovery_advice(Path(self.tmp.name) / "m.db"), "")
        self.assertEqual(_recovery_advice(None), "")

    def test_recovery_plan_reads_a_real_library(self):
        # Read-side integration over the real fixture: an empty journal
        # directory answers an empty plan.
        from bindery.library import recovery_plan

        root = make_library(Path(self.tmp.name) / "plan")
        self.assertEqual(recovery_plan(root / "metadata.db"), [])


class TestInstallReceipts(unittest.TestCase):
    """Receipt emission (issue #351, with #350's recovery_ref seam kept for
    the replay lane): only committed installs become receipts, the real
    PreservationStore validates them against the pinned contract, and
    ledger trouble warns instead of failing the install."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_library(Path(self.tmp.name), dir_id=9)
        self.epub = self.root / "Author" / "Title (9)" / "Title - Author.epub"
        self.new = self.root / "repaired.epub"
        self.new.write_bytes(b"REPAIRED")
        from cquarry.preservation import PreservationStore

        self.ledger = Path(self.tmp.name) / "receipts.jsonl"
        self.store = PreservationStore(str(self.ledger))

    def tearDown(self):
        self.tmp.cleanup()

    def _rows(self, root=None):
        con = sqlite3.connect((root or self.root) / "metadata.db")
        try:
            return con.execute(
                "SELECT format, name, uncompressed_size FROM data"
            ).fetchall()
        finally:
            con.close()

    def _uuids(self, root=None):
        con = sqlite3.connect((root or self.root) / "metadata.db")
        try:
            book_uuid = con.execute("SELECT uuid FROM books WHERE id = 1").fetchone()[0]
            row = con.execute("SELECT uuid FROM library_id LIMIT 1").fetchone()
            return book_uuid, row[0] if row else None
        finally:
            con.close()

    def _receipts(self, ledger=None):
        import json

        text = (ledger or self.ledger).read_text()
        return [json.loads(line) for line in text.splitlines()]

    def test_replace_emits_a_repair_receipt(self):
        from bindery import __version__

        install_format(
            self.epub,
            self.new,
            CalibreIdResolver(self.root),
            expected_target=hashlib.sha256(b"EPUB").hexdigest(),
            expected_source=hashlib.sha256(b"REPAIRED").hexdigest(),
            receipts=self.store,
        )
        self.assertEqual(self.epub.read_bytes(), b"REPAIRED")
        receipts = self._receipts()
        self.assertEqual(len(receipts), 1)
        rec = receipts[0]
        book_uuid, library_uuid = self._uuids()
        self.assertEqual(rec["action"], "repair")
        self.assertEqual(rec["outcome"], "completed")
        self.assertEqual(rec["record_uuid"], book_uuid)
        self.assertEqual(rec["library_uuid"], library_uuid)
        self.assertEqual(rec["tool"], {"name": "bindery-cli", "version": __version__})
        digests = {o["object_id"]: o["digest"] for o in rec["objects"]}
        self.assertEqual(
            digests,
            {
                f"EPUB:{book_uuid}:prior": hashlib.sha256(b"EPUB").hexdigest(),
                f"EPUB:{book_uuid}:repaired": hashlib.sha256(b"REPAIRED").hexdigest(),
            },
        )

    def test_registration_emits_format_created(self):
        root = make_library(Path(self.tmp.name) / "adopt")
        con = sqlite3.connect(root / "metadata.db")
        con.execute("DELETE FROM data")
        con.commit()
        con.close()
        book_dir = root / "Author" / "Title (1)"
        stray = book_dir / "Title - Author.epub"  # the derived name agrees
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        from cquarry.preservation import PreservationStore

        ledger = Path(self.tmp.name) / "adopt.jsonl"
        install_format(
            stray,
            new,
            CalibreIdResolver(root),
            expected_target=hashlib.sha256(b"EPUB").hexdigest(),
            expected_source=hashlib.sha256(b"REPAIRED").hexdigest(),
            receipts=PreservationStore(str(ledger)),
        )
        receipts = self._receipts(ledger)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["action"], "format_created")
        self.assertEqual(receipts[0]["outcome"], "completed")
        self.assertEqual(
            receipts[0]["objects"][0]["digest"], hashlib.sha256(b"REPAIRED").hexdigest()
        )
        self.assertEqual(
            self._rows(root), [("EPUB", "Title - Author", len(b"REPAIRED"))]
        )

    def test_rolled_back_batches_leave_no_receipt(self):
        # Divergent name: the adopt aborts (no evidence), and the guarded
        # two-step's row write fails after the placement, so nothing
        # commits and the ledger must stay empty.
        from cquarry import write as cq_write

        root = make_library(Path(self.tmp.name) / "rollback")
        con = sqlite3.connect(root / "metadata.db")
        con.execute("DELETE FROM data")
        con.commit()
        con.close()
        book_dir = root / "Author" / "Title (1)"
        stray = book_dir / "Odd name.epub"
        (book_dir / "Title - Author.epub").rename(stray)
        stray.write_bytes(b"EPUB")
        new = root / "repaired.epub"
        new.write_bytes(b"REPAIRED")
        from cquarry.preservation import PreservationStore

        ledger = Path(self.tmp.name) / "rollback.jsonl"

        calls = []
        real_add_format = cq_write.WritableCalibreDB.add_format

        def deny_on_second(db_self, *a, **k):
            calls.append(1)
            if len(calls) >= 2:
                raise ValueError("row write refused")
            return real_add_format(db_self, *a, **k)

        with (
            mock.patch.object(cq_write.WritableCalibreDB, "add_format", deny_on_second),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            install_format(
                stray,
                new,
                CalibreIdResolver(root),
                receipts=PreservationStore(str(ledger)),
            )
        self.assertEqual(len(calls), 2)
        self.assertFalse(ledger.exists())
        con = sqlite3.connect(root / "metadata.db")
        try:
            self.assertEqual(con.execute("SELECT format FROM data").fetchall(), [])
        finally:
            con.close()

    def test_ledger_failure_warns_and_installs(self):
        from cquarry.preservation import PreservationStore

        with (
            mock.patch.object(PreservationStore, "append", side_effect=OSError("gone")),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            install_format(
                self.epub,
                self.new,
                CalibreIdResolver(self.root),
                receipts=self.store,
            )
        self.assertEqual(self.epub.read_bytes(), b"REPAIRED")
        self.assertIn("preservation receipt not recorded", err.getvalue())
        self.assertEqual(self._rows(), [("EPUB", "Title - Author", len(b"REPAIRED"))])


if __name__ == "__main__":
    unittest.main()
