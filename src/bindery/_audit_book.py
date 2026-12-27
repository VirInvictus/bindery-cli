"""Load one EPUB for the audit: spine, navigation, text, and archive damage."""

from __future__ import annotations

import html
import os
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from . import _protection
from ._archive import norm_path, resolve_href
from .transforms import visible_text as _visible_text

CONTAINER_NS = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
OPF_NS = "{http://www.idpf.org/2007/opf}"


class Book:
    """A decompressed EPUB: spine documents read once and shared by every
    analyzer. The whole point of the single-pass design lives here."""

    __slots__ = (
        "_visible",
        "corrupt",
        "docs",
        "dup_entries",
        "encrypted",
        "extra_docs",
        "image_dims",
        "lang",
        "names",
        "nav",
        "nav_html",
        "ncx",
        "ncx_path",
        "obfuscated",
        "obfuscated_declared",
        "protected",
        "conflicts",
        "extra_docs_truncated",
        "opf",
        "opf_path",
        "calibre_book_id",
        "rootfiles",
        "spine",
        "spine_missing",
        "spine_missing_delim",
        "toc_refs",
        "toc_absent",
    )

    def __init__(
        self,
        spine,
        nav,
        lang,
        docs,
        names,
        corrupt,
        toc_refs,
        toc_absent,
        encrypted=None,
        spine_missing=0,
        spine_missing_delim=0,
        dup_entries=0,
        obfuscated=None,
        obfuscated_declared=None,
        protected=None,
        conflicts=None,
        opf=None,
        ncx=None,
        ncx_path=None,
        nav_html="",
        extra_docs=None,
        extra_docs_truncated=False,
        rootfiles=None,
        opf_path="",
        image_dims=None,
        calibre_book_id=None,
    ):
        self.spine = spine  # resolved, in-order, in-archive spine doc paths
        self.nav = nav  # the nav document path, or None
        self.lang = lang  # declared dc:language (lowercased), or ""
        self.docs = docs  # {path: decoded html} for every spine doc
        self.names = names  # full archive namelist (for image / marker counts)
        self.corrupt = corrupt  # entries whose full read failed (CRC/truncation)
        # DRM: entries declared in META-INF/encryption.xml whose read failed.
        # A declared entry that reads fine is not here. Their unreadability
        # is the book's business model, not damage, so they get their own
        # verdict instead of CORRUPT / re-source.
        self.encrypted = encrypted if encrypted is not None else []
        # Font-obfuscation declarations (Phase 16): entries encryption.xml
        # declares under an obfuscation algorithm. Readable ones are benign
        # publisher embedding (the OBFUSCATED advisory); an unreadable one is
        # a broken font, not a business model.
        self.obfuscated_declared = (
            obfuscated_declared if obfuscated_declared is not None else set()
        )
        self.obfuscated = obfuscated if obfuscated is not None else []
        # Why a repair would refuse the book, and the stored entries whose
        # font-obfuscation declaration contradicts what they are (issue #320).
        self.protected = protected if protected is not None else []
        self.conflicts = conflicts if conflicts is not None else []
        # itemrefs that could not be resolved to an archive file (dangling
        # idref, decoded-href vs stored-name mismatch): a large count on an
        # EMPTY-verdict book is the diagnostic, not a content-less stub.
        # width/height parsed from image-entry headers (PNG IHDR, GIF screen
        # descriptor, JPEG SOF): the fixed-layout analyzer's resolution
        # signal, read bounded at load so no analyzer re-opens the archive
        self.image_dims = image_dims if image_dims is not None else {}
        self.spine_missing = spine_missing
        # The delim-recoverable slice of spine_missing (issue #26): itemrefs
        # whose href resolves once its raw #/? delimiters are percent-encoded
        # -- the file IS in the archive, the reference spelling is what
        # defeats it. The shell verdict must not call this state a shell
        # (the content is shipped; --encode-ref-delims is the repair).
        self.spine_missing_delim = spine_missing_delim
        # duplicate archive entry names (zip resolves last-wins silently);
        # surfaced in the archive verdict so nothing is silently shadowed
        self.dup_entries = dup_entries
        # Spine-integrity accounting (phase 8): nav/NCX ToC references vs what
        # the archive actually contains. The official Wandering Inn builds
        # ship series-wide ToC manifests (~750 references vs 14-19 real
        # content docs) — reported as `convention`, not flagged.
        self.toc_refs = toc_refs
        self.toc_absent = toc_absent
        # The parsed package and the decoded NCX text: the cover and
        # NCX<->nav drift analyzers read the package's own wiring (v0.44.0).
        # Both are None on a shell book.
        self.opf = opf
        self.opf_path = opf_path  # archive-relative package path for manifest hrefs
        # The sidecar's declared Calibre book id (issue #211), read through
        # cquarry's OPF grammar so the ecosystem shares one parse. None when
        # the sidecar declares none, the OPF does not parse, or the cquarry
        # stack is absent (the 3.12/3.13 core-compat leg).
        self.calibre_book_id = calibre_book_id
        # Every container rootfile full-path, in declaration order (the
        # inspect graph's evidence; load_book itself reads only the first
        # one, exactly as before).
        self.rootfiles = rootfiles if rootfiles is not None else []
        self.ncx = ncx
        self.ncx_path = ncx_path
        self.nav_html = nav_html
        # Non-spine content documents (v0.50.0): archive html the spine never
        # reaches. Fan-bundle junk (ad pages, pasted reviews) is package
        # furniture, and a broken manifest can leave it all off the spine
        # (the Hothouse case: 53 content docs, a resolved spine of one).
        self.extra_docs = extra_docs if extra_docs is not None else {}
        # True when the 64 MiB non-spine retention cap stopped the census
        # early: consumers must not read extra_docs as a complete corpus.
        self.extra_docs_truncated = extra_docs_truncated
        self._visible: list[str] | None = None

    def visible_texts(self) -> list[str]:
        """Rendered text, one entry per spine doc, computed once per book.

        emptytext and ocr both need it, and under `all` they each used to strip
        tags over the whole book independently: the second pass was pure waste
        in a design whose entire point is touching each EPUB once.
        """
        if self._visible is None:
            self._visible = [_visible_text(self.docs.get(d, "")) for d in self.spine]
        return self._visible


# v0.43.0 XML hardening (stdlib-only): a single EPUB component above this
# size is refused before decompression (a real book's largest component --
# one content doc, the OPF, the NCX -- is nowhere near it), and the
# metadata XML parser refuses DOCTYPE/ENTITY declarations, which is
# defusedxml's entity protection without the dependency.
_MAX_ENTRY_BYTES = 32 * 1024 * 1024
# The entries whose bytes load_book keeps: the text surfaces the analyzers
# consult. Images, fonts, and media are read for the CRC sweep and dropped
# (issue #52's memory-retention point).
_RAW_CACHE_SUFFIXES = (
    ".xhtml",
    ".html",
    ".htm",
    ".xht",
    ".xml",
    ".opf",
    ".ncx",
    ".css",
    ".svg",
    ".txt",
)

# Retention cap for non-spine content documents (v0.50.0): the contamination
# analyzer sweeps the whole archive's html, but a pathological archive stops
# feeding the corpus here -- the corruption/completeness verdicts own it.
_MAX_EXTRA_HTML_BYTES = 64 * 1024 * 1024

# Archive suffixes that count as content documents for that corpus.
CONTENT_EXTS = (".xhtml", ".html", ".htm")

# Manifest media types that count as content documents regardless of the
# archive name's extension: an extensionless XHTML spine doc (issue #75)
# is prose, not an unknown binary.
_CONTENT_MEDIA_TYPES = ("application/xhtml+xml", "text/html")

# a stand-in root for a refused metadata parse: iter() over it is empty
_ET_EMPTY = ET.Element("empty")


def _has_dtd(blob: bytes) -> bool:
    """A DOCTYPE or ENTITY declaration in any spelling xml.etree accepts.
    The v0.43.0 scan read only the first 4 KiB as ASCII, so a declaration
    behind a long leading comment or encoded as UTF-16 slipped through into
    the parser (issue #52)."""
    views = [blob.upper()]
    for encoding in ("utf-16-le", "utf-16-be"):
        views.append(blob.decode(encoding, "ignore").upper().encode("ascii", "ignore"))
    return any(b"<!DOCTYPE" in v or b"<!ENTITY" in v for v in views)


def _safe_xml_parse(blob: bytes | None):
    """xml.etree parse for UNTRUSTED metadata files, stdlib-hardened: a
    DOCTYPE or ENTITY declaration anywhere in the blob is refused before
    parsing, which is defusedxml's entity protection without the
    dependency. Returns None for a refused or unparseable blob; callers
    treat that exactly like a missing file."""
    if blob is None:
        return None
    if _has_dtd(blob):
        return None
    try:
        return ET.fromstring(blob)
    except Exception:
        return None


def _sidecar_calibre_id(opf_text: bytes | None) -> str | None:
    """The sidecar's declared Calibre book id, read through cquarry's OPF
    grammar (issue #211) so the ecosystem shares one parse and the audit
    gains the identity signal cquarry's recovery scan uses to detect
    copied sidecars. Read-only evidence: an absent stack (the 3.12/3.13
    core-compat leg), a pre-3.6 cquarry, or a parser refusal yields None,
    never an audit failure."""
    if not opf_text:
        return None
    try:
        from cquarry.opf import parse_opf
    except ImportError:
        return None
    try:
        return parse_opf(opf_text).get("calibre_book_id") or None
    except ValueError:
        return None


# The image-entry suffixes the fixed-layout analyzer reasons about. Only
# these get a bounded header read; dims stay unknown for anything else.
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp")


def _image_dimensions(head: bytes) -> tuple[int, int] | None:
    """Width/height from an image header, or None: PNG IHDR (fixed offset),
    GIF screen descriptor, or the first JPEG SOF frame marker within the
    bounded head. Header-only parsing; a format or marker beyond the head
    stays unknown rather than guessed."""
    if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR" and len(head) >= 24:
        w = int.from_bytes(head[16:20], "big")
        h = int.from_bytes(head[20:24], "big")
        return (w, h) if w and h else None
    if head[:3] == b"GIF" and len(head) >= 10:
        w = int.from_bytes(head[6:8], "little")
        h = int.from_bytes(head[8:10], "little")
        return (w, h) if w and h else None
    if head[:2] == b"\xff\xd8":
        i = 2
        n = len(head)
        while i < n:
            if head[i] != 0xFF:
                i += 1
                continue
            # ITU-T T.81 B.1.1.2: any number of 0xFF fill bytes may precede
            # a marker, and the marker is the first non-fill byte. Reading
            # the second fill as the marker misread the real segment length
            # and leapt past the SOF header (issue #61).
            while i < n and head[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = head[i]
            i += 1
            if marker == 0x00 or marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                continue  # a stuffed byte, SOI, TEM, or an RST marker
            if marker in (0xD9, 0xDA):
                break  # EOI, or SOS: entropy-coded data follows
            if i + 2 > n:
                break
            seg_len = int.from_bytes(head[i : i + 2], "big")
            if seg_len < 2:
                return None
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                if i + 7 > n:
                    return None
                h = int.from_bytes(head[i + 3 : i + 5], "big")
                w = int.from_bytes(head[i + 5 : i + 7], "big")
                return (w, h) if w and h else None
            i += seg_len
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
        chunk = head[12:16]
        if chunk == b"VP8X":
            # the canvas size is stored minus one, 24-bit little-endian
            w = 1 + int.from_bytes(head[24:27], "little")
            h = 1 + int.from_bytes(head[27:30], "little")
            return (w, h) if w and h else None
        if chunk == b"VP8 " and len(head) >= 26:
            if head[23] == 0x9D and head[24] == 0x01 and head[25] == 0x2A:
                w = int.from_bytes(head[26:28], "little") & 0x3FFF
                h = int.from_bytes(head[28:30], "little") & 0x3FFF
                return (w, h) if w and h else None
        if chunk == b"VP8L" and len(head) >= 25 and head[20] == 0x2F:
            bits = int.from_bytes(head[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (w, h) if w and h else None
    return None


def load_book(path: Path) -> Book:
    """Open an EPUB once: fully read EVERY archive entry (the CRC sweep the
    phase-1 skill used to do by hand), resolve spine + nav + declared
    language, and read every spine document's HTML. Decoded utf-8 with
    replacement (never raises); a corrupted archive entry (bad CRC, truncated
    stream) is recorded in `Book.corrupt` and reads as empty text — the
    corruption verdict, not emptytext, owns that story."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        nameset = set(names)
        corrupt: list[str] = []
        encrypted: list[str] = []
        spine_missing = 0
        spine_missing_delim = 0
        dup_entries = len(names) - len(nameset)  # zip resolves last-wins
        raw: dict[str, bytes] = {}
        image_dims: dict[str, tuple[int, int]] = {}
        # Declared before `_read` (which consults them on every call) and
        # populated once the OPF resolves, ahead of the CRC sweep: the early
        # META-INF/OPF reads hit the empty sets and key on suffixes alone.
        spine_set: set[str] = set()
        manifest_content: set[str] = set()

        # Entries declared encrypted (DRM): an unreadable one is the book's
        # business model, not a damaged archive, so it gets its own verdict.
        # Declared before `_read`, whose except branch consults the set (the
        # container read below can be the first failed read), and parsed
        # before the container so a book with a dead container still
        # classifies its unreadable entries by algorithm.
        encrypted_names: set[str] = set()
        obfuscated_declared: set[str] = set()
        conflicts: list[str] = []
        target_types: dict[str, str] = {}

        def _read(name: str) -> bytes | None:
            """Fully read one entry (CRC + real decompression, not just the
            central directory's word). A corrupt entry is recorded and its
            content treated as absent — never silently swallowed."""
            if name in raw:
                return raw[name]
            if name in corrupt or name in encrypted:
                return None
            try:
                # v0.43.0 hardening: the declared size is checked BEFORE the
                # read, so a bomb entry (a tiny zip that decompresses to
                # gigabytes) is refused instead of downloaded into memory.
                # Issue #52: a refused entry lands in `corrupt` (the archive
                # verdict names it) instead of a local list nothing read —
                # the discard read the book as CLEAN / emptytext EMPTY. The
                # stream is also bounded at read time, so a lying declared
                # size cannot buy an unbounded decompression either.
                if z.getinfo(name).file_size > _MAX_ENTRY_BYTES:
                    corrupt.append(name)
                    return None
                with z.open(name) as f:
                    blob = f.read(_MAX_ENTRY_BYTES + 1)
                if len(blob) > _MAX_ENTRY_BYTES:
                    corrupt.append(name)
                    return None
            except Exception:
                if name in encrypted_names:
                    encrypted.append(name)  # DRM, not damage
                else:
                    corrupt.append(name)
                return None
            # Only text surfaces are ever consulted again (spine docs, nav,
            # extra html, OPF/NCX/container/encryption); caching every image
            # and font held the whole archive in memory for nothing (#52).
            # Spine and manifest-declared content docs whose archive names
            # carry no extension key on membership instead: the suffix-only
            # gate decompressed a book's whole extensionless spine in the
            # CRC sweep and dropped it, and the analyzers read EMPTY (#75).
            if (
                name.lower().endswith(_RAW_CACHE_SUFFIXES)
                or name in spine_set
                or name in manifest_content
            ):
                raw[name] = blob
            return blob

        def _readable_obfuscated() -> list[str]:
            # A font algorithm proves nothing by itself: the target has to be
            # a font, or the declaration contradicts the package (issue #320).
            conflicts.extend(
                _protection.contradictions(declarations, names, target_types)
            )
            obfuscated_declared.difference_update(conflicts)
            protected.extend(
                f"{d.target} is declared encrypted"
                for d in declarations
                if not d.obfuscated and d.target not in encrypted
            )
            return [
                n
                for n in sorted(encrypted_names & obfuscated_declared)
                if n in nameset and n not in corrupt and n not in encrypted
            ]

        # guard on the nameset: _read records a failed probe as corrupt, and
        # most books simply have no encryption.xml at all
        enc_blob = (
            _read("META-INF/encryption.xml")
            if ("META-INF/encryption.xml" in nameset)
            else None
        )
        declarations: list[_protection.Declaration] = []
        protected: list[str] = []
        if enc_blob:
            declarations, enc_problem = _protection.parse_encryption(enc_blob, names)
            if enc_problem:
                protected.append(enc_problem)
            encrypted_names.update(d.target for d in declarations)
            obfuscated_declared.update(d.target for d in declarations if d.obfuscated)
        if _protection.SIGNATURES in nameset:
            sig_blob = _read(_protection.SIGNATURES)
            sig_problem = sig_blob and _protection.signature_problem(sig_blob)
            if sig_problem:
                protected.append(sig_problem)

        container_blob = _read("META-INF/container.xml")
        if container_blob is None:
            # Corrupt (bad CRC) or absent container entry: the archive is the
            # book's whole story. Hand back the shell book — the archive
            # verdict names the entry and the body-text analyzers stay
            # silent — instead of parsing None into a TypeError that reads
            # as a generic scan error.
            obfuscated = _readable_obfuscated()
            return Book(
                [],
                None,
                "",
                {},
                names,
                corrupt,
                0,
                0,
                encrypted=encrypted,
                dup_entries=dup_entries,
                obfuscated=obfuscated,
                obfuscated_declared=obfuscated_declared,
                protected=protected,
                conflicts=conflicts,
                opf=None,
                ncx=None,
                nav_html="",
            )
        container = _safe_xml_parse(container_blob)
        if container is None:
            # A container that PARSES but was refused (DOCTYPE/ENTITY
            # declarations: untrusted-XML policy, v0.43.0) or is otherwise
            # unparseable gets the same shell-book outcome as an absent
            # one -- the archive is the book's whole story.
            obfuscated = _readable_obfuscated()
            return Book(
                [],
                None,
                "",
                {},
                names,
                corrupt,
                0,
                0,
                encrypted=encrypted,
                dup_entries=dup_entries,
                obfuscated=obfuscated,
                obfuscated_declared=obfuscated_declared,
                protected=protected,
                conflicts=conflicts,
                opf=None,
                ncx=None,
                nav_html="",
            )
        rootfile = container.find(".//c:rootfile", CONTAINER_NS)
        opf_path = rootfile.get("full-path") if rootfile is not None else None
        # every declared rootfile, in order: multiple-rootfile books are
        # real (the inspect graph reports them), load_book reads the first
        rootfiles = [
            el.get("full-path")
            for el in container.findall(".//c:rootfile", CONTAINER_NS)
            if el.get("full-path")
        ]
        if not opf_path:
            raise ValueError("container.xml has no rootfile")
        opf_text = _read(opf_path)
        opf = _safe_xml_parse(opf_text)
        if opf is None:
            # same shell-book outcome for a refused/unparseable OPF
            obfuscated = _readable_obfuscated()
            return Book(
                [],
                None,
                "",
                {},
                names,
                corrupt,
                0,
                0,
                encrypted=encrypted,
                dup_entries=dup_entries,
                obfuscated=obfuscated,
                obfuscated_declared=obfuscated_declared,
                protected=protected,
                conflicts=conflicts,
                opf=None,
                ncx=None,
                nav_html="",
                rootfiles=rootfiles,
            )
        calibre_book_id = _sidecar_calibre_id(opf_text)
        base = os.path.dirname(opf_path)

        manifest: dict[str, str] = {}
        manifest_types: dict[str, str] = {}
        nav_href: str | None = None
        for it in opf.iter(OPF_NS + "item"):
            item_id, href = it.get("id"), it.get("href")
            if not item_id or not href:
                continue
            manifest[item_id] = href
            manifest_types[item_id] = it.get("media-type") or ""
            if "nav" in (it.get("properties") or "").split():
                nav_href = href

        lang = ""
        for el in opf.iter():
            if el.tag.endswith("}language") and el.text:
                lang = el.text.strip().lower()
                break

        def full(href: str, rel_base: str | None = None) -> str:
            # `rel_base` overrides the OPF directory: a nav or NCX document in
            # a subdirectory carries hrefs relative to ITS OWN directory, not
            # the OPF's (a nested NCX resolved against the OPF dir counted
            # every target absent).
            return resolve_href(href, base if rel_base is None else rel_base)

        spine: list[str] = []
        for itemref in opf.iter(OPF_NS + "itemref"):
            idref = itemref.get("idref")
            href = manifest.get(idref) if idref else None
            if not href:
                spine_missing += 1
                continue
            if full(href) in nameset:
                spine.append(full(href))
            else:
                # A decoded-href vs stored-name mismatch (NFC/NFD, %20 vs +,
                # backslash names) silently dropped the doc and read as EMPTY
                # on a book full of prose; count it so EMPTY carries the
                # diagnostic.
                spine_missing += 1
                if ("#" in href or "?" in href) and full(
                    href.replace("#", "%23").replace("?", "%3F")
                ) in nameset:
                    # Delim-recoverable (issue #26): the raw #/? in the
                    # filename made the href resolve as path + fragment,
                    # and the encoded spelling finds the shipped file. The
                    # shell verdict subtracts this slice before deciding.
                    spine_missing_delim += 1
        nav = full(nav_href) if nav_href else None

        # The cache-membership sets resolve against the same normalization
        # the spine used, and before the CRC sweep runs: `_read` keys every
        # extensionless content doc off these (issue #75).
        spine_set = set(spine)
        manifest_content = {
            full(href)
            for item_id, href in manifest.items()
            if (manifest_types.get(item_id) or "").lower() in _CONTENT_MEDIA_TYPES
        }

        target_types.update(
            (norm_path(full(href)), manifest_types.get(item_id) or "")
            for item_id, href in manifest.items()
        )

        # The single full pass: every archive entry is fully read here (the
        # CRC sweep), so the text analysis below runs on what actually
        # decompressed. Corrupt entries are named, not averaged away.
        for name in names:
            if name.endswith("/"):
                continue
            blob = _read(name)
            # The fixed-layout analyzer needs only an image header. The
            # full read above already had to decompress the image for CRC.
            if blob is not None and name.lower().endswith(_IMAGE_SUFFIXES):
                dims = _image_dimensions(blob[:65536])
                if dims is not None:
                    image_dims[name] = dims
            del blob

        docs: dict[str, str] = {}
        for doc in spine:
            blob = raw.get(doc)
            docs[doc] = blob.decode("utf-8", "replace") if blob is not None else ""

        # Non-spine content documents (v0.50.0), in archive order, retention
        # capped: the contamination analyzer sweeps them (package junk can
        # sit entirely off the spine), nothing else reads them.
        extra_docs: dict[str, str] = {}
        extra_docs_truncated = False
        extra_bytes = 0
        for name in names:
            if name in spine_set or not (
                name.lower().endswith(CONTENT_EXTS) or name in manifest_content
            ):
                continue
            blob = raw.get(name)
            if blob is None:
                continue
            extra_bytes += len(blob)
            if extra_bytes > _MAX_EXTRA_HTML_BYTES:
                # the retention cap stopped the census early; the flag
                # travels so no consumer reads the corpus as complete
                extra_docs_truncated = True
                break
            extra_docs[name] = blob.decode("utf-8", "replace")

        # Readable obfuscation-declared entries are benign publisher
        # embedding: their own advisory, never the DRM verdict. (Unreadable
        # declared entries land in `encrypted` via _read and are split by
        # algorithm at verdict time.) Computed after the full pass, when
        # corrupt/encrypted are final.
        obfuscated = _readable_obfuscated()

        # ToC reference accounting: every nav/NCX anchor target checked against
        # the archive (manifest items are the spine's own source and already
        # accounted by the spine resolution). This runs INSIDE the open zip:
        # the accounting reads nav/NCX bodies through `_read`, and a read
        # after close raises and poisons Book.corrupt.
        toc_refs = 0
        toc_absent = 0

        def _account(href: str, href_base: str) -> None:
            nonlocal toc_refs, toc_absent
            href = html.unescape(href.strip())
            if href.startswith("#"):
                return  # in-page anchor, not an archive target
            if re.match(r"^[a-z]+:", href, re.IGNORECASE):
                return  # foreign URL scheme, not an archive target
            toc_refs += 1
            if full(href, href_base) not in nameset:
                toc_absent += 1

        nav_html = docs.get(nav) if nav else None
        if nav_html is None and nav and nav in nameset:
            # The nav document is usually in the spine, but nothing requires
            # it. A DECLARED-but-absent nav is a manifest leftover, not a
            # damaged archive: it is skipped here and must not poison
            # Book.corrupt (a healthy book with a leftover nav/toc.ncx entry
            # is not "re-source" material).
            blob = _read(nav)
            nav_html = blob.decode("utf-8", "replace") if blob is not None else ""
        if nav_html:
            nav_dir = os.path.dirname(nav) if nav else ""
            for m in re.finditer(r'href\s*=\s*["\']([^"\']+)', nav_html):
                _account(m.group(1), nav_dir)
        ncx_path = None
        for it in opf.iter(OPF_NS + "item"):
            if (it.get("media-type") or "").lower() == "application/x-dtbncx+xml":
                ncx_path = full(it.get("href") or "")
                break
        ncx_text = ""
        if ncx_path and ncx_path in nameset:
            blob = _read(ncx_path)
            if blob is not None:
                ncx_text = blob.decode("utf-8", "replace")
                for m in re.finditer(
                    r'<content[^>]+src\s*=\s*["\']([^"\']+)',
                    ncx_text,
                ):
                    _account(m.group(1), os.path.dirname(ncx_path))

    return Book(
        spine,
        nav,
        lang,
        docs,
        names,
        corrupt,
        toc_refs,
        toc_absent,
        encrypted=encrypted,
        spine_missing=spine_missing,
        spine_missing_delim=spine_missing_delim,
        dup_entries=dup_entries,
        obfuscated=obfuscated,
        obfuscated_declared=obfuscated_declared,
        protected=protected,
        conflicts=conflicts,
        opf=opf,
        opf_path=opf_path,
        calibre_book_id=calibre_book_id,
        ncx=ncx_text,
        ncx_path=ncx_path,
        nav_html=nav_html or "",
        extra_docs=extra_docs,
        extra_docs_truncated=extra_docs_truncated,
        rootfiles=rootfiles,
        image_dims=image_dims,
    )
