"""Calibre-library-aware helpers: find books and install a repaired format.

Existing catalogue files and their format rows are replaced together through
cquarry's writer. Files outside the catalogue use atomic in-place replacement.
An optional backup is taken first by the caller.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cquarry.preservation import PreservationStore
    from cquarry.write import RecoveryReport


class FormatInstallError(OSError):
    """An install failed. The caller still owns the repaired candidate."""


class DigestMismatch(FormatInstallError):
    """A file no longer holds the bytes the run reviewed (issue #319)."""


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require_digest(path: Path, expected: str | None, role: str) -> None:
    """Raise DigestMismatch unless `path` holds exactly the `expected` bytes."""
    if expected is None:
        return
    try:
        actual = file_sha256(path)
    except FileNotFoundError as exc:
        raise DigestMismatch(f"{role} is gone: {path}") from exc
    if actual != expected:
        raise DigestMismatch(f"{role} changed since it was validated: {path}")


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


def make_backup(
    epub: Path,
    backup_dir: Path | None,
    keep: int | None = None,
    *,
    expected_digest: str | None = None,
) -> Path:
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

    `expected_digest` pins the copied bytes to the ones the run reviewed: a
    book that changed since then is never filed as the original.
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
        if expected_digest is not None and file_sha256(tmp) != expected_digest:
            raise DigestMismatch(f"the book changed since it was validated: {epub}")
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


_NAME_MAX = 255


def _atomic_temp_path(target: Path) -> Path:
    """The temp path used beside `target` by atomic_replace.

    The plain `<name>.bindery.tmp` name is kept while it fits the 255-byte
    filename limit (NAME_MAX). A book name near that limit, such as the
    244-byte name in issue #266 where the 12-byte suffix overflows to 256
    bytes, uses a short hashed `.bindery-<digest>.tmp` in the same directory
    instead. Either way the temp stays beside the target, so the final
    os.replace is a same-filesystem rename.
    """
    candidate = target.name + ".bindery.tmp"
    if len(os.fsencode(candidate)) <= _NAME_MAX:
        return target.with_name(candidate)
    digest = hashlib.sha256(os.fsencode(target.name)).hexdigest()[:16]
    return target.with_name(f".bindery-{digest}.tmp")


def atomic_replace(
    target: Path,
    new_file: Path,
    *,
    expected_target: str | None = None,
    expected_source: str | None = None,
) -> None:
    """Replace `target` with the contents of `new_file`, atomically and in place.

    `new_file` is copied into the target's directory first so the final os.replace is a
    same-filesystem rename (atomic). File mode of the original is preserved. On any
    failure the temp file is removed, so a half-written temp never lingers in the
    library. The temp name is `<name>.bindery.tmp`, shortened to a hashed
    `.bindery-<digest>.tmp` when the suffixed name would exceed the 255-byte
    filename limit (#266).

    `expected_source` pins the staged copy to the bytes the gate accepted, and
    `expected_target` pins the file being replaced to the bytes the run read.
    The target check is the last step before the rename; a mismatch raises
    DigestMismatch and leaves the target alone.
    """
    # A fresh format's destination does not exist yet; a replacement
    # inherits the original's mode.
    mode = target.stat().st_mode if target.exists() else 0o644
    tmp = _atomic_temp_path(target)
    try:
        shutil.copyfile(new_file, tmp)
        os.chmod(tmp, mode)
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        require_digest(tmp, expected_source, "the repaired candidate")
        require_digest(target, expected_target, "the book")
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    # fsync the directory too, so the rename itself survives a crash (either the old
    # or the new file is durable; never a missing or partial one). Best effort:
    # some filesystems (FUSE/sshfs shapes) reject a directory fsync, and raising
    # after a successful rename would report a write that actually happened as a
    # failure.
    try:
        dfd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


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


class _ForeignRegistration(Exception):
    """cquarry's transactional registration derived a destination name that is
    not the stray's own. The batch is aborted so the guarded two-step can
    register the file under its own name, as this branch always has."""


def _same_catalogued_file(target: Path, catalogued: Path) -> bool:
    """True when `target` and `catalogued` name the same existing file.

    Case-insensitive name equality is not identity: on a case-sensitive
    filesystem a case-variant stray passes every name check, and the row
    update then wrote the stray's size over the catalogued file's (issue #60,
    the 2026-09-08 stray-size incident's cousin through the resolver's
    case-folded index). A case-insensitive volume answers True for two
    spellings of one file, so equivalent spellings keep working. Either path
    missing answers False, so a missing catalogue file cannot license a swap.
    """
    try:
        return os.path.samefile(target, catalogued)
    except OSError:
        return False


def _verify_guess(
    book, catalogued: Path | None, target: Path, db_path: Path, book_id: int
) -> None:
    """A guessed ``(id)`` directory fragment may only drive a data-row update
    when metadata.db agrees the target IS that book's EPUB: the book row must
    exist, the file must live in the book's own directory, and (when an EPUB is
    catalogued) carry its stored name. Anything else is a stray file inside a
    book directory, and updating the row from it wrote the stray's size over
    the catalogued file's (the 2026-09-08 stray-size incident: a 999-byte file
    untouched on disk while ``data`` recorded 8123 bytes). ``catalogued`` is
    the book's catalogued EPUB path as cquarry resolves it, or None when no
    EPUB is catalogued."""
    if book is None:
        raise _UnverifiedBookId(
            f"book {book_id} does not exist in metadata.db (a stale (id) directory)"
        )
    book_dir = (Path(db_path).parent / book["path"]).resolve()
    if target.parent.resolve() != book_dir:
        raise _UnverifiedBookId(
            f"{target.name} is not in book {book_id}'s catalogued directory"
        )
    if catalogued is not None and target.name.lower() != catalogued.name.lower():
        # The name check is case-insensitive, so a case-variant stray passes
        # it; identity is proven with samefile (issue #60).
        if catalogued.exists() and _same_catalogued_file(target, catalogued):
            return  # a case-variant spelling of the catalogued file itself
        raise _UnverifiedBookId(
            f"{target.name} is not the catalogued EPUB of book {book_id} "
            f"(data.name is {catalogued.stem})"
        )


def recovery_plan(db_path: Path) -> list[dict[str, object]]:
    """The interrupted catalog-write transactions a reader can see
    (cquarry 3.6+): one JSON-ready record per unresolved journal,
    oldest first. Read-only; nothing here blocks or changes anything."""
    from cquarry.db import CalibreDB
    from cquarry.recovery import interrupted_transactions

    db = CalibreDB(str(db_path))
    try:
        return list(interrupted_transactions(db))
    finally:
        db.close()


def recover_interrupted(db_path: Path) -> list[RecoveryReport]:
    """Replay the journals cquarry classified as converged (write tier).

    Held records are never replayed: an OPF sidecar showing new bytes
    without its committed marker, or any marker-absent cover journal, is
    a person's call, and stays until acknowledge_held() names it."""
    from cquarry.write import WritableCalibreDB

    with WritableCalibreDB(str(db_path)) as wdb:
        return list(wdb.recover_interrupted())


def acknowledge_held(db_path: Path, tx_id: str) -> bool:
    """Acknowledge one held journal by its transaction id, releasing the
    books it names. False when no held record carries that id."""
    from cquarry.write import WritableCalibreDB

    with WritableCalibreDB(str(db_path)) as wdb:
        return wdb.acknowledge_held(tx_id)


def _format_recovery_plan(records: list[dict[str, object]]) -> str:
    """Compact one-line-per-journal text from interrupted_transactions
    records. Pure and stack-free, so the CLI surface is testable without
    a cquarry stack."""
    lines: list[str] = []
    for rec in records:
        tx = rec.get("tx_id", "?")
        verdict = rec.get("verdict", "?")
        reasons = rec.get("reasons") or []
        reason = f": {reasons[0]}" if reasons else ""
        lines.append(f"tx {tx} {verdict}{reason}")
    return "; ".join(lines)


def _recovery_advice(db_path: Path | None) -> str:
    """Best-effort diagnosis text for a write cquarry refused because an
    unresolved journal names the book. Empty when nothing is pending or
    the read side is unavailable: this is advice, never the error."""
    if db_path is None:
        return ""
    try:
        records = recovery_plan(db_path)
    except Exception:
        return ""
    plan = _format_recovery_plan(records)
    if not plan:
        return ""
    return (
        f"Interrupted catalog write(s): {plan}. "
        "`bindery library --recover` lists them (--apply replays the "
        "converged ones); a held record needs "
        "`bindery library --acknowledge-held TX --apply`."
    )


def _now_iso() -> str:
    """The receipt timestamp: a timezone-aware ISO instant (the
    preservation contract's completed-receipt requirement)."""
    return datetime.now(UTC).isoformat()


def _library_uuid(wdb) -> str | None:
    """The library's identity uuid from the write handle's own connection
    (the read tier's get_library_uuid lives on CalibreDB, which the write
    handle is not). None on a schema without the library_id table."""
    try:
        row = wdb.conn.execute("SELECT uuid FROM library_id LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def _append_install_receipts(
    store: PreservationStore, drafts: list[dict[str, object]]
) -> None:
    """Commit the collected install receipts into the caller's ledger.

    Evidence trouble (a contract refusal, an unwritable ledger) is a
    warning, never an install failure: the catalog write has already
    committed, and failing the install over its receipt would misreport
    a write that happened."""
    import sys

    from cquarry.preservation import make_receipt

    from . import __version__

    for draft in drafts:
        try:
            store.append(
                make_receipt(
                    tool={"name": "bindery-cli", "version": __version__},
                    **draft,
                )
            )
        except Exception as exc:
            print(
                f"WARNING: preservation receipt not recorded: {exc}",
                file=sys.stderr,
            )


def install_format(
    target: Path,
    new_file: Path,
    resolver: CalibreIdResolver | None = None,
    *,
    expected_target: str | None = None,
    expected_source: str | None = None,
    receipts: PreservationStore | None = None,
) -> None:
    """Install a repaired EPUB through cquarry's writer.

    A verified existing EPUB and its row are replaced together through
    replace_format_file, and a stray whose row was lost is registered through
    add_format_file's adopt-untracked mode, both transactional. Failed writes
    raise FormatInstallError and leave new_file with the caller. A loose file
    or unverified target is repaired in place without updating the catalogue.
    A stray whose name diverges from the name cquarry derives for its book
    falls back to the guarded add_format two-step, registering under the
    stray's own name.

    A write cquarry refuses because an unresolved recovery journal names the
    book (RecoveryPendingError, cquarry 3.6+) is a clean diagnosed refusal,
    never a traceback and never a fallback write: a pending journal holds
    deferred file operations for this book, and replacing bytes underneath
    one could desync the replay.

    `expected_target` and `expected_source` are the SHA-256 digests of the book
    the run reviewed and of the candidate the gate accepted. Every route checks
    both before it replaces anything.

    `receipts` (optional) is a cquarry.preservation PreservationStore: the
    committed installs append a receipt apiece (repair for a replaced
    catalogued EPUB, format_created for a registered stray), carrying the
    source and candidate digests, the book and library UUIDs, and bindery's
    tool identity. Receipts are evidence of commits only: a draft raised
    inside a batch that later rolls back never becomes one, and a ledger
    failure warns instead of failing the install.
    """
    receipts_pending: list[dict[str, object]] = []
    receipts_draft: list[dict[str, object]] = []

    def save_in_place() -> None:
        atomic_replace(
            target,
            new_file,
            expected_target=expected_target,
            expected_source=expected_source,
        )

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
        save_in_place()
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
        save_in_place()
        return

    from cquarry.helpers import is_safe_file_name
    from cquarry.write import RecoveryPendingError, WritableCalibreDB

    if receipts is not None:
        from cquarry.preservation import EventObject

    registering_new = False
    placed = False
    name = target.stem

    def keep_repair(error: Exception) -> None:
        """Save the repair where the file already lives, and say what happened. A
        catalogue problem must never lose it."""
        import sys

        if not placed:
            save_in_place()
        if isinstance(error, _UnverifiedBookId):
            message = (
                f"{error}; saving the repaired file in place and leaving the "
                "catalog row untouched."
            )
        else:
            message = (
                f"the repaired file for book {calibre_id} was saved in place, but "
                f"the Calibre catalog was not updated ({error})."
            )
        print(f"WARNING: {message}", file=sys.stderr)

    try:
        # Hold the catalogue write lock from the identity check through
        # installation, so the verified book path and row cannot change.
        with WritableCalibreDB(str(db_path)) as wdb, wdb.batch():
            # The one raw read left in this function: cquarry's write handle
            # exposes no public book-directory reader (catalogued_format_path
            # needs the format row), and the guess verification below needs
            # books.path whether or not an EPUB is catalogued (issue #169).
            book = wdb.conn.execute(
                "SELECT path, uuid FROM books WHERE id = ?", (int(calibre_id),)
            ).fetchone()
            # The catalogued path resolves through cquarry's write-side
            # reader inside the lock; its ValueError means no EPUB is
            # catalogued, the registering branch's shape. verify stays off:
            # a missing catalogued file is this function's own message below,
            # not a FileNotFoundError.
            try:
                catalogued = Path(
                    wdb.catalogued_format_path(int(calibre_id), "EPUB", verify=False)
                )
            except ValueError:
                catalogued = None
            if guess_only:
                _verify_guess(book, catalogued, target, db_path, int(calibre_id))
            elif book is None:
                # The resolver's id comes from the format map, so a missing
                # books row means the catalog changed under us; same handling,
                # and this access used to be an uncaught TypeError.
                raise _UnverifiedBookId(
                    f"book {calibre_id} has no row in metadata.db (stale catalog)"
                )
            if catalogued is not None:
                # The id match is name-shape evidence, not file identity — the
                # guess path's name check passes case-variant spellings too —
                # so prove the target IS the catalogued file before its row is
                # rewritten (issue #60). samefile is the identity test.
                if not _same_catalogued_file(target, catalogued):
                    if not catalogued.exists():
                        raise _UnverifiedBookId(
                            f"book {calibre_id}'s catalogued EPUB is missing"
                        )
                    raise _UnverifiedBookId(
                        f"{target.name} is a distinct file from book {calibre_id}'s "
                        f"catalogued EPUB ({catalogued.name}); the row stands"
                    )
                # The prior bytes' digest is pinned BEFORE the replace: the
                # verb swaps the file in place, so reading it afterwards
                # would digest the candidate and call it the original.
                prior_digest = expected_target or file_sha256(catalogued)
                wdb.replace_format_file(
                    int(calibre_id),
                    "EPUB",
                    new_file,
                    expected_digest=prior_digest,
                    expected_source_digest=expected_source,
                )
                if receipts is not None and book["uuid"]:
                    receipts_draft.append(
                        {
                            "action": "repair",
                            "outcome": "completed",
                            "completed": _now_iso(),
                            "record_uuid": str(book["uuid"]),
                            "library_uuid": _library_uuid(wdb),
                            "objects": [
                                EventObject(
                                    object_id=f"EPUB:{book['uuid']}:prior",
                                    digest=prior_digest,
                                    provenance="verified",
                                ),
                                EventObject(
                                    object_id=f"EPUB:{book['uuid']}:repaired",
                                    digest=expected_source,
                                    provenance="verified",
                                ),
                            ],
                        }
                    )
                elif receipts is not None:
                    import sys

                    print(
                        "WARNING: no preservation receipt recorded: book "
                        f"{calibre_id} has no uuid in metadata.db",
                        file=sys.stderr,
                    )
            else:
                registering_new = True
                # Register the format under the name the file already carries
                # (Calibre's "Title - Author" convention), not the repaired
                # temp file's throwaway stem.
                stem = name.strip()
                if (
                    stem != name
                    or not stem
                    or stem.lower().endswith(".epub")
                    or ":" in stem
                    or not is_safe_file_name(stem)
                ):
                    # Mirror the name guards cquarry's add_format applies,
                    # on the stem it actually checks: add_format strips
                    # first, then refuses the format's own extension, an
                    # unsafe single path component, or any colon spelling.
                    # A stem whose stripped form differs would register
                    # under the stripped name while the file places under
                    # the raw one, so it refuses too. Every refusal fires
                    # before the copy, so the book directory never holds a
                    # file no catalog row registers and no row names a file
                    # that does not exist; the handler below keeps the
                    # in-place failure shape (issue #182).
                    raise ValueError(
                        f"format file name {name!r} is not registrable as a "
                        "Calibre format name"
                    )
                # The transactional adopt stages the repaired file over the
                # stray inside cquarry's batch, so row and file land together
                # and a failed batch restores the stray. cquarry derives the
                # registered name itself (the book's first catalogued
                # format's name, else constructed from the title and
                # author), so the adopt only stands when that derivation
                # agrees with the stray's own name; a divergent name aborts
                # the batch and the handler below re-registers through the
                # guarded two-step, which places the file under its own name.
                # cquarry takes no destination digest for a file without a
                # row, so the stray is checked here, under the write lock.
                require_digest(target, expected_target, "the book")
                wdb.add_format_file(
                    int(calibre_id),
                    "EPUB",
                    new_file,
                    adopt_untracked=True,
                    expected_source_digest=expected_source,
                )
                registered = Path(
                    wdb.catalogued_format_path(int(calibre_id), "EPUB", verify=False)
                )
                if not _same_catalogued_file(registered, target):
                    raise _ForeignRegistration(registered.name)
                if receipts is not None and book["uuid"]:
                    receipts_draft.append(
                        {
                            "action": "format_created",
                            "outcome": "completed",
                            "completed": _now_iso(),
                            "record_uuid": str(book["uuid"]),
                            "library_uuid": _library_uuid(wdb),
                            "objects": [
                                EventObject(
                                    object_id=f"EPUB:{book['uuid']}:registered",
                                    digest=expected_source,
                                    provenance="verified",
                                ),
                            ],
                        }
                    )
                elif receipts is not None:
                    import sys

                    print(
                        "WARNING: no preservation receipt recorded: book "
                        f"{calibre_id} has no uuid in metadata.db",
                        file=sys.stderr,
                    )
    except _ForeignRegistration:
        receipts_draft.clear()
        # The aborted batch rolled the row and any staged file back; re-run
        # the two-step this branch served before the adopt mode existed, so
        # a divergent-name stray still registers under its own name.
        try:
            with WritableCalibreDB(str(db_path)) as wdb, wdb.batch():
                book = wdb.conn.execute(
                    "SELECT path, uuid FROM books WHERE id = ?", (int(calibre_id),)
                ).fetchone()
                if book is None:
                    raise _UnverifiedBookId(
                        f"book {calibre_id} has no row in metadata.db (stale catalog)"
                    )
                # The window between the aborted batch and this lock is not
                # linearizable: a concurrent writer may have registered the
                # book's EPUB there. The two-step must then refuse, or its
                # placement and add_format would stomp that registration (the
                # 2026-09-08 stray-size rule).
                try:
                    wdb.catalogued_format_path(int(calibre_id), "EPUB", verify=False)
                except ValueError:
                    pass
                else:
                    raise _UnverifiedBookId(
                        f"book {calibre_id} gained an EPUB row while the "
                        "registration was being retried"
                    )
                dest_dir = Path(db_path).parent / book["path"]
                dest_dir.mkdir(parents=True, exist_ok=True)
                destination = dest_dir / f"{name}.epub"
                require_digest(target, expected_target, "the book")
                atomic_replace(
                    destination,
                    new_file,
                    expected_target=expected_target if destination.exists() else None,
                    expected_source=expected_source,
                )
                placed = True
                wdb.add_format(int(calibre_id), "EPUB", name, new_file.stat().st_size)
                if receipts is not None and book["uuid"]:
                    receipts_draft.append(
                        {
                            "action": "format_created",
                            "outcome": "completed",
                            "completed": _now_iso(),
                            "record_uuid": str(book["uuid"]),
                            "library_uuid": _library_uuid(wdb),
                            "objects": [
                                EventObject(
                                    object_id=f"EPUB:{book['uuid']}:registered",
                                    digest=expected_source,
                                    provenance="verified",
                                ),
                            ],
                        }
                    )
                elif receipts is not None:
                    import sys

                    print(
                        "WARNING: no preservation receipt recorded: book "
                        f"{calibre_id} has no uuid in metadata.db",
                        file=sys.stderr,
                    )
        except RecoveryPendingError as e:
            # A journal naming the book appeared between the aborted adopt
            # and the guarded two-step. The candidate bytes are already
            # placed at the derived destination (placement precedes the row
            # write by design), so the refusal names that state instead of
            # keeping it silent: the row is absent, and a journal replay
            # around the placed file needs a person first.
            receipts_draft.clear()
            raise FormatInstallError(
                f"Calibre book {calibre_id}: {e} {_recovery_advice(db_path)}"
                " (the repaired file was placed at the catalog destination "
                "but not registered; resolve the journal, then re-run or "
                "remove the placed file)".rstrip()
            ) from e
        except (_UnverifiedBookId, ValueError, sqlite3.Error) as e:
            receipts_draft.clear()
            keep_repair(e)
        else:
            receipts_pending.extend(receipts_draft)
            receipts_draft.clear()
    except RecoveryPendingError as e:
        # A pending journal names this book: refuse cleanly with cquarry's
        # diagnosis and the bindery recovery surface. No fallback write: the
        # journal holds deferred file operations for this book, and saving
        # the repair underneath one could desync the replay.
        receipts_draft.clear()
        raise FormatInstallError(
            f"Calibre book {calibre_id}: {e} {_recovery_advice(db_path)}".rstrip()
        ) from e
    except _UnverifiedBookId as e:
        receipts_draft.clear()
        keep_repair(e)
    except (ValueError, sqlite3.Error, OSError) as e:
        receipts_draft.clear()
        if not registering_new:
            raise FormatInstallError(f"Calibre book {calibre_id}: {e}") from e
        if isinstance(e, OSError):
            raise
        keep_repair(e)
    else:
        receipts_pending.extend(receipts_draft)
        receipts_draft.clear()
    if receipts is not None and receipts_pending:
        _append_install_receipts(receipts, receipts_pending)
