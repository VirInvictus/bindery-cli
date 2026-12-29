"""A source EPUB ZIP reader with bounded caching for repeated text passes."""

from __future__ import annotations

import posixpath
import sys
import zipfile
from collections import OrderedDict
from functools import cached_property
from pathlib import Path
from typing import Literal
from urllib.parse import unquote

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


def norm_path(path: str) -> str:
    """The comparison spelling for archive names and percent-encoded URLs."""
    return posixpath.normpath(unquote(path))


def resolve_href(href: str, base: str = "") -> str:
    """The archive member that `href` names from the directory `base`.

    Drops the fragment, decodes percent escapes, and normalizes separators and dot
    segments. Raw markup callers unescape entities first; an XML parser already has."""
    path = unquote(href.split("#", 1)[0]).replace("\\", "/")
    return posixpath.normpath(f"{base}/{path}" if base else path)


class EpubArchive(zipfile.ZipFile):
    """Cache small source text entries without retaining media payloads.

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

    def read(self, name: str | zipfile.ZipInfo, pwd: bytes | None = None) -> bytes:
        if not self._cache_limit or pwd is not None:
            return super().read(name, pwd)
        entry = self._entry(name)
        key = (entry, "bytes")
        cached = self._cache.get(key)
        if isinstance(cached, bytes):
            self._cache.move_to_end(key)
            return cached
        data = super().read(entry)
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
