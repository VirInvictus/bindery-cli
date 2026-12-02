"""The EPUB 2 to EPUB 3 migration's deterministic ports (issue #70 item 3b,
the 2.0-C readiness work): the OPF guide to landmark `epub:type` mapping
and the `xml:lang` to `lang` root-attribute sync.

These are the pieces of the 2.0 upgrade lane that port cleanly into
stdlib before their flags exist (`--landmarks-from-guide`,
`--upgrade-package`, the roadmap's 2.0-C program): pure functions over
text, no consumer yet, tested so the flags that call them inherit green
paths. The mapping is the one Calibre's `oeb/polish/upgrade.py` ships for
the same job, guide type to `epub:type` value, lowercased on lookup, with
the empty-string `notes` mapping meaning "no epub:type equivalent" rather
than a value. Nothing here mutates a book: every consumer is a future
flag that will run under the gate like any other repair.
"""

from __future__ import annotations

import re

from bindery.transforms import _outside_protected, walk_attrs

# Guide `type` -> EPUB 3 landmark `epub:type`. Ported from Calibre
# oeb/polish/upgrade.py's guide_epubtype_map (the same job, the same
# spelling rules); `notes` maps to the empty string because EPUB 3 has no
# notes landmark value -- the guide reference simply earns no epub:type.
GUIDE_EPUBTYPE_MAP: dict[str, str] = {
    "acknowledgements": "acknowledgments",
    "other.afterword": "afterword",
    "other.appendix": "appendix",
    "other.backmatter": "backmatter",
    "bibliography": "bibliography",
    "text": "bodymatter",
    "other.chapter": "chapter",
    "colophon": "colophon",
    "other.conclusion": "conclusion",
    "other.contributors": "contributors",
    "copyright-page": "copyright-page",
    "cover": "cover",
    "dedication": "dedication",
    "other.division": "division",
    "epigraph": "epigraph",
    "other.epilogue": "epilogue",
    "other.errata": "errata",
    "other.footnotes": "footnotes",
    "foreword": "foreword",
    "other.frontmatter": "frontmatter",
    "glossary": "glossary",
    "other.halftitlepage": "halftitlepage",
    "other.imprint": "imprint",
    "other.imprimatur": "imprimatur",
    "index": "index",
    "other.introduction": "introduction",
    "other.landmarks": "landmarks",
    "other.loa": "loa",
    "loi": "loi",
    "lot": "lot",
    "other.lov": "lov",
    "notes": "",
    "other.notice": "notice",
    "other.other-credits": "other-credits",
    "other.part": "part",
    "other.preamble": "preamble",
    "preface": "preface",
    "other.prologue": "prologue",
    "other.rearnotes": "rearnotes",
    "other.subchapter": "subchapter",
    "title-page": "titlepage",
    "toc": "toc",
    "other.volume": "volume",
    "other.warning": "warning",
}


def guide_epubtype_for(gtype: str) -> str | None:
    """The epub:type value for one OPF guide `type`, case-insensitively;
    None when the guide type has no landmark equivalent (unknown types,
    and `notes`, whose value is deliberately the empty string). A
    Calibre custom guide type (`other.calibre-epub-type-X`, what a
    downgraded EPUB 3 landmark round-trips as) restores X, the same arm
    Calibre's own upgrade rides."""
    gtype = gtype.lower()
    prefix = "other.calibre-epub-type-"
    if gtype.startswith(prefix):
        return gtype[len(prefix) :] or None
    return GUIDE_EPUBTYPE_MAP.get(gtype) or None


# The root element's start tag, matched once: the `lang` sync touches the
# `<html>` element only, and a quoted value inside an attribute cannot end
# the match early. The attributes themselves are read by the sequential
# walker (issue #47's discipline), so a `lang=` spelled inside another
# attribute's quoted value is never the root's declaration.
_HTML_ROOT_TAG_RE = re.compile(
    r"""<html(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*?)\s*(/?)>""",
    re.IGNORECASE | re.DOTALL,
)


@_outside_protected
def sync_lang_attributes(html_text: str) -> tuple[str, int]:
    """Add `lang` to the root `<html>` element from its `xml:lang`, when the
    root carries `xml:lang` and no bare `lang`.

    EPUB 2's XHTML 1.1 forbids the bare `lang` attribute, so EPUB 2
    documents carry `xml:lang` only; EPUB 3 wants both (software that
    reads only `lang` sees nothing otherwise). Adding the bare attribute
    repeats the declaration the document already makes: rendering is
    untouched, and the XML validity question is the upgrade lane's to
    gate. An html root without `xml:lang` is untouched; a document with
    no `<html>` start tag is untouched. The protected-span machinery
    (comments and CDATA) runs the match per unprotected chunk, so a
    `<html>` spelled inside a comment is never the root."""
    m = _HTML_ROOT_TAG_RE.search(html_text)
    if m is None:
        return html_text, 0
    saw_lang = False
    xml_lang: str | None = None
    quote = '"'
    for name, q, val, _a, _b, _vs, _ve in walk_attrs(m.group(0), 1):
        if not q:
            continue
        local = name.lower()
        if local == "lang":
            saw_lang = True
        elif local == "xml:lang":
            xml_lang = val
            quote = q
    if saw_lang or xml_lang is None:
        return html_text, 0
    attrs = m.group(1)
    insertion = f"{attrs} lang={quote}{xml_lang}{quote}"
    start, end = m.span(1)
    out = html_text[:start] + insertion + html_text[end:]
    return out, 1
