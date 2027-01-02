"""The reviewed split execution engine (#291).

Takes a VALIDATED plan (the #290 contract: per-boundary human approval,
sha256-bound to the source) and produces a NEW candidate EPUB in which
the planned document has been cut at heading boundaries into N output
documents. The original file is never touched; the candidate carries
its own receipts and must pass the standard gates (epubcheck + the
verify verb's strict comparison) before any install conversation even
begins.

Mechanics, in the order they matter:

* **Whole-element cuts.** Every boundary offset points at a heading
  start tag (validated by #290), so each output file is a verbatim
  slice of the source document sharing the original ``<head>``: markup
  between boundaries moves byte-exact, and nothing is ever cut inside
  an element.
* **Reference remapping.** The engine first maps every (planned
  document, id) pair to the output file that now holds it, then rewrites
  every reference to a planned document, in the book's other documents,
  its NCX and guide, and the outputs themselves, as a path relative to
  the file that holds the reference. A reference without a fragment, or
  with one no element carries, goes to the first output. A bare
  ``#fragment`` that was already dangling is left as it is.
* **Package surgery.** The OPF's manifest item for the planned doc is
  replaced by one item per output (same media-type, sequential hrefs
  beside the original) and the spine itemref fans out at the original
  position; the rest of the package keeps its bytes. The nav and NCX keep their entries, retargeted; rebuilding
  their hierarchy is #316's surface.
* **Byte-exact elsewhere.** Every archive entry with nothing to rewrite
  is copied verbatim, same compression; mimetype stays stored first.
* **All or nothing.** A signed or encrypted book is refused before any
  output exists, and the candidate is built in a sibling temporary file
  that takes its name only when complete.

Document reordering and merged chapters are refused by the validator with
a strict PlanError; this module simply never sees one.

The engine produces a candidate and a receipt; it does NOT install
anything, does not touch Calibre, and never runs in sweeps or --all
(the CLI surface refuses those wiring points).
"""

from __future__ import annotations

import hashlib
import html
import os
import posixpath
import re
import shutil
import zipfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote
from xml.etree import ElementTree as ET

from ._archive import EpubArchive, file_sha256, resolve_href, safe_xml_parse
from ._audit_book import rootfile_paths
from ._graph import manifest_items
from ._protection import require_repairable
from ._splitplan import scan_document
from .transforms import _attr_escape, outside_protected_map, outside_raw_text_map

__all__ = ["SplitResult", "split_book"]

# Members that can point into a content document, by name or declared type.
_REFERRER_SUFFIXES = (".xhtml", ".html", ".htm", ".xht", ".ncx", ".svg", ".smil")
_REFERRER_TYPES = frozenset(
    {
        "application/xhtml+xml",
        "application/x-dtbncx+xml",
        "application/smil+xml",
        "image/svg+xml",
    }
)
_TAG_RE = re.compile(r"""<([a-zA-Z][\w:.-]*)((?:"[^"]*"|'[^']*'|[^>"'])*+)>""")
_ATTR_RE = re.compile(r"""(?<=\s)([\w:.-]+)(\s*=\s*)("[^"]*"|'[^']*')""")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_REFERENCE_ATTRS = frozenset({"href", "xlink:href", "src", "data", "epub:textref"})


class SplitResult:
    """What one execution produced: the candidate path, per-output
    facts, the remap counts, and the receipts a reviewer needs."""

    def __init__(self) -> None:
        self.outputs: list[dict[str, Any]] = []
        self.references_rewritten = 0
        # The nav/NCX hierarchy rewrite lands with the navigation slice;
        # these stay zero and honest here rather than pretending.
        self.nav_entries_added = 0
        self.ncx_entries_added = 0
        self.untouched_entries = 0
        self.candidate_sha256 = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "outputs": list(self.outputs),
            "references_rewritten": self.references_rewritten,
            "nav_entries_added": self.nav_entries_added,
            "ncx_entries_added": self.ncx_entries_added,
            "untouched_entries": self.untouched_entries,
            "candidate_sha256": self.candidate_sha256,
        }


class _Moves:
    """Where the planned documents' content went."""

    def __init__(self) -> None:
        self.outputs: dict[str, list[str]] = {}
        self._ids: dict[tuple[str, str], str] = {}

    def add(self, doc: str, pieces: list[tuple[str, str]]) -> None:
        """Record `doc`'s (output name, text) pieces, in reading order. The
        first element to carry an id is the one a link reaches."""
        self.outputs[doc] = [name for name, _text in pieces]
        for name, text in pieces:
            for element_id in _collect_ids(text):
                self._ids.setdefault((doc, element_id), name)

    def retarget(self, href: str, referrer: str, output: str | None) -> str | None:
        """The new spelling of a decoded reference, or None to leave it. A
        reference inside a planned document resolves against the original
        `referrer` and is written for the `output` that now holds it."""
        path, mark, fragment = href.partition("#")
        doc = resolve_href(path, posixpath.dirname(referrer)) if path else referrer
        if doc not in self.outputs:
            return None
        target = self._ids.get((doc, fragment)) or self._ids.get(
            (doc, unquote(fragment))
        )
        if not path and target in (None, output):
            return None
        return _relative(target or self.outputs[doc][0], referrer) + mark + fragment


def split_book(
    source: Path,
    plan: dict[str, Any],
    *,
    docs: list[str],
    output: Path,
) -> SplitResult:
    """Execute a validated plan: read the source archive, cut every
    planned document (in the plan's spine order), write the candidate.
    `output` must not exist, and appears only once it is complete."""
    if os.path.lexists(output):
        raise ValueError(f"refusing to overwrite {output}; pick a new candidate path")
    result = SplitResult()
    with EpubArchive(source, cache_bytes=0) as zin:
        opf_name = _find_opf(zin)
        if opf_name is None:
            raise ValueError("no OPF package found; the archive is not an EPUB")
        opf_data = zin.read(opf_name)
        package = safe_xml_parse(opf_data)
        if package is None:
            raise ValueError(f"the package document {opf_name!r} does not parse")
        media_types = {
            item.path: item.media_type.lower()
            for item in manifest_items(package, opf_name)
        }
        require_repairable(zin, media_types)

        names = set(zin.namelist())
        moves = _Moves()
        pieces: dict[str, list[tuple[str, str]]] = {}
        frames: dict[str, tuple[str, str]] = {}
        titles: dict[str, str] = {}
        continues: dict[str, str] = {}
        taken = set(names)
        for split in plan["splits"]:
            doc = split["doc"]
            if split.get("decision", "split") != "split":
                continue  # reviewed, and left whole
            if doc not in names:
                raise ValueError(f"planned doc {doc!r} is not in the archive")
            boundaries = sorted(split["boundaries"], key=lambda b: b["offset"])
            head, segments, tail, first_title = _cut(
                zin.read(doc).decode("utf-8"), [b["offset"] for b in boundaries]
            )
            suffix = posixpath.splitext(doc)[1] or ".xhtml"
            new_names = [
                posixpath.join(
                    posixpath.dirname(doc), f"{split['output_stem']}-{i:03d}{suffix}"
                )
                for i in range(1, len(segments) + 1)
            ]
            if taken.intersection(new_names):
                raise ValueError(
                    f"output name collision for {doc!r}; give the plan a "
                    "distinct output_stem"
                )
            taken.update(new_names)
            pieces[doc] = list(zip(new_names, segments, strict=True))
            frames[doc] = (head, tail)
            # A boundary titles the output it starts. The first output starts
            # at the top of the document, before any boundary.
            boundary_titles = [b.get("title") or "" for b in boundaries]
            titles.update(
                zip(new_names, [first_title or "Part 1", *boundary_titles], strict=True)
            )
            chapter = new_names[0]
            for name, boundary in zip(new_names[1:], boundaries, strict=True):
                if boundary.get("kind") == "continuation":
                    continues[name] = chapter
                else:
                    chapter = name
            # Every output repeats the head, so an id there reads as the
            # first output's.
            (first, text), *rest = pieces[doc]
            moves.add(doc, [(first, head + text), *rest])

        # Every id's new home is known: references can move now.
        def rewrite(text: str, referrer: str, output_name: str | None = None) -> str:
            text, count = _rewrite_references(
                text, lambda href: moves.retarget(href, referrer, output_name)
            )
            result.references_rewritten += count
            return text

        # surrogateescape hands back every byte it cannot decode.
        opf_text = opf_data.decode("utf-8", "surrogateescape")
        written: dict[str, list[tuple[str, bytes]]] = {}
        for doc, parts in pieces.items():
            head, tail = frames[doc]
            written[doc] = []
            for new_name, segment in parts:
                data = rewrite(head + segment + tail, doc, new_name).encode("utf-8")
                written[doc].append((new_name, data))
                result.outputs.append(
                    {
                        "path": new_name,
                        "title": titles[new_name],
                        "continues": continues.get(new_name),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "bytes": len(data),
                    }
                )
            opf_text = _fan_out(opf_text, package, opf_name, doc, moves.outputs[doc])
        opf_text = rewrite(opf_text, opf_name)
        replaced = {opf_name: opf_text.encode("utf-8", "surrogateescape")}
        for name in sorted(names - pieces.keys() - {opf_name}):
            if (
                name.lower().endswith(_REFERRER_SUFFIXES)
                or media_types.get(name) in _REFERRER_TYPES
            ):
                before = result.references_rewritten
                text = zin.read(name).decode("utf-8", "surrogateescape")
                text = rewrite(text, name)
                if result.references_rewritten != before:
                    replaced[name] = text.encode("utf-8", "surrogateescape")

        _write_candidate(zin, output, written, replaced, result)
    return result


def _write_candidate(
    zin: zipfile.ZipFile,
    output: Path,
    written: dict[str, list[tuple[str, bytes]]],
    replaced: dict[str, bytes],
    result: SplitResult,
) -> None:
    """Build the candidate beside `output`, then give it that name."""
    temporary = output.with_name(f".{output.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("xb") as raw, zipfile.ZipFile(raw, "w") as zout:
            for entry in zin.infolist():
                name = entry.filename
                if zin.getinfo(name) is not entry:
                    continue  # shadowed by a later entry of the same name
                if name in written:
                    for new_name, data in written[name]:
                        info = zipfile.ZipInfo(new_name, date_time=entry.date_time)
                        info.compress_type = zipfile.ZIP_DEFLATED
                        info.external_attr = entry.external_attr
                        zout.writestr(info, data)
                    continue
                info = zipfile.ZipInfo(name, date_time=entry.date_time)
                info.external_attr = entry.external_attr
                info.compress_type = (
                    zipfile.ZIP_STORED if name == "mimetype" else entry.compress_type
                )
                if name in replaced:
                    zout.writestr(info, replaced[name])
                    continue
                info.file_size = entry.file_size
                with zin.open(entry) as reader, zout.open(info, "w") as writer:
                    shutil.copyfileobj(reader, writer)
                result.untouched_entries += 1
        result.candidate_sha256 = file_sha256(temporary)
        if os.path.lexists(output):
            raise ValueError(f"refusing to overwrite {output}; it now exists")
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)


def _cut(raw: str, cuts: list[int]) -> tuple[str, list[str], str, str]:
    """(everything through the body tag, the body's slices, everything from
    the body's end, the first heading's text) for one document."""
    scan = scan_document(raw)
    if scan.frame_start is None or scan.frame_end is None:
        raise ValueError("the document has no complete <body>")
    edges = [scan.frame_start, *cuts, scan.frame_end]
    if any(a >= b for a, b in zip(edges, edges[1:], strict=False)):
        raise ValueError("a boundary is outside the document body")
    segments = [raw[a:b] for a, b in zip(edges, edges[1:], strict=False)]
    first = scan.anchors[0] if scan.anchors else None
    title = first.text if first is not None and first.offset < edges[1] else ""
    return raw[: edges[0]], segments, raw[edges[-1] :], title


def _find_opf(zin: zipfile.ZipFile) -> str | None:
    if "META-INF/container.xml" not in zin.namelist():
        return None
    root = safe_xml_parse(zin.read("META-INF/container.xml"))
    return next(iter(rootfile_paths(root)), None) if root is not None else None


def _collect_ids(markup: str) -> list[str]:
    """Every link target `markup` defines, in document order."""
    ids: list[str] = []

    def collect(span: str) -> tuple[str, int]:
        for tag in _TAG_RE.finditer(span):
            for attr in _ATTR_RE.finditer(tag[2]):
                if attr[1] in ("id", "xml:id") or (
                    attr[1] == "name" and tag[1].lower() == "a"
                ):
                    ids.append(html.unescape(attr[3][1:-1]))
        return span, 0

    outside_raw_text_map(markup, collect)
    return ids


def _rewrite_references(
    markup: str, retarget: Callable[[str], str | None]
) -> tuple[str, int]:
    """Apply `retarget` to every reference attribute outside comments,
    CDATA, scripts, and styles."""
    count = 0

    def attribute(m: re.Match[str]) -> str:
        nonlocal count
        if m[1].lower() not in _REFERENCE_ATTRS:
            return m[0]
        quoted = m[3]
        new = retarget(html.unescape(quoted[1:-1]).strip())
        if new is None:
            return m[0]
        count += 1
        mark = quoted[0]
        return f"{m[1]}{m[2]}{mark}{_attr_escape(new, mark)}{mark}"

    def tags(span: str) -> tuple[str, int]:
        return _TAG_RE.sub(
            lambda t: f"<{t[1]}{_ATTR_RE.sub(attribute, t[2])}>", span
        ), 0

    return outside_raw_text_map(markup, tags)[0], count


def _relative(target: str, referrer: str) -> str:
    """The URL that names archive member `target` from `referrer`."""
    base = "/" + posixpath.dirname(referrer)
    return quote(posixpath.relpath("/" + target, base), safe="/!$&'()*+,;=@~")


def _fan_out(
    opf_text: str, package: ET.Element, opf_name: str, doc: str, new_names: list[str]
) -> str:
    """Replace the doc's manifest item and spine itemref with one per
    output. The tags are edited in place, because serializing the parsed
    package would drop the prefixes of attributes such as `opf:role`."""
    used = {element.get("id") for element in package.iter()}
    item_id = next(
        (item.id for item in manifest_items(package, opf_name) if item.path == doc),
        None,
    )
    if item_id is None:
        raise ValueError(f"the manifest has no item for {doc!r}")
    new_ids: list[str] = []
    for i in range(1, len(new_names) + 1):
        new_id = f"{item_id}-s{i:03d}"
        while new_id in used:
            new_id += "x"
        used.add(new_id)
        new_ids.append(new_id)
    items = [
        {"id": new_id, "href": _relative(name, opf_name)}
        for new_id, name in zip(new_ids, new_names, strict=True)
    ]
    # Only the first itemref can keep an id, or a page-spread property.
    refs = [{"idref": new_ids[0]}] + [
        {"idref": new_id, "id": None, "properties": None} for new_id in new_ids[1:]
    ]
    opf_text = _repeat_tag(opf_text, "item", "id", item_id, items)
    return _repeat_tag(opf_text, "itemref", "idref", item_id, refs)


def _repeat_tag(
    markup: str, element: str, key: str, value: str, copies: list[dict[str, str | None]]
) -> str:
    """Replace the first `element` whose `key` is `value` with one copy per
    entry of `copies`, which maps attributes to new values, or to None to
    drop them."""
    tag_re = re.compile(
        rf"(\s*)<((?:[\w.-]+:)?{element})(?=\s)"
        r"""((?:"[^"]*"|'[^']*'|[^>"'])*+)(>(?:\s*</\2\s*>)?)"""
    )
    done = False

    def tag(m: re.Match[str]) -> str:
        nonlocal done
        attributes = {a[1]: html.unescape(a[3][1:-1]) for a in _ATTR_RE.finditer(m[3])}
        if done or attributes.get(key) != value:
            return m[0]
        done = True
        return "".join(
            f"{m[1]}<{m[2]}{_set_attributes(m[3], changes)}{m[4]}" for changes in copies
        )

    markup, _ = outside_protected_map(markup, lambda span: (tag_re.sub(tag, span), 0))
    if not done:
        raise ValueError(f"the package has no {element} with {key} {value!r}")
    return markup


def _mask(markup: str) -> str:
    """`markup` with every comment blanked, so offsets still line up."""
    return _COMMENT_RE.sub(lambda m: " " * len(m[0]), markup)


def _tags(masked: str, element: str) -> Iterable[re.Match[str]]:
    return re.finditer(
        rf"<((?:[\w.-]+:)?){element}(?=[\s/>])"
        r"""((?:"[^"]*"|'[^']*'|[^>"'])*+)>(?:\s*</\1"""
        rf"{element}\s*>)?",
        masked,
    )


def _attribute(tag_attributes: str, name: str) -> str | None:
    for m in _ATTR_RE.finditer(tag_attributes):
        if m[1] == name:
            return html.unescape(m[3][1:-1])
    return None


def _set_attributes(attributes: str, changes: dict[str, str | None]) -> str:
    def attribute(m: re.Match[str]) -> str:
        if m[1] not in changes:
            return m[0]
        new = changes[m[1]]
        mark = m[3][0]
        return (
            "" if new is None else f"{m[1]}{m[2]}{mark}{_attr_escape(new, mark)}{mark}"
        )

    return _ATTR_RE.sub(attribute, attributes)
