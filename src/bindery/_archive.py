"""The lowest-level file reads: a caching EPUB ZIP reader, the unpacked size limits,
path spelling, file digests, and the parser for untrusted XML."""

from __future__ import annotations

import hashlib
import math
import posixpath
import sys
import zipfile
from collections import OrderedDict
from functools import cached_property
from pathlib import Path
from typing import Literal
from urllib.parse import unquote
from xml.etree import ElementTree as ET

TEXT_CACHE_BYTES = 24 * 1024 * 1024
_TEXT_SUFFIXES = (
    ".xhtml",
    ".html",
    ".htm",
    ".xml",
    ".opf",
    ".ncx",
    ".css",
    ".xpgt",
    ".svg",
    ".smil",
)

# What one book may unpack to. The limits stop an archive that is tiny on disk from
# filling memory or the temp disk; real books stay far below them.
MAX_TEXT_BYTES = 32 * 1024 * 1024
MAX_BINARY_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
_BINARY_SUFFIXES = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".avif", ".jxl",
    ".otf", ".ttf", ".ttc", ".woff", ".woff2", ".eot", ".dfont", ".pfb",
    ".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac",
    ".mp4", ".m4v", ".mov", ".webm", ".ogv", ".avi",
)  # fmt: skip


class ArchiveTooLarge(zipfile.BadZipFile):
    """The book unpacks to more than Bindery will read."""


def entry_limit(name: str) -> int:
    """The unpacked size allowed for one entry: an image, font, or media file gets
    the larger limit, and anything else is held to the one for text."""
    binary = name.lower().endswith(_BINARY_SUFFIXES)
    return MAX_BINARY_BYTES if binary else MAX_TEXT_BYTES


def size_text(size: int) -> str:
    return f"{math.ceil(size / (1024 * 1024)):,} MiB"


def refuse_oversized_archive(archive: zipfile.ZipFile) -> None:
    """Refuse on the sizes the archive declares, before anything is unpacked. An
    entry cannot deliver more than it declares: zipfile cuts the output there."""
    total = sum(entry.file_size for entry in archive.infolist())
    if total > MAX_ARCHIVE_BYTES:
        raise ArchiveTooLarge(
            f"the book unpacks to {size_text(total)}, over the "
            f"{size_text(MAX_ARCHIVE_BYTES)} limit"
        )


def refuse_oversized_entry(entry: zipfile.ZipInfo) -> None:
    limit = entry_limit(entry.filename)
    if entry.file_size > limit:
        raise ArchiveTooLarge(
            f"{entry.filename!r} unpacks to {size_text(entry.file_size)}, over the "
            f"{size_text(limit)} limit for one file of its kind"
        )


def norm_path(path: str) -> str:
    """The comparison spelling for archive names and percent-encoded URLs."""
    return posixpath.normpath(unquote(path))


def resolve_href(href: str, base: str = "") -> str:
    """The archive member that `href` names from the directory `base`.

    Drops the fragment, decodes percent escapes, and normalizes separators and dot
    segments. Raw markup callers unescape entities first; an XML parser already has."""
    path = unquote(href.split("#", 1)[0]).replace("\\", "/")
    return posixpath.normpath(f"{base}/{path}" if base else path)


def file_sha256_and_size(path: Path) -> tuple[str, int]:
    """The digest of a file and how many bytes it covers, without holding the
    file in memory."""
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return digest, stream.tell()


def file_sha256(path: Path) -> str:
    return file_sha256_and_size(path)[0]


def _has_dtd(blob: bytes) -> bool:
    """A DOCTYPE or ENTITY declaration in any spelling xml.etree accepts.
    The v0.43.0 scan read only the first 4 KiB as ASCII, so a declaration
    behind a long leading comment or encoded as UTF-16 slipped through into
    the parser (issue #52)."""
    views = [blob.upper()]
    for encoding in ("utf-16-le", "utf-16-be"):
        views.append(blob.decode(encoding, "ignore").upper().encode("ascii", "ignore"))
    return any(b"<!DOCTYPE" in v or b"<!ENTITY" in v for v in views)


def safe_xml_parse(blob: bytes | None) -> ET.Element | None:
    """xml.etree parse for UNTRUSTED metadata files, stdlib-hardened: a
    DOCTYPE or ENTITY declaration anywhere in the blob is refused before
    parsing, which is defusedxml's entity protection without the
    dependency. Returns None for a refused or unparseable blob; callers
    treat that exactly like a missing file."""
    if blob is None or _has_dtd(blob):
        return None
    try:
        return ET.fromstring(blob)
    except Exception:
        return None


class EpubArchive(zipfile.ZipFile):
    """Cache small source text entries without retaining media payloads, and refuse a
    book over the unpacked size limits when it is opened.

    Raw and decoded values share one LRU byte budget. Member objects, rather
    than names, distinguish duplicate entries. Name reads retain ZipFile's
    ordinary lookup semantics.
    """

    def __init__(self, path: Path, *, cache_bytes: int = TEXT_CACHE_BYTES):
        self._cache_limit = cache_bytes
        self._cache_bytes = 0
        self._cache: OrderedDict[tuple[zipfile.ZipInfo, str], bytes | str] = (
            OrderedDict()
        )
        super().__init__(path, "r")
        try:
            refuse_oversized_archive(self)
            for entry in self.infolist():
                refuse_oversized_entry(entry)
        except ArchiveTooLarge:
            self.close()
            raise

    @cached_property
    def raw_names(self) -> dict[str, str]:
        """Raw names keyed by comparison spelling, in first-seen order."""
        paths: dict[str, str] = {}
        for name in self.namelist():
            paths.setdefault(norm_path(name), name)
        return paths

    def _entry(self, member: str | zipfile.ZipInfo) -> zipfile.ZipInfo:
        return self.getinfo(member) if isinstance(member, str) else member

    def _remember(self, key: tuple[zipfile.ZipInfo, str], value: bytes | str) -> None:
        size = sys.getsizeof(value)
        if size > self._cache_limit:
            return
        while self._cache_bytes + size > self._cache_limit:
            _, removed = self._cache.popitem(last=False)
            self._cache_bytes -= sys.getsizeof(removed)
        self._cache[key] = value
        self._cache_bytes += size

    def _read_entry(self, entry: zipfile.ZipInfo, pwd: bytes | None = None) -> bytes:
        # An unbounded read inflates the whole stream before it is cut at the declared
        # size, so an entry that understates its size would still fill memory.
        with self.open(entry, "r", pwd) as stream:
            return stream.read(entry.file_size + 1)

    def read(self, name: str | zipfile.ZipInfo, pwd: bytes | None = None) -> bytes:
        entry = self._entry(name)
        if not self._cache_limit or pwd is not None:
            return self._read_entry(entry, pwd)
        key = (entry, "bytes")
        cached = self._cache.get(key)
        if isinstance(cached, bytes):
            self._cache.move_to_end(key)
            return cached
        data = self._read_entry(entry)
        if entry.filename.lower().endswith(_TEXT_SUFFIXES):
            self._remember(key, data)
        return data

    def read_text(
        self,
        member: str | zipfile.ZipInfo,
        *,
        errors: Literal["strict", "replace"] = "strict",
        data: bytes | None = None,
    ) -> str:
        if not self._cache_limit:
            return (self.read(member) if data is None else data).decode("utf-8", errors)
        entry = self._entry(member)
        if data is not None and data is not self._cache.get((entry, "bytes")):
            # The caller edited the bytes: the cache speaks for the source only.
            return data.decode("utf-8", errors)
        strict_key = (entry, "strict")
        cached = self._cache.get(strict_key)
        if isinstance(cached, str):
            self._cache.move_to_end(strict_key)
            return cached
        key = (entry, errors)
        if key != strict_key:
            cached = self._cache.get(key)
            if isinstance(cached, str):
                self._cache.move_to_end(key)
                return cached
        if data is None:
            data = self.read(entry)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            if errors == "strict":
                raise
            text = data.decode("utf-8", errors)
        else:
            key = strict_key
        if entry.filename.lower().endswith(_TEXT_SUFFIXES):
            self._remember(key, text)
        return text

    def close(self) -> None:
        super().close()
        self._cache.clear()
        self._cache_bytes = 0


def read_archive_text(
    archive: zipfile.ZipFile,
    member: str | zipfile.ZipInfo,
    *,
    errors: Literal["strict", "replace"] = "strict",
) -> str:
    """Let pure census helpers work with both cached and ordinary ZIP readers."""
    if isinstance(archive, EpubArchive):
        return archive.read_text(member, errors=errors)
    return archive.read(member).decode("utf-8", errors)
