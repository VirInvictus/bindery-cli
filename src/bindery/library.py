"""Calibre-library-aware helpers: find books and install a repaired format.

File placement is atomic and surgical: the repaired EPUB is written to a temporary
file in the target's directory, fsynced, then os.replace()d over the original so the
path and filename Calibre expects never change and no half-written file is ever
visible. With a resolved book id the ``data`` row follows through cquarry's write
module (OPF-resync queue included); without one, only the .epub is touched and
metadata.opf, cover.jpg, and metadata.db are left alone for Calibre's Quality Check
sync to reconcile. An optional backup is taken first.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
from pathlib import Path


def iter_epubs(root: Path):
    """Yield every .epub under a Calibre library tree, sorted. Case-insensitive on the
    suffix: Calibre emits lowercase, but a hand-added Book.EPUB should not be invisible.
    Books inside .caltrash are deletions pending Calibre's own cleanup, never repair
    candidates: the 2026-10-24 whole-library census found two of them walking the tree,
    and an --apply could in principle have written into the trash."""
    yield from sorted(
        p
        for p in root.rglob("*.epub", case_sensitive=False)
        if p.is_file() and ".caltrash" not in p.parts
    )


def backup_path(epub: Path, backup_dir: Path | None) -> Path:
    """Where the backup of `epub` should go."""
    if backup_dir is None:
        return epub.with_suffix(epub.suffix + ".bak")
    # One mirroring level under backup_dir, keyed by the source file's
    # identity: the resolved book directory keeps the layout readable, the
    # resolved path digest separates distinct sources that share it. The old
    # key (the book directory name alone) gave two same-named books in
    # different subtrees one rotation, so re-backing either up could delete
    # the other's only original (issue #59); a backup directory reused
    # between input roots is equally safe now. Everything derives from
    # resolve(), so a symlinked library root and its real path share one
    # rotation instead of splitting it.
    resolved = epub.resolve()
    digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:12]
    return backup_dir / f"{resolved.parent.name}--{digest}" / resolved.name


def make_backup(epub: Path, backup_dir: Path | None, keep: int | None = None) -> Path:
    """Back `epub` up, never overwriting an earlier backup.

    The slots are per source file (backup_path's digest key), so rotation
    can never mix two books' bytes: the first backup of a book is the only
    copy of the author original, so a second --apply must not clobber it
    (the 2026-09-08 finding: a second --apply destroyed the only copy; and
    issue #59's same-named books in different subtrees, where the shared
    rotation let one book's re-backup delete the other's original). Later
    backups rotate: book.epub.bak, book.epub.bak2, book.epub.bak3, ...

    `keep` (--backup-keep, opt-in) bounds the rotation: the original `.bak`
    plus keep-1 rotation slots, and a book holding more than that from
    earlier unlimited runs trims down to the cap (issue #56). The original
    `.bak` is never removed by the cap: it is the only copy of the author
    original. The new bytes are copied to a scratch name before any rotation
    move, so a failed copy (disk full, interrupt) leaves every existing
    backup in place (issue #56's delete-before-copy defect).
    """
    dst = backup_path(epub, backup_dir)
    dst.parent.mkdir(parents=True, exist_ok=True)
    # The slot scan: slot 1 is `dst` itself (the author original), the
    # rotation slots are dst2..dstN, contiguous by construction.
    highest = 1 if dst.exists() else 0
    while dst.with_name(dst.name + str(highest + 1)).exists():
        highest += 1
    cap = keep - 1 if keep is not None and keep >= 2 else None
    excess = max(0, highest - cap) if cap is not None else 0
    if highest == 0:
        final = dst
    elif excess:
        final = dst.with_name(dst.name + str(highest - excess + 1))
    else:
        final = dst.with_name(dst.name + str(highest + 1))
    # Copy first (issue #56): nothing existing moves until the new bytes are
    # on disk; a disk-full or interrupt mid-copy must never leave a truncated
    # file sitting at a backup name, and a leftover .part is invisible to the
    # rotation scan. The shift consumes each source as it writes the slot
    # below it, so a completed shift leaves no duplicates behind.
    tmp = dst.with_name(dst.name + ".part")
    try:
        shutil.copy2(epub, tmp)
        for i in range(2 + excess, highest + 1):
            os.replace(
                dst.with_name(dst.name + str(i)),
                dst.with_name(dst.name + str(i - excess)),
            )
        os.replace(tmp, final)
        # Doomed slots the shift's destinations never reached (a big trim can
        # leave more doomed slots than there are survivors to overwrite them)
        # are deleted last, after the new bytes are already in place.
        for i in range(highest - excess + 2, 2 + excess):
            dst.with_name(dst.name + str(i)).unlink(missing_ok=True)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return final


def atomic_replace(target: Path, new_file: Path) -> None:
    """Replace `target` with the contents of `new_file`, atomically and in place.

    `new_file` is copied into the target's directory first so the final os.replace is a
    same-filesystem rename (atomic). File mode of the original is preserved. On any
    failure the temp file is removed, so a half-written .bindery.tmp never lingers in
    the library.
    """
    # A fresh format's destination does not exist yet; a replacement
    # inherits the original's mode.
    mode = target.stat().st_mode if target.exists() else 0o644
    tmp = target.with_name(target.name + ".bindery.tmp")
    try:
        shutil.copyfile(new_file, tmp)
        os.chmod(tmp, mode)
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    # fsync the directory too, so the rename itself survives a crash (either the old
    # or the new file is durable; never a missing or partial one).
    dfd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


class CalibreIdResolver:
    """Resolve Calibre book ids from ``metadata.db`` via cquarry — no guessing.

    Builds a lazy, one-shot map of EPUB path -> book id using cquarry's own
    layout logic (:meth:`CalibreDB.get_format_path`), so the path truth lives
    in exactly one place and a hand-renamed ``Author/Title (id)/`` directory
    can never cause the wrong book to be replaced. Returns ``None`` (caller
    falls back to the directory-name heuristic) when metadata.db is missing,
    unreadable, or the file is not a catalogued EPUB.
    """

    def __init__(self, library_root: Path) -> None:
        self._root = Path(library_root)
        self._paths: dict[str, int] | None = None

    def _load(self) -> None:
        if self._paths is not None:
            return
        self._paths = {}
        db_path = self._root / "metadata.db"
        if not db_path.is_file():
            return
        try:
            from cquarry.db import CalibreDB

            db = CalibreDB(str(db_path))
        except Exception:
            return
        try:
            # cquarry 1.8's format_path_index() is this map, built canonically
            # in one data⋈books query (the per-book get_format_path loop this
            # used to run is the same construction, N queries over). Keys are
            # re-normalized the resolver's historical way — resolve() for
            # symlinked library dirs, .lower() for case-insensitive matching.
            index = db.format_path_index()
            for path, bid in index.items():
                if not path.upper().endswith(".EPUB"):
                    continue  # the resolver maps EPUBs only
                self._paths[str(Path(path).resolve()).lower()] = bid
        finally:
            db.close()

    def id_for(self, epub: Path) -> int | None:
        """The catalogued book id for `epub`, or None if not in metadata.db."""
        self._load()
        return self._paths.get(str(Path(epub).resolve()).lower())

    @property
    def db_path(self) -> Path:
        """The metadata.db this resolver reads its id map from."""
        return self._root / "metadata.db"


def guess_calibre_id(epub: Path) -> str | None:
    """Legacy fallback: pull the id out of the ``(123)`` directory fragment.

    Only used when cquarry cannot resolve the id (no metadata.db, or the file
    is not catalogued) — the heuristic breaks on renamed directories, which is
    exactly why the resolver above is preferred.
    """
    match = re.search(r"\((\d+)\)/[^/]+\.epub$", str(epub.absolute()))
    return match.group(1) if match else None


class _UnverifiedBookId(Exception):
    """A book id whose link to the target file could not be verified against
    metadata.db: the data row must never be updated from this file."""


def _same_catalogued_file(target: Path, catalogued: Path) -> bool:
    """True when `target` and `catalogued` name the same existing file.

    Case-insensitive name equality is not identity: on a case-sensitive
    filesystem a case-variant stray passes every name check, and the row
    update then wrote the stray's size over the catalogued file's (issue #60,
    the 2026-09-08 stray-size incident's cousin through the resolver's
    case-folded index). A case-insensitive volume answers True for two
    spellings of one file, so equivalent spellings keep working. Either path
    missing answers False; the call sites decide whether that refuses or
    proceeds (a missing catalogued file keeps the historical behavior).
    """
    try:
        return os.path.samefile(target, catalogued)
    except OSError:
        return False


def _verify_guess(book, row, target: Path, db_path: Path, book_id: int) -> None:
    """A guessed ``(id)`` directory fragment may only drive a data-row update
    when metadata.db agrees the target IS that book's EPUB: the book row must
    exist, the file must live in the book's own directory, and (when an EPUB is
    catalogued) carry its stored name. Anything else is a stray file inside a
    book directory, and updating the row from it wrote the stray's size over
    the catalogued file's (the 2026-09-08 stray-size incident: a 999-byte file
    untouched on disk while ``data`` recorded 8123 bytes)."""
    if book is None:
        raise _UnverifiedBookId(
            f"book {book_id} does not exist in metadata.db (a stale (id) directory)"
        )
    book_dir = (Path(db_path).parent / book["path"]).resolve()
    if target.parent.resolve() != book_dir:
        raise _UnverifiedBookId(
            f"{target.name} is not in book {book_id}'s catalogued directory"
        )
    if row is not None and target.name.lower() != (row["name"] + ".epub").lower():
        # The name check is case-insensitive, so a case-variant stray passes
        # it; identity is proven with samefile (issue #60).
        catalogued = Path(db_path).parent / book["path"] / (row["name"] + ".epub")
        if catalogued.exists() and _same_catalogued_file(target, catalogued):
            return  # a case-variant spelling of the catalogued file itself
        raise _UnverifiedBookId(
            f"{target.name} is not the catalogued EPUB of book {book_id} "
            f"(data.name is {row['name']})"
        )


def install_format(
    target: Path, new_file: Path, resolver: CalibreIdResolver | None = None
) -> None:
    """Install a repaired EPUB as a book's format through cquarry's write module.

    The book id comes from cquarry's metadata.db view when a resolver is given
    (accurate even for hand-renamed directories); the legacy ``(id)``
    directory-name guess is the fallback, and without any id the repaired
    file is saved atomically in place instead.

    With a book id, the repaired file is placed in the book's directory —
    an atomic replace over the catalogued file when one exists (same path,
    same ``data.name``; Calibre's layout never changes) — and the ``data``
    row follows through ``WritableCalibreDB``: ``set_format`` (cquarry
    1.17's sanctioned remove+add in one transaction) when the format
    exists, a fresh ``add_format`` otherwise. The
    row's size stays truthful and the book lands in ``metadata_dirtied``, so
    Calibre regenerates its sidecar .opf. Files are the caller's
    responsibility in cquarry; they are placed here, atomically, before the
    row is written, and a failed row update degrades to the in-place save
    with a warning rather than losing the repair.

    A guessed id is only trusted when metadata.db corroborates it (the book
    exists, the file sits in that book's directory carrying its stored name);
    otherwise the repair is saved in place and the row is left untouched.

    This used to shell out to ``calibredb add_format``; the native path drops
    the external CLI dependency and the flag-shape crash class with it (the
    2026-08-31 ``--replace`` incident).
    """
    calibre_id: str | None = None
    guess_only = False
    if resolver is not None:
        bid = resolver.id_for(target)
        if bid is not None:
            calibre_id = str(bid)
    if calibre_id is None:
        calibre_id = guess_calibre_id(target)
        guess_only = calibre_id is not None
    if calibre_id is None:
        import sys

        print(
            f"WARNING: Could not resolve the Calibre id for {target.name} "
            "(not in metadata.db, no (id) directory). Saving in place instead.",
            file=sys.stderr,
        )
        atomic_replace(target, new_file)
        return

    if resolver is not None:
        db_path = resolver.db_path
    else:
        # The legacy guess comes from a path inside a library tree whose root
        # only calibredb knew (its default library / CALIBRE_DBPATH). Mirror
        # that contract; with neither, do not guess where to write.
        env = os.environ.get("CALIBRE_DBPATH")
        db_path = Path(env) / "metadata.db" if env else None
    if db_path is None or not db_path.is_file():
        import sys

        print(
            f"WARNING: No metadata.db found for book {calibre_id} (no resolver "
            "library, CALIBRE_DBPATH unset or missing). Saving in place instead.",
            file=sys.stderr,
        )
        atomic_replace(target, new_file)
        return

    from cquarry.write import WritableCalibreDB

    placed = False
    try:
        with WritableCalibreDB(str(db_path)) as wdb:
            book = wdb.conn.execute(
                "SELECT path FROM books WHERE id = ?", (int(calibre_id),)
            ).fetchone()
            row = wdb.conn.execute(
                "SELECT name FROM data WHERE book = ? AND upper(format) = 'EPUB'",
                (int(calibre_id),),
            ).fetchone()
            if guess_only:
                _verify_guess(book, row, target, db_path, int(calibre_id))
            elif book is None:
                # The resolver's id comes from the format map, so a missing
                # books row means the catalog changed under us; same handling,
                # and this access used to be an uncaught TypeError.
                raise _UnverifiedBookId(
                    f"book {calibre_id} has no row in metadata.db (stale catalog)"
                )
            if row is not None:
                # The resolver's index keys are lowercased, so the id match is
                # name-shape evidence, not file identity: prove the target IS
                # the catalogued file before its row is rewritten (issue #60).
                catalogued = (
                    Path(db_path).parent / book["path"] / (row["name"] + ".epub")
                )
                if catalogued.exists() and not _same_catalogued_file(
                    target, catalogued
                ):
                    raise _UnverifiedBookId(
                        f"{target.name} is a distinct file from book {calibre_id}'s "
                        f"catalogued EPUB ({catalogued.name}); the row stands"
                    )
                # Identity proven: place through the catalogued path itself. A
                # target spelled through a file symlink would otherwise have
                # the symlink replaced by a regular file, leaving the
                # catalogued name holding the old bytes under a truthful-size
                # row; through its own name the bytes land where the row
                # points. A missing catalogued file (broken library) keeps
                # the historical placement through the target.
                atomic_replace(catalogued if catalogued.exists() else target, new_file)
                placed = True
                # cquarry 1.17's set_format is the sanctioned remove+add;
                # the explicit two-call batch this used to compose is
                # retired with it.
                wdb.set_format(
                    int(calibre_id), "EPUB", row["name"], new_file.stat().st_size
                )
            else:
                dest_dir = Path(db_path).parent / book["path"]
                # Register the format under the name the file already carries
                # (Calibre's "Title - Author" convention), not the repaired
                # temp file's throwaway stem.
                name = target.stem
                dest_dir.mkdir(parents=True, exist_ok=True)
                atomic_replace(dest_dir / f"{name}.epub", new_file)
                placed = True
                with wdb.batch():
                    wdb.add_format(
                        int(calibre_id), "EPUB", name, new_file.stat().st_size
                    )
    except _UnverifiedBookId as e:
        import sys

        if not placed:
            # The repair is never lost to a catalog mismatch: save it in place
            # (the path the file already lives at) and say what happened.
            atomic_replace(target, new_file)
            placed = True
        print(
            f"WARNING: {e}; saving the repaired file in place and leaving the "
            "catalog row untouched.",
            file=sys.stderr,
        )
    except (ValueError, sqlite3.Error) as e:
        import sys

        if not placed:
            # The repair must never be lost to a database problem: save it in
            # place (same path the library already knows) and say what happened.
            atomic_replace(target, new_file)
            placed = True
        print(
            f"WARNING: the repaired file for book {calibre_id} was saved, but the "
            f"database row could not be updated ({e}); Calibre may show a stale "
            "size until its next metadata refresh.",
            file=sys.stderr,
        )
