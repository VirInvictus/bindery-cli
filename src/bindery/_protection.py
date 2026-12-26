"""Decide whether a book's signature or encryption descriptors allow a rewrite.

Descriptors are read, never edited, and protected payloads are never decoded.
A font-obfuscation declaration is believed only when its target is a font.
"""

from __future__ import annotations

import posixpath
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from ._archive import norm_path

# Publisher font embedding: the head of the font is scrambled but the entry
# decompresses fine. The ns.adobe.com URI is what ADE-processed files carry;
# the adobe.com/2005 form is the spec text (Phase 16 prevalence study).
OBFUSCATION_ALGOS = frozenset(
    {
        "http://www.idpf.org/2008/embedding",
        "http://www.adobe.com/2005/pdf/enc#RC",
        "http://ns.adobe.com/pdf/enc#RC",
    }
)
ENCRYPTION = "META-INF/encryption.xml"
SIGNATURES = "META-INF/signatures.xml"

_MAX_DESCRIPTOR_BYTES = 8 * 1024 * 1024
_FONT_SUFFIXES = (".otf", ".ttf", ".ttc", ".woff", ".woff2", ".eot", ".dfont", ".pfb")
_FONT_TYPE_WORDS = ("font", "opentype", "truetype")
_CONTENT_SUFFIXES = (
    ".xhtml", ".html", ".htm", ".xml", ".opf", ".ncx", ".css", ".svg", ".js",
    ".smil", ".pls", ".jpg", ".jpeg", ".png", ".gif", ".webp",
)  # fmt: skip
_CONTENT_TYPES = ("text/", "image/", "audio/", "video/", "application/xhtml+xml")


class ProtectedBook(Exception):
    """The book's own descriptors rule out rewriting it."""


@dataclass(frozen=True)
class Declaration:
    """One EncryptedData target, spelled as the archive stores it."""

    target: str
    obfuscated: bool


@dataclass(frozen=True)
class Protection:
    fonts: frozenset[str] = frozenset()
    refusals: tuple[str, ...] = ()


def _local(element: ET.Element) -> str:
    return element.tag.rpartition("}")[2] if isinstance(element.tag, str) else ""


def _parse(blob: bytes) -> ET.Element | None:
    """The document element, or None when it is malformed or declares a DTD."""
    views = [blob.upper()]
    for encoding in ("utf-16-le", "utf-16-be"):
        views.append(blob.decode(encoding, "ignore").upper().encode("ascii", "ignore"))
    if any(b"<!DOCTYPE" in view or b"<!ENTITY" in view for view in views):
        return None
    try:
        return ET.fromstring(blob)
    except (ET.ParseError, ValueError, LookupError):
        return None


def parse_encryption(
    blob: bytes, names: Iterable[str]
) -> tuple[list[Declaration], str | None]:
    """The declared targets, and why the descriptor cannot be fully trusted."""
    root = _parse(blob)
    if root is None or _local(root) != "encryption":
        return [], f"{ENCRYPTION} is unreadable"
    stored = set(names)
    by_path: dict[str, str] = {}
    for name in sorted(stored):
        by_path.setdefault(norm_path(name), name)
    declarations = []
    problem = None
    for child in root:
        if _local(child) != "EncryptedData":
            problem = problem or (
                f"{ENCRYPTION} carries an unsupported {_local(child)} declaration"
            )
    for data in root.iter():
        if _local(data) != "EncryptedData":
            continue
        # Direct children only: KeyInfo can nest a second EncryptionMethod
        # that describes the wrapped key rather than this payload.
        algorithms = [
            child.get("Algorithm") or ""
            for child in data
            if _local(child) == "EncryptionMethod"
        ]
        uris = [
            uri
            for child in data
            if _local(child) == "CipherData"
            for reference in child.iter()
            if _local(reference) == "CipherReference"
            and (uri := (reference.get("URI") or "").strip())
        ]
        if not uris:
            problem = problem or f"{ENCRYPTION} declares encryption without a target"
        obfuscated = len(algorithms) == 1 and algorithms[0] in OBFUSCATION_ALGOS
        for uri in uris:
            path = norm_path(uri.replace("\\", "/")).lstrip("/")
            target = uri if uri in stored else by_path.get(path, path)
            declarations.append(Declaration(target, obfuscated))
    return declarations, problem


def is_font_target(name: str, media_type: str | None) -> bool:
    """A target can be an obfuscated font only when nothing says otherwise."""
    kind = (media_type or "").strip().lower()
    suffix = posixpath.splitext(name)[1].lower()
    if suffix in _CONTENT_SUFFIXES or kind.startswith(_CONTENT_TYPES):
        return False
    return suffix in _FONT_SUFFIXES or any(word in kind for word in _FONT_TYPE_WORDS)


def contradictions(
    declarations: Iterable[Declaration],
    names: Iterable[str],
    media_types: Mapping[str, str],
) -> list[str]:
    """Stored entries declared as obfuscated fonts that are not fonts."""
    stored = set(names)
    return sorted(
        {
            item.target
            for item in declarations
            if item.obfuscated
            and item.target in stored
            and not is_font_target(item.target, media_types.get(norm_path(item.target)))
        }
    )


def signature_problem(blob: bytes) -> str | None:
    root = _parse(blob)
    if root is None:
        return f"{SIGNATURES} is unreadable"
    if any(_local(element) == "Signature" for element in root.iter()):
        return f"the book is signed ({SIGNATURES})"
    return None


def _descriptors(archive: zipfile.ZipFile, wanted: str) -> list[zipfile.ZipInfo]:
    return [i for i in archive.infolist() if i.filename.casefold() == wanted.casefold()]


def _read(archive: zipfile.ZipFile, entry: zipfile.ZipInfo) -> bytes:
    if entry.file_size > _MAX_DESCRIPTOR_BYTES:
        return b""  # parses as unreadable, which refuses
    with archive.open(entry) as stream:
        return stream.read(_MAX_DESCRIPTOR_BYTES)


def inspect(archive: zipfile.ZipFile, media_types: Mapping[str, str]) -> Protection:
    """Classify the descriptors. Any refusal means the book must not be rewritten."""
    names = archive.namelist()
    refusals = []
    for entry in _descriptors(archive, SIGNATURES):
        if problem := signature_problem(_read(archive, entry)):
            refusals.append(problem)
    declarations: list[Declaration] = []
    for entry in _descriptors(archive, ENCRYPTION):
        found, problem = parse_encryption(_read(archive, entry), names)
        declarations += found
        if problem:
            refusals.append(problem)
    for item in declarations:
        if not item.obfuscated:
            refusals.append(f"{item.target} is declared encrypted")
    for target in contradictions(declarations, names, media_types):
        refusals.append(f"{target} is declared an obfuscated font but is not a font")
    fonts = frozenset(i.target for i in declarations if i.obfuscated)
    return Protection(fonts & frozenset(names), tuple(dict.fromkeys(refusals)))


def refusal_summary(refusals: tuple[str, ...]) -> str:
    more = f" (+{len(refusals) - 1} more)" if len(refusals) > 1 else ""
    return f"{refusals[0]}{more}"


def require_repairable(
    archive: zipfile.ZipFile, media_types: Mapping[str, str]
) -> frozenset[str]:
    """The obfuscated fonts a repair must leave alone, or a refusal."""
    for entry in archive.infolist():
        if entry.flag_bits & 0x1:
            # zipfile's own words, so callers keep one "encrypted" sub-reason.
            raise RuntimeError(
                f"File {entry.filename!r} is encrypted, password required for extraction"
            )
    protection = inspect(archive, media_types)
    if protection.refusals:
        raise ProtectedBook(refusal_summary(protection.refusals))
    return protection.fonts
