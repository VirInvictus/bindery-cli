"""Accessibility and archive checks over a loaded audit book."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .transforms import _iter_content_markup, walk_attrs

if TYPE_CHECKING:
    from .audit import Book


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
        root_lang = None
        for tag, _, _ in _iter_content_markup(text):
            if tag["name"] is None or tag["close"]:
                continue
            name = tag["name"].lower().rsplit(":", 1)[-1]
            attrs = {
                attr.lower(): value
                for attr, _, value, *_ in walk_attrs(
                    tag[0], tag.end("name") - tag.start()
                )
            }
            if name == "img":
                imgs += 1
                decorative = attrs.get("role", "").strip().lower() in (
                    "presentation",
                    "none",
                ) or attrs.get("aria-hidden", "").strip().lower() in ("true", "1")
                if not decorative and "alt" not in attrs:
                    no_alt += 1
            if name == "html" and root_lang is None:
                root_lang = any(
                    attrs.get(key, "").strip() for key in ("lang", "xml:lang")
                )
            for attr, value in attrs.items():
                if attr.rsplit(":", 1)[-1] == "href":
                    empty_hrefs += value == ""
                    root_absolute += value.startswith("/")
        if root_lang is False:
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
        "protected": book.protected,
        "conflicts": book.conflicts,
    }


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
