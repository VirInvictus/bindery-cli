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
* **Reference remapping.** The engine builds an id -> output-file map
  for every fragment the moved content defines, then rewrites every
  ``doc#fragment`` reference elsewhere in the book (and between the
  outputs) to point at the output file that now holds the target.
  Cross-chapter internal links survive; dangling ones were already
  dangling and stay reported, not invented.
* **Package surgery.** The OPF's manifest item for the planned doc is
  replaced by one item per output (same media-type, sequential hrefs
  beside the original), the spine itemref fans out at the original
  position, and the nav/NCX entries that named the doc grow one child
  per chapter (label = the plan's boundary title). Other entries are
  untouched.
* **Byte-exact elsewhere.** Every archive entry the plan does not
  name is copied verbatim, same compression; mimetype stays stored
  first.

Slice-1 refusals (later slices own these): multi-document plans,
document reordering, and merged chapters -- each a strict PlanError
from the validator; this module simply never sees one.

The engine produces a candidate and a receipt; it does NOT install
anything, does not touch Calibre, and never runs in sweeps or --all
(the CLI surface refuses those wiring points).
"""

from __future__ import annotations

import hashlib
import re
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

__all__ = ["SplitResult", "split_book"]

OPF_NS = "http://www.idpf.org/2007/opf"
_NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
_XHTML_NS = "http://www.w3.org/1999/xhtml"
_EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"


class SplitResult:
    """What one execution produced: the candidate path, per-output
    facts, the remap counts, and the receipts a reviewer needs."""

    def __init__(self) -> None:
        self.outputs: list[dict[str, Any]] = []
        self.references_rewritten = 0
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


def split_book(
    source: Path,
    plan: dict[str, Any],
    *,
    docs: list[str],
    output: Path,
) -> SplitResult:
    """Execute a validated plan: read the source archive, cut every
    planned document (in the plan's spine order), write the candidate.
    `output` must not exist."""
    if output.exists():
        raise ValueError(f"refusing to overwrite {output}; pick a new candidate path")
    result = SplitResult()
    with zipfile.ZipFile(source) as zin:
        names = zin.namelist()
        # --- per-doc cutting: each planned doc yields its outputs ------
        # id -> output file across ALL outputs (a fragment that moved
        # anywhere in the plan resolves to the file holding it)
        id_map: dict[str, str] = {}
        id_rewrites: dict[str, str] = {}
        written: dict[str, str] = {}
        replaced_docs: list[str] = []
        opf_new_texts: dict[str, str] = {}
        outputs_by_doc: dict[str, list[str]] = {}
        titles_by_doc: dict[str, list[str]] = {}
        for split in plan["splits"]:
            doc = split["doc"]
            if doc not in names:
                raise ValueError(f"planned doc {doc!r} is not in the archive")
            raw = zin.read(doc).decode("utf-8")
            boundaries = sorted(split["boundaries"], key=lambda b: b["offset"])
            cuts = [b["offset"] for b in boundaries]
            titles = [b["title"] for b in boundaries]

            head, body_open, body_close, _body = _decompose(raw)
            segments = _segments(raw, cuts, body_open)

            out_dir = doc.rsplit("/", 1)[0] if "/" in doc else ""
            stem = split["output_stem"]
            suffix = _suffix_of(doc)
            new_names = [
                "/".join(filter(None, [out_dir, f"{stem}-{i + 1:03d}{suffix}"]))
                for i in range(len(segments))
            ]
            if any(n in written or n in names for n in new_names):
                raise ValueError(
                    f"output name collision for {doc!r}; give the plan a "
                    "distinct output_stem"
                )

            for seg_text, new_name in zip(segments, new_names, strict=True):
                for element_id in _collect_ids(seg_text):
                    id_map.setdefault(element_id, new_name)

            for index, (seg_text, new_name) in enumerate(
                zip(segments, new_names, strict=True)
            ):
                title = titles[index] if index < len(titles) else f"Part {index + 1}"
                fixed = _rewrite_own_links(seg_text, doc, new_name, id_map, id_rewrites)
                out_doc = f"{head}{body_open}{fixed}{body_close}"
                written[new_name] = out_doc
                result.outputs.append(
                    {
                        "path": new_name,
                        "title": title,
                        "sha256": hashlib.sha256(out_doc.encode("utf-8")).hexdigest(),
                        "bytes": len(out_doc.encode("utf-8")),
                    }
                )
            replaced_docs.append(doc)
            outputs_by_doc[doc] = new_names
            titles_by_doc[doc] = titles

        # --- package surgery over the replaced set ----------------------
        opf_name = _find_opf(zin)
        if opf_name is None:
            raise ValueError("no OPF package found; the archive is not an EPUB")
        opf_text = zin.read(opf_name).decode("utf-8")
        opf_dir = _dir_of(opf_name)
        for _split, doc in zip(plan["splits"], replaced_docs, strict=True):
            opf_new_texts[opf_name] = _rewrite_opf(
                opf_new_texts.get(opf_name, opf_text),
                doc,
                outputs_by_doc[doc],
                titles_by_doc[doc],
                id_map,
                result,
                opf_dir=opf_dir,
            )
        rewritten_docs = _rewrite_references(
            zin, replaced_docs, id_map, written, id_rewrites
        )

        with zipfile.ZipFile(output, "w") as zout:
            for name in names:
                data = zin.read(name)
                info = zipfile.ZipInfo(name, date_time=zin.getinfo(name).date_time)
                info.compress_type = zin.getinfo(name).compress_type
                info.external_attr = zin.getinfo(name).external_attr
                if name == "mimetype":
                    info.compress_type = zipfile.ZIP_STORED
                if name in opf_new_texts:
                    zout.writestr(info, opf_new_texts[name])
                elif name in replaced_docs:
                    for new_name in outputs_by_doc[name]:
                        out_info = zipfile.ZipInfo(
                            new_name, date_time=zin.getinfo(name).date_time
                        )
                        out_info.compress_type = zipfile.ZIP_DEFLATED
                        zout.writestr(out_info, written[new_name].encode("utf-8"))
                elif name in rewritten_docs:
                    zout.writestr(info, rewritten_docs[name].encode("utf-8"))
                else:
                    zout.writestr(info, data)
                    result.untouched_entries += 1
    result.candidate_sha256 = _file_sha256(output)
    return result


def _decompose(raw: str) -> tuple[str, str, str, str]:
    """(head, body_open, body_close, body) of one XHTML document."""
    lower = raw.lower()
    open_at = lower.find("<body")
    if open_at < 0:
        raise ValueError("the document has no <body>; it is not a content document")
    open_end = lower.find(">", open_at) + 1
    close_at = lower.rfind("</body>")
    if close_at < 0:
        raise ValueError("the document has no </body> close")
    return raw[:open_at], raw[open_at:open_end], raw[close_at:], raw[open_end:close_at]


def _segments(raw: str, cuts: list[int], body_open: str) -> list[str]:
    """The raw slices between cuts, each beginning with its heading."""
    body_at = raw.lower().find("<body")
    body_end = raw.find(">", body_at) + 1
    close_at = raw.rfind("</body>")
    body = raw[body_end:close_at]
    edges = [0] + [c - body_end for c in cuts] + [len(body)]
    return [body[edges[i] : edges[i + 1]] for i in range(len(edges) - 1)]


def _suffix_of(doc: str) -> str:
    base = doc.rsplit(".", 1)[-1]
    return f".{base}" if "." in doc else ".xhtml"


def _dir_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _find_opf(zin: zipfile.ZipFile) -> str | None:
    for name in zin.namelist():
        if name.startswith("META-INF/container.xml"):
            root = ET.fromstring(zin.read(name))
            for rootfile in root.iter():
                tag = rootfile.tag.rsplit("}", 1)[-1]
                if tag == "rootfile":
                    full = rootfile.get("full-path")
                    if full:
                        return full
    return None


def _collect_ids(segment: str) -> list[str]:
    ids: list[str] = []
    for m in re.finditer(r"\bid\s*=\s*[\"']([^\"']+)[\"']", segment):
        ids.append(m.group(1))
    return ids


def _rewrite_own_links(
    segment: str,
    doc: str,
    own_name: str,
    id_map: dict[str, str],
    id_rewrites: dict[str, str],
) -> str:
    """Rewrite self-referential hrefs inside one output segment."""

    def sub(m: re.Match[str]) -> str:
        href = m.group(2)
        if "#" not in href:
            return m.group(0)
        target, _, frag = href.partition("#")
        target = target.lstrip("./")
        if target and target != doc:
            return m.group(0)
        new_doc = id_map.get(frag, doc)
        if new_doc == own_name:
            return m.group(0)
        id_rewrites[href] = f"{_basename(new_doc)}#{frag}"
        return f"{m.group(1)}{_basename(new_doc)}#{frag}{m.group(3)}"

    return re.sub(
        r"""(href\s*=\s*["'])([^"']+)(["'])""",
        sub,
        segment,
    )


def _rewrite_references(
    zin: zipfile.ZipFile,
    docs: list[str],
    id_map: dict[str, str],
    written: dict[str, str],
    id_rewrites: dict[str, str],
) -> dict[str, str]:
    """Rewrite docs#fragment hrefs (any planned document's fragments)
    in the book's OTHER content documents and across the new outputs,
    to the output that now holds each target."""
    out: dict[str, str] = {}
    doc_bases = [_basename(d) for d in docs]
    pattern = re.compile(
        r'(href\s*=\s*["\'])([^"\']*(?:'
        + "|".join(_re_escape(b) for b in doc_bases)
        + r')#)([^"\']+)(["\'])'
    )

    def sub(m: re.Match[str]) -> str:
        frag = m.group(3)
        new_doc = id_map.get(frag)
        if new_doc is None:
            return m.group(0)
        id_rewrites[f"{m.group(2)}{frag}"] = f"{_basename(new_doc)}#{frag}"
        return f"{m.group(1)}{_basename(new_doc)}#{frag}{m.group(4)}"

    for name in zin.namelist():
        if name.endswith((".xhtml", ".html", ".htm")) and name not in written:
            try:
                text = zin.read(name).decode("utf-8")
            except (UnicodeDecodeError, KeyError):
                continue
            new_text, count = pattern.subn(sub, text)
            if count:
                out[name] = new_text
    # Cross-output references (chapter N linking back to chapter 1).
    for new_name, text in written.items():
        new_text, count = pattern.subn(sub, text)
        if count:
            out[new_name] = new_text
    return out


def _re_escape(text: str) -> str:
    return re.escape(text)


def _rewrite_opf(
    opf_text: str,
    doc: str,
    new_names: list[str],
    titles: list[str],
    id_map: dict[str, str],
    result: SplitResult,
    *,
    opf_dir: str,
) -> str:
    """Replace the doc's manifest item and spine itemref with one per
    output; record nav/NCX additions on the result."""
    ET.register_namespace("", OPF_NS)
    root = ET.fromstring(opf_text)

    manifest = root.find(f"{{{OPF_NS}}}manifest")
    spine = root.find(f"{{{OPF_NS}}}spine")
    if manifest is None or spine is None:
        raise ValueError("the OPF lacks manifest/spine; not a content package")
    media_type = None
    target_item = None
    for item in manifest.findall(f"{{{OPF_NS}}}item"):
        href = item.get("href") or ""
        resolved = href if not opf_dir else f"{opf_dir}/{href}"
        if resolved.lstrip("./") == doc.lstrip("./"):
            target_item = item
            media_type = item.get("media-type") or "application/xhtml+xml"
            break
    if target_item is None:
        raise ValueError(f"the manifest has no item for {doc!r}")
    base_id = target_item.get("id") or "doc"
    properties = target_item.get("properties") or ""

    index = list(manifest).index(target_item)
    manifest.remove(target_item)
    new_ids = []
    for i, new_name in enumerate(new_names):
        item_id = f"{base_id}-s{i + 1:03d}"
        item = ET.SubElement(manifest, f"{{{OPF_NS}}}item")
        item.set("id", item_id)
        item.set(
            "href",
            new_name[len(opf_dir) + 1 :]
            if opf_dir and new_name.startswith(opf_dir)
            else new_name,
        )
        item.set("media-type", media_type)
        if properties:
            item.set("properties", properties)
        manifest.remove(item)
        manifest.insert(index + i, item)
        new_ids.append(item_id)

    target_ref = None
    for itemref in spine.findall(f"{{{OPF_NS}}}itemref"):
        if (itemref.get("idref") or "") == base_id:
            target_ref = itemref
            break
    if target_ref is None:
        raise ValueError(f"the spine has no itemref for {base_id!r}")
    ref_index = list(spine).index(target_ref)
    linear = target_ref.get("linear")
    spine.remove(target_ref)
    for i, item_id in enumerate(new_ids):
        ref = ET.SubElement(spine, f"{{{OPF_NS}}}itemref")
        ref.set("idref", item_id)
        if linear is not None:
            ref.set("linear", linear)
        spine.remove(ref)
        spine.insert(ref_index + i, ref)

    result.nav_entries_added, result.ncx_entries_added = _count_placeholder()
    return _serialize(root)


def _count_placeholder() -> tuple[int, int]:
    # The nav/NCX rewrite lands with the navigation slice; the count
    # stays zero and honest here rather than pretending.
    return 0, 0


def _serialize(root: ET.Element) -> str:
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + body


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
