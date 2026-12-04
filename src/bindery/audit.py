#!/usr/bin/env python3
"""
bindery audit: read the actual text of every EPUB and flag content problems that
metadata and structural validators cannot see. Ten analyzers, one tool:

  content      non-English bodies (wrong-language editions) and injected
               foreign-language ad-notices (declared lang=eng, body Portuguese
               / Russian / etc.)
  pagenumbers  print page numbers (and running headers) captured as body *text*
               by a bad PDF/OCR conversion, so they reflow into the middle of a
               sentence ("where the hay cart 16 was taking him")
  emptytext    content-less stubs: a "Bookmate" export is cover/promo images
               plus a tiny HTML placeholder, the spine pointing only at the
               placeholder, the book itself absent (passes epubcheck and a
               structural repairer because the one referenced doc is valid)
  ocr          OCR/conversion-damaged prose: paragraphs split mid-sentence
               ("could just make out the shape" / "of another boat"), plus
               dictionary-free side signals (en-dashes inside words, doubled
               opening quotes, space-stripped proper nouns recurring alongside
               their hyphenated form). Character-substitution errors ("sonic"
               for "some") are OUT OF SCOPE: catching those needs a wordlist,
               and this tool is stdlib-only by contract.
  monolithic   one spine doc so large that readers refuse to render it, though
               the book totals normally
  completeness the phase-1 spot-check: prose-doc count against the spine, the
               opening/closing text of the first/middle/last prose doc, a
               trailing-ToC classification of the final doc, and the fraction
               of unreadable docs (advisory: it reports the shape a human
               judges, it never flags the book)
  cover        the package's own cover wiring: EPUB2 meta, EPUB3
               properties declaration, and whether the named file exists
               (advisory)
  tocdrift     the NCX navMap vs EPUB3 nav toc structural diff (advisory)
  contamination fan-bundle cosmetics: another series' name stamped on the
               content docs (head <title> template reuse, headings, running
               text), known ad-page signatures (jnovels, zerobooks), and
               pasted review-site text in the first few spine docs
               (advisory: the phase-1 disposition is judge-and-import, it
               never flags the book)
  shell        a manifest that names mostly files the archive never carried:
               the book is a shell of a series-wide manifest and needs a
               re-source, never a repair (advisory)
  all          run everything in a SINGLE decompression pass per book

The body-text analyzers began as standalone scripts (audit_epub_content.py /
audit_epub_pagenumbers.py / audit_epub_emptytext.py), merged here because they
shared the same spine resolution, library/directory dual-mode, and exit codes,
differing only in the per-book verdict. `all` opens each EPUB once and feeds
the decoded spine to all ten analyzers (the expensive part is decompression,
so this is a real win at library scale).

Sister surface, not sibling file: the catalogue audit lives in cquarry (and
its CalibreQuarry CLI), and bindery's own repair/library verbs repair the
structure this tool audits. The scan reads body text and changes nothing; the
one write path is the opt-in --tag TAG, which tags flagged books in
metadata.db through cquarry's trigger-safe write module after the run
(library and single-book modes). The audit's own reads open metadata.db
strictly mode=ro.

Run from the library directory (or pass an explicit path):
    bindery audit all                     # all six audits, whole library
    bindery audit content                 # one audit, whole library
    bindery audit all ~/Downloads         # vet loose .epub files before import
    bindery audit emptytext ~/Downloads --min-chars 1000
    bindery audit all --id 1234           # single-book mode via cquarry

(`python3 -m bindery audit ...` is the same thing as `bindery audit ...`.)

Library mode pulls the EPUB list (and tags / declared language) from
metadata.db; directory mode scans every .epub it finds recursively, the
workflow for checking downloads before they enter the library.

Exit codes:
    0 = clean (THIN empty-text hits are advisory and do not fail the run)
    1 = a real problem found (foreign content, baked page numbers, empty book,
        OCR-damaged prose) or a scan error
    2 = setup error (missing DB / library, or no .epub files in directory)
    3 = a flagged run whose --tag apply ALSO failed (1 from findings, 2 from
        the tagging write; documented here because it surfaced unexplained
        on a tagging failure)
"""

import html
import os
import re
import sys
import zipfile
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

from bindery._reports import write_json
from bindery.pagination import ROMAN_MAX, ROMAN_RE, roman_value


class _LazyUI:
    # vir_tui rides the Python 3.14 VirInvictus stack, marker-gated out of
    # 3.12/3.13 installs since the v0.40.0 floor drop. A module-level import
    # would make the whole package unimportable there (and LOAD_GLOBAL never
    # consults module __getattr__), so this proxy defers the import to the
    # first render call, where cli.py's dispatch guard can answer cleanly.
    def __getattr__(self, name: str):
        import vir_tui

        return getattr(vir_tui, name)


ui = _LazyUI()


# ----------------------------------------------------------------------------
# Shared scaffolding
# ----------------------------------------------------------------------------


def resolve_library_root() -> Path | None:
    """The library root is wherever metadata.db sits: next to this script (the
    copy living inside the library) or the current working directory (running
    the repo copy from inside a library), in that order."""
    for d in (Path(__file__).resolve().parent, Path.cwd()):
        if (d / "metadata.db").is_file():
            return d
    return None


# ANSI colours come from the one styling surface (issue #66): the same
# pre-gated names, now NO_COLOR-aware, with vir-tui's theme verbs one import
# away for anything that wants them.
from bindery._ui import BOLD, GREEN, RED, RESET, YELLOW  # noqa: E402

CONTAINER_NS = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
OPF_NS = "{http://www.idpf.org/2007/opf}"

# Font-obfuscation algorithms (publisher embedding; the font is scrambled at
# offset 0 but the entry decompresses fine). The ns.adobe.com URI is what
# real-world ADE-processed files actually carry; the adobe.com/2005 form is
# the spec text. Both must be recognized (Phase 16 prevalence study).
OBFUSCATION_ALGOS = {
    "http://www.idpf.org/2008/embedding",
    "http://www.adobe.com/2005/pdf/enc#RC",
    "http://ns.adobe.com/pdf/enc#RC",
}

_PCT = re.compile(r"(?:%[0-9A-Fa-f]{2})+")


def _pct_decode(href: str) -> str:
    """Percent-decode an OPF href (UTF-8). OPF manifest hrefs are IRIs, so a
    reserved char like '!' is written '%21' and a multi-byte char as a run of
    %XX (e.g. 'ö' -> '%C3%B6'); each run must be decoded as bytes together.
    Stdlib-only stand-in for urllib.parse.unquote; invalid escapes stay literal."""
    return _PCT.sub(
        lambda m: bytes.fromhex(m.group(0).replace("%", "")).decode("utf-8", "replace"),
        href,
    )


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
        "obfuscated",
        "obfuscated_declared",
        "opf",
        "opf_path",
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
        opf=None,
        ncx=None,
        nav_html="",
        extra_docs=None,
        opf_path="",
        image_dims=None,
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
        self.ncx = ncx
        self.nav_html = nav_html
        # Non-spine content documents (v0.50.0): archive html the spine never
        # reaches. Fan-bundle junk (ad pages, pasted reviews) is package
        # furniture, and a broken manifest can leave it all off the spine
        # (the Hothouse case: 53 content docs, a resolved spine of one).
        self.extra_docs = extra_docs if extra_docs is not None else {}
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

        # guard on the nameset: _read records a failed probe as corrupt, and
        # most books simply have no encryption.xml at all
        enc_blob = (
            _read("META-INF/encryption.xml")
            if ("META-INF/encryption.xml" in nameset)
            else None
        )
        if enc_blob:
            try:
                for ed in (_safe_xml_parse(enc_blob) or _ET_EMPTY).iter():
                    if ed.tag.split("}")[-1] != "EncryptedData":
                        continue
                    algo = ""
                    uri = ""
                    for child in ed.iter():
                        local = child.tag.split("}")[-1]
                        if local == "EncryptionMethod":
                            algo = child.get("Algorithm") or ""
                        elif local == "CipherReference" and child.get("URI"):
                            uri = child.get("URI")
                    if not uri:
                        continue
                    encrypted_names.add(uri)
                    if algo in OBFUSCATION_ALGOS:
                        obfuscated_declared.add(uri)
            except ET.ParseError:
                pass

        container_blob = _read("META-INF/container.xml")
        if container_blob is None:
            # Corrupt (bad CRC) or absent container entry: the archive is the
            # book's whole story. Hand back the shell book — the archive
            # verdict names the entry and the body-text analyzers stay
            # silent — instead of parsing None into a TypeError that reads
            # as a generic scan error.
            obfuscated = [
                n
                for n in sorted(encrypted_names & obfuscated_declared)
                if n not in corrupt and n not in encrypted
            ]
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
            obfuscated = [
                n
                for n in sorted(encrypted_names & obfuscated_declared)
                if n not in corrupt and n not in encrypted
            ]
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
                opf=None,
                ncx=None,
                nav_html="",
            )
        rootfile = container.find(".//c:rootfile", CONTAINER_NS)
        opf_path = rootfile.get("full-path") if rootfile is not None else None
        if not opf_path:
            raise ValueError("container.xml has no rootfile")
        opf = _safe_xml_parse(_read(opf_path))
        if opf is None:
            # same shell-book outcome for a refused/unparseable OPF
            obfuscated = [
                n
                for n in sorted(encrypted_names & obfuscated_declared)
                if n not in corrupt and n not in encrypted
            ]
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
                opf=None,
                ncx=None,
                nav_html="",
            )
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
            # Decode the percent-encoded IRI and drop any #fragment before
            # matching the archive namelist; otherwise a spine doc whose
            # filename has a reserved char (e.g. '!' written '%21') resolves to
            # nothing and the book reads as empty (false EMPTY verdict).
            # `rel_base` overrides the OPF directory: a nav or NCX document in
            # a subdirectory carries hrefs relative to ITS OWN directory, not
            # the OPF's (a nested NCX resolved against the OPF dir counted
            # every target absent).
            use_base = base if rel_base is None else rel_base
            href = _pct_decode(href.split("#", 1)[0])
            return os.path.normpath(f"{use_base}/{href}" if use_base else href).replace(
                "\\", "/"
            )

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

        # The single full pass: every archive entry is fully read here (the
        # CRC sweep), so the text analysis below runs on what actually
        # decompressed. Corrupt entries are named, not averaged away.
        for name in names:
            if name.endswith("/"):
                continue
            _read(name)

        # The fixed-layout analyzer's resolution signal (issue #43): a
        # bounded header read per image entry, parsed for dimensions and
        # nothing else. The bytes are not retained.
        for name in names:
            if not name.lower().endswith(_IMAGE_SUFFIXES):
                continue
            try:
                with z.open(name) as f:
                    head = f.read(65536)
            except Exception:
                continue
            dims = _image_dimensions(head)
            if dims is not None:
                image_dims[name] = dims

        docs: dict[str, str] = {}
        for doc in spine:
            blob = raw.get(doc)
            docs[doc] = blob.decode("utf-8", "replace") if blob is not None else ""

        # Non-spine content documents (v0.50.0), in archive order, retention
        # capped: the contamination analyzer sweeps them (package junk can
        # sit entirely off the spine), nothing else reads them.
        extra_docs: dict[str, str] = {}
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
                break
            extra_docs[name] = blob.decode("utf-8", "replace")

        # Readable obfuscation-declared entries are benign publisher
        # embedding: their own advisory, never the DRM verdict. (Unreadable
        # declared entries land in `encrypted` via _read and are split by
        # algorithm at verdict time.) Computed after the full pass, when
        # corrupt/encrypted are final.
        obfuscated = [
            n
            for n in sorted(encrypted_names & obfuscated_declared)
            if n not in corrupt and n not in encrypted
        ]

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
        opf=opf,
        opf_path=opf_path,
        ncx=ncx_text,
        nav_html=nav_html or "",
        extra_docs=extra_docs,
        image_dims=image_dims,
    )


# ----------------------------------------------------------------------------
# Analyzer: content (non-English / injected notices)
# ----------------------------------------------------------------------------

CAP = 400_000  # clean chars read per book; ample for a language verdict

STYLE_RE = re.compile(r"<(style|script)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
WORD_RE = re.compile(r"[a-zA-ZàâäéèêëïîôöùûüçñáíóúãõßÀ-ÿ']+")
SIGNATURE_RE = re.compile(r"importknig|книжный импорт|knizhny", re.IGNORECASE)

# Distinctive stopword sets. Book-length text makes the vote unambiguous;
# the small EN/IT overlap on "i" etc. is swamped by the rest.
STOPWORDS: dict[str, set[str]] = {
    "en": set(
        [
            "the",
            "of",
            "and",
            "to",
            "a",
            "in",
            "that",
            "is",
            "was",
            "for",
            "it",
            "with",
            "as",
            "his",
            "on",
            "be",
            "at",
            "by",
            "he",
            "this",
            "had",
            "not",
            "are",
            "but",
            "from",
            "or",
            "have",
            "an",
            "they",
            "which",
            "one",
            "you",
            "were",
            "her",
            "all",
            "she",
            "there",
            "would",
            "their",
        ]
    ),
    "de": set(
        [
            "der",
            "die",
            "und",
            "in",
            "den",
            "von",
            "zu",
            "das",
            "mit",
            "sich",
            "des",
            "auf",
            "für",
            "ist",
            "im",
            "dem",
            "nicht",
            "ein",
            "eine",
            "als",
            "auch",
            "es",
            "an",
            "werden",
            "aus",
            "er",
            "hat",
            "dass",
            "sie",
            "nach",
            "wird",
            "bei",
            "einer",
            "um",
        ]
    ),
    "fr": set(
        [
            "le",
            "la",
            "les",
            "de",
            "des",
            "un",
            "une",
            "et",
            "en",
            "dans",
            "que",
            "qui",
            "pour",
            "pas",
            "sur",
            "au",
            "avec",
            "ce",
            "il",
            "ne",
            "se",
            "plus",
            "par",
            "je",
            "nous",
            "vous",
            "est",
            "son",
            "ses",
            "aux",
        ]
    ),
    "es": set(
        [
            "el",
            "la",
            "los",
            "las",
            "de",
            "un",
            "una",
            "y",
            "en",
            "que",
            "no",
            "se",
            "con",
            "por",
            "para",
            "es",
            "su",
            "lo",
            "como",
            "más",
            "pero",
            "sus",
            "le",
            "ya",
            "o",
            "este",
            "sí",
            "porque",
            "esta",
            "entre",
        ]
    ),
    "it": set(
        [
            "il",
            "lo",
            "la",
            "i",
            "gli",
            "le",
            "di",
            "un",
            "uno",
            "una",
            "e",
            "che",
            "non",
            "per",
            "con",
            "su",
            "come",
            "più",
            "ma",
            "anche",
            "da",
            "sono",
            "mi",
            "si",
            "nel",
            "alla",
            "dei",
            "delle",
        ]
    ),
    "pt": set(
        [
            "o",
            "a",
            "os",
            "as",
            "de",
            "um",
            "uma",
            "e",
            "que",
            "do",
            "da",
            "em",
            "não",
            "se",
            "com",
            "por",
            "para",
            "mais",
            "mas",
            "como",
            "ao",
            "dos",
            "das",
            "na",
            "no",
            "à",
            "seu",
        ]
    ),
    "nl": set(
        [
            "de",
            "het",
            "een",
            "en",
            "van",
            "te",
            "dat",
            "die",
            "in",
            "is",
            "op",
            "ik",
            "niet",
            "met",
            "zijn",
            "er",
            "maar",
            "om",
            "ook",
            "als",
            "voor",
            "naar",
            "dan",
            "zou",
            "hij",
            "heeft",
        ]
    ),
}


def script_of(codepoint: int) -> str | None:
    if 0x0400 <= codepoint <= 0x04FF:
        return "Cyrillic"
    if 0x4E00 <= codepoint <= 0x9FFF:
        return "CJK-Han"
    if 0x3040 <= codepoint <= 0x30FF:
        return "Japanese-kana"
    if 0xAC00 <= codepoint <= 0xD7A3:
        return "Korean"
    if 0x0600 <= codepoint <= 0x06FF:
        return "Arabic"
    if 0x0370 <= codepoint <= 0x03FF:
        return "Greek"
    if 0x0590 <= codepoint <= 0x05FF:
        return "Hebrew"
    if 0x0900 <= codepoint <= 0x097F:
        return "Devanagari"
    return None


def _content_clean(html: str) -> str:
    html = STYLE_RE.sub(" ", html)
    return WS_RE.sub(" ", TAG_RE.sub(" ", html))


def analyze_content(book: Book) -> dict:
    """Language / script signal over the (pre-read) spine."""
    docs = book.spine
    parts: list[str] = []
    total = 0
    for doc in docs:
        if total >= CAP:
            break
        text = _content_clean(book.docs.get(doc, ""))
        parts.append(text)
        total += len(text)
    if docs and docs[-1] not in docs[: len(parts)]:
        parts.append(_content_clean(book.docs.get(docs[-1], "")))

    text = " ".join(parts)
    # Count scripts over the first 250k letters in a single pass, instead of
    # materializing a list of every letter's codepoint in a book-length string.
    scripts: Counter = Counter()
    total_letters = 0
    for c in text:
        if c.isalpha():
            total_letters += 1
            s = script_of(ord(c))
            if s:
                scripts[s] += 1
            if total_letters >= 250_000:
                break
    nonlatin = sum(scripts.values())
    total_letters = total_letters or 1
    words = WORD_RE.findall(text.lower())[:5000]
    ratios = {
        code: (sum(w in stops for w in words) / len(words) if words else 0.0)
        for code, stops in STOPWORDS.items()
    }
    best = max(ratios, key=lambda c: ratios[c])
    return {
        "lang": book.lang,
        "scripts": dict(scripts),
        "nonlatin": nonlatin,
        "nonlatin_frac": nonlatin / total_letters,
        "ratios": ratios,
        "best": best,
        "nwords": len(words),
        "signature": bool(SIGNATURE_RE.search(text)),
    }


def findings(r: dict) -> list[tuple[str, str]]:
    """Classify a content result into [(category, detail)]; empty = English and clean."""
    out: list[tuple[str, str]] = []
    if r["nonlatin"] >= 150 and r["nonlatin_frac"] > 0.02:
        top = max(r["scripts"], key=lambda s: r["scripts"][s])
        out.append(
            (
                "NON-LATIN SCRIPT",
                f"{r['nonlatin_frac'] * 100:.0f}% {top} ({r['nonlatin']} non-Latin letters)",
            )
        )
    if (
        r["best"] != "en"
        and r["nwords"] >= 400
        and r["ratios"][r["best"]] > 0.06
        and r["ratios"][r["best"]] > 1.3 * r["ratios"]["en"]
    ):
        top3 = ", ".join(
            f"{c}={v:.2f}"
            for c, v in sorted(r["ratios"].items(), key=lambda x: -x[1])[:3]
        )
        out.append(("LATIN-SCRIPT FOREIGN", f"looks {r['best'].upper()} [{top3}]"))
    if r["signature"]:
        out.append(
            ("INJECTION SIGNATURE", "importknig / Книжный импорт signature present")
        )
    return out


def scan_content(path: Path) -> dict:
    """Convenience: load + analyze a single file (used by tests / ad-hoc runs)."""
    return analyze_content(load_book(path))


# ----------------------------------------------------------------------------
# Analyzer: pagenumbers (print page numbers baked into body text)
# ----------------------------------------------------------------------------

INT_RE = re.compile(r"\d{1,4}$")
# The strict roman-numeral grammar lives in pagination.py (the canonical
# home; audit imports it so there is never a second copy to drift -- the
# unification side of the 2026-09-15 "document or unify" box, the copies
# having been byte-identical). History: a character-set match
# ([ivxlcdm]{2,7}) read ordinary words (mid, dim, mix, lid, civil) as page
# numbers, inflating baked-hit counts (reported 2026-09-08). Two gates
# replace it: the numeral must be well-formed (subtractive pairs explicit),
# and its value must stay under 100, because page numbers in roman form do
# not run that high while words do (mix = 1009, civ = 104).
# Block-level elements we track to reconstruct reading order.
BLOCK_TAGS = {
    "p",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "li",
    "td",
    "th",
    "blockquote",
    "section",
    "caption",
    "figcaption",
}

# Tuning, validated by hand against a 3,897-EPUB library (every flagged book and
# the full n>=2 tail inspected). At these values the detector flagged 21 books,
# all true positives; the false-positive tail (experimental footnote-poems,
# scraped web-serial vote counts, placeholder section labels) all fell under
# MIN_BAKED_HITS or MIN_SPAN. Lowering MIN_BAKED_HITS to catch the few remaining
# 3-4 hit books (a localized stray-number patch) starts admitting those.
PROSE_MIN = 120  # a neighbour this long counts as a prose paragraph
RUNHEAD_MIN_REPEAT = 8  # a short block repeated this often is a running header
RUNHEAD_MAX_LEN = 60  # running headers are short
MIN_BAKED_HITS = 5  # below this, a handful of hits is too often coincidence
MIN_SPAN = 0.10  # flagged numbers must cover this fraction of the book (drops
# localized clusters: footnote-poems, scraped comment sections)
MIN_RUN = 1  # ascending run is informative but not gated; the baked test already
# requires genuine sentence interruption, so a short run is not disqualifying


def number_value(text: str) -> int | None:
    """A bare page-number-ish value (1-9999 arabic, or a roman numeral), else None."""
    if INT_RE.fullmatch(text):
        return int(text)
    if 2 <= len(text) <= 7 and ROMAN_RE.fullmatch(text):
        v = roman_value(text)
        return v if v is not None and v < ROMAN_MAX else None
    return None


class _Blocks:
    """Minimal block extractor over html.parser; tracks the innermost block tag
    so each emitted (tag, text) pair is one rendered block in reading order.

    img_before[i] is True when an image (img/svg) appeared between the last
    text before blocks[i] and blocks[i]'s own first text. Used by the ocr
    analyzer to clear paragraphs interrupted by a rendered figure (an inline
    formula or card diagram reads as a mid-sentence split otherwise).
    in_quote[i] is True when blocks[i] was emitted inside a <blockquote>
    (a display quotation legitimately starts and ends mid-sentence). Both are
    ocr-only; pagenumbers ignores them."""

    def __init__(self):
        from html.parser import HTMLParser

        outer = self

        class _P(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.stack: list[str] = []
                self.buf: list[str] = []
                self.img_gap = False  # image seen since the last text content
                self.block_img = False  # img_gap captured at this block's first text
                self.has_text = False

            def handle_starttag(self, tag, attrs):
                del attrs
                if tag in ("img", "image", "svg"):
                    self.img_gap = True
                if tag in BLOCK_TAGS:
                    outer._flush(self)
                    self.stack.append(tag)

            def handle_endtag(self, tag):
                if tag in BLOCK_TAGS:
                    outer._flush(self)
                    # pop only the matching open tag: a stray mis-nested
                    # closer used to pop an unrelated ancestor off the
                    # stack and drop later blocks' in_quote guard
                    if self.stack and self.stack[-1] == tag:
                        self.stack.pop()
                    elif tag in self.stack:
                        idx = len(self.stack) - 1 - self.stack[::-1].index(tag)
                        del self.stack[idx]

            def handle_data(self, data):
                if data.strip():
                    if not self.has_text:
                        self.block_img = self.img_gap
                        self.has_text = True
                    self.img_gap = False
                self.buf.append(data)

        self.blocks: list[tuple[str, str]] = []
        self.img_before: list[bool] = []
        self.in_quote: list[bool] = []
        self._parser = _P()

    def _flush(self, parser):
        text = "".join(parser.buf).strip()
        parser.buf.clear()
        if text:
            tag = parser.stack[-1] if parser.stack else "?"
            self.blocks.append((tag, text))
            self.img_before.append(parser.block_img)
            self.in_quote.append("blockquote" in parser.stack)
        parser.has_text = False
        parser.block_img = False

    def feed(self, html: str):
        self._parser.feed(html)
        self._parser.close()
        self._flush(self._parser)


def analyze_pagenumbers(book: Book) -> dict:
    """Score baked-in page numbers over the (pre-read) spine, skipping nav."""
    blocks: list[tuple[str, str]] = []
    for doc in book.spine:
        if book.nav and doc == book.nav:
            continue
        parser = _Blocks()
        try:
            parser.feed(book.docs.get(doc, ""))
        except Exception:
            continue
        li = sum(1 for t, _ in parser.blocks if t == "li")
        # a doc that is mostly <li> is a TOC / page-list, not body text
        if parser.blocks and li / len(parser.blocks) > 0.5:
            continue
        blocks.extend(parser.blocks)

    text_len = sum(len(t) for _, t in blocks) or 1

    # Running headers / footers / watermarks: short blocks repeated many times.
    freq = Counter(
        t
        for t in (b[1] for b in blocks)
        if len(t) <= RUNHEAD_MAX_LEN and number_value(t) is None
    )
    runheads = {t for t, c in freq.items() if c >= RUNHEAD_MIN_REPEAT}

    hits: list[tuple[int, int]] = []  # (char offset, value)
    examples: list[dict] = []
    offset = 0
    for i, (tag, text) in enumerate(blocks):
        if tag in ("p", "div"):
            v = number_value(text)
            # 1500-2099 are almost always years (chronologies, dated chapters),
            # not page numbers; a real page count rarely reaches them.
            if v is not None and not (1500 <= v <= 2099):
                ptag, ptxt = blocks[i - 1] if i > 0 else ("", "")
                ntag, ntxt = blocks[i + 1] if i + 1 < len(blocks) else ("", "")
                prose_prev = ptag in ("p", "div") and len(ptxt) > PROSE_MIN
                prose_next = ntag in ("p", "div") and len(ntxt) > PROSE_MIN
                if prose_prev or prose_next:
                    prev_runhead = ptxt in runheads
                    next_runhead = ntxt in runheads
                    word_split = (
                        bool(ptxt) and ptxt[-1] == "-" and ptxt[-2:-1].isalpha()
                    )
                    lower_cont = bool(ntxt) and ntxt[0].islower()
                    # the previous body paragraph is unfinished (ends mid-word /
                    # mid-clause), so the number is wedged into a live sentence.
                    prev_unfinished = prose_prev and (
                        ptxt[-1].islower() or ptxt[-1] == ","
                    )
                    baked = (
                        word_split
                        or lower_cont
                        or (prev_unfinished and (prose_next or next_runhead))
                        or (prev_runhead and next_runhead)
                    )
                    if baked:
                        hits.append((offset, v))
                        if len(examples) < 8:
                            examples.append(
                                {"v": text, "prev": ptxt[-60:], "next": ntxt[:60]}
                            )
        offset += len(text)

    vals = [v for _, v in hits]
    if hits:
        span = (hits[-1][0] - hits[0][0]) / text_len
    else:
        span = 0.0
    run = best = 1 if vals else 0
    for i in range(1, len(vals)):
        if vals[i] - vals[i - 1] in (1, 2):
            best += 1
            run = max(run, best)
        else:
            best = 1
    return {
        "n_hits": len(hits),
        "span": span,
        "run": run,
        "watermark": any(
            re.search(r"download|boykma|\.com\b", h, re.IGNORECASE) for h in runheads
        ),
        "examples": examples,
    }


def is_defective(r: dict) -> bool:
    return (
        r["n_hits"] >= MIN_BAKED_HITS and r["span"] >= MIN_SPAN and r["run"] >= MIN_RUN
    )


def scan_pagenumbers(path: Path) -> dict:
    return analyze_pagenumbers(load_book(path))


# ----------------------------------------------------------------------------
# Analyzer: emptytext (empty / no-body-text stubs)
# ----------------------------------------------------------------------------

DEFAULT_MIN_CHARS = 2000  # at or below this: EMPTY (real defect)
DEFAULT_THIN_CHARS = 20000  # below this: THIN (advisory review)
# Monolithic-document floor (phase-1 skill: "roughly 300-500k" chars is where
# readers start refusing). A single content doc at or above this flags.
DEFAULT_MAX_DOC_CHARS = 300_000

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
BOOKMATE_MARKERS = ("bookmate.css", "calibre_bookmarks.txt")

# Partial / placeholder exports: a DRM-locked or sample export leaves most
# chapters as the same tiny "content unavailable" placeholder, so the book
# validates and clears the total-char floor on the strength of one or two real
# chapters (the whole-book char count is fooled). Detect by a known signature,
# or by the same short stub repeated across a large fraction of the spine.
# Seen cases: BookShout ("something went wrong loading... bookshout.com").
_PLACEHOLDER_SIG = re.compile(
    r"bookshout|something went wrong loading|failed to load|"
    r"(content|page|book)\s+(is\s+)?(not available|unavailable|could not be loaded)",
    re.IGNORECASE,
)
PLACEHOLDER_STUB_MIN = 12  # ignore blank / trivial spine docs
PLACEHOLDER_STUB_MAX = 600  # a placeholder stub is short
PLACEHOLDER_MIN_REPEAT = 3  # the same stub across at least this many spine docs
PLACEHOLDER_MIN_FRAC = 0.30  # ...and at least this fraction of the spine

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _visible_text(html: str) -> str:
    """Rendered text: drop script/style, strip tags, decode entities, collapse
    whitespace."""
    from html import unescape

    html = _SCRIPT_STYLE_RE.sub(" ", html)
    text = _TAG_RE.sub(" ", html)
    text = unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _visible_chars(html: str) -> int:
    return len(_visible_text(html))


# Stub identity pools BODY text (the image-carrier fix, 2026-10-06): a
# converter stamps the same head <title> on every shell page, so
# whole-document text welded unrelated docs into a fake stub class (the Great
# Change divider-page misfire, issue #1). An image-carrier rule (empty body
# text, an <img>/<image> present) marks divider pages: furniture, never
# stubs. Mirrored by epub._stub_body_text / epub._stub_is_image_carrier, with
# one deliberate divergence since 2026-11-23: the repair side exempts ANY
# image carrier (placeholder text on an image page never licenses a drop;
# the oceanofpdf cover that read as the stub class), while this audit side
# keeps the empty-text carrier rule so an ad-stamped gutting still reads as
# the placeholder class it is.
_BODY_SPAN_RE = re.compile(r"<body\b[^>]*>(.*)</body>", re.IGNORECASE | re.DOTALL)
_IMAGE_CARRIER_RE = re.compile(r"<(?:img|image)\b", re.IGNORECASE)


def _body_visible_text(html: str) -> str:
    """Visible text of the <body> span (whole document when there is none)."""
    m = _BODY_SPAN_RE.search(html)
    return _visible_text(m.group(1)) if m else _visible_text(html)


def _is_image_carrier(html: str, body_text: str) -> bool:
    """True for a doc with no body text that carries an image element: a
    divider page (furniture), never a stub."""
    return body_text == "" and bool(_IMAGE_CARRIER_RE.search(html))


def analyze_emptytext(book: Book) -> dict:
    """Count visible text across the (pre-read) spine and gather triage signals."""
    texts = book.visible_texts()
    chars = sum(len(t) for t in texts)
    images = sum(1 for n in book.names if n.lower().endswith(IMAGE_EXTS))
    bookmate = any(any(m in n.lower() for m in BOOKMATE_MARKERS) for n in book.names)

    # Partial / placeholder export: a known DRM signature anywhere, or the same
    # short stub repeated across a large fraction of the spine (most chapters
    # replaced by an identical "content unavailable" notice). Blank docs are
    # excluded by PLACEHOLDER_STUB_MIN so well-made books full of small section
    # dividers (each with distinct text) do not trip it. The pool is the BODY
    # text, and image-carrier pages are excluded outright: the four Kobo
    # divider pages of the Great Change carry only a full-bleed <img>, and
    # their identical head <title> used to be the "stub" every one of them
    # matched (offering a --strip-stub-docs that deleted real illustrations).
    sig = any(_PLACEHOLDER_SIG.search(t) for t in texts)
    body_texts = []
    carriers = []
    for d in book.spine:
        doc_html = book.docs.get(d, "")
        body = _body_visible_text(doc_html)
        body_texts.append(body)
        carriers.append(_is_image_carrier(doc_html, body))
    stubs = Counter(
        t
        for t, carrier in zip(body_texts, carriers, strict=True)
        if not carrier and PLACEHOLDER_STUB_MIN <= len(t) <= PLACEHOLDER_STUB_MAX
    )
    stub_n = stubs.most_common(1)[0][1] if stubs else 0
    spine_n = max(1, len(book.spine))
    repeated = (
        stub_n >= PLACEHOLDER_MIN_REPEAT and stub_n / spine_n >= PLACEHOLDER_MIN_FRAC
    )
    return {
        "chars": chars,
        "spine_len": len(book.spine),
        "spine_missing": book.spine_missing,
        "images": images,
        "bookmate": bookmate,
        "placeholder": bool(sig or repeated),
        "placeholder_sig": sig,
        "stub_docs": stub_n,
        "corrupt_n": len(book.corrupt),
        "corrupt_first": book.corrupt[0] if book.corrupt else "",
    }


def classify(r: dict, min_chars: int, thin_chars: int) -> str:
    # A corrupt archive entry reads as empty text; reporting EMPTY here would
    # be the right alarm for the wrong disease. The corruption verdict owns it.
    if r.get("corrupt_n"):
        return "CORRUPT"
    if r["chars"] <= min_chars:
        return "EMPTY"
    if r.get("placeholder"):
        return "PARTIAL"
    if r["chars"] < thin_chars:
        return "THIN"
    return "OK"


def _empty_detail(r: dict) -> str:
    bits = [f"{r['chars']} chars", f"spine {r['spine_len']}", f"{r['images']} images"]
    if r.get("spine_missing"):
        bits.append(
            f"{r['spine_missing']} spine itemref(s) unresolved to archive files"
        )
    if r.get("corrupt_n"):
        bits.append(f"corrupt:{r['corrupt_n']} (first: {r['corrupt_first']})")
    if r["bookmate"]:
        bits.append("bookmate")
    if r.get("placeholder"):
        if r.get("placeholder_sig"):
            bits.append("partial: DRM/placeholder signature")
        else:
            bits.append(
                f"partial: {r['stub_docs']}/{r['spine_len']} identical stub docs"
            )
    return ", ".join(bits)


def scan_emptytext(path: Path) -> dict:
    return analyze_emptytext(load_book(path))


# ----------------------------------------------------------------------------
# Analyzer: monolithic (one spine doc that is far too large)
# ----------------------------------------------------------------------------


# The fixed-layout/image-page thresholds (issue #43), stated where the
# verdict reads them: a spine dominated by full-page image carriers is a
# page-scan book the text battery cannot deep-verify; a DECLARED fixed
# layout is a legitimate format and stays advisory, with the resolution
# signal as the quality line.
_IMAGE_CARRIER_CHARS = 200
_IMAGE_CARRIER_FRACTION = 0.6
_IMAGE_CARRIER_MIN_SPINE = 8
_LOW_RES_WIDTH = 800


_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_NAME_VIEWPORT_RE = re.compile(
    r"(?<![\w:.-])name\s*=\s*[\"\']viewport[\"\']", re.IGNORECASE
)
_META_CONTENT_RE = re.compile(
    r"(?<![\w:.-])content\s*=\s*([\"\'])(.*?)\1", re.IGNORECASE
)


def _meta_declares_pixel_viewport(tag: str) -> bool:
    """A `<meta name=viewport>` whose content declares explicit pixel
    dimensions is the fixed-layout signal (issue #71): EPUB's fixed-layout
    viewport spell is `content="width=1200, height=1600"`, while the
    responsive `content="width=device-width,initial-scale=1"` every
    reflowable HTML5 book cargo-cults is not a layout declaration. The name
    and content attributes are checked independently of their order (the
    prefixed-meta rev-order lesson)."""
    m = _META_CONTENT_RE.search(tag)
    if m is None:
        return False
    value = m.group(2)
    if re.search(r"width\s*=\s*device-width", value, re.IGNORECASE):
        return False
    return bool(
        re.search(r"(?<![\w-])width\s*=\s*\d+", value, re.IGNORECASE)
        and re.search(r"(?<![\w-])height\s*=\s*\d+", value, re.IGNORECASE)
    )


def analyze_imagescan(book: Book) -> dict:
    """The page-scan detector (issue #43): what fraction of the spine is
    full-page image carriers (an <img>/<svg:image> carrying near-no text),
    whether the package declares a fixed layout (`rendition:layout`
    pre-paginated or a viewport meta), and the median page-image width when
    the headers carry dimensions. AZW3-to-EPUB page-scan conversions pass
    the text battery on thin OCR; this names the shape before import."""
    spine_docs = len(book.spine)
    carriers = 0
    pixel_viewports = 0
    widths: list[int] = []
    for doc in book.spine:
        html_text = book.docs.get(doc, "")
        if not html_text:
            continue
        if not re.search(r"<img\b|<image\b", html_text, re.IGNORECASE):
            continue
        if _visible_chars(_body_visible_text(html_text)) >= _IMAGE_CARRIER_CHARS:
            continue
        carriers += 1
        # the viewport meta names the page's own layout: it is a
        # fixed-layout signal only on the carrier docs themselves, only
        # when it declares pixel dimensions (issue #71: a responsive
        # `width=device-width` meta is reflowable markup), and only when a
        # majority of the carriers declare it (one pixel-viewport cover
        # plate in a reflowable book is not a fixed-layout declaration)
        for meta_m in _META_TAG_RE.finditer(html_text):
            tag = meta_m.group(0)
            if _META_NAME_VIEWPORT_RE.search(tag) and _meta_declares_pixel_viewport(
                tag
            ):
                pixel_viewports += 1
                break
        doc_dir = os.path.dirname(doc)
        img_its = re.finditer(
            r"<img\b[^>]*(?<![\w:.-])src\s*=\s*([\"'])(.*?)\1",
            html_text,
            re.IGNORECASE,
        )
        image_its = re.finditer(
            r"<image\b[^>]*(?<![\w:.-])(?:xlink:)?href\s*=\s*([\"'])(.*?)\1",
            html_text,
            re.IGNORECASE,
        )
        for im in list(img_its) + list(image_its):
            # the cover analyzer's shape: percent-decoded, fragment-less,
            # backslash-normalized, matched against the archive spelling
            target = _pct_decode(im.group(2).split("#", 1)[0])
            if not target:
                continue
            resolved = os.path.normpath(f"{doc_dir}/{target}" if doc_dir else target)
            resolved = resolved.replace("\\", "/")
            dims = book.image_dims.get(resolved)
            if dims is None:
                continue
            widths.append(dims[0])
            break
    fraction = (carriers / spine_docs) if spine_docs else 0.0
    median_w = 0
    if widths:
        ws = sorted(widths)
        median_w = ws[len(ws) // 2]
    # The viewport spelling elevates only when the carriers dominate the
    # spine (the same dominance the IMAGE-PAGE flag demands) AND a majority
    # of them declare pixel dimensions: one pixel-viewport cover plate in a
    # reflowable book is neither a fixed layout nor a page scan (issue #71).
    viewport_majority = (
        carriers > 0
        and pixel_viewports * 2 >= carriers
        and fraction >= _IMAGE_CARRIER_FRACTION
    )
    return {
        "spine_docs": spine_docs,
        "carriers": carriers,
        "carrier_frac": fraction,
        "fixed_layout": viewport_majority or _declared_pre_paginated(book),
        "median_width": median_w,
    }


def _declared_pre_paginated(book: Book) -> bool:
    if book.opf is None:
        return False
    for meta in book.opf.iter():
        if meta.tag.split("}")[-1] != "meta":
            continue
        if (meta.get("property") or "").lower() != "rendition:layout":
            continue
        if (meta.text or "").strip().lower() == "pre-paginated":
            return True
    return False


def analyze_monolithic(book: Book) -> dict:
    """Find the largest single content document, in characters.

    Monolithic documents are invisible to emptytext (whole-book volume, not
    per-doc shape) and to epubcheck (which never sees renderer memory limits):
    a "clean" 30M-char dictionary that will not render past a point on real
    readers. Reuses the shared visible_texts() cache, so this adds no second
    decompression pass.
    """
    texts = book.visible_texts()
    worst_i = max(range(len(texts)), key=lambda i: len(texts[i]), default=None)
    return {
        "max_doc_chars": len(texts[worst_i]) if worst_i is not None else 0,
        "worst_doc": book.spine[worst_i] if worst_i is not None else "",
        "spine_len": len(book.spine),
    }


def is_monolithic(r: dict, max_doc_chars: int) -> bool:
    """Flag only at or above the threshold; high-but-under stays silent
    (advisory silence, like THIN)."""
    return r["max_doc_chars"] >= max_doc_chars


def scan_monolithic(path: Path) -> dict:
    return analyze_monolithic(load_book(path))


# ----------------------------------------------------------------------------
# Analyzer: completeness (the phase-1 spot-check: does the book reach its end?)
# ----------------------------------------------------------------------------

# A spine doc at or above this many visible chars is real content; under it is
# front/back matter (title pages, colophons) or furniture.
PROSE_DOC_MIN_CHARS = 400
SPOT_CHARS = 120  # opening/closing excerpt length per sampled doc
# A book this far unreadable (corrupt entries + unresolved itemrefs against
# all spine itemrefs) draws the advisory, though it never fails a run.
COMPLETENESS_UNREADABLE_FLAG = 0.10

# Trailing-ToC detection, tuned on the 2026-09-10 Redwall run: Lord
# Brocktree's trailing ToC is a 520-char link list sitting AFTER a real
# Epilogue doc, while Mattimeo's final doc carries chapter headings with real
# prose after every one of them and must never classify as a ToC. A ToC page
# is dense with short link lines and carries no real paragraphs.
TRAILING_TOC_MIN_BLOCKS = 4  # fewer lines is a colophon or pager, not a ToC
TRAILING_TOC_SHORT_MAX = 100  # a chapter-heading line is short
TRAILING_TOC_SHORT_FRAC = 0.75  # most lines are short
TRAILING_TOC_LONG_BLOCK = 400  # a real paragraph runs longer than any ToC line
TRAILING_TOC_LINK_FRAC = 0.5  # at least half the lines carry a link

_TOC_BLOCK_SPLIT_RE = re.compile(r"</(?:p|div|li|h[1-6]|td)>", re.IGNORECASE)
_A_TAG_RE = re.compile(r"<a[\s>]", re.IGNORECASE)


def _trailing_toc(html_src: str) -> bool:
    """Is this document a chapter list? Short link lines dominate and no
    block runs to paragraph length; a heading followed by real prose (the
    Mattimeo split-doc case) keeps a document out."""
    body = _SCRIPT_STYLE_RE.sub(" ", html_src)
    blocks: list[str] = []
    for chunk in _TOC_BLOCK_SPLIT_RE.split(body):
        text = _visible_text(chunk)
        if text:
            blocks.append(text)
    if len(blocks) < TRAILING_TOC_MIN_BLOCKS:
        return False
    short = sum(1 for b in blocks if len(b) <= TRAILING_TOC_SHORT_MAX)
    if short / len(blocks) < TRAILING_TOC_SHORT_FRAC:
        return False
    if any(len(b) > TRAILING_TOC_LONG_BLOCK for b in blocks):
        return False
    links = len(_A_TAG_RE.findall(body))
    return links >= len(blocks) * TRAILING_TOC_LINK_FRAC


def analyze_completeness(book: Book) -> dict:
    """The phase-1 completeness spot-check, over the (pre-read) spine.

    Reports the shape a human needs in order to judge "does this book reach
    its end": the prose-doc count against the spine, opening/closing excerpts
    of the first/middle/last prose doc, a trailing-ToC classification of the
    final doc, and the fraction of spine docs that could not be read at all
    (corrupt entries plus unresolved itemrefs). A trailing ToC is book
    furniture: it is excluded from the prose sampling so the closing excerpt
    comes from the real back matter (Lord Brocktree's Epilogue, not its
    520-char ToC). Reuses the shared visible_texts() cache: no second pass.
    """
    texts = book.visible_texts()
    spine_n = len(book.spine)
    trailing = ""
    if spine_n >= 2 and _trailing_toc(book.docs.get(book.spine[-1], "")):
        trailing = book.spine[-1]
    prose = [
        (book.spine[i], texts[i])
        for i in range(spine_n)
        if len(texts[i]) >= PROSE_DOC_MIN_CHARS and book.spine[i] != trailing
    ]
    corrupt_set = set(book.corrupt)
    unreadable = (
        sum(1 for i in range(spine_n) if not texts[i] and book.spine[i] in corrupt_set)
        + book.spine_missing
    )
    blank_docs = sum(
        1 for i in range(spine_n) if not texts[i] and book.spine[i] not in corrupt_set
    )
    spots: list[dict] = []
    if prose:
        picks = sorted({0, len(prose) // 2, len(prose) - 1})
        spots = [
            {
                "doc": prose[i][0],
                "chars": len(prose[i][1]),
                "opens": prose[i][1][:SPOT_CHARS],
                "ends": prose[i][1][-SPOT_CHARS:],
            }
            for i in picks
        ]
    total = spine_n + book.spine_missing
    return {
        "spine_docs": spine_n,
        "spine_missing": book.spine_missing,
        "prose_docs": len(prose),
        "unreadable": unreadable,
        "unreadable_frac": (unreadable / total) if total else 0.0,
        "blank_docs": blank_docs,
        "trailing_toc": trailing,
        "spots": spots,
    }


def scan_completeness(path: Path) -> dict:
    return analyze_completeness(load_book(path))


def analyze_shell(book: Book) -> dict:
    """The shell-book detector (the 2026-11-04 Wandering Inn diagnosis):
    what fraction of the manifest's content hrefs name files the archive
    does not contain. The loader's `spine_missing` already counts the
    itemrefs that could not resolve; a high fraction on a book that still
    opens means the converter wrote the series-wide manifest and shipped a
    sliver of the archive -- 738 and 736 manifest items missing of 755 and
    752 on the two shells. Re-source territory: no repair can fabricate
    the missing files, and the spine guard correctly refuses to drop them.

    The delim-recoverable slice (`spine_missing_delim`, issue #26) is NOT
    missing content: the file is in the archive and the raw #/? in the
    href is what defeats resolution. The shell verdict runs on the
    GENUINE fraction (missing minus recoverable) -- the Elminster shape
    (36 of 38 hrefs defeated, all 36 files shipped) read as a shell and
    said re-source while the repair was one encode away. Advisory by
    contract, like completeness."""
    spine_n = len(book.spine)
    missing = book.spine_missing
    delim = book.spine_missing_delim
    genuine = max(0, missing - delim)
    # the denominator is resolved + missing (the manifest the book claims),
    # not the resolved spine alone: on a shell the resolved spine is the
    # sliver (14 of 752), so a spine-only denominator read shells at over
    # 100% (the 2026-11-04 display quirk, fixed v1.0.0)
    total = spine_n + missing
    frac = (missing / total) if total else 0.0
    return {
        "spine_docs": spine_n,
        "missing": missing,
        "manifest_total": total,
        "missing_frac": frac,
        "delim_recoverable": delim,
        "genuine_missing": genuine,
        "genuine_frac": (genuine / total) if total else 0.0,
    }


def _shell_dir(r: dict) -> tuple[bool, str, list[str]]:
    lines = [
        f"spine {r['spine_docs']}, manifest-missing {r['missing']} "
        f"({r['missing_frac'] * 100:.0f}%)"
    ]
    status = "OK"
    if r["spine_docs"] and r["genuine_frac"] >= 0.5:
        status = (
            "SHELL: the manifest names files the archive never carried; "
            "re-source, never repair"
        )
    elif r["delim_recoverable"]:
        status = (
            f"ADVISORY: {r['delim_recoverable']} of the missing hrefs resolve "
            "once their raw #/? are percent-encoded (the files are shipped); "
            "--encode-ref-delims territory, not re-source"
        )
    return (False, status, lines)


def analyze_a11y(book: Book) -> dict:
    """The advisory accessibility analyzer (issue #70 item 5, the
    Calibre polish check's a11y slice, narrowed to what a text scan can
    honestly answer): images missing alt text (decorative roles and
    aria-hidden excluded), documents with no lang/xml:lang on their root,
    the EPUB accessibility metadata's absence, and the link-hygiene
    shapes a string check can name (empty href, root-absolute href).
    Advisory by contract like completeness and the shell: it never flags
    a book and never moves an exit code -- the numbers are a human's
    judgment material, not a repair queue."""
    no_alt = 0
    imgs = 0
    no_lang_docs: list[str] = []
    empty_hrefs = 0
    root_absolute = 0
    doc_surfaces: list[tuple[str, str]] = [(d, book.docs[d]) for d in book.spine]
    doc_surfaces += list(book.extra_docs.items())
    for doc, text in doc_surfaces:
        for m in _A11Y_IMG_TAG_RE.finditer(text):
            attrs = m.group(1)
            imgs += 1
            if not _A11Y_DECORATIVE_RE.search(attrs) and not _A11Y_ALT_RE.search(attrs):
                no_alt += 1
        for m in _A11Y_HREF_RE.finditer(text):
            v = m.group(2)
            if v == "":
                empty_hrefs += 1
            elif v.startswith("/"):
                root_absolute += 1
        hm = _A11Y_HTML_ROOT_RE.search(text)
        if hm is not None and not re.search(
            r"""\b(?:xml:)?lang\s*=""", hm.group(1), re.IGNORECASE
        ):
            no_lang_docs.append(doc)
    # the EPUB accessibility metadata lives in the parsed OPF: the schema:
    # prefixed property elements, namespace folded away by the local name
    has_access_meta = False
    if book.opf is not None:
        for el in book.opf.iter():
            if not isinstance(el.tag, str):
                continue
            # the EPUB a11y metadata spells the property in two shapes: a
            # meta whose `property` attribute names it (EPUB 3) or an
            # element whose own tag is the property name
            props = [el.tag.rsplit("}", 1)[-1]]
            if el.get("property"):
                props.append(el.get("property").rsplit(":", 1)[-1])
            if any(pv in ("accessMode", "accessibilityFeature") for pv in props):
                has_access_meta = True
                break
    return {
        "imgs": imgs,
        "no_alt": no_alt,
        "docs_without_lang": no_lang_docs,
        "empty_hrefs": empty_hrefs,
        "root_absolute_hrefs": root_absolute,
        "has_accessibility_metadata": has_access_meta,
    }


def _a11y_dir(r: dict) -> tuple[bool, str, list[str]]:
    findings: list[str] = []
    if r["no_alt"]:
        findings.append(
            f"{r['no_alt']}/{r['imgs']} images carry no alt attribute "
            "(decorative roles excluded)"
        )
    if r["docs_without_lang"]:
        names = ", ".join(r["docs_without_lang"][:3])
        more = (
            f" (+{len(r['docs_without_lang']) - 3} more)"
            if len(r["docs_without_lang"]) > 3
            else ""
        )
        findings.append(f"documents with no lang/xml:lang on the root: {names}{more}")
    if not r["has_accessibility_metadata"]:
        findings.append("no schema:accessMode/accessibilityFeature metadata in the OPF")
    if r["empty_hrefs"]:
        findings.append(f'{r["empty_hrefs"]} empty href="" references')
    if r["root_absolute_hrefs"]:
        findings.append(
            f'{r["root_absolute_hrefs"]} root-absolute href="/..." references'
        )
    status = "ADVISORY" if findings else "OK"
    return (False, status, findings)


def scan_a11y(path: Path) -> dict:
    return analyze_a11y(load_book(path))


def _completeness_dir(r: dict) -> tuple[bool, str, list[str]]:
    """Advisory by contract: the archive, spine, and emptytext verdicts own
    the flags; completeness reports the shape a human judges."""
    lines = [
        f"prose {r['prose_docs']}/{r['spine_docs']} spine docs, "
        f"unreadable {r['unreadable']} ({r['unreadable_frac'] * 100:.0f}%)"
    ]
    status = "OK"
    if r["trailing_toc"]:
        lines.append(f"trailing ToC: {r['trailing_toc']}")
        status = "ADVISORY"
    elif r["unreadable_frac"] >= COMPLETENESS_UNREADABLE_FLAG:
        status = "ADVISORY"
    if r["blank_docs"]:
        lines.append(f"{r['blank_docs']} spine doc(s) present but blank")
    lines += [f"{s['doc']}: [{s['opens']}] ... [{s['ends']}]" for s in r["spots"]]
    return (False, status, lines)


# ----------------------------------------------------------------------------
# Analyzer: cover wiring (advisory; the EPUB3 slice of the ruled hybrid)
# ----------------------------------------------------------------------------


def analyze_cover(book: Book) -> dict:
    """The cover-wiring audit slice (v0.44.0, the EPUB3 half of the ruled
    hybrid). Reads the package's own cover wiring, never the images:
    EPUB2's <meta name="cover" content=...> (dangling when the content
    names no manifest id -- fix_cover_meta's repair class), EPUB3's
    properties~="cover-image" manifest item (absent on books that never
    got one), and whether the named cover file actually exists in the
    archive. Advisory by contract: every class here is wiring opinion,
    not schema damage; the exit code never moves."""
    out = {
        "epub2_meta": None,
        "epub2_dangling": False,
        "epub3_item": None,
        "epub3_declared": False,
        "cover_file": None,
        "cover_file_absent": False,
    }
    if book.opf is None:
        return out
    manifest: dict[str, tuple[str, bool]] = {}
    cover_prop_id = None
    for it in book.opf.iter(OPF_NS + "item"):
        item_id, href = it.get("id"), it.get("href")
        if not item_id or not href:
            continue
        props = (it.get("properties") or "").split()
        manifest[item_id] = (href, "cover-image" in props)
        if "cover-image" in props:
            cover_prop_id = item_id
    # EPUB2: the legacy <meta name="cover" content="ID"/>.
    for meta in book.opf.iter():
        if meta.tag.split("}")[-1] != "meta":
            continue
        if (meta.get("name") or "").lower() == "cover":
            content_id = meta.get("content") or ""
            out["epub2_meta"] = content_id
            out["epub2_dangling"] = bool(content_id) and content_id not in manifest
            break
    # EPUB3: the properties declaration.
    if cover_prop_id is not None:
        href, _ = manifest[cover_prop_id]
        out["epub3_declared"] = True
        out["epub3_item"] = cover_prop_id
        out["cover_file"] = href
    elif out["epub2_meta"] and not out["epub2_dangling"]:
        out["cover_file"] = manifest[out["epub2_meta"]][0]
    if out["cover_file"]:
        # resolve against the OPF's directory, percent-decoded, fragment-
        # less -- the same shape the loader resolves spine hrefs with
        base = os.path.dirname(book.opf_path)
        target = _pct_decode(out["cover_file"].split("#", 1)[0])
        resolved = os.path.normpath(f"{base}/{target}" if base else target).replace(
            "\\", "/"
        )
        out["cover_file_absent"] = resolved not in set(book.names)
    return out


def _cover_dir(r: dict) -> tuple[bool, str, list[str]]:
    lines: list[str] = []
    if r["epub2_dangling"]:
        lines.append(f"EPUB2 cover meta names no manifest id ({r['epub2_meta']!r})")
    if r["epub3_declared"]:
        lines.append(f"EPUB3 cover-image property on item {r['epub3_item']!r}")
    elif r["epub2_meta"] is None and not r["epub3_declared"]:
        lines.append("no cover wiring (neither EPUB2 meta nor EPUB3 property)")
    if r["cover_file_absent"]:
        lines.append(f"cover file absent from the archive ({r['cover_file']!r})")
    wired = bool(r["epub2_meta"]) or r["epub3_declared"]
    status = (
        "OK"
        if (wired and not r["epub2_dangling"] and not r["cover_file_absent"])
        else "ADVISORY"
    )
    return (False, status, lines)


def _cover_sections(advisory) -> int:
    """Print the cover-wiring advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}COVER WIRING ({len(advisory)} to eyeball;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            _p, _s, lines = _cover_dir(r)
            for ln in lines:
                print(f"    {ln}")
        print()
        print(
            f"{YELLOW}{BOLD}cover DONE{RESET}: wiring opinions, never a failure;"
            f" --fix-cover repairs the EPUB2 half."
        )
        return 0
    print(f"{GREEN}{BOLD}cover CLEAN{RESET}: every book's cover wiring resolves.")
    return 0


# ----------------------------------------------------------------------------
# Analyzer: NCX<->nav drift (advisory; structural diff only, never synthesis)
# ----------------------------------------------------------------------------


def _toc_labels_from_nav(nav_html: str) -> list[tuple[str, str]]:
    """(label, target) pairs from an EPUB3 nav toc document, in order."""
    pairs: list[tuple[str, str]] = []
    for m in re.finditer(
        r"<a\s[^>]*href\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
        nav_html,
        re.IGNORECASE | re.DOTALL,
    ):
        label = _visible_text(m.group(2))
        pairs.append((label, m.group(1).strip()))
    return pairs


def _toc_points_from_ncx(ncx: str) -> list[tuple[str, str]]:
    """(label, target) pairs from an NCX navMap, in document order."""
    pairs: list[tuple[str, str]] = []
    for np in re.finditer(r"<navPoint\b.*?</navPoint>", ncx, re.IGNORECASE | re.DOTALL):
        body = np.group(0)
        lm = re.search(r"<text[^>]*>(.*?)</text>", body, re.IGNORECASE | re.DOTALL)
        cm = re.search(
            r"<content[^>]+src\s*=\s*[\"']([^\"']+)[\"']",
            body,
            re.IGNORECASE,
        )
        label = _visible_text(lm.group(1)) if lm else ""
        pairs.append((label, cm.group(1).strip() if cm else ""))
    return pairs


def analyze_tocdrift(book: Book) -> dict:
    """The NCX<->nav drift detector (v0.44.0): a structural diff of the
    two tables of contents an EPUB 3 book may carry -- the EPUB2 NCX
    navMap and the EPUB3 nav document -- reported as which entries each
    side is missing and which labels disagree. Advisory by contract and
    audit-only: ToC synthesis is out of the repair charter permanently,
    so the detector's product is a decision for a human (or the
    acquisition manifest's decisions_needed), never a rewrite. Books
    without both sides report 'no comparison possible' (clean)."""
    out = {
        "ncx_points": 0,
        "nav_entries": 0,
        "missing_in_nav": [],
        "missing_in_ncx": [],
        "label_mismatches": [],
    }
    if book.opf is None:
        return out
    # the nav document may sit outside the spine; the loader read it for
    # the ToC accounting either way
    nav_html = book.nav_html or (book.docs.get(book.nav, "") if book.nav else "")
    if not (book.ncx and nav_html):
        return out
    ncx_pairs = _toc_points_from_ncx(book.ncx)
    nav_pairs = _toc_labels_from_nav(nav_html)
    out["ncx_points"] = len(ncx_pairs)
    out["nav_entries"] = len(nav_pairs)
    # keyed on the full link target, fragment included: the two formats
    # agree chapter by chapter, and a navPoint whose NCX target carries
    # #two while the nav link points at the bare file IS drift. (A
    # same-target different-label pair is drift in wording only, and is
    # reported as a label mismatch.)
    ncx_by_target: dict[str, str] = {}
    for label, target in ncx_pairs:
        ncx_by_target.setdefault(target, label)
    nav_by_target: dict[str, str] = {}
    for label, target in nav_pairs:
        nav_by_target.setdefault(target, label)
    for target, label in ncx_by_target.items():
        if target not in nav_by_target:
            out["missing_in_nav"].append((label, target))
        elif nav_by_target[target] != label:
            out["label_mismatches"].append((target, label, nav_by_target[target]))
    for target, label in nav_by_target.items():
        if target not in ncx_by_target:
            out["missing_in_ncx"].append((label, target))
    return out


def _tocdrift_dir(r: dict) -> tuple[bool, str, list[str]]:
    if not r["ncx_points"] or not r["nav_entries"]:
        return (False, "OK", ["no NCX<->nav comparison possible (one side absent)"])
    lines = []
    if r["missing_in_nav"]:
        lines.append(
            f"{len(r['missing_in_nav'])} NCX point(s) absent from the nav toc"
            f" (e.g. {r['missing_in_nav'][0][1]!r})"
        )
    if r["missing_in_ncx"]:
        lines.append(
            f"{len(r['missing_in_ncx'])} nav entr(ies) absent from the NCX"
            f" (e.g. {r['missing_in_ncx'][0][1]!r})"
        )
    if r["label_mismatches"]:
        lines.append(
            f"{len(r['label_mismatches'])} label mismatch(es)"
            f" (e.g. {r['label_mismatches'][0][1]!r} vs {r['label_mismatches'][0][2]!r})"
        )
    return (False, "ADVISORY" if lines else "OK", lines)


def _tocdrift_sections(advisory) -> int:
    """Print the drift advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}NCX<->NAV DRIFT ({len(advisory)} to eyeball;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            _p, _s, lines = _tocdrift_dir(r)
            for ln in lines:
                print(f"    {ln}")
        print()
        print(
            f"{YELLOW}{BOLD}tocdrift DONE{RESET}: the diff is a human decision;"
            f" ToC synthesis is out of charter permanently."
        )
        return 0
    print(f"{GREEN}{BOLD}tocdrift CLEAN{RESET}: no dual-ToC drift found.")
    return 0


# ----------------------------------------------------------------------------
# Analyzer: archive corruption (always on; owns the "empty body" story)
# ----------------------------------------------------------------------------


def analyze_corrupt(book: Book) -> dict:
    """Archive entries whose full read failed (bad CRC, truncated stream), plus
    entries declared encrypted (DRM) under their own status.

    Reported as its own verdict in every mode — a corrupt entry decompresses
    to nothing, and letting emptytext call that EMPTY mislabels a damaged
    archive as a content-less stub (the phase-1 re-source advice that follows
    from EMPTY would then aim at the wrong disease). Encryption.xml's font
    obfuscation entries are reported separately: readable ones are benign
    publisher embedding (OBFUSCATED advisory), an unreadable one is a broken
    font (damage), and only the non-obfuscation algorithms imply DRM.
    """
    drm_n = sum(1 for n in book.encrypted if n not in book.obfuscated_declared)
    return {
        "n": len(book.corrupt),
        "first": book.corrupt[0] if book.corrupt else "",
        "encrypted_n": len(book.encrypted),
        "encrypted_first": book.encrypted[0] if book.encrypted else "",
        "encrypted_drm_n": drm_n,
        "obfuscated_n": len(book.obfuscated),
        "obfuscated_first": book.obfuscated[0] if book.obfuscated else "",
        "dup_entries": book.dup_entries,
    }


def _archive_owns_body(r: dict) -> bool:
    """True when the archive verdict owns the book's body-text story: a
    corrupt entry decompresses to nothing and DRM-encrypted spine docs read
    as empty text, so emptytext/completeness would report the wrong disease
    (an EMPTY verdict beside the ENCRYPTED skip)."""
    return bool(r["n"]) or bool(r["encrypted_drm_n"])


def _corrupt_verdict(r: dict) -> tuple[bool, str, list[str]]:
    if r.get("encrypted_n") and not r.get("encrypted_drm_n"):
        # every unreadable declared entry is font-obfuscation: a broken
        # font, not a business model. Damage; the re-source advice is right.
        return (
            True,
            "CORRUPT",
            [
                f"unreadable obfuscated font(s): {r['encrypted_n']} "
                f"(first: {r['encrypted_first']}): broken, not DRM; re-source"
            ],
        )
    if r.get("encrypted_n"):
        lines = []
        if r.get("n"):
            lines.append(
                f"corrupt:{r['n']} (first: {r['first']}): damaged archive; re-source"
            )
        lines.append(
            f"encrypted:{r['encrypted_drm_n']} (first: {r['encrypted_first']})"
            ": DRM-protected; not repairable, skip"
        )
        return (
            True,
            "ENCRYPTED" if not r.get("n") else "CORRUPT",
            lines,
        )
    if r.get("n"):
        lines = [f"corrupt:{r['n']} (first: {r['first']}): damaged archive; re-source"]
        if r.get("dup_entries"):
            lines.append(
                f"duplicate entries: {r['dup_entries']} (zip resolves last-wins; "
                "which copy wins is undefined)"
            )
        return (
            True,
            "CORRUPT",
            lines,
        )
    if r.get("obfuscated_n"):
        return (
            False,
            "OBFUSCATED",
            [
                f"obfuscated font(s): {r['obfuscated_n']} "
                f"(first: {r['obfuscated_first']}): publisher embedding, "
                "readable; benign"
            ],
        )
    return (False, "OK", [])


# ----------------------------------------------------------------------------
# Analyzer: spine integrity (ToC bloat vs a true fragment)
# ----------------------------------------------------------------------------


def spine_integrity(book: Book) -> dict:
    """Classify absent ToC/NCX targets.

    The official Wandering Inn builds ship series-wide ToC manifests (~750
    references vs 14-19 real content docs): `convention` when the absent
    count is ~= the reference count and the present docs' chapter span is
    consecutive — reported, never flagged. A broken span means the book is
    missing part of itself: `fragment`, flagged. Unnumbered or absent==0
    cases are `ok`/`unknown` (silent or advisory).
    """
    absent, refs = book.toc_absent, book.toc_refs
    if absent == 0:
        return {"class": "ok", "refs": refs, "absent": 0}
    if not book.spine:
        # a spineless book has no span to judge; it used to fall through to
        # nums[0] and IndexError the whole library/directory run
        return {"class": "unknown", "refs": refs, "absent": absent}
    nums = []
    for doc in book.spine:
        found = re.findall(r"\d+", doc.rsplit("/", 1)[-1])
        if not found:
            return {"class": "unknown", "refs": refs, "absent": absent}
        nums.append(int(found[-1]))
    nums = sorted(set(nums))  # part1a/part1b carries ONE chapter number, not two
    span = (
        "consecutive" if nums == list(range(nums[0], nums[0] + len(nums))) else "broken"
    )
    if refs >= 20 and absent >= refs * 0.9 and span == "consecutive":
        return {"class": "convention", "refs": refs, "absent": absent}
    if span == "broken":
        return {"class": "fragment", "refs": refs, "absent": absent}
    return {"class": "unknown", "refs": refs, "absent": absent}


def _spine_verdict(r: dict) -> tuple[bool, str, list[str]]:
    if r["class"] == "fragment":
        return (
            True,
            "FRAGMENT",
            [f"toc {r['refs']} refs, {r['absent']} absent: span broken"],
        )
    if r["class"] == "convention":
        return (
            False,
            "ADVISORY",
            [
                f"toc {r['refs']} refs, {r['absent']} absent (series-wide manifest convention)"
            ],
        )
    return (
        False,
        "ADVISORY",
        [f"toc {r['refs']} refs, {r['absent']} absent (unjudgeable span)"],
    )


# ----------------------------------------------------------------------------
# Analyzer: ocr (OCR/conversion-damaged prose)
# ----------------------------------------------------------------------------

# Tuning, validated by hand against a 4,605-EPUB library: every book passing
# the joint gate was inspected via its split examples. At these values the
# detector flagged 105 books; 104 were confirmed damage (line-wrap and
# page-break splits, double-spaced OCR text, running headers wedged into
# sentences), with one borderline residue (a book whose display quotes are
# publisher-styled plain <p>s, indistinguishable from damage without CSS).
# The motivating case: a damaged Jingo EPUB measured 80 mid-sentence splits
# where a clean edition of the same text measured 0.
#
# Known misses, by design: damage whose signature is word TRUNCATION ("which
# bel[ong] to western Spain") or whitespace corruption rather than paragraph
# splitting, and low-grade split damage that lands in the same func_frac band
# as literary stream-of-consciousness (Gulag Archipelago at 0.243 vs. The
# Sound and the Fury at 0.242: no threshold separates them).
OCR_MIN_PARAS = 50  # below this the rate is noise, not a signal
OCR_MIN_SPLITS = 10  # absolute floor; a handful of splits is coincidence
OCR_FLAG_RATE = 0.010  # splits per prose paragraph; FLAG at or above
OCR_FUNC_MIN = 0.25  # see func_frac below

# A split only counts when one side is a substantial prose block (reuses the
# pagenumbers notion of prose), so verse and dialogue beats -- short lines that
# legitimately end unpunctuated and start lowercase -- do not accumulate.
_OCR_PROSE_MIN = PROSE_MIN

# Residual false-positive guards, each from a class found in the validation
# sweep. A back-of-book index rendered as <p> blocks reads as a wall of
# unpunctuated lowercase runs ("See also" is its near-universal signature).
# An epistolary sign-off is a dangling sub-40-char fragment with no terminal
# punctuation ("in which hope I rest," / "respected sir,"). A display equation
# set as text is mostly non-alphabetic ("the equation" / "y2 + y = x3 - x ?")
# and renders fine on its own line.
_OCR_INDEX_RE = re.compile(r"\bSee also\b")
_OCR_INDEX_MIN_BLOCKS = 3
_OCR_TAIL_MIN = 40
_OCR_TERMINALS = ".!?\"'’”…)"
_OCR_ALPHA_MIN = 0.5


def _alpha_density(text: str) -> float:
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 0.0
    return sum(c.isalpha() for c in chars) / len(chars)


# The style-vs-damage discriminator. Deliberately unpunctuated literary prose
# (Fosse's Septology, Evaristo's "Girl, Woman, Other", Kingsnorth's "The Wake")
# racks up enormous split rates, but its paragraphs end at CLAUSE boundaries;
# conversion damage splits at line-wrap/page-break positions, so the fragment
# ends on a function word ("sat the disembodied" / "heads who were..."). On the
# reference library, style books measured func_frac <= 0.11 and every hand-
# confirmed damage case >= 0.26, so 0.25 separates cleanly. A small closed
# function-word set, same spirit as the content analyzer's stopword votes --
# not a dictionary.
OCR_FUNC_WORDS = frozenset(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "but",
        "of",
        "to",
        "in",
        "on",
        "at",
        "by",
        "with",
        "for",
        "from",
        "as",
        "that",
        "this",
        "these",
        "those",
        "his",
        "her",
        "their",
        "its",
        "my",
        "your",
        "our",
        "was",
        "were",
        "is",
        "are",
        "be",
        "been",
        "being",
        "had",
        "has",
        "have",
        "he",
        "she",
        "they",
        "it",
        "we",
        "you",
        "i",
        "not",
        "no",
        "so",
        "if",
        "when",
        "than",
        "then",
        "who",
        "whom",
        "which",
        "into",
        "onto",
        "over",
        "under",
        "between",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "up",
        "down",
        "out",
        "off",
        "very",
        "more",
        "most",
        "some",
        "any",
        "each",
        "every",
        "either",
        "neither",
    ]
)

# En-dash embedded inside a word: OCR reads a hyphen as U+2013 ("bottom–feedin'").
EN_DASH_WORD_RE = re.compile(r"[A-Za-z]–[A-Za-z]")
# Doubled opening quote: an opening single quote re-recognized before a
# dialogue contraction ("' 'Course"). Straight or curly. The first quote must
# follow whitespace: a closing quote hugs the word before it, so this stays
# blind to legitimate close-then-open sequences ("...said.' 'No...") that
# single-quote-dialogue books produce constantly.
DOUBLED_QUOTE_RE = re.compile(r"(?<=\s)['‘]\s+['‘’]\w")
# A space-stripped proper-noun compound: CamelCase with 2+ humps
# ("AnkhMorpork"); only damage when the hyphenated form also appears.
_CAMEL_RE = re.compile(r"\b[A-Z][a-z]+(?:[A-Z][a-z]+)+\b")
_HUMP_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")


def analyze_ocr(book: Book) -> dict:
    """Score OCR/conversion damage over the (pre-read) spine, skipping nav.

    Primary signal: mid-sentence paragraph splits -- a prose block ends without
    terminal punctuation (last char a lowercase letter or comma) and the next
    prose block starts lowercase. Splits are only paired within one spine doc;
    chapter-file boundaries never produce a pair, and a pair interrupted by a
    rendered image (inline formula, card diagram) is cleared."""
    paras = 0
    splits = 0
    func_splits = 0
    examples: list[dict] = []
    for doc in book.spine:
        if book.nav and doc == book.nav:
            continue
        parser = _Blocks()
        try:
            parser.feed(book.docs.get(doc, ""))
        except Exception:
            continue
        li = sum(1 for t, _ in parser.blocks if t == "li")
        # a doc that is mostly <li> is a TOC / page-list, not body text
        if parser.blocks and li / len(parser.blocks) > 0.5:
            continue
        # a back-of-book index rendered as <p> blocks is not body text either
        if (
            sum(1 for _, t in parser.blocks if _OCR_INDEX_RE.search(t))
            >= _OCR_INDEX_MIN_BLOCKS
        ):
            continue
        paras += sum(1 for t, _ in parser.blocks if t in ("p", "div"))
        # pairs must be adjacent in reading order: an intervening heading /
        # scene-break block means a boundary, not a mid-sentence split
        for i in range(len(parser.blocks) - 1):
            ptag, prev = parser.blocks[i]
            ntag, nxt = parser.blocks[i + 1]
            if ptag not in ("p", "div") or ntag not in ("p", "div"):
                continue
            if parser.img_before[i + 1]:
                continue
            # a display quotation starts (and its resumption ends) mid-sentence
            # by design; never pair into or out of a <blockquote>
            if parser.in_quote[i] or parser.in_quote[i + 1]:
                continue
            # a dangling short unterminated fragment is a sign-off, not a
            # sentence remnant; a mostly-non-alphabetic fragment is display math
            if len(nxt) < _OCR_TAIL_MIN and nxt[-1] not in _OCR_TERMINALS:
                continue
            if min(_alpha_density(prev), _alpha_density(nxt)) < _OCR_ALPHA_MIN:
                continue
            unfinished = prev[-1].islower() or prev[-1] == ","
            lower_start = nxt[0].islower()
            substantial = len(prev) > _OCR_PROSE_MIN or len(nxt) > _OCR_PROSE_MIN
            if unfinished and lower_start and substantial:
                words = prev.rstrip(",").split()
                last = words[-1].lower() if words else ""
                # "Lordat noticed that" / lowercase block is the block-
                # quotation idiom of academic prose, not damage: an attribution
                # ending on "that" introduces a quote set as its own block,
                # which rightly starts lowercase
                if last == "that":
                    continue
                splits += 1
                if last in OCR_FUNC_WORDS:
                    func_splits += 1
                if len(examples) < 8:
                    examples.append({"prev": prev[-60:], "next": nxt[:60]})

    # Side signals over the visible text (dictionary-free by design).
    text = " ".join(book.visible_texts())
    glued: list[str] = []
    for w in set(_CAMEL_RE.findall(text)):
        hyphenated = _HUMP_RE.sub("-", w)
        if hyphenated in text:
            glued.append(f"{w}~{hyphenated}")
    return {
        "paras": paras,
        "splits": splits,
        "split_rate": splits / paras if paras else 0.0,
        "func_frac": func_splits / splits if splits else 0.0,
        "en_dash_words": len(EN_DASH_WORD_RE.findall(text)),
        "doubled_quotes": len(DOUBLED_QUOTE_RE.findall(text)),
        "glued": sorted(glued)[:8],
        "examples": examples,
    }


def is_ocr_damaged(r: dict) -> bool:
    return (
        r["paras"] >= OCR_MIN_PARAS
        and r["splits"] >= OCR_MIN_SPLITS
        and r["split_rate"] >= OCR_FLAG_RATE
        and r["func_frac"] >= OCR_FUNC_MIN
    )


def _ocr_detail(r: dict) -> str:
    bits = [
        f"{r['splits']} mid-sentence splits / {r['paras']} paragraphs "
        f"({r['split_rate'] * 100:.1f}%, {r['func_frac'] * 100:.0f}% on function words)"
    ]
    if r["en_dash_words"]:
        bits.append(f"en-dash-in-word x{r['en_dash_words']}")
    if r["doubled_quotes"]:
        bits.append(f"doubled quotes x{r['doubled_quotes']}")
    if r["glued"]:
        bits.append("glued nouns: " + ", ".join(r["glued"][:3]))
    return ", ".join(bits)


def scan_ocr(path: Path) -> dict:
    return analyze_ocr(load_book(path))


# ----------------------------------------------------------------------------
# Analyzer: contamination (fan-bundle ads, foreign-title template reuse,
# review-paste front matter; advisory, the judge-and-import class)
# ----------------------------------------------------------------------------

# Tuned on the 2026-10-14 phase-1 wave (issue #8): the Grandmaster of Demonic
# Cultivation fan bundles stamp another series' name ("Full Metal Panic!
# Volume 5") into every content doc's head <title> — invisible to the
# rendered text — and ship a whole Jnovels/Zerobooks ad page whose own head
# title names a third series ("Kokoro Connect Volume 4"); Hothouse's front
# matter is pasted Amazon review text ("3 of 4 people found the following
# review helpful"). All three books were approved for import regardless (the
# junk is cosmetic inside otherwise sound files), so this analyzer is
# ADVISORY by contract, like completeness/cover/tocdrift: it never flags a
# book and never moves an exit code. The disposition for this class is
# judge-and-import.

CONTAM_TITLE_REPEAT = 3  # identical head titles before template reuse reads
CONTAM_RUNHEAD_REPEAT = 3  # identical visible short blocks before a foreign
# running header reads
CONTAM_TITLE_MAX = 100  # a title-ish block is short
CONTAM_MARKER_PREFIX = 4  # alpha chars required before a volume marker: the
# named title in front of it ("Full Metal Panic! Volume 5"), absent from a
# part label ("BOOK ONE: THE RING SETS OUT") whose marker leads
CONTAM_REVIEW_DOCS = 5  # review paste hides in the first few spine docs

# Sweep (a): a volume/book marker. The marker alone never flags -- the named
# words in front of it are what names a foreign title.
_MARKER_RE = re.compile(
    r"\b(?:vol(?:ume)?s?|book)s?\.?,?\s*(?:no\.?\s*)?(?:\d+|[ivxlcdm]{1,7})\b",
    re.IGNORECASE,
)
_HEAD_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HEAD_STRIP_RE = re.compile(r"<head\b.*?</head>", re.IGNORECASE | re.DOTALL)
_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")

# A repeated head title made only of these words is navigation junk, not a
# foreign title.
_FURNITURE_WORDS = frozenset(
    "contents table cover title page copyright toc chapter index glossary "
    "about navigation colophon dedication part book volume section appendix "
    "notes footnotes introduction foreword afterword the of and a illustration".split()
)

# Sweep (b): known fan-bundle site/ad signatures. Extensible: add a name +
# regex when a new bundle surfaces (the issue's "and kin"). Zerobooks rides
# along because the observed Jnovels ad page plugs it in the same breath.
_AD_SIGNATURES: list[tuple[str, re.Pattern[str]]] = [
    ("jnovels", re.compile(r"\bjnovels\b", re.IGNORECASE)),
    ("kokoro connect", re.compile(r"\bkokoro\s+connect\b", re.IGNORECASE)),
    ("zerobooks", re.compile(r"\bzerobooks\b", re.IGNORECASE)),
    (
        "light-novel plug",
        re.compile(
            r"\bdownload\s+(?:all\s+)?(?:your\s+)?favou?rite\s+"
            r"(?:light\s+)?novels\b",
            re.IGNORECASE,
        ),
    ),
]

# Sweep (c): review-paste fingerprints, scoped to the first CONTAM_REVIEW_DOCS
# spine docs. Strong fingerprints flag a doc alone (review-site UI text has no
# place in a book); weak ones need corroboration -- a second weak pattern in
# the same doc -- because a lone "Reviewer:" can be legitimate attribution and
# a critic star row can be a real praise page.
_REVIEW_STRONG: list[tuple[str, re.Pattern[str]]] = [
    (
        "helpful count",
        re.compile(
            r"\b\d+\s+of\s+\d+\s+people\s+found\s+"
            r"(?:this|the following(?:\s+review)?)\s+helpful\b",
            re.IGNORECASE,
        ),
    ),
    ("helpful prompt", re.compile(r"\bwas this review helpful\b", re.IGNORECASE)),
    ("star rating", re.compile(r"\bout of\s+5\s+stars\b", re.IGNORECASE)),
    ("verified purchase", re.compile(r"\bverified purchase\b", re.IGNORECASE)),
]
_REVIEW_WEAK: list[tuple[str, re.Pattern[str]]] = [
    ("reviewer byline", re.compile(r"\breviewer\s*:", re.IGNORECASE)),
    ("reviews header", re.compile(r"\b(?:top\s+|customer\s+)reviews\b", re.IGNORECASE)),
    ("star row", re.compile(r"[★☆]{3}")),
]


def _norm_key(s: str) -> str:
    """Normalization for title comparison: casefold, punctuation to spaces."""
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _own_names(book: Book) -> set[str]:
    """Normalized title-ish strings that belong to the book itself: titles,
    creator, publisher, and series metadata. A shell book has none."""
    if book.opf is None:
        return set()
    names: set[str] = set()
    for el in book.opf.iter():
        local = el.tag.split("}")[-1]
        if local in ("title", "creator", "publisher") and el.text:
            names.add(_norm_key(el.text))
        elif local == "meta":
            name = (el.get("name") or "").lower()
            prop = (el.get("property") or "").lower()
            if name == "calibre:series" and el.get("content"):
                names.add(_norm_key(el.get("content")))
            elif prop == "belongs-to-collection" and el.text:
                names.add(_norm_key(el.text))
    return names


def _is_foreign(text: str, own: set[str]) -> bool:
    """Title-looking, short, and matching none of the book's own names
    (containment either way catches 'Series Name' vs 'Series Name Vol. 2';
    the volume-marker-stripped form as well, so a running header reading
    'Series Volume 3' stays the book's own when the metadata spells it
    'Series 3')."""
    t = text.strip()
    if not 3 <= len(t) <= CONTAM_TITLE_MAX:
        return False
    norm = _norm_key(t)
    if not norm:
        return False
    stripped = _norm_key(_MARKER_RE.sub(" ", t))
    for o in own:
        if len(o) < 4:
            continue
        if o in norm or norm in o:
            return False
        if stripped and (o in stripped or stripped in o):
            return False
    return True


def _is_own_phrase(norm: str, own: set[str]) -> bool:
    """Containment either way against the book's own names, for short
    phrases (an ad signature that is itself a series title)."""
    return any(len(o) >= 4 and (o in norm or norm in o) for o in own)


def _marked_foreign_title(text: str, own: set[str]) -> bool:
    """A foreign title carrying its own volume/book marker with named words
    in front of it: the Full Metal Panic shape. A part label whose marker
    leads ("BOOK II: THE RING SETS OUT"; the spelled-out "BOOK ONE" never
    matches the marker grammar at all) has nothing before the marker and
    never flags."""
    if not _is_foreign(text, own):
        return False
    m = _MARKER_RE.search(text)
    if m is None:
        return False
    return sum(c.isalpha() for c in text[: m.start()]) >= CONTAM_MARKER_PREFIX


def _repeated_title_worthy(norm: str) -> bool:
    """A repeated head title worth judging: some real words in it, not a
    furniture phrase ('contents' stamped on every shell page)."""
    if norm == "unknown":
        return False
    words = set(norm.split())
    if words and words <= _FURNITURE_WORDS:
        return False
    return sum(c.isalpha() for c in norm) >= 4


def analyze_contamination(book: Book) -> dict:
    """Fan-bundle contamination over the archive's content documents, three
    sweeps:

    foreign_titles  another title/series named where the book's own identity
                    belongs -- head <title> template reuse (the MDZS stamps)
                    or visible headings / repeated running text
    ads             known fan-bundle ad signatures in visible body text
    reviews         review-paste front matter in the first few content docs

    The corpus is the spine PLUS the archive's non-spine html (Book.extra_docs):
    fan-bundle junk is package furniture, and a broken manifest can leave it
    all off the spine (Hothouse: 53 content docs, a resolved spine of one).
    Advisory by contract (issue #8): every verdict answers problem=False.
    Skipped wholesale on a shell book: with no package metadata there is no
    'own' to judge foreignness against.
    """
    out: dict = {"foreign_titles": [], "ads": [], "reviews": []}
    if book.opf is None:
        return out
    own = _own_names(book)
    # spine first in reading order, then the archive's extras in namelist
    # order: the review-paste window ("first few docs") lands on real front
    # matter for a healthy book and on the archive head for a broken one
    corpus = list(book.spine) + list(book.extra_docs)
    src: dict[str, str] = {**book.docs, **book.extra_docs}
    texts = book.visible_texts() + [
        _visible_text(book.extra_docs[d]) for d in book.extra_docs
    ]

    # Sweep (a), head <title>s: the template-reuse stamp sits in every
    # content doc's head, invisible to the rendered text.
    head_counts: Counter = Counter()
    head_first_text: dict[str, str] = {}
    head_first_doc: dict[str, str] = {}
    for doc in corpus:
        m = _HEAD_TITLE_RE.search(src.get(doc, ""))
        if m is None:
            continue
        t = _visible_text(m.group(1))
        norm = _norm_key(t)
        if not norm or not 3 <= len(t) <= CONTAM_TITLE_MAX:
            continue
        head_counts[norm] += 1
        head_first_text.setdefault(norm, t)
        head_first_doc.setdefault(norm, doc)

    foreign: dict[str, dict] = {}

    def _add_foreign(norm: str, text: str, doc: str, count: int) -> None:
        cur = foreign.get(norm)
        if cur is None:
            foreign[norm] = {"title": text.strip(), "count": count, "where": doc}
        else:
            cur["count"] += count

    for norm, n in head_counts.items():
        t0 = head_first_text[norm]
        marked = _marked_foreign_title(t0, own)
        repeated = (
            n >= CONTAM_TITLE_REPEAT
            and _repeated_title_worthy(norm)
            and _is_foreign(t0, own)
        )
        if marked or repeated:
            _add_foreign(norm, t0, head_first_doc[norm], n)

    # Sweep (a), visible blocks: headings (a pasted foreign title page) and
    # repeated short blocks (running text), the same marker rule. The head
    # region is stripped first: html.parser reads <title> text as data, and
    # the head-title sweep above already owns that content (feeding the head
    # here double-counted every template stamp).
    block_counts: Counter = Counter()
    block_first_text: dict[str, str] = {}
    block_first_doc: dict[str, str] = {}
    for doc in corpus:
        html_src = _HEAD_STRIP_RE.sub(" ", src.get(doc, ""))
        parser = _Blocks()
        try:
            parser.feed(html_src)
        except Exception:
            continue
        for btag, btext in parser.blocks:
            if len(btext) > CONTAM_TITLE_MAX:
                continue
            if btag in _HEADING_TAGS:
                if _marked_foreign_title(btext, own):
                    _add_foreign(_norm_key(btext), btext, doc, 1)
                continue
            norm = _norm_key(btext)
            if not norm:
                continue
            block_counts[norm] += 1
            block_first_text.setdefault(norm, btext)
            block_first_doc.setdefault(norm, doc)
    for norm, n in block_counts.items():
        if n >= CONTAM_RUNHEAD_REPEAT and _marked_foreign_title(
            block_first_text[norm], own
        ):
            _add_foreign(norm, block_first_text[norm], block_first_doc[norm], n)

    out["foreign_titles"] = sorted(foreign.values(), key=lambda f: -f["count"])

    # Sweep (b): one line per signature, first hit as the sample. A
    # signature that IS one of the book's own names is skipped outright:
    # "kokoro connect" is a series name, and a legitimate volume of that
    # series mentions it in body prose on every doc (site-name signatures
    # like jnovels can never be an own title, so nothing is lost).
    ad_hits: dict[str, list[tuple[str, re.Match]]] = {}
    for name, rx in _AD_SIGNATURES:
        if _is_own_phrase(_norm_key(name), own):
            continue
        for doc, text in zip(corpus, texts, strict=True):
            m = rx.search(text)
            if m:
                ad_hits.setdefault(name, []).append((doc, m))
    for name, hits in sorted(ad_hits.items()):
        doc0, m0 = hits[0]
        text0 = next(t for d, t in zip(corpus, texts, strict=True) if d == doc0)
        out["ads"].append(
            {
                "sig": name,
                "n": len(hits),
                "where": doc0,
                "snippet": f"...{text0[max(0, m0.start() - 30) : m0.end() + 50]}...",
            }
        )

    # Sweep (c): the first few content docs; a doc flags on one strong
    # fingerprint or two weak ones.
    for doc, text in list(zip(corpus, texts, strict=True))[:CONTAM_REVIEW_DOCS]:
        strong = [(n, m) for n, rx in _REVIEW_STRONG if (m := rx.search(text))]
        weak = [(n, m) for n, rx in _REVIEW_WEAK if (m := rx.search(text))]
        if not strong and len(weak) < 2:
            continue
        for name, m in (strong + weak)[:3]:
            out["reviews"].append(
                {
                    "sig": name,
                    "where": doc,
                    "snippet": f"...{text[max(0, m.start() - 30) : m.end() + 50]}...",
                }
            )
    return out


def _contamination_dir(r: dict) -> tuple[bool, str, list[str]]:
    lines: list[str] = []
    for f in r["foreign_titles"][:3]:
        lines.append(
            f"foreign title in head/heading text ({f['count']} doc(s), "
            f"e.g. {f['where']}): {f['title']!r}"
        )
    if len(r["foreign_titles"]) > 3:
        lines.append(f"(+{len(r['foreign_titles']) - 3} more foreign titles)")
    for a in r["ads"][:3]:
        lines.append(
            f"fan-bundle ad signature {a['sig']!r} on {a['n']} doc(s) "
            f"(e.g. {a['where']}): {a['snippet']}"
        )
    if len(r["ads"]) > 3:
        lines.append(f"(+{len(r['ads']) - 3} more ad signatures)")
    for rv in r["reviews"][:3]:
        lines.append(
            f"review-paste fingerprint {rv['sig']!r} on {rv['where']}: {rv['snippet']}"
        )
    return (False, "ADVISORY" if lines else "OK", lines)


def _contamination_sections(advisory) -> int:
    """Print the contamination advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}FAN-BUNDLE CONTAMINATION ({len(advisory)} to eyeball;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            _p, _s, lines = _contamination_dir(r)
            for ln in lines:
                print(f"    {ln}")
        print()
        print(
            f"{YELLOW}{BOLD}contamination DONE{RESET}: fan-bundle cosmetics;"
            f" judge-and-import, never a failure."
        )
        return 0
    print(
        f"{GREEN}{BOLD}contamination CLEAN{RESET}: no fan-bundle contamination found."
    )
    return 0


# ----------------------------------------------------------------------------
# Per-analyzer reporting (library mode)
# ----------------------------------------------------------------------------


def _content_sections(nonlatin_hits, latin_foreign, signature_hits) -> int:
    """Print the content sections; return 1 if any unexpected hit or signature."""

    def show(label: str, hits: list[tuple], color: str) -> int:
        unexpected = [h for h in hits if not h[3]]
        expected = [h for h in hits if h[3]]
        if hits:
            print(f"{color}{BOLD}{label} ({len(hits)}){RESET}")
            for book_id, title, tag, _exp, detail in sorted(unexpected):
                print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
                print(f"    {detail}")
            for book_id, title, tag, _exp, detail in sorted(expected):
                print(f"  #{book_id} [{tag}] {title}  {GREEN}(expected-foreign){RESET}")
                print(f"    {detail}")

        return len(unexpected)

    unexpected = 0
    unexpected += show("NON-LATIN SCRIPT", nonlatin_hits, RED)
    unexpected += show("LATIN-SCRIPT FOREIGN (stopword vote)", latin_foreign, RED)
    # An injected piracy/ad notice is a defect no matter what language the book
    # is declared in, so the expected-foreign flag never applies here: without
    # this, a signature hit on a declared-foreign book printed "(expected-
    # foreign)" and "0 file(s) need review" while still failing the run.
    signature_hits = [(b, t, g, False, d) for b, t, g, _e, d in signature_hits]
    unexpected += show("INJECTION SIGNATURE", signature_hits, YELLOW)
    if unexpected == 0 and not signature_hits:
        print(f"{GREEN}{BOLD}content CLEAN{RESET}: no unexpected foreign content.")
        return 0
    print(
        f"{RED}{BOLD}content FOUND{RESET}: {unexpected} file(s) need review "
        f"(replace wrong-language editions with English copies)."
    )
    return 1


def _pagenum_sections(found) -> int:
    if found:
        print(f"{RED}{BOLD}BAKED-IN PAGE NUMBERS ({len(found)}){RESET}")
        for book_id, title, tag, r in sorted(found, key=lambda x: -x[3]["n_hits"]):
            mark = f"  {YELLOW}[watermark]{RESET}" if r["watermark"] else ""
            print(
                f"  {RED}#{book_id}{RESET} [{tag}] {title}{mark}\n"
                f"    {r['n_hits']} baked numbers, {r['span'] * 100:.0f}% of book, run {r['run']}"
            )
            for ex in r["examples"][:3]:
                print(f"      ...{ex['prev']}  {BOLD}{ex['v']}{RESET}  {ex['next']}...")
        print()
        print(
            f"{RED}{BOLD}pagenumbers FOUND{RESET}: {len(found)} file(s) need review "
            f"(re-source and replace bad conversions)."
        )
        return 1
    print(f"{GREEN}{BOLD}pagenumbers CLEAN{RESET}: no baked-in page numbers found.")
    return 0


def _empty_sections(empty, partial, thin) -> int:
    if empty:
        print(f"{RED}{BOLD}EMPTY / NO TEXT ({len(empty)}){RESET}")
        for book_id, title, tag, r in sorted(empty, key=lambda x: x[3]["chars"]):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}\n    {_empty_detail(r)}")
        print()
    if partial:
        print(f"{RED}{BOLD}PARTIAL / PLACEHOLDER EXPORT ({len(partial)}){RESET}")
        for book_id, title, tag, r in sorted(partial, key=lambda x: x[3]["chars"]):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}\n    {_empty_detail(r)}")
        print()
    if thin:
        print(
            f"{YELLOW}{BOLD}THIN (review; may be legitimately short) ({len(thin)}){RESET}"
        )
        for book_id, title, tag, r in sorted(thin, key=lambda x: x[3]["chars"]):
            print(
                f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}\n    {_empty_detail(r)}"
            )
        print()
    found = len(empty) + len(partial)
    if found:
        print(f"{RED}{BOLD}emptytext FOUND{RESET}: {found} file(s) need re-sourcing.")
        return 1
    suffix = f" ({len(thin)} thin, advisory)" if thin else ""
    print(f"{GREEN}{BOLD}emptytext CLEAN{RESET}: every EPUB has body text{suffix}.")
    return 0


def _ocr_sections(found) -> int:
    if found:
        print(f"{RED}{BOLD}OCR-DAMAGED PROSE ({len(found)}){RESET}")
        for book_id, title, tag, r in sorted(found, key=lambda x: -x[3]["split_rate"]):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}\n    {_ocr_detail(r)}")
            for ex in r["examples"][:3]:
                print(f"      ...{ex['prev']}  {BOLD}/{RESET}  {ex['next']}...")
        print()
        print(
            f"{RED}{BOLD}ocr FOUND{RESET}: {len(found)} file(s) need review "
            f"(re-source and replace damaged conversions)."
        )
        return 1
    print(f"{GREEN}{BOLD}ocr CLEAN{RESET}: no OCR-damaged prose found.")
    return 0


def _monolithic_sections(hits) -> int:
    if hits:
        print(f"{RED}{BOLD}MONOLITHIC DOCUMENTS ({len(hits)}){RESET}")
        for book_id, title, tag, r in sorted(
            hits, key=lambda x: -x[3]["max_doc_chars"]
        ):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
            print(
                f"    max doc {r['max_doc_chars']:,} chars ({r['worst_doc']});"
                f" spine {r['spine_len']}"
            )
        print()
        print(
            f"{RED}{BOLD}monolithic FOUND{RESET}: {len(hits)} file(s) need review "
            f"(readers may refuse to render; re-source or split by hand)."
        )
        return 1
    print(f"{GREEN}{BOLD}monolithic CLEAN{RESET}: no oversized single document.")
    return 0


def _corrupt_sections(hits) -> int:
    """The archive flag section. Each hit carries the verdict's own lines, so
    a DRM-encrypted book (issue #51) prints its ENCRYPTED story instead of a
    corrupt count the verdict never measured."""
    if hits:
        print(f"{RED}{BOLD}CORRUPT ARCHIVES ({len(hits)}){RESET}")
        for book_id, title, tag, lines in sorted(hits):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
            for line in lines:
                print(f"    {line}")
        print()
        print(
            f"{RED}{BOLD}archive FOUND{RESET}: {len(hits)} file(s) need re-sourcing "
            f"or are not readable (a damaged archive is not a content decision)."
        )
        return 1
    print(f"{GREEN}{BOLD}archive CLEAN{RESET}: every entry fully readable.")
    return 0


def _spine_sections(hits, advisory) -> int:
    if advisory:
        print(
            f"{YELLOW}{BOLD}TOC MANIFEST CONVENTION ({len(advisory)}; reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            print(f"    toc {r['refs']} refs, {r['absent']} absent ({r['class']})")
        print()
    if hits:
        print(f"{RED}{BOLD}SPINE FRAGMENTS ({len(hits)}){RESET}")
        for book_id, title, tag, r in sorted(hits):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
            print(f"    toc {r['refs']} refs, {r['absent']} absent: span broken")
        print()
        print(
            f"{RED}{BOLD}spine FOUND{RESET}: {len(hits)} file(s) are fragments "
            f"of themselves; quarantine."
        )
        return 1
    if not advisory:
        print(f"{GREEN}{BOLD}spine CLEAN{RESET}: every ToC target present.")
    return 0


def _imagescan_dir(r: dict) -> tuple[bool, str, list[str]]:
    """A spine dominated by full-page image carriers is flagged (the text
    battery cannot deep-verify page scans; re-source from a text edition).
    A DECLARED fixed layout stays advisory: the format is legitimate, and
    the median page-image width is the quality line when headers carry it."""
    lines = [
        f"image carriers {r['carriers']}/{r['spine_docs']} spine docs "
        f"({r['carrier_frac'] * 100:.0f}%)",
    ]
    flagged = (
        r["spine_docs"] >= _IMAGE_CARRIER_MIN_SPINE
        and r["carrier_frac"] >= _IMAGE_CARRIER_FRACTION
        and not r["fixed_layout"]
    )
    if flagged:
        lines.append("a book of page scans; re-source from a text edition")
        return (True, "IMAGE-PAGE BOOK", lines)
    if r["fixed_layout"]:
        quality = (
            f"median page-image width {r['median_width']}px"
            if r["median_width"]
            else "page-image dimensions unknown"
        )
        lines.append(f"declared fixed layout; {quality}")
        return (
            r["median_width"] > 0 and r["median_width"] < _LOW_RES_WIDTH,
            "FIXED-LAYOUT",
            lines,
        )
    return (False, "OK", lines)


def _imagescan_sections(hits, fxl_hits) -> int:
    rc = 0
    if hits:
        print(f"{RED}{BOLD}IMAGE-PAGE BOOKS ({len(hits)}){RESET}")
        for book_id, title, tag, r in sorted(hits):
            print(f"  {RED}#{book_id}{RESET} [{tag}] {title}")
            print(
                f"    image carriers {r['carriers']}/{r['spine_docs']} "
                f"({r['carrier_frac'] * 100:.0f}%): re-source from a text edition"
            )
        print()
        print(
            f"{RED}{BOLD}imagescan FOUND{RESET}: {len(hits)} book(s) are page "
            f"scans (the text battery cannot verify them)."
        )
        rc |= 1
    if fxl_hits:
        # declared fixed layouts whose page images run small: a quality
        # signal, a different remedy than a page scan
        print(
            f"{YELLOW}{BOLD}FIXED-LAYOUT, LOW-RESOLUTION ({len(fxl_hits)};"
            f" legitimate format, small page images){RESET}"
        )
        for book_id, title, tag, r in sorted(fxl_hits):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            print(
                f"    median page-image width {r['median_width']}px: check the "
                "scan quality before accepting"
            )
        print()
        rc |= 1
    if not hits and not fxl_hits:
        print(f"{GREEN}{BOLD}imagescan CLEAN{RESET}: no page-scan spine.")
    return rc


def _shell_sections(advisory) -> int:
    """Print the shell advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}SHELL BOOKS ({len(advisory)} to re-source;"
            f" reported, not flagged){RESET}"
        )
        # the advisory rows carry the analyzer result as a fourth element,
        # exactly like completeness/cover/tocdrift/contamination; unpacking
        # three of four crashed the whole library run (issue #50)
        for book_id, title, tag, _r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
    return 0


def _completeness_sections(advisory) -> int:
    """Print the completeness advisories; the analyzer never fails a run."""
    if advisory:
        print(
            f"{YELLOW}{BOLD}COMPLETENESS SPOT-CHECK ({len(advisory)} to eyeball;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(advisory):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            _p, _s, lines = _completeness_dir(r)
            for ln in lines:
                print(f"    {ln}")
        print()
        print(
            f"{YELLOW}{BOLD}completeness DONE{RESET}: read the excerpts above;"
            f" a trailing ToC or unreadable docs never fail the run."
        )
        return 0
    print(f"{GREEN}{BOLD}completeness CLEAN{RESET}: every book reads whole.")
    return 0


def _obfuscated_sections(hits) -> int:
    """Print the font-obfuscation advisories; benign, never a failure."""
    if hits:
        print(
            f"{YELLOW}{BOLD}OBFUSCATED FONTS ({len(hits)}; publisher embedding;"
            f" reported, not flagged){RESET}"
        )
        for book_id, title, tag, r in sorted(hits):
            print(f"  {YELLOW}#{book_id}{RESET} [{tag}] {title}")
            print(
                f"    obfuscated font(s): {r['obfuscated_n']} "
                f"(first: {r['obfuscated_first']}): readable; benign"
            )
        print()
    return 0


# ----------------------------------------------------------------------------
# Runner
# ----------------------------------------------------------------------------

# The a11y analyzer's matchers: the same quote-aware lazy tag shape the
# other scan matchers use, plus the decorative-role exclusion (a plain
# attribute search, no walker needed on the pre-read doc text)
_A11Y_IMG_TAG_RE = re.compile(
    r"""<img\b(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/?)>""",
    re.IGNORECASE | re.DOTALL,
)
_A11Y_DECORATIVE_RE = re.compile(
    r"""(?:\brole\s*=\s*["'](?:presentation|none)["']|\baria-hidden\s*=\s*["'](?:true|1)["'])""",
    re.IGNORECASE,
)
_A11Y_ALT_RE = re.compile(
    r"""(?:^|\s)alt\s*=\s*(["'])((?:(?!\1).)*)\1""", re.IGNORECASE
)
_A11Y_HREF_RE = re.compile(
    r"""(?:^|\s)(?:[\w.-]+:)?href\s*=\s*(["'])((?:(?!\1).)*)\1""",
    re.IGNORECASE,
)
_A11Y_HTML_ROOT_RE = re.compile(
    r"""<html\b(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/?)>""",
    re.IGNORECASE | re.DOTALL,
)

ALL: tuple[str, ...] = (
    "content",
    "pagenumbers",
    "emptytext",
    "ocr",
    "monolithic",
    "completeness",
    "cover",
    "tocdrift",
    "contamination",
    "shell",
    "imagescan",
    "a11y",
)


def _dir_dispatch(
    min_chars: int, thin_chars: int, max_doc_chars: int
) -> dict[str, object]:
    """The per-key verdict dispatch shared by run_directory and run_single.

    Every ALL key must appear here exactly once. run_directory's old if/elif
    chain fell through to the ocr analyzer on any key it did not name, which
    silently reported ocr verdicts under the cover and tocdrift keys in
    directory/single mode ever since v0.44.0 shipped those analyzers; the
    map form makes a missed key a KeyError (loud) instead of a mislabeled
    verdict (silent), and test_contamination pins the key set to ALL.
    """

    def _empty(b: Book):
        return _empty_dir(analyze_emptytext(b), min_chars, thin_chars)

    def _mono(b: Book):
        return _monolithic_dir(analyze_monolithic(b), max_doc_chars)

    return {
        "content": lambda b: _content_dir(analyze_content(b)),
        "pagenumbers": lambda b: _pagenum_dir(analyze_pagenumbers(b)),
        "emptytext": _empty,
        "ocr": lambda b: _ocr_dir(analyze_ocr(b)),
        "monolithic": _mono,
        "completeness": lambda b: _completeness_dir(analyze_completeness(b)),
        "cover": lambda b: _cover_dir(analyze_cover(b)),
        "tocdrift": lambda b: _tocdrift_dir(analyze_tocdrift(b)),
        "contamination": lambda b: _contamination_dir(analyze_contamination(b)),
        "shell": lambda b: _shell_dir(analyze_shell(b)),
        "imagescan": lambda b: _imagescan_dir(analyze_imagescan(b)),
        "a11y": lambda b: _a11y_dir(analyze_a11y(b)),
    }


def _record_verdict(
    record: dict, key: str, verdict: tuple[bool, str, list[str]]
) -> None:
    """Fold one analyzer verdict into a book's audit --json record."""
    problem, status, lines = verdict
    record["verdicts"][key] = {
        "problem": problem,
        "status": status,
        "details": list(lines),
    }
    if problem:
        record["status"] = "problem"


def write_audit_json(
    json_path: str | Path,
    records: list[dict],
    *,
    root: Path,
    selected: list[str],
    min_chars: int,
    thin_chars: int,
    max_doc_chars: int,
    scanned: int,
    error_count: int,
) -> bool:
    """Emit the machine-readable audit report (audit --json FILE).

    Same shape as library --json: mode/root/summary plus one record per file
    carrying per-analyzer verdicts (problem/status/details). This is the
    contract every downstream consumer of the phase-1 EPUB slice reads.
    Returns False (and reports) when the write fails: the caller turns that
    into a trouble exit instead of losing the run's summary to a traceback.
    """
    payload = {
        "mode": "audit",
        "root": str(root),
        "analyzers": sorted(set(selected) | {"archive", "spine"}),
        "thresholds": {
            "min_chars": min_chars,
            "thin_chars": thin_chars,
            "max_doc_chars": max_doc_chars,
        },
        "summary": {
            "scanned": scanned,
            "problems": sum(1 for r in records if r["status"] == "problem"),
            "errors": error_count,
        },
        "books": records,
    }
    try:
        write_json(Path(json_path).expanduser(), payload)
        return True
    except OSError as e:
        print(f"ERROR: could not write --json file {json_path}: {e}", file=sys.stderr)
        return False


def run_library(
    selected: list[str],
    min_chars: int,
    thin_chars: int,
    tag: str | None = None,
    max_doc_chars: int = DEFAULT_MAX_DOC_CHARS,
    json_path: str | Path | None = None,
) -> int:
    # The scan loop below reuses `tag` for its per-book display column; keep
    # the --tag argument under a distinct name so it survives that shadowing.
    audit_tag = tag
    library_root = resolve_library_root()
    if library_root is None:
        print(
            "ERROR: no metadata.db next to this script or in the current "
            "directory. Run from the library directory."
        )
        return 2
    db_path = library_root / "metadata.db"

    from cquarry.db import CalibreDB

    try:
        db = CalibreDB(str(db_path))
    except Exception as e:
        print(f"ERROR: cannot open {db_path}: {e}")
        return 2
    try:
        cur = db.conn.cursor()
        booktags: dict[int, list[str]] = {}
        for bid, tname in cur.execute(
            "SELECT bt.book, t.name FROM books_tags_link bt JOIN tags t ON t.id = bt.tag"
        ):
            booktags.setdefault(bid, []).append(tname)
        declared: dict[int, set[str]] = {}
        for bid, lang in cur.execute(
            "SELECT bl.book, l.lang_code FROM books_languages_link bl "
            "JOIN languages l ON l.id = bl.lang_code"
        ):
            declared.setdefault(bid, set()).add(lang)
        rows = cur.execute(
            "SELECT b.id, b.title FROM books b "
            "JOIN data d ON d.book = b.id WHERE d.format = 'EPUB' ORDER BY b.id"
        ).fetchall()
        # Canonical path resolution (library root / books.path / name.epub)
        # comes from cquarry so the layout logic lives in exactly one place.
        epubs = [
            (
                bid,
                title,
                Path(db.get_format_path(bid, "EPUB", verify=False)),
            )
            for bid, title in rows
        ]
    finally:
        db.close()

    nonlatin_hits: list[tuple] = []
    latin_foreign: list[tuple] = []
    signature_hits: list[tuple] = []
    pagenum_found: list[tuple] = []
    empty_hits: list[tuple] = []
    partial_hits: list[tuple] = []
    thin_hits: list[tuple] = []
    ocr_found: list[tuple] = []
    mono_hits: list[tuple] = []
    imagescan_hits: list[tuple] = []
    fxl_hits: list[tuple] = []
    completeness_advisory: list[tuple] = []
    shell_advisory: list[tuple] = []
    cover_advisory: list[tuple] = []
    tocdrift_advisory: list[tuple] = []
    contamination_advisory: list[tuple] = []
    corrupt_hits: list[tuple] = []
    obfuscated_hits: list[tuple] = []
    spine_hits: list[tuple] = []
    spine_advisory: list[tuple] = []
    errors: list[tuple] = []
    json_records: list[dict] = []
    scanned = 0

    for book_id, title, full in ui.tqdm(epubs, desc=ui.info("Scanning library")):
        tags = booktags.get(book_id, [])
        tag = tags[0] if tags else "?"
        record = {
            "id": book_id,
            "title": title,
            "path": str(full),
            "status": "clean",
            "verdicts": {},
        }
        json_records.append(record)
        try:
            book = load_book(full)
            spine_r = spine_integrity(book)
        except Exception as e:
            errors.append((book_id, title, tag, f"{type(e).__name__}: {e}"))
            record["status"] = "error"
            record["error"] = f"{type(e).__name__}: {e}"
            continue
        scanned += 1
        corrupt_r = analyze_corrupt(book)
        # The verdict drives collection, not the corrupt count alone: a
        # DRM-encrypted or broken-obfuscated-font book has n == 0 and must
        # still print, fail the run, and take the tag (issue #51). The
        # obfuscated advisory below and the JSON record stay unchanged.
        c_problem, _c_status, c_lines = _corrupt_verdict(corrupt_r)
        if c_problem:
            corrupt_hits.append((book_id, title, tag, c_lines))
        if corrupt_r["obfuscated_n"]:
            obfuscated_hits.append((book_id, title, tag, corrupt_r))
        # the archive verdict is always recorded: OBFUSCATED (benign) and OK
        # both come back from the verdict with problem False
        _record_verdict(record, "archive", _corrupt_verdict(corrupt_r))
        if spine_r["class"] == "fragment":
            spine_hits.append((book_id, title, tag, spine_r))
            _record_verdict(record, "spine", _spine_verdict(spine_r))
        elif spine_r["class"] != "ok":
            spine_advisory.append((book_id, title, tag, spine_r))
            _record_verdict(record, "spine", _spine_verdict(spine_r))
        else:
            _record_verdict(record, "spine", (False, "OK", []))

        if "content" in selected:
            r = analyze_content(book)
            langs = declared.get(book_id, set())
            decl = ",".join(sorted(langs)) if langs else "?"
            expected = any(lang != "eng" for lang in langs) or any(
                t.startswith("NonFic.Language.") for t in tags
            )
            for category, detail in findings(r):
                if category == "NON-LATIN SCRIPT":
                    nonlatin_hits.append(
                        (book_id, title, tag, expected, f"{detail}; declared={decl}")
                    )
                elif category == "LATIN-SCRIPT FOREIGN":
                    latin_foreign.append(
                        (book_id, title, tag, expected, f"{detail}; declared={decl}")
                    )
                else:
                    signature_hits.append((book_id, title, tag, expected, detail))
            _record_verdict(record, "content", _content_dir(r))

        if "pagenumbers" in selected:
            r = analyze_pagenumbers(book)
            if is_defective(r):
                pagenum_found.append((book_id, title, tag, r))
            _record_verdict(record, "pagenumbers", _pagenum_dir(r))

        if "emptytext" in selected and not _archive_owns_body(corrupt_r):
            r = analyze_emptytext(book)
            verdict = classify(r, min_chars, thin_chars)
            if verdict == "EMPTY":
                empty_hits.append((book_id, title, tag, r))
            elif verdict == "PARTIAL":
                partial_hits.append((book_id, title, tag, r))
            elif verdict == "THIN":
                thin_hits.append((book_id, title, tag, r))
            # skipped wholesale when the archive verdict owns the book's
            # body-text story, so the record carries no emptytext key there
            _record_verdict(record, "emptytext", _empty_dir(r, min_chars, thin_chars))

        if "ocr" in selected:
            r = analyze_ocr(book)
            if is_ocr_damaged(r):
                ocr_found.append((book_id, title, tag, r))
            _record_verdict(record, "ocr", _ocr_dir(r))

        if "monolithic" in selected:
            r = analyze_monolithic(book)
            if is_monolithic(r, max_doc_chars):
                mono_hits.append((book_id, title, tag, r))
            _record_verdict(record, "monolithic", _monolithic_dir(r, max_doc_chars))

        if "imagescan" in selected:
            r = analyze_imagescan(book)
            problem, status, _lines = _imagescan_dir(r)
            if problem:
                if status == "FIXED-LAYOUT":
                    # a legitimate format whose page images run small: a
                    # quality signal with its own remedy, never the
                    # page-scan banner (review of 3ebb2d7)
                    fxl_hits.append((book_id, title, tag, r))
                else:
                    imagescan_hits.append((book_id, title, tag, r))
            _record_verdict(record, "imagescan", (problem, status, _lines))

        if "completeness" in selected and not _archive_owns_body(corrupt_r):
            r = analyze_completeness(book)
            _p, status, lines = _completeness_dir(r)
            if status != "OK":
                completeness_advisory.append((book_id, title, tag, r))
            # advisory by contract: problem is always False, so the record
            # status and the exit code are never moved by this analyzer
            _record_verdict(record, "completeness", (False, status, lines))

        if "shell" in selected:
            r = analyze_shell(book)
            _p, status, lines = _shell_dir(r)
            if status != "OK":
                shell_advisory.append((book_id, title, tag, r))
            # advisory by contract: problem is always False
            _record_verdict(record, "shell", (False, status, lines))

        if "cover" in selected:
            r = analyze_cover(book)
            _p, status, lines = _cover_dir(r)
            if status != "OK":
                cover_advisory.append((book_id, title, tag, r))
            # advisory by contract, like completeness
            _record_verdict(record, "cover", (False, status, lines))

        if "tocdrift" in selected:
            r = analyze_tocdrift(book)
            _p, status, lines = _tocdrift_dir(r)
            if status != "OK":
                tocdrift_advisory.append((book_id, title, tag, r))
            _record_verdict(record, "tocdrift", (False, status, lines))

        if "contamination" in selected:
            r = analyze_contamination(book)
            _p, status, lines = _contamination_dir(r)
            if status != "OK":
                contamination_advisory.append((book_id, title, tag, r))
            # advisory by contract, like completeness: judge-and-import,
            # never a failure
            _record_verdict(record, "contamination", (False, status, lines))

    print(f"Scanned {scanned} EPUBs in {library_root}\n")
    rc = 0
    multi = len(selected) > 1
    for key in ALL:
        if key not in selected:
            continue
        if multi:
            print(f"{BOLD}== {key} =={RESET}")
        if key == "content":
            rc |= _content_sections(nonlatin_hits, latin_foreign, signature_hits)
        elif key == "pagenumbers":
            rc |= _pagenum_sections(pagenum_found)
        elif key == "emptytext":
            rc |= _empty_sections(empty_hits, partial_hits, thin_hits)
        elif key == "monolithic":
            rc |= _monolithic_sections(mono_hits)
        elif key == "imagescan":
            rc |= _imagescan_sections(imagescan_hits, fxl_hits)
        elif key == "completeness":
            rc |= _completeness_sections(completeness_advisory)
        elif key == "shell":
            rc |= _shell_sections(shell_advisory)
        elif key == "cover":
            rc |= _cover_sections(cover_advisory)
        elif key == "tocdrift":
            rc |= _tocdrift_sections(tocdrift_advisory)
        elif key == "contamination":
            rc |= _contamination_sections(contamination_advisory)
        else:
            rc |= _ocr_sections(ocr_found)
        if multi:
            print()

    # The archive and spine verdicts are always-on — their scan runs on every
    # book whether or not any content analyzer was selected — so their
    # sections are not gated on --only. A CRC-corrupt book must print and
    # fail the run in library mode exactly as it does in directory mode;
    # leaving these branches inside the ALL loop made them dead code and let
    # a corrupt book exit 0 with "emptytext CLEAN".
    rc |= _corrupt_sections(corrupt_hits)
    rc |= _obfuscated_sections(obfuscated_hits)
    rc |= _spine_sections(spine_hits, spine_advisory)

    if errors:
        print(f"{YELLOW}{BOLD}SCAN ERRORS ({len(errors)}){RESET}")
        for book_id, title, tag, msg in errors:
            print(f"  #{book_id} [{tag}] {title}\n    {msg}")
        print()
        rc |= 1

    if json_path is not None:
        if not write_audit_json(
            json_path,
            json_records,
            root=library_root,
            selected=selected,
            min_chars=min_chars,
            thin_chars=thin_chars,
            max_doc_chars=max_doc_chars,
            scanned=scanned,
            error_count=len(errors),
        ):
            rc |= 1

    if audit_tag:
        rc |= _apply_audit_tag(
            library_root,
            audit_tag,
            {
                # expected-foreign content findings are informational (the
                # book is DECLARED that way); only unexpected hits get tagged
                "content": [h[0] for h in nonlatin_hits if not h[3]]
                + [h[0] for h in latin_foreign if not h[3]]
                + [h[0] for h in signature_hits],  # signatures are always defects
                "pagenumbers": [h[0] for h in pagenum_found],
                "emptytext": [
                    h[0] for h in empty_hits + partial_hits
                ],  # THIN is advisory and stays untagged
                "ocr": [h[0] for h in ocr_found],
                "monolithic": [h[0] for h in mono_hits],
                "imagescan": [h[0] for h in imagescan_hits],
                "archive": [h[0] for h in corrupt_hits],
                "spine": [h[0] for h in spine_hits],
            },
        )
    return rc


def _apply_audit_tag(
    library_root: Path, tag: str, flagged: dict[str, list[int]]
) -> int:
    """Apply ``tag`` to every flagged book via cquarry's opt-in write path.

    Only reached with the explicit --tag flag; the audit itself stays strictly
    read-only. Calibre should be closed so the write does not fight its lock.
    Returns 0 on success, 2 on setup failure.
    """
    from cquarry.write import WritableCalibreDB

    ids = sorted({bid for bids in flagged.values() for bid in bids})
    if not ids:
        print("Nothing flagged; no tags applied.")
        return 0
    db_path = library_root / "metadata.db"
    try:
        with WritableCalibreDB(str(db_path)) as wdb:
            applied = 0
            for bid in ids:
                if wdb.add_tag(bid, tag):
                    applied += 1
    except Exception as e:
        print(f"ERROR: tagging failed ({type(e).__name__}: {e}).")
        print("Is Calibre closed? The write path refuses to fight its lock.")
        return 2
    print(
        f"Tagged {applied} of {len(ids)} flagged books with [{tag}]"
        " (already-tagged books skipped)."
    )
    return 0


def _content_dir(r: dict) -> tuple[bool, str, list[str]]:
    hits = findings(r)
    if not hits:
        return False, "OK", []
    return True, "REVIEW", [f"{cat}: {detail}" for cat, detail in hits]


def _pagenum_dir(r: dict) -> tuple[bool, str, list[str]]:
    if not is_defective(r):
        return False, "OK", []
    mark = "  [watermark]" if r["watermark"] else ""
    lines = [
        f"{r['n_hits']} baked numbers, {r['span'] * 100:.0f}% of book, run {r['run']}{mark}"
    ]
    lines += [
        f"...{ex['prev']}  {ex['v']}  {ex['next']}..." for ex in r["examples"][:2]
    ]
    return True, "REVIEW", lines


def _empty_dir(r: dict, min_chars: int, thin_chars: int) -> tuple[bool, str, list[str]]:
    verdict = classify(r, min_chars, thin_chars)
    if verdict == "OK":
        return False, "OK", []
    if verdict == "CORRUPT":
        return True, "CORRUPT", [_empty_detail(r)]
    return verdict in ("EMPTY", "PARTIAL"), verdict, [_empty_detail(r)]


def _monolithic_dir(r: dict, max_doc_chars: int) -> tuple[bool, str, list[str]]:
    if is_monolithic(r, max_doc_chars):
        return (
            True,
            "FLAG",
            [f"max doc {r['max_doc_chars']:,} chars ({r['worst_doc']})"],
        )
    return False, "OK", [f"max doc {r['max_doc_chars']:,} chars"]


def _ocr_dir(r: dict) -> tuple[bool, str, list[str]]:
    if not is_ocr_damaged(r):
        return False, "OK", []
    lines = [_ocr_detail(r)]
    lines += [f"...{ex['prev']}  /  {ex['next']}..." for ex in r["examples"][:2]]
    return True, "REVIEW", lines


def run_directory(
    directory: Path,
    selected: list[str],
    min_chars: int,
    thin_chars: int,
    max_doc_chars: int = DEFAULT_MAX_DOC_CHARS,
    json_path: str | Path | None = None,
) -> int:
    if not directory.is_dir():
        print(f"ERROR: {directory} is not a directory.")
        return 2
    # the is_file filter matches iter_epubs: a directory named *.epub is a
    # spurious scan error, not a book; .caltrash is excluded for the same
    # reason it is excluded there (trash is not library content)
    epubs = sorted(
        p
        for p in directory.rglob("*.epub", case_sensitive=False)
        if p.is_file() and ".caltrash" not in p.parts
    )
    if not epubs:
        print(f"No .epub files found under {directory}")
        return 2

    print(f"Auditing {len(epubs)} EPUB(s) in {directory}\n")
    multi = len(selected) > 1
    dispatch = _dir_dispatch(min_chars, thin_chars, max_doc_chars)
    problems = 0
    errors = 0
    json_records: list[dict] = []
    for path in ui.tqdm(epubs, desc=ui.info("Scanning directory")):
        record: dict = {"path": str(path), "status": "clean", "verdicts": {}}
        json_records.append(record)
        try:
            book = load_book(path)
            spine_r = spine_integrity(book)
        except Exception as e:
            ui.tqdm.write(
                f"  {YELLOW}ERROR {RESET} {path.name}\n      {type(e).__name__}: {e}"
            )
            errors += 1
            record["status"] = "error"
            record["error"] = f"{type(e).__name__}: {e}"
            continue

        verdicts = []
        book_problems = False
        corrupt_r = analyze_corrupt(book)
        for key in ALL:
            if key not in selected:
                continue
            if key in ("emptytext", "completeness") and _archive_owns_body(corrupt_r):
                continue  # the archive verdict owns this book's body-text story
            problem, status, lines = dispatch[key](book)
            if problem:
                book_problems = True
            verdicts.append((key, problem, status, lines))

        if corrupt_r["n"]:
            book_problems = True
        problem, status, lines = _corrupt_verdict(corrupt_r)
        if problem:
            book_problems = True
        verdicts.append(("archive", problem, status, lines))

        if spine_r["class"] != "ok":
            problem, status, lines = _spine_verdict(spine_r)
            if problem:
                book_problems = True
            verdicts.append(("spine", problem, status, lines))

        # JSON record: the display verdicts; the spine verdict backfilled OK
        # when it was silent (the archive verdict is always present now).
        # emptytext stays absent when the archive verdict owns the story.
        for key, problem, status, lines in verdicts:
            _record_verdict(record, key, (problem, status, lines))
        if "spine" not in record["verdicts"]:
            _record_verdict(record, "spine", (False, "OK", []))
        if book_problems:
            # the console counter counts books (one line each), matching
            # summary.problems, which counts records
            problems += 1

        if multi:
            ui.tqdm.write(f"  {path.name}")
            for key, problem, status, lines in verdicts:
                color = RED if problem else (YELLOW if status != "OK" else GREEN)
                ui.tqdm.write(f"      {color}{status:<6}{RESET} {key}")
                for ln in lines:
                    ui.tqdm.write(f"          {ln}")
        else:
            _key, problem, status, lines = verdicts[0]
            color = RED if problem else (YELLOW if status != "OK" else GREEN)
            ui.tqdm.write(f"  {color}{status:<6}{RESET} {path.name}")
            for ln in lines:
                ui.tqdm.write(f"      {ln}")
    print()

    json_ok = True
    if json_path is not None:
        json_ok = write_audit_json(
            json_path,
            json_records,
            root=directory,
            selected=selected,
            min_chars=min_chars,
            thin_chars=thin_chars,
            max_doc_chars=max_doc_chars,
            scanned=len(epubs) - errors,
            error_count=errors,
        )

    rc = 0 if json_ok else 1
    if problems == 0 and errors == 0:
        print(f"{GREEN}{BOLD}CLEAN{RESET}: no problems in {len(epubs)} file(s).")
        return rc
    print(
        f"{RED}{BOLD}FOUND{RESET}: {problems} problem(s) need review, "
        f"{errors} scan error(s)."
    )
    return 1 | rc


def run_single(
    book_id: int,
    selected: list[str],
    min_chars: int,
    thin_chars: int,
    tag: str | None = None,
    max_doc_chars: int = DEFAULT_MAX_DOC_CHARS,
    json_path: str | Path | None = None,
) -> int:
    """Audit one library book by id — cquarry's single-entity fetch.

    Uses :meth:`CalibreDB.get_book` so only that book's row is read instead
    of caching the entire library layout, then resolves the EPUB through
    cquarry's ``get_format_path``. The audit itself stays strictly read-only;
    ``--tag`` applies via cquarry's opt-in write path only when flagged.
    """
    library_root = resolve_library_root()
    if library_root is None:
        print(
            "ERROR: no metadata.db next to this script or in the current "
            "directory. Run from the library directory."
        )
        return 2

    from cquarry.db import CalibreDB

    try:
        db = CalibreDB(str(library_root / "metadata.db"))
    except Exception as e:
        print(f"ERROR: cannot open {library_root / 'metadata.db'}: {e}")
        return 2
    try:
        rec = db.get_book(book_id)
        if rec is None:
            print(f"ERROR: no book #{book_id} in {library_root}")
            return 2
        title = rec["title"]
        tags = rec["tags"]
        try:
            path = Path(db.get_format_path(book_id, "EPUB", verify=True))
        except (ValueError, FileNotFoundError) as e:
            print(f"ERROR: book #{book_id} ({title}): {e}")
            return 2
    finally:
        db.close()

    try:
        book = load_book(path)
        spine_r = spine_integrity(book)
    except Exception as e:
        print(f"ERROR reading {path.name}: {type(e).__name__}: {e}")
        if json_path is not None:
            write_audit_json(
                json_path,
                [
                    {
                        "id": book_id,
                        "title": title,
                        "path": str(path),
                        "status": "error",
                        "error": f"{type(e).__name__}: {e}",
                        "verdicts": {},
                    }
                ],
                root=library_root,
                selected=selected,
                min_chars=min_chars,
                thin_chars=thin_chars,
                max_doc_chars=max_doc_chars,
                scanned=0,
                error_count=1,
            )
        return 1  # the error record is best-effort; the run already failed

    tag_display = tags[0] if tags else "?"
    print(f"Auditing #{book_id} [{tag_display}] {title}\n  {path}\n")
    problems = 0
    multi = len(selected) > 1
    dispatch = _dir_dispatch(min_chars, thin_chars, max_doc_chars)
    verdicts = []
    corrupt_r = analyze_corrupt(book)
    for key in ALL:
        if key not in selected:
            continue
        if key in ("emptytext", "completeness") and _archive_owns_body(corrupt_r):
            # Corruption or DRM owns the body-text story for this book;
            # reporting EMPTY here would be the wrong disease.
            continue
        problem, status, lines = dispatch[key](book)
        if problem:
            problems += 1
        verdicts.append((key, problem, status, lines))

    problem, status, lines = _corrupt_verdict(corrupt_r)
    if problem:
        problems += 1
    verdicts.append(("archive", problem, status, lines))

    if spine_r["class"] != "ok":
        problem, status, lines = _spine_verdict(spine_r)
        if problem:
            problems += 1
        verdicts.append(("spine", problem, status, lines))

    record: dict = {
        "id": book_id,
        "title": title,
        "path": str(path),
        "status": "clean",
        "verdicts": {},
    }
    for key, problem, status, lines in verdicts:
        _record_verdict(record, key, (problem, status, lines))
    if "spine" not in record["verdicts"]:
        _record_verdict(record, "spine", (False, "OK", []))
    json_ok = True
    if json_path is not None:
        json_ok = write_audit_json(
            json_path,
            [record],
            root=library_root,
            selected=selected,
            min_chars=min_chars,
            thin_chars=thin_chars,
            max_doc_chars=max_doc_chars,
            scanned=1,
            error_count=0,
        )

    for key, problem, status, lines in verdicts:
        if multi:
            print(f"  {key}")
        color = RED if problem else (YELLOW if status != "OK" else GREEN)
        prefix = "      " if multi else "  "
        print(f"{prefix}{color}{status:<6}{RESET} {key}")
        for ln in lines:
            print(f"{prefix}    {ln}")

    rc = 0 if json_ok else 1
    if problems:
        rc = 1
        print(f"\n{RED}{BOLD}FOUND{RESET}: {problems} problem(s) need review.")
    else:
        print(f"\n{GREEN}{BOLD}CLEAN{RESET}: book #{book_id} passed the audit.")
    if tag and problems:
        rc |= _apply_audit_tag(
            library_root,
            tag,
            {key: [book_id] for key, problem, _s, _l in verdicts if problem},
        )
    return rc
