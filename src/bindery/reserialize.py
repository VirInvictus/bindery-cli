"""Last-resort structural repair: re-parse a malformed document and re-emit it as
well-formed XHTML.

This is the only part of Bindery that is not a minimal, byte-level edit: it parses the
whole document with html5lib's lenient HTML5 parser (the same recovery a browser does)
and serializes the result back as XHTML, which closes unclosed elements (`<p>`, `<div>`,
`<span>`, `<blockquote>`, ...) that the regex transforms cannot. Because it reformats,
it runs only on documents that are *not* already well-formed, leaving good files exactly
as they are, and only when the user opts in with --reserialize. html5lib is imported
lazily so the rest of Bindery has no third-party dependency.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from .transforms import _START_TAG_RE, _mask_protected

XHTML_NS = "http://www.w3.org/1999/xhtml"

# An HTML document carries an `<html>` root. A broken document without one is
# some other kind of XML (a page template, a sidecar), and html5lib's HTML
# algorithm must never touch it.
_HTML_ROOT_RE = re.compile(r"<html(?=[\s/>])", re.IGNORECASE)

# The reserved namespace and the standard foreign prefixes, registered so
# the serialization reads xmlns:svg= instead of a generated ns0: (issue #54).
_XMLNS_NS = "{http://www.w3.org/2000/xmlns/}"
_FOREIGN_PREFIXES = (
    ("svg", "http://www.w3.org/2000/svg"),
    ("math", "http://www.w3.org/1998/Math/MathML"),
    ("xlink", "http://www.w3.org/1999/xlink"),
    ("epub", "http://www.idpf.org/2007/ops"),
)


def _serialize(root) -> str:
    """Serialize the rebuilt tree without the reserved xmlns binding.

    html5lib records each foreign element's xmlns attribute in the reserved
    {http://www.w3.org/2000/xmlns/} namespace, and ElementTree serializes
    that as a prefix binding, which W3C Namespaces in XML 1.0 makes a fatal
    namespace error (issue #54: a broken XHTML page carrying inline SVG or
    MathML reserialized into XML every strict parser rejected). The recorded
    attributes are dropped: ElementTree re-emits the real declarations from
    the element and attribute namespaces itself. ET.register_namespace is
    process-global: any later ET serialization in this interpreter spells
    those four namespaces with these prefixes (no in-repo consumer today;
    the plugin never enables --reserialize)."""
    for el in root.iter():
        for attr in [a for a in el.attrib if a.startswith(_XMLNS_NS)]:
            del el.attrib[attr]
    for prefix, uri in _FOREIGN_PREFIXES:
        ET.register_namespace(prefix, uri)
    return ET.tostring(root, encoding="unicode")


def reserialize_if_broken(s: str) -> tuple[str, int]:
    """If `s` is not well-formed XML and carries an `<html>` root, re-parse it
    leniently and re-emit as XHTML.

    Returns (text, 1) if it was rebuilt, or (s, 0) if it already parsed or is
    not HTML. A broken non-HTML XML sidecar is left untouched: html5lib's
    HTML algorithm would structurally rewrite it (html/body-wrapped,
    ns0:-prefixed) while leaving it well-formed, which is corruption, not
    repair (reported 2026-09-08). Raises RuntimeError if html5lib is needed
    but not installed.
    """
    try:
        ET.fromstring(s)
        return s, 0
    except ET.ParseError:
        pass

    root_tag = _START_TAG_RE.search(_mask_protected(s))
    if root_tag is None or not _HTML_ROOT_RE.match(root_tag[0]):
        return s, 0

    try:
        import html5lib
    except ImportError as e:  # pragma: no cover
        raise RuntimeError(
            "--reserialize requires html5lib (install it: uv pip install html5lib)"
        ) from e

    root = html5lib.parse(s, treebuilder="etree", namespaceHTMLElements=False)
    root.set("xmlns", XHTML_NS)
    body = _serialize(root)
    out = f'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n{body}'
    # The gate cannot read what the parser cannot: verify the round trip
    # before claiming a repair (issue #54's old output failed its own parse).
    try:
        ET.fromstring(out)
    except ET.ParseError:
        return s, 0
    return out, 1
