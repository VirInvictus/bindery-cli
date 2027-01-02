"""`bindery recover` (#318): what can still be read from a damaged EPUB file,
and a new EPUB made of only that.

A file inside the book counts as recovered only if its bytes match a checksum
that the archive itself recorded. Anything else is listed with a reason and
left out: no text is guessed, and two different files with one name are both
left out. The damaged book is only read.

Two small files have fixed contents and are written again if they are lost: the
`mimetype` file, and `container.xml` when exactly one package document is left
for it to name.
"""

from __future__ import annotations

import hashlib
import mmap
import os
import stat
import struct
import tempfile
import zipfile
import zlib
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

from ._archive import MAX_ARCHIVE_BYTES, ArchiveTooLarge, entry_limit, size_text
from ._audit_book import load_book
from ._graph import manifest_items
from ._protection import ENCRYPTION, SIGNATURES, ProtectedBook, require_repairable

STATUSES = {
    "undamaged": "every file in the archive can be read; nothing was written",
    "recovered": "the archive was damaged, and nothing that it names is missing",
    "partial": "some of the book is missing",
    "unrecoverable": "no book can be made, because its package document or all "
    "of its text is lost",
}
MEMBER_STATUSES = {
    "recovered": "matches its recorded checksum",
    "rebuilt": "was lost, and has fixed contents that were written again",
    "unreadable": "was found, but its contents are damaged",
    "lost": "is listed in the archive, but was not found",
    "ambiguous": "exists in different versions, so none was chosen",
    "unlisted": "was found, but the archive's own list does not have it",
    "unsafe": "has a name or type that must not be written",
}
MIMETYPE, CONTAINER = "mimetype", "META-INF/container.xml"
_RIGHTS = "META-INF/rights.xml"
_LOCAL, _CENTRAL, _DESCRIPTOR = b"PK\x03\x04", b"PK\x01\x02", b"PK\x07\x08"
_EPOCH = (1980, 1, 1, 0, 0, 0)
_CHUNK = 1 << 16
_MAX_ENTRIES = 65535


class RecoverRefused(Exception):
    """Nothing can be written; the message is the whole explanation."""


@dataclass
class Claim:
    """What the archive's own list says about one file."""

    name: str
    offset: int | None
    crc: int
    size: int
    packed: int
    method: int
    is_link: bool = False
    encrypted: bool = False


@dataclass
class Member:
    """One file found in the archive."""

    name: str
    offset: int
    end: int
    start: int = 0
    method: int = 0
    packed: int = 0
    size: int = 0
    sha256: str = ""
    problem: str = ""
    date: tuple[int, int, int, int, int, int] = _EPOCH


class _Budget:
    """Work allowed for one book, so that a hostile file cannot run forever."""

    def __init__(self, limit: int) -> None:
        self.left = limit

    def spend(self, amount: int) -> None:
        self.left -= amount
        if self.left < 0:
            raise ArchiveTooLarge(
                f"the book unpacks to more than {size_text(MAX_ARCHIVE_BYTES)}"
            )


def _name(raw: bytes) -> str:
    """Names are UTF-8 in practice, also where the archive does not say so."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp437")


def _directory(path: Path) -> list[Claim] | None:
    """The archive's own list of files, or None when it cannot be read."""
    try:
        with zipfile.ZipFile(path) as archive:
            return [
                Claim(
                    entry.orig_filename
                    if entry.flag_bits & 0x800
                    else _name(entry.orig_filename.encode("cp437")),
                    entry.header_offset,
                    entry.CRC,
                    entry.file_size,
                    entry.compress_size,
                    entry.compress_type,
                    stat.S_ISLNK(entry.external_attr >> 16),
                    bool(entry.flag_bits & 1),
                )
                for entry in archive.infolist()
            ]
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError, struct.error):
        return None
    except (NotImplementedError, UnicodeError):
        return None


def _leftover_claims(view: mmap.mmap, start: int) -> list[Claim]:
    """Rows of a broken list, from `start`. They say what is lost."""
    claims = []
    at = view.find(_CENTRAL, start)
    while at != -1 and at + 46 <= len(view) and len(claims) < _MAX_ENTRIES:
        fields = struct.unpack_from("<4s6H3I5H2I", view, at)
        method, crc, packed, size, n, x, c = fields[4], *fields[7:13]
        name = view[at + 46 : at + 46 + n]
        if n and len(name) == n:
            link = stat.S_ISLNK(fields[15] >> 16)
            claims.append(Claim(_name(name), None, crc, size, packed, method, link))
        at = view.find(_CENTRAL, at + 46 + n + x + c if n else at + 4)
    return claims


def _unpack(
    view: mmap.mmap,
    member: Member,
    budget: _Budget,
    sink: Callable[[bytes], object] | None = None,
) -> tuple[int, str]:
    """Read one file's contents. Sets its size, digest, and end, and returns
    its checksum with what went wrong."""
    limit = entry_limit(member.name)
    digest, crc, size, problem = hashlib.sha256(), 0, 0, ""
    inflater = (
        zlib.decompressobj(-15) if member.method == zipfile.ZIP_DEFLATED else None
    )
    at = member.start
    stop = len(view) if inflater else min(len(view), at + member.packed)
    while True:
        if inflater is None:
            data = view[at : min(stop, at + _CHUNK)]
            at += len(data)
            done = not data
        else:
            packed = inflater.unconsumed_tail
            if not packed:
                packed = view[at : at + _CHUNK]
                at += len(packed)
            budget.spend(len(packed))
            try:
                data = inflater.decompress(packed, 1 << 20)
            except zlib.error:
                problem = "its contents are damaged"
                break
            done = inflater.eof
            if not done and not packed and not data:
                problem = "it is cut short"
                break
        size += len(data)
        budget.spend(len(data))
        if size > limit:
            problem = f"it unpacks to more than {size_text(limit)}"
            break
        crc = zlib.crc32(data, crc)
        digest.update(data)
        if sink is not None and data:
            sink(data)
        if done:
            break
    if inflater is not None:
        at -= len(inflater.unused_data)
    elif at - member.start < member.packed:
        problem = problem or "it is cut short"
    member.size, member.sha256, member.end = size, digest.hexdigest(), at
    return crc, problem


def _stored_length(view: mmap.mmap, start: int) -> int | None:
    """Where an unpacked file ends if its length was written after it."""
    at = view.find(_DESCRIPTOR, start)
    while at != -1 and at + 16 <= len(view):
        if struct.unpack_from("<I", view, at + 8)[0] == at - start:
            return at - start
        at = view.find(_DESCRIPTOR, at + 4)
    return None


def _read_member(
    view: mmap.mmap, offset: int, budget: _Budget, claim: Claim | None = None
) -> Member | None:
    """The file whose header is at `offset`, with `problem` set unless a recorded
    checksum proves it. None when no header can be there."""
    if offset < 0 or offset + 30 > len(view):
        return None
    signature, _, flags, method, time, date, crc, packed, size, n, x = (
        struct.unpack_from("<4sHHHHHIIIHH", view, offset)
    )
    start = offset + 30 + n + x
    raw = view[offset + 30 : offset + 30 + n]
    if claim is None and (signature != _LOCAL or not n or len(raw) != n):
        return None
    name = claim.name if claim else _name(raw)
    member = Member(name, offset, offset + 4, start, method, packed)
    member.date = (
        (date >> 9) + 1980,
        (date >> 5) & 15,
        date & 31,
        time >> 11,
        (time >> 5) & 63,
        (time & 31) * 2,
    )
    if flags & 1 and claim is None:
        member.problem = "it is encrypted, or its header is damaged"
        return member
    if name.endswith("/"):
        member.end = start
        return member
    later = bool(flags & 8)
    proofs = [] if later else [(crc, size)]
    if claim:
        member.method, member.packed = claim.method, claim.packed
        proofs.append((claim.crc, claim.size))
    elif later and method == zipfile.ZIP_STORED:
        length = _stored_length(view, start)
        if length is None:
            member.problem = "it is cut short"
            return member
        member.packed = length
    if member.method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        member.problem = "its compression is not one that EPUB allows"
        return member
    found, problem = _unpack(view, member, budget)
    if later and not problem:
        at = member.end + (4 if view[member.end : member.end + 4] == _DESCRIPTOR else 0)
        if at + 12 <= len(view):
            crc, _, size = struct.unpack_from("<III", view, at)
            proofs.append((crc, size))
            if (found, member.size) == (crc, size):
                member.end = at + 12
    if not problem and (found, member.size) not in proofs:
        problem = "it does not match its checksum"
    if not (problem or claim or member.size):
        # An empty file and a header that was never filled in look the same,
        # unless the next record follows at once.
        after = view[member.end : member.end + 2]
        if after and after != b"PK":
            problem = "its header is not filled in"
    if claim and signature == _LOCAL and _name(raw) != claim.name:
        problem = problem or "its two recorded names differ"
    member.problem = problem
    if problem:
        member.end = offset + 4
    return member


def _scan(view: mmap.mmap, budget: _Budget) -> list[Member]:
    """Every file with a header, in file order. The contents of a proven file
    are skipped, so a book stored inside a book is not taken apart."""
    members: list[Member] = []
    at = view.find(_LOCAL)
    while at != -1:
        member = _read_member(view, at, budget)
        if member is not None:
            members.append(member)
            if len(members) > _MAX_ENTRIES:
                raise RecoverRefused("the archive has too many entries")
        at = view.find(_LOCAL, member.end if member else at + 4)
    return members


def _unsafe(name: str) -> bool:
    parts = name.split("/")
    return (
        name.startswith("/")
        or "\\" in name
        or ":" in parts[0]
        or ".." in parts
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
    )


def _survey(view: mmap.mmap, path: Path) -> tuple[bool, list[dict], dict[str, Member]]:
    """Whether the archive's list was readable, a row for each file, and the
    files that are proven and safe, by name."""
    budget = _Budget(4 * MAX_ARCHIVE_BYTES)
    listed = _directory(path)
    tried: list[Member] = []
    scanned: list[Member] | None = None
    first = min((claim.offset or 0 for claim in listed or []), default=0)
    if first and view.find(_LOCAL, 0, first) != -1:
        scanned = _scan(view, budget)
        if any(not m.problem and m.offset < first < m.end for m in scanned):
            listed = None  # the list of an archive inside this one
    if listed is not None:
        for claim in listed:
            if claim.encrypted:
                raise ProtectedBook(f"{claim.name} is encrypted")
            member = _read_member(view, claim.offset or 0, budget, claim)
            if member is not None:
                tried.append(member)
        if len(tried) == len(listed) and not any(m.problem for m in tried):
            return True, [], {}
    if scanned is None:
        scanned = _scan(view, budget)
    if listed is None:
        proven_end = max((m.end for m in scanned if not m.problem), default=0)
        claims = _leftover_claims(view, proven_end)
    else:
        claims = listed
    versions: dict[str, dict[str, Member]] = {}
    failed: dict[str, Member] = {}
    for member in [*tried, *scanned]:
        if member.name.endswith("/"):
            continue
        if member.problem:
            failed.setdefault(member.name, member)
        else:
            versions.setdefault(member.name, {}).setdefault(member.sha256, member)
    links = {claim.name for claim in claims if claim.is_link}
    known = {claim.name for claim in claims if not claim.name.endswith("/")}
    rows: list[dict] = []
    good: dict[str, Member] = {}
    for name in dict.fromkeys([*versions, *failed, *known]):
        found = list(versions.get(name, {}).values())
        row: dict[str, Any] = {"name": name, "status": "recovered", "reason": ""}
        if name in links or _unsafe(name):
            row["status"] = "unsafe"
        elif listed is not None and name not in known:
            row["status"] = "unlisted"
        elif len(found) > 1:
            row["status"] = "ambiguous"
        elif found:
            good[name] = found[0]
            row |= {"size": found[0].size, "sha256": found[0].sha256}
        elif name in failed:
            row |= {"status": "unreadable", "reason": failed[name].problem}
            row["readable_bytes"] = failed[name].size
        else:
            row["status"] = "lost"
        row["reason"] = row["reason"] or MEMBER_STATUSES[row["status"]]
        rows.append(row)
    return listed is not None, rows, good


def _write(
    view: mmap.mmap, good: dict[str, Member], rebuilt: dict[str, bytes], target: Path
) -> None:
    """Write the proven files, and read every one of them back."""
    budget = _Budget(2 * MAX_ARCHIVE_BYTES)
    order = sorted(good, key=lambda name: (name != MIMETYPE, good[name].offset))
    with target.open("xb") as raw, zipfile.ZipFile(raw, "w") as archive:
        if MIMETYPE in rebuilt:
            archive.writestr(zipfile.ZipInfo(MIMETYPE, _EPOCH), rebuilt[MIMETYPE])
        for name in order:
            member = good[name]
            info = zipfile.ZipInfo(name, member.date)
            stored = name == MIMETYPE or member.method == zipfile.ZIP_STORED
            info.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
            info.file_size = member.size
            with archive.open(info, "w") as stream:
                _unpack(view, member, budget, stream.write)
        if CONTAINER in rebuilt:
            archive.writestr(zipfile.ZipInfo(CONTAINER, _EPOCH), rebuilt[CONTAINER])
    with zipfile.ZipFile(target) as archive:
        for name, member in good.items():
            with archive.open(name) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != member.sha256:
                    raise OSError(f"{name} was not written correctly")


def _container(package: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        f"  <rootfiles>\n    <rootfile full-path={quoteattr(package)} "
        'media-type="application/oebps-package+xml"/>\n  </rootfiles>\n</container>\n'
    ).encode()


def recover_book(source: Path, output: Path | None = None) -> dict[str, Any]:
    """The record of what can be recovered. Writes `output` if it is given and
    the archive is damaged, and never replaces a file."""
    if source.stat().st_size == 0:
        raise RecoverRefused("the file is empty")
    with (
        source.open("rb") as raw,
        closing(mmap.mmap(raw.fileno(), 0, access=mmap.ACCESS_READ)) as view,
    ):
        listed, rows, good = _survey(view, source)
        result: dict[str, Any] = {
            "status": "undamaged",
            "list_readable": listed,
            "files": rows,
            "missing": [],
            "reading_order": None,
            "written": False,
        }
        if listed and not rows:
            return result
        if not good:
            raise RecoverRefused("no file inside it can be read")
        for row in rows:
            folded = row["name"].casefold()
            if row["status"] != "recovered" and folded in {
                name.casefold() for name in (ENCRYPTION, SIGNATURES, _RIGHTS)
            }:
                raise ProtectedBook(
                    f"{row['name']} is lost, so what it protects is unknown"
                )
        rebuilt: dict[str, bytes] = {}
        if MIMETYPE not in good:
            rebuilt[MIMETYPE] = b"application/epub+zip"
        packages = [name for name in good if name.lower().endswith(".opf")]
        if CONTAINER not in good and len(packages) == 1:
            rebuilt[CONTAINER] = _container(packages[0])
        for name in rebuilt:
            rows[:] = [row for row in rows if row["name"] != name]
            reason = MEMBER_STATUSES["rebuilt"]
            rows.append({"name": name, "status": "rebuilt", "reason": reason})
        with tempfile.TemporaryDirectory(
            prefix=".bindery-recover-", dir=output.parent if output else None
        ) as folder:
            candidate = Path(folder) / "recovered.epub"
            _write(view, good, rebuilt, candidate)
            _describe(candidate, result)
            if output is not None and result["status"] != "unrecoverable":
                # A link never replaces a file that appeared in the meantime.
                try:
                    os.link(candidate, output)
                except FileExistsError:
                    raise RecoverRefused(f"{output} now exists") from None
                except OSError:  # no hard links here
                    with output.open("xb") as target:
                        try:
                            target.write(candidate.read_bytes())
                        except OSError:
                            output.unlink()
                            raise
                result["written"] = True
    return result


def _describe(candidate: Path, result: dict[str, Any]) -> None:
    """What the recovered book still names but does not have."""
    book = load_book(candidate)
    if book.opf is None or not book.opf_path:
        result["status"] = "unrecoverable"
        return
    items = manifest_items(book.opf, book.opf_path)
    with zipfile.ZipFile(candidate) as archive:
        try:
            require_repairable(archive, {i.path: i.media_type.lower() for i in items})
        except RuntimeError as e:
            raise ProtectedBook(str(e)) from e
        names = set(archive.namelist())
    reading = {item.path for item in items if item.id in _spine_ids(book.opf)}
    wanted = dict.fromkeys(i.path for i in items if "://" not in i.href)
    gone = [path for path in wanted if path not in names]
    listed = {row["name"] for row in result["files"] if _is_loss(row)}
    for path in [*gone, *sorted(listed - set(gone))]:
        result["missing"].append({"path": path, "in_reading_order": path in reading})
    result["reading_order"] = {
        "documents": len(reading),
        "recovered": len(reading & names),
    }
    result["status"] = "partial" if result["missing"] else "recovered"
    if not reading & names:
        result["status"] = "unrecoverable"


def _is_loss(row: dict[str, Any]) -> bool:
    return row["status"] in ("unreadable", "lost", "ambiguous", "unsafe")


def _spine_ids(opf: Any) -> set[str]:
    return {
        element.get("idref") or ""
        for element in opf.iter()
        if isinstance(element.tag, str) and element.tag.rpartition("}")[2] == "itemref"
    }
