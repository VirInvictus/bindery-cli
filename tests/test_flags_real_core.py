"""Every repair flag, driven through the real command line and the real
repair core (no mocks). The 2026-10-02 test-gap sweep named this gap:
almost every CLI-level test mocks bindery.cli.repair_epub, so only a
couple of flags were ever proven to work from argv. Each row here runs
`bindery repair <fixture> <out> --<flag> --no-validate --json` through
main() against a minimal book carrying exactly that flag's defect, and
asserts the flag's own fix key fired in the JSON record.

--no-validate is deliberate: the gate itself is pinned by the
mocked-oracle tests and runs for real wherever epubcheck exists; CI has
no epubcheck, and this file pins the argv-to-fix path, which is
flag-independent of the oracle."""

import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

from bindery._capabilities import operation_matrix
from bindery._repair_options import _REPAIR_FLAG_TABLE
from bindery.cli import main

try:
    import html5lib  # noqa: F401

    HAVE_HTML5LIB = True
except ImportError:
    HAVE_HTML5LIB = False

CONTAINER = (
    '<?xml version="1.0"?><container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n"

LONG = (
    "the quick brown fox jumped over the lazy dog and then kept on running for many "
    "miles across the wide green fields under a bright and cloudless summer sky"
)

STUB_DOC = (
    '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
    "<body>This content is not available.</body></html>"
)


def _doc(body: str, *, title: str = "t") -> str:
    return (
        '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
        f"<head><title>{title}</title></head><body>{body}</body></html>"
    )


def _opf(items, refs, *, version: str = "2.0", meta: str = "", guide: str = "") -> str:
    return (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" '
        f'version="{version}" unique-identifier="id">'
        f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">{meta}</metadata>'
        f"<manifest>{''.join(items)}</manifest>"
        f"<spine>{''.join(refs)}</spine>{guide}</package>"
    )


def _item(id_: str, href: str, mt: str = "application/xhtml+xml") -> str:
    return f'<item id="{id_}" href="{href}" media-type="{mt}"/>'


def _ref(id_: str) -> str:
    return f'<itemref idref="{id_}"/>'


def _fixtures() -> dict:
    """flag option -> (entries, expected fix key). Each book is minimal and
    carries exactly one flag's defect; the assertion is that the flag's own
    fix key fires through the real core."""
    c1 = _item("c1", "c1.xhtml")
    r1 = _ref("c1")
    plain = _doc("<p>word word word word</p>")
    scheme_opf = (
        '<?xml version="1.0"?><package '
        'xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="uid"><metadata '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>t</dc:title><dc:language>en</dc:language>"
        '<dc:identifier id="uid" opf:scheme="isbn">9780000000000'
        "</dc:identifier></metadata>"
        f"<manifest>{c1}</manifest><spine>{r1}</spine></package>"
    )
    scheme_entries = {
        "OEBPS/content.opf": scheme_opf,
        "OEBPS/c1.xhtml": plain,
    }
    delim_manifest = _opf([c1, _item("d", "Book_#01.htm")], [r1, _ref("d")])
    delim_entries = {
        "OEBPS/content.opf": delim_manifest,
        "OEBPS/c1.xhtml": plain,
        "OEBPS/Book_#01.htm": plain,
    }
    # the OPF carries the bracketed href: a standalone --encode-ref-brackets
    # selection must reach the OPF branch (the dispatch listed it nowhere
    # before v1.1.0, so the documented "runs on the OPF" never fired alone)
    bracket_entries = {
        "OEBPS/content.opf": _opf([c1, _item("d", "k[1].htm")], [r1, _ref("d")]),
        "OEBPS/c1.xhtml": plain,
        "OEBPS/k[1].htm": plain,
    }
    compressed_chapter = zipfile.ZipInfo("OEBPS/c1.xhtml")
    compressed_chapter.compress_type = zipfile.ZIP_BZIP2
    guide = '<guide><reference type="text" href="c1.xhtml"/></guide>'
    return {
        "--rewire-package-uid": (
            {
                "OEBPS/content.opf": _opf(
                    [c1],
                    [r1],
                    meta='<dc:identifier id="actual">urn:test</dc:identifier>',
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "package_uid_rewired",
        ),
        "--recover-uid-from-ncx": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("ncx", "toc.ncx", "application/x-dtbncx+xml")],
                    [r1],
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/toc.ncx": (
                    '<?xml version="1.0"?>'
                    '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                    '<head><meta name="dtb:uid" content="urn:uuid:recovered"/></head>'
                    "<docTitle><text>t</text></docTitle><navMap>"
                    '<navPoint id="np1" playOrder="1">'
                    "<navLabel><text>Ch1</text></navLabel>"
                    '<content src="c1.xhtml"/></navPoint></navMap></ncx>'
                ),
            },
            "package_uid_recovered_from_ncx",
        ),
        "--fix-ncx-structure": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("ncx", "toc.ncx", "application/x-dtbncx+xml")],
                    [r1],
                    meta='<dc:identifier id="id">urn:uuid:1111</dc:identifier>',
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/toc.ncx": (
                    '<?xml version="1.0"?>'
                    '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
                    "<head/><docTitle><text>t</text></docTitle><navMap>"
                    '<navPoint playOrder="1">'
                    "<navLabel><text>Ch1</text></navLabel>"
                    '<content src="c1.xhtml"/></navPoint></navMap></ncx>'
                ),
            },
            "ncx_version_added",
        ),
        "--prune-empty-nav": (
            {
                "OEBPS/content.opf": _opf([c1], [r1], guide="<guide></guide>"),
                "OEBPS/c1.xhtml": plain,
            },
            "empty_guides_pruned",
        ),
        "--fix-opf-metadata": (
            {
                "OEBPS/content.opf": _opf(
                    [c1],
                    [r1],
                    meta="<dc:language>en_US</dc:language><dc:source></dc:source>",
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "empty_dc_elements_removed",
        ),
        "--normalize-media-types": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("img", "pic.jpg", "image/jpeg")],
                    [r1],
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/pic.jpg": PNG_BYTES,
            },
            "verified_media_types_normalized",
        ),
        "--fix-ocf-hygiene": (
            {
                "OEBPS/content.opf": _opf(
                    [
                        c1,
                        _item("res", "../META-INF/container.xml", "application/xml"),
                    ],
                    [r1],
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "reserved_manifest_items_pruned",
        ),
        "--fix-version-grammar": (
            {
                "OEBPS/content.opf": _opf(
                    [c1],
                    [r1],
                ).replace("<spine>", '<spine page-progression-direction="default">'),
                "OEBPS/c1.xhtml": plain,
            },
            "redundant_opf_attrs_stripped",
        ),
        "--fix-css-syntax": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("css", "style.css", "text/css")], [r1]
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/style.css": "p { color: red;\n",
            },
            "css_unterminated_blocks_closed",
        ),
        "--fix-legacy-css": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("css", "style.css", "text/css")], [r1]
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/style.css": "p::first-line { color: grey; }\n",
            },
            "legacy_css_normalized",
        ),
        "--fix-css-images": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("css", "style.css", "text/css")], [r1]
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/style.css": 'body { background-image: url("missing.png"); }\n',
            },
            "css_missing_images_fixed",
        ),
        "--fix-svg-casing": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<svg xmlns="http://www.w3.org/2000/svg" viewbox="0 0 10 10">'
                    '<rect width="10" height="10"/></svg>'
                ),
            },
            "svg_names_restored",
        ),
        "--fix-lang-dir": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<p dir="RTL">hello</p>'),
            },
            "dir_values_lowercased",
        ),
        "--fix-nested-lists": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<ul><li>One</li><ul><li>Sub</li></ul></ul>"),
            },
            "nested_lists_attached",
        ),
        "--fix-legacy-attrs": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<p is="bad">hello</p>'),
            },
            "invalid_is_attrs_removed",
        ),
        "--fix-missing-scripts": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<script src="missing.js"></script><p>hi</p>'),
            },
            "missing_scripts_removed",
        ),
        "--fix-charset-encoding": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("css", "s.css", "text/css")], [r1]
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/s.css": '@charset "iso-8859-1";\n/* caf\xe9 */\n'.encode(
                    "latin-1"
                ),
            },
            "css_transcoded_utf8",
        ),
        "--fix-unterminated-entities": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p>a&nbsp b</p>"),
            },
            "unterminated_entities_recovered",
        ),
        "--normalize-epub2-nfc": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p>cafe\u0301</p>"),
            },
            "epub2_text_nfc_normalized",
        ),
        "--fix-uri-refs": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("c2", "ch{1}.xhtml")], [r1, _ref("c2")]
                ),
                "OEBPS/c1.xhtml": _doc('<p><a href="ch{1}.xhtml">next</a></p>'),
                "OEBPS/ch{1}.xhtml": plain,
            },
            "uri_path_chars_encoded",
        ),
        "--prune-package-self-refs": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("self", "content.opf", "application/oebps-package+xml")],
                    [r1],
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "package_self_refs_pruned",
        ),
        "--normalize-zip-compression": (
            {"OEBPS/content.opf": _opf([c1], [r1]), compressed_chapter: plain},
            "zip_members_recompressed",
        ),
        "--transcode-xml-utf8": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p>café</p>")
                .replace(
                    '<?xml version="1.0"?>',
                    '<?xml version="1.0" encoding="ISO-8859-1"?>',
                )
                .encode("iso-8859-1"),
            },
            "xml_documents_transcoded",
        ),
        "--fix-container-version": (
            {
                "META-INF/container.xml": CONTAINER.replace(
                    '<container version="1.0"', "<container"
                ),
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": plain,
            },
            "container_version_fixed",
        ),
        "--dedupe-guides": (
            {
                "OEBPS/content.opf": _opf([c1], [r1], guide=guide + guide),
                "OEBPS/c1.xhtml": plain,
            },
            "duplicate_guides_removed",
        ),
        "--fix-opf-scheme": (scheme_entries, "opf_scheme_stripped"),
        "--strip-presentational-attrs": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<p align="center">Keep this paragraph.</p>'),
            },
            "presentational_attrs_stripped",
        ),
        "--fix-ids": (
            {
                "OEBPS/content.opf": _opf([_item("1bad", "c1.xhtml")], [_ref("1bad")]),
                "OEBPS/c1.xhtml": plain,
            },
            "fix_manifest_ids",
        ),
        "--add-img-alt": (
            {
                "OEBPS/content.opf": _opf([c1, _item("i", "i.png", "image/png")], [r1]),
                "OEBPS/c1.xhtml": _doc('<p>x</p><img src="i.png"/>'),
                "OEBPS/i.png": PNG_BYTES,
            },
            "img_alt_added",
        ),
        "--reserialize": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": (
                    '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                    "<p>one<p>two</body></html>"
                ),
            },
            "reserialized",
        ),
        "--strip-bad-attrs": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<img v:shapes="x" src="i.png"/>'),
            },
            "stripped_invalid_attrs",
        ),
        "--escape-unknown-entities": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p>a &foo; b</p>"),
            },
            "escape_unknown_entities",
        ),
        "--fix-empty-body": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": (
                    '<html xmlns="http://www.w3.org/1999/xhtml"><body></body></html>'
                ),
            },
            "fix_empty_body",
        ),
        "--fix-missing-title": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": (
                    '<html xmlns="http://www.w3.org/1999/xhtml">'
                    "<head></head><body><p>x</p></body></html>"
                ),
            },
            "fix_missing_title",
        ),
        "--fix-id-colons": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<h2 id="s:1">t</h2><a href="#s:1">go</a>'),
            },
            "fix_id_colons",
        ),
        "--unwrap-block-in-inline": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<span><div class="c">block</div></span>'),
            },
            "unwrap_block_in_inline",
        ),
        "--strip-invalid-value": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<div value="1">x</div>'),
            },
            "strip_invalid_value",
        ),
        "--unwrap-illegal-tags": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<w>hidden</w><p>x</p>"),
            },
            "unwrap_illegal_tags",
        ),
        "--fix-page-map": (
            {
                "OEBPS/content.opf": (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'version="2.0" unique-identifier="id"><metadata/>'
                    f"<manifest>{c1}{_item('n', 'toc.ncx', 'application/x-dtbncx+xml')}"
                    f'</manifest><spine page-map="pmap" toc="n">{r1}</spine></package>'
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/toc.ncx": (
                    '<?xml version="1.0"?>'
                    '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                    "<head/><docTitle><text>t</text></docTitle><navMap>"
                    '<pageList><navTarget id="pg1" playOrder="1">'
                    "<navLabel><text>1</text></navLabel>"
                    '<content src="c1.xhtml"/></navTarget></pageList>'
                    "</navMap></ncx>"
                ),
            },
            "page_map_stripped",
        ),
        "--strip-epub3-attrs": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<p epub:type="chapter" role="doc-chapter" aria-hidden="true">x</p>'
                ),
            },
            "epub3_attrs_stripped",
        ),
        "--fix-duplicate-ids": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<h2 id="heading_id_2">first</h2>'
                    '<h2 id="heading_id_2">second</h2>'
                    '<a href="#heading_id_2">go</a>'
                ),
            },
            "fix_duplicate_ids",
        ),
        "--declare-missing-items": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<p>x</p><img src="images/i.png"/>'),
                "OEBPS/images/i.png": PNG_BYTES,
            },
            "manifest_items_declared",
        ),
        "--wrap-blockquote-inline": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<blockquote><em>quote</em></blockquote>"),
            },
            "blockquote_inline_runs_wrapped",
        ),
        "--relocate-table-filepos": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<table><tr><td>x</td></tr><a id="filepos12"></a></table>'
                ),
            },
            "table_filepos_anchors_relocated",
        ),
        "--downgrade-epub3-tags": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<figure><figcaption>cap</figcaption></figure>"),
            },
            "epub3_tags_downgraded",
        ),
        "--repoint-missing-paths": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc('<img src="../Images/pic.png" alt="test"/>'),
                "OEBPS/pic.png": PNG_BYTES,
            },
            "missing_paths_repointed",
        ),
        "--repoint-moved-fragments": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("c2", "c2.xhtml")], [r1, _ref("c2")]
                ),
                "OEBPS/c1.xhtml": _doc('<a href="#note1">Note</a>'),
                "OEBPS/c2.xhtml": _doc('<p id="note1">Found</p>'),
            },
            "moved_fragments_repointed",
        ),
        "--prune-missing-resources": (
            {
                "OEBPS/content.opf": _opf([c1, _item("orphan", "absent2.xhtml")], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<link href="gone.css" rel="stylesheet" type="text/css"/>'
                    '<img src="absent.png"/>'
                ),
            },
            "dead_links_pruned",
        ),
        "--strip-broken-anchors": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("c2", "c2.xhtml")], [r1, _ref("c2")]
                ),
                "OEBPS/c1.xhtml": _doc(
                    '<a href="c2.xhtml#nope">text</a>'
                    '<a href="#note1" name="note1">note</a>'
                ),
                "OEBPS/c2.xhtml": _doc("<p>no ids here</p>"),
            },
            "broken_fragment_hrefs_stripped",
        ),
        "--prune-dangling-ncx-targets": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("n", "toc.ncx", "application/x-dtbncx+xml")], [r1]
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/toc.ncx": (
                    '<?xml version="1.0"?>'
                    '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                    "<head/><docTitle><text>t</text></docTitle><navMap>"
                    '<navPoint id="nav0" playOrder="1">'
                    "<navLabel><text>Cover</text></navLabel>"
                    '<content src="c0.xhtml"/></navPoint>'
                    '<navPoint id="nav1" playOrder="2">'
                    "<navLabel><text>One</text></navLabel>"
                    '<content src="c1.xhtml"/></navPoint>'
                    "</navMap></ncx>"
                ),
            },
            "ncx_dangling_targets_pruned",
        ),
        "--encode-url-spaces": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("i", "raw name.png", "image/png")], [r1]
                ),
                "OEBPS/c1.xhtml": _doc('<img src="raw name.png"/>'),
                "OEBPS/raw name.png": PNG_BYTES,
            },
            "entries_renamed",
        ),
        "--encode-ref-delims": (delim_entries, "refs_delim_encoded"),
        "--encode-ref-brackets": (bracket_entries, "bracket_refs_encoded"),
        "--prune-missing-css-imports": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/styles/main.css": '@import "gone.css";p{color:black}',
            },
            "missing_css_imports_pruned",
        ),
        "--rename-case-collisions": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("two", "C1.xhtml")], [r1, _ref("two")]
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/C1.xhtml": _doc("<p>second chapter</p>"),
            },
            "case_collisions_renamed",
        ),
        "--strip-dead-font-faces": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/page_styles.css": (
                    "@font-face {\n  font-family: 'Dante';\n"
                    "  src: url(styles/XXXXXXXXXXXXXXXX) format('truetype');\n}\n"
                    "p { margin: 0; }"
                ),
            },
            "dead_font_faces_stripped",
        ),
        "--fix-container": (
            {
                "META-INF/container.xml": (
                    '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="OEBPS/missing.opf" '
                    'media-type="application/oebps-package+xml"/>'
                    "</rootfiles></container>"
                ),
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": plain,
            },
            "container_generated",
        ),
        "--fix-media-types": (
            {
                "OEBPS/content.opf": _opf(
                    [
                        c1,
                        _item("i", "i.png", "image/jpeg"),
                        _item("f", "f.ttf", "text/plain"),
                    ],
                    [r1],
                ),
                "OEBPS/c1.xhtml": _doc("<p>x</p>"),
                "OEBPS/i.png": PNG_BYTES,
                "OEBPS/f.ttf": b"\x00\x01\x00\x00\x00",
            },
            "media_types_normalized",
        ),
        "--fix-cover": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("cov", "cover.png", "image/jpeg")],
                    [r1],
                    meta='<meta name="cover" content="nope"/>',
                    guide='<guide><reference type="cover" href="cover.png"/></guide>',
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/cover.png": PNG_BYTES,
            },
            "cover_meta_repointed",
        ),
        "--fix-ncx-ref": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("toc1", "toc.ncx", "application/x-dtbncx+xml")],
                    [r1],
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "spine_toc_wired",
        ),
        "--dedupe-opf-entries": (
            {
                "OEBPS/content.opf": _opf(
                    [
                        c1,
                        _item("i", "i.png", "image/png"),
                        _item("i2", "i.png", "image/png"),
                    ],
                    [r1],
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/i.png": PNG_BYTES,
            },
            "manifest_dupes_removed",
        ),
        "--strip-empty-identifiers": (
            {
                "OEBPS/content.opf": _opf(
                    [c1],
                    [r1],
                    meta='<dc:identifier opf:scheme="ISBN"/>',
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "empty_identifiers_stripped",
        ),
        "--fix-spine-mimes": (
            {
                "OEBPS/content.opf": _opf(
                    [_item("h", "legacy.html", "text/html")],
                    [_ref("h")],
                ),
                "OEBPS/legacy.html": plain,
            },
            "spine_mimes_normalized",
        ),
        "--fix-comment-double-hyphen": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<!-- a -- b --><p>x</p>"),
            },
            "fix_comment_double_hyphen",
        ),
        "--strip-pagination": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    "".join(
                        f"<p>{LONG} and</p><p>{n}</p><p>kept {LONG}.</p>"
                        for n in range(1, 25)
                    )
                ),
            },
            "stripped_pagination",
        ),
        "--strip-broken-tags": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p>text /div&gt; more</p>"),
            },
            "stripped_broken_tags",
        ),
        "--strip-watermarks": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": plain,
                "oceanofpdf.com": "",
            },
            "dropped_marker",
        ),
        "--strip-stub-docs": (
            {
                "OEBPS/content.opf": _opf(
                    [_item(f"s{i}", f"s{i}.xhtml") for i in range(3)]
                    + [_item(f"c{i}", f"c{i}.xhtml") for i in range(2)],
                    [_ref(f"s{i}") for i in range(3)]
                    + [_ref(f"c{i}") for i in range(2)],
                ),
                "OEBPS/s0.xhtml": STUB_DOC,
                "OEBPS/s1.xhtml": STUB_DOC,
                "OEBPS/s2.xhtml": STUB_DOC,
                "OEBPS/c0.xhtml": _doc(
                    "<p>Chapter one begins here with plenty of real prose so the "
                    "book has honest chapters beside its placeholder pages.</p>"
                ),
                "OEBPS/c1.xhtml": _doc(
                    "<p>Chapter two continues the real text with its own words, "
                    "long enough that no analyzer would call it a placeholder.</p>"
                ),
            },
            "stub_docs_dropped",
        ),
        "--fix-svg-dup-ids": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/page0001.svg": (
                    '<svg xmlns="http://www.w3.org/2000/svg" '
                    'xmlns:xlink="http://www.w3.org/1999/xlink">'
                    '<defs><path id="gl2305" d="M0 0"/>'
                    '<path id="gl2305" d="M1 1"/></defs>'
                    '<use xlink:href="#gl2305"/></svg>'
                ),
            },
            "fix_svg_dup_ids",
        ),
        "--fix-cdata-terminator": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<style type="text/css">/*<![CDATA[*/ p { color: red; } '
                    "/*]]></style><p>x</p>"
                ),
            },
            "fix_cdata_terminator",
        ),
        "--fix-misnested-inline": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p><i><b>S</i></b> <i><b>ome</i></b></p>"),
            },
            "fix_misnested_inline",
        ),
        "--fix-stray-close": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<div class="wedge" /><div class="container"><p>x</p></div></div>'
                ),
            },
            "fix_stray_close",
        ),
        "--fix-unterminated-attr": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": (
                    '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                    '<head><title>t</title></head><body><p class="footnote>\n'
                    "footnote text here</p></body></html>"
                ),
            },
            "fix_unterminated_attr",
        ),
        "--wrap-body-inline": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p>a</p><i>b</i> c<p>d</p>"),
            },
            "body_inline_runs_wrapped",
        ),
        "--strip-empty-body-anchors": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p>a</p><a/><p>d</p>"),
            },
            "empty_body_anchors_removed",
        ),
        "--fix-nested-anchors": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<p><a href="#t"><a id="p3"/>x</a></p><p id="t">y</p>'
                ),
            },
            "nested_anchors_rewritten",
        ),
        "--convert-legacy-markup": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p>a <strike>b</strike></p>"),
            },
            "legacy_elements_styled",
        ),
        "--fix-opf-dates": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]).replace(
                    "</metadata>",
                    "<dc:date>2003-03-04 00:00:00-08:00</dc:date></metadata>",
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "opf_dates_joined",
        ),
        "--dedupe-landmarks": (
            {
                "OEBPS/content.opf": _opf([c1], [r1], version="3.0"),
                "OEBPS/c1.xhtml": _doc(
                    '<nav xmlns:epub="http://www.idpf.org/2007/ops" '
                    'epub:type="landmarks"><ol>'
                    + '<li><a epub:type="cover" href="c1.xhtml">C</a></li>' * 2
                    + "</ol></nav>"
                ),
            },
            "duplicate_landmarks_removed",
        ),
        "--fix-body-role": (
            {
                "OEBPS/content.opf": _opf([c1], [r1], version="3.0"),
                "OEBPS/c1.xhtml": _doc("<p>a</p>").replace(
                    "<body>", '<body role="doc-chapter">'
                ),
            },
            "body_roles_moved",
        ),
        "--fix-nav-aria-name": (
            {
                "OEBPS/content.opf": _opf(
                    [
                        '<item id="nav" href="nav.xhtml" '
                        'media-type="application/xhtml+xml" properties="nav"/>',
                        c1,
                    ],
                    [r1],
                    version="3.0",
                ),
                "OEBPS/nav.xhtml": _doc(
                    '<nav xmlns:epub="http://www.idpf.org/2007/ops" epub:type="toc" '
                    'aria-labelledby="toc"><h1 id="toc">Contents</h1><ol>'
                    '<li><a href="c1.xhtml">One</a></li></ol></nav>'
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "nav_aria_names_moved",
        ),
        "--fix-unclosed-inline": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc("<p><b>TITLE</p><i><p>note</i></p>"),
            },
            "fix_unclosed_inline",
        ),
        "--wrap-bare-xhtml": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": "<p>Summary &amp; <b>notes</b></p>",
            },
            "bare_xhtml_wrapped",
        ),
        "--fix-unique-identifier": (
            {
                "OEBPS/content.opf": (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'version="2.0" unique-identifier="bookid">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    "<dc:title>t</dc:title>"
                    "<dc:identifier>urn:uuid:dangling</dc:identifier>"
                    "</metadata>"
                    f"<manifest>{c1}</manifest><spine>{r1}</spine></package>"
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "unique_identifier_wired",
        ),
        "--fix-unbound-prefix": (
            {
                "OEBPS/content.opf": (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'version="2.0" unique-identifier="id">'
                    # The 9.7.0 embed scar (issue #22): no xmlns:dc on
                    # <metadata>; the creator self-declares it, the
                    # identifier's ns0:scheme is out of scope, and dc:date's
                    # own element prefix is unbound.
                    "<metadata>"
                    '<dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/" '
                    'xmlns:ns0="http://www.idpf.org/2007/opf" '
                    'ns0:role="aut">A</dc:creator>'
                    '<dc:identifier id="id" ns0:scheme="calibre">uuid-x</dc:identifier>'
                    "<dc:date>2001-01-02</dc:date>"
                    "</metadata>"
                    f"<manifest>{c1}</manifest><spine>{r1}</spine></package>"
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "unbound_prefixes_bound",
        ),
        "--fix-package-version": (
            {
                "OEBPS/content.opf": (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'version="1.0" unique-identifier="id">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    "<dc:title>t</dc:title><dc:language>en</dc:language>"
                    '<dc:identifier id="id">x</dc:identifier></metadata>'
                    f"<manifest>{c1}</manifest><spine>{r1}</spine></package>"
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "package_version_fixed",
        ),
        "--fix-doctype": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" '
                    '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">'
                    '<html xmlns="http://www.w3.org/1999/xhtml">'
                    "<head><title>t</title></head><body><p>x</p></body></html>"
                ),
            },
            "doctype_normalized",
        ),
        "--prune-invalid-guide-refs": (
            {
                "OEBPS/content.opf": _opf(
                    [c1, _item("cover", "cover.jpg", "image/jpeg")],
                    [r1],
                    guide=(
                        '<reference type="other.ms-coverimage-standard" '
                        'title="Cover" href="cover.jpg"/>'
                        '<reference type="toc" title="T" href="c1.xhtml"/>'
                    ),
                ),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/cover.jpg": b"\xff\xd8\xff\xe0",
            },
            "invalid_guide_refs_pruned",
        ),
        "--fix-item-properties": (
            {
                # EPUB 3 only: properties is EPUB3 vocabulary and the repair
                # gates on the package version
                "OEBPS/content.opf": _opf(
                    [
                        '<item id="nav" href="nav.xhtml" '
                        'media-type="application/xhtml+xml" properties="nav"/>'
                    ],
                    [_ref("nav")],
                    version="3.0",
                ),
                "OEBPS/nav.xhtml": (
                    '<html xmlns="http://www.w3.org/1999/xhtml">'
                    "<head><title>n</title><script>1</script></head>"
                    "<body><p>x</p></body></html>"
                ),
            },
            "item_properties_added",
        ),
        "--prune-stale-scripted": (
            {
                "OEBPS/content.opf": _opf(
                    [c1.replace("/>", ' properties="scripted"/>')],
                    [r1],
                    version="3.0",
                ),
                "OEBPS/c1.xhtml": plain,
            },
            "stale_scripted_pruned",
        ),
        "--fix-svg-xlink": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": plain,
                "OEBPS/cover.svg": (
                    '<svg xmlns="http://www.w3.org/2000/svg">'
                    '<use xlink:href="#figure"/></svg>'
                ),
            },
            "svg_xlink_bound",
        ),
        "--recover-auxiliary-spine": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": _doc(
                    '<p><a href="extra.xhtml#note">Read note</a></p>'
                ),
                "OEBPS/extra.xhtml": _doc('<p id="note">Footnote</p>'),
            },
            "auxiliary_spine_items_recovered",
        ),
        "--prune-orphaned-spine": (
            {
                "OEBPS/content.opf": _opf([c1], [r1, _ref("unmatched")]),
                "OEBPS/c1.xhtml": plain,
            },
            "orphaned_spine_items_pruned",
        ),
        "--prune-dead-spine": (
            {
                "OEBPS/content.opf": _opf(
                    [
                        _item("live", "live.xhtml"),
                        _item("d1", "ghost1.xhtml"),
                        _item("d2", "ghost2.xhtml"),
                    ],
                    [_ref("live"), _ref("d1"), _ref("d2")],
                ),
                "OEBPS/live.xhtml": _doc("<p>word word word word</p>"),
            },
            "dead_spine_items_pruned",
        ),
        "--fix-double-colon-tags": (
            {
                "OEBPS/content.opf": _opf([c1], [r1]),
                "OEBPS/c1.xhtml": (
                    '<?xml version="1.0"?><html '
                    'xmlns="http://www.w3.org/1999/xhtml">'
                    "<head><title>t</title></head><body><pre><code><span>"
                    "std::vector<std::shared_ptr>&gt; data;</span>"
                    "</code></pre></body></html>"
                ),
            },
            "double_colon_tags_escaped",
        ),
    }


def _changed_surfaces(before: Path, after: Path) -> set[str]:
    """Which capability edges the edit from one archive to the other touched."""
    suffixes = {
        ".opf": "package-opf",
        ".ncx": "ncx",
        ".css": "stylesheet",
        ".svg": "markup",
        ".xhtml": "markup",
        ".html": "markup",
        ".htm": "markup",
    }
    with zipfile.ZipFile(before) as old, zipfile.ZipFile(after) as new:
        names = set(old.namelist()) & set(new.namelist())
        surfaces = {
            "container"
            if name.startswith("META-INF/")
            else suffixes.get(Path(name).suffix.lower(), "zip-structure")
            for name in names
            if old.read(name) != new.read(name)
        }
        if set(old.namelist()) != set(new.namelist()):
            surfaces.add("zip-structure")
    return surfaces


class FlagEndToEndTests(unittest.TestCase):
    def test_fixtures_cover_the_registered_repair_flags(self):
        self.assertEqual(
            set(_fixtures()),
            {
                "--" + dest.replace("_", "-")
                for rows in _REPAIR_FLAG_TABLE.values()
                for dest, _, _ in rows
            },
        )

    def test_each_fixture_counter_is_registered_for_candidate_retries(self):
        from bindery._repair_options import _REPAIRS

        fixtures = _fixtures()
        for spec in _REPAIRS:
            flag = "--" + spec.dest.replace("_", "-")
            with self.subTest(flag=flag):
                self.assertIn(fixtures[flag][1], spec.counters)

    def test_every_fixture_fires_through_argv_inside_its_declared_surfaces(self):
        """Issues #378 and #374: no registered flag is only described by its
        fixture, and no repair edits a part of the book its row leaves out."""
        rows = {row["operation"]: row for row in operation_matrix()}
        for flag, (_, counter) in _fixtures().items():
            if flag == "--reserialize" and not HAVE_HTML5LIB:
                continue
            with self.subTest(flag=flag):
                self.assertGreaterEqual(self._fixes_for(flag).get(counter, 0), 1)
                operation = flag.removeprefix("--").replace("-", "_")
                self.assertLessEqual(
                    self._changed_surfaces, set(rows[operation]["edges"])
                )

    def test_rewire_package_uid(self):
        self.assertEqual(
            self._fixes_for("--rewire-package-uid")["package_uid_rewired"], 1
        )

    def test_prune_package_self_refs(self):
        self.assertEqual(
            self._fixes_for("--prune-package-self-refs")["package_self_refs_pruned"], 1
        )

    def test_normalize_zip_compression(self):
        self.assertEqual(
            self._fixes_for("--normalize-zip-compression")["zip_members_recompressed"],
            1,
        )

    def test_transcode_xml_utf8(self):
        self.assertEqual(
            self._fixes_for("--transcode-xml-utf8")["xml_documents_transcoded"], 1
        )

    def test_fix_container_version(self):
        self.assertEqual(
            self._fixes_for("--fix-container-version")["container_version_fixed"], 1
        )

    def test_dedupe_guides(self):
        self.assertEqual(
            self._fixes_for("--dedupe-guides")["duplicate_guides_removed"], 1
        )

    def test_strip_presentational_attrs(self):
        self.assertEqual(
            self._fixes_for("--strip-presentational-attrs"),
            {"presentational_attrs_stripped": 1},
        )

    def _fixes_for(self, flag: str) -> dict:
        entries, _ = _fixtures()[flag]
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            out = Path(td) / "out.json"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
                if "META-INF/container.xml" not in entries:
                    z.writestr("META-INF/container.xml", CONTAINER)
                for entry, data in entries.items():
                    z.writestr(entry, data)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(
                    [
                        "repair",
                        str(src),
                        str(dst),
                        flag,
                        "--no-validate",
                        "--json",
                        str(out),
                    ]
                )
            self.assertEqual(rc, 0, f"{flag}: main() returned {rc}: {buf.getvalue()}")
            self.assertTrue(dst.exists(), f"{flag}: nothing written")
            self._changed_surfaces = _changed_surfaces(src, dst)
            record = json.loads(out.read_text())
        self.assertEqual(record["status"], "unvalidated", flag)
        return record["fixes"]

    def test_fix_ids(self):
        self.assertGreaterEqual(self._fixes_for("--fix-ids")["fix_manifest_ids"], 1)

    def test_add_img_alt(self):
        self.assertGreaterEqual(self._fixes_for("--add-img-alt")["img_alt_added"], 1)

    @unittest.skipUnless(HAVE_HTML5LIB, "html5lib not installed")
    def test_reserialize(self):
        self.assertGreaterEqual(self._fixes_for("--reserialize")["reserialized"], 1)

    def test_strip_bad_attrs(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-bad-attrs")["stripped_invalid_attrs"], 1
        )

    def test_escape_unknown_entities(self):
        self.assertGreaterEqual(
            self._fixes_for("--escape-unknown-entities")["escape_unknown_entities"], 1
        )

    def test_fix_empty_body(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-empty-body")["fix_empty_body"], 1
        )

    def test_fix_missing_title(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-missing-title")["fix_missing_title"], 1
        )

    def test_fix_id_colons(self):
        self.assertGreaterEqual(self._fixes_for("--fix-id-colons")["fix_id_colons"], 1)

    def test_unwrap_block_in_inline(self):
        self.assertGreaterEqual(
            self._fixes_for("--unwrap-block-in-inline")["unwrap_block_in_inline"], 1
        )

    def test_strip_invalid_value(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-invalid-value")["strip_invalid_value"], 1
        )

    def test_unwrap_illegal_tags(self):
        self.assertGreaterEqual(
            self._fixes_for("--unwrap-illegal-tags")["unwrap_illegal_tags"], 1
        )

    def test_fix_page_map(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-page-map")["page_map_stripped"], 1
        )

    def test_strip_epub3_attrs(self):
        # Issue #11: the fixture carries epub:type + role + aria-hidden, so
        # the extended set must strip all three.
        self.assertGreaterEqual(
            self._fixes_for("--strip-epub3-attrs")["epub3_attrs_stripped"], 3
        )

    def test_fix_duplicate_ids(self):
        self.assertEqual(self._fixes_for("--fix-duplicate-ids")["fix_duplicate_ids"], 1)

    def test_declare_missing_items(self):
        self.assertEqual(
            self._fixes_for("--declare-missing-items")["manifest_items_declared"], 1
        )

    def test_downgrade_epub3_tags(self):
        self.assertGreaterEqual(
            self._fixes_for("--downgrade-epub3-tags")["epub3_tags_downgraded"], 1
        )

    def test_prune_missing_resources(self):
        self.assertGreaterEqual(
            self._fixes_for("--prune-missing-resources")["dead_links_pruned"], 1
        )

    def test_strip_broken_anchors(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-broken-anchors")["broken_fragment_hrefs_stripped"],
            1,
        )
        # issue #179: the name-only anchor converts before the census, and
        # its inbound link survives the same argv-driven run
        self.assertGreaterEqual(
            self._fixes_for("--strip-broken-anchors")["anchor_name_ids_added"], 1
        )

    def test_prune_dangling_ncx_targets(self):
        self.assertGreaterEqual(
            self._fixes_for("--prune-dangling-ncx-targets")[
                "ncx_dangling_targets_pruned"
            ],
            1,
        )

    def test_encode_url_spaces(self):
        self.assertGreaterEqual(
            self._fixes_for("--encode-url-spaces")["entries_renamed"], 1
        )

    def test_encode_ref_delims(self):
        self.assertGreaterEqual(
            self._fixes_for("--encode-ref-delims")["refs_delim_encoded"], 1
        )

    def test_encode_ref_brackets(self):
        self.assertGreaterEqual(
            self._fixes_for("--encode-ref-brackets")["bracket_refs_encoded"], 1
        )

    def test_strip_dead_font_faces(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-dead-font-faces")["dead_font_faces_stripped"], 1
        )

    def test_fix_container(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-container")["container_generated"], 1
        )

    def test_fix_opf_scheme(self):
        # issue #45: the EPUB 2 identifier attribute on an EPUB 3 package
        self.assertGreaterEqual(
            self._fixes_for("--fix-opf-scheme")["opf_scheme_stripped"], 1
        )

    def test_fix_media_types(self):
        # v0.56.0: the fixture carries an image AND a font misdeclaration
        self.assertGreaterEqual(
            self._fixes_for("--fix-media-types")["media_types_normalized"], 2
        )

    def test_fix_unique_identifier(self):
        self.assertEqual(
            self._fixes_for("--fix-unique-identifier")["unique_identifier_wired"], 1
        )

    def test_fix_cover(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-cover")["cover_meta_repointed"], 1
        )

    def test_fix_comment_double_hyphen(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-comment-double-hyphen")["fix_comment_double_hyphen"],
            1,
        )

    def test_strip_pagination(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-pagination")["stripped_pagination"], 20
        )

    def test_strip_broken_tags(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-broken-tags")["stripped_broken_tags"], 1
        )

    def test_strip_watermarks(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-watermarks")["dropped_marker"], 1
        )

    def test_strip_stub_docs(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-stub-docs")["stub_docs_dropped"], 3
        )

    def test_strip_stub_docs_keeps_carrier_cover_and_drops_dangling_guide_ref(self):
        # the Morimoto shape (2026-11-23): a cover whose only text is the
        # stub class's ad line must survive the drop (image carrier), and a
        # guide reference naming a genuinely dropped stub must go with it
        # instead of reading OPF-031 + RSC-007 on the pruned book
        entries = {
            "OEBPS/content.opf": _opf(
                [_item(f"s{i}", f"s{i}.xhtml") for i in range(3)]
                + [_item(f"c{i}", f"c{i}.xhtml") for i in range(2)]
                + [_item("cov", "cover.xhtml")],
                [_ref(f"s{i}") for i in range(3)]
                + [_ref(f"c{i}") for i in range(2)]
                + [_ref("cov")],
                guide=(
                    "<guide>"
                    '<reference type="text" href="s0.xhtml"/>'
                    '<reference type="cover" href="cover.xhtml"/>'
                    "</guide>"
                ),
            ),
            "OEBPS/s0.xhtml": STUB_DOC,
            "OEBPS/s1.xhtml": STUB_DOC,
            "OEBPS/s2.xhtml": STUB_DOC,
            "OEBPS/cover.xhtml": _doc(
                '<img alt="image" src="cover.jpg"/>'
                "<p>This content is not available.</p>"
            ),
            "OEBPS/c0.xhtml": _doc(
                "<p>Chapter one begins here with plenty of real prose so the "
                "book has honest chapters beside its placeholder pages.</p>"
            ),
            "OEBPS/c1.xhtml": _doc(
                "<p>Chapter two continues the real text with its own words, "
                "long enough that no analyzer would call it a placeholder.</p>"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            out = Path(td) / "out.json"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
                z.writestr("META-INF/container.xml", CONTAINER)
                for entry, data in entries.items():
                    z.writestr(entry, data)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(
                    [
                        "repair",
                        str(src),
                        str(dst),
                        "--strip-stub-docs",
                        "--no-validate",
                        "--json",
                        str(out),
                    ]
                )
            self.assertEqual(rc, 0)
            record = json.loads(out.read_text())
            fixes = record["fixes"]
            self.assertEqual(fixes.get("stub_docs_dropped"), 3)
            self.assertEqual(fixes.get("stub_guide_refs_dropped"), 1)
            with zipfile.ZipFile(dst) as z:
                names = z.namelist()
                opf = z.read("OEBPS/content.opf").decode()
        self.assertIn("OEBPS/cover.xhtml", names)
        self.assertIn('href="cover.xhtml"', opf)
        self.assertNotIn('href="s0.xhtml"', opf)

    def test_fix_svg_dup_ids(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-svg-dup-ids")["fix_svg_dup_ids"], 1
        )

    def test_fix_cdata_terminator(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-cdata-terminator")["fix_cdata_terminator"], 1
        )

    def test_fix_misnested_inline(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-misnested-inline")["fix_misnested_inline"], 2
        )

    def test_fix_stray_close(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-stray-close")["fix_stray_close"], 1
        )

    def test_fix_unterminated_attr(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-unterminated-attr")["fix_unterminated_attr"], 1
        )

    def test_epub2_body_and_anchor_repairs(self):
        for flag, counter in (
            ("--wrap-body-inline", "body_inline_runs_wrapped"),
            ("--strip-empty-body-anchors", "empty_body_anchors_removed"),
            ("--fix-nested-anchors", "nested_anchors_rewritten"),
            ("--convert-legacy-markup", "legacy_elements_styled"),
            ("--fix-opf-dates", "opf_dates_joined"),
            ("--dedupe-landmarks", "duplicate_landmarks_removed"),
            ("--fix-body-role", "body_roles_moved"),
            ("--fix-nav-aria-name", "nav_aria_names_moved"),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(self._fixes_for(flag)[counter], 1)

    def test_fix_unclosed_inline(self):
        self.assertEqual(
            self._fixes_for("--fix-unclosed-inline")["fix_unclosed_inline"], 2
        )

    def test_wrap_bare_xhtml(self):
        self.assertEqual(self._fixes_for("--wrap-bare-xhtml")["bare_xhtml_wrapped"], 1)

    def test_fix_unbound_prefix(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-unbound-prefix")["unbound_prefixes_bound"], 1
        )

    def test_fix_package_version(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-package-version")["package_version_fixed"], 1
        )

    def test_fix_doctype(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-doctype")["doctype_normalized"], 1
        )

    def test_prune_invalid_guide_refs(self):
        self.assertGreaterEqual(
            self._fixes_for("--prune-invalid-guide-refs")["invalid_guide_refs_pruned"],
            1,
        )

    def test_fix_item_properties(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-item-properties")["item_properties_added"], 1
        )

    def test_prune_dead_spine(self):
        self.assertGreaterEqual(
            self._fixes_for("--prune-dead-spine")["dead_spine_items_pruned"], 2
        )

    def test_fix_double_colon_tags(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-double-colon-tags")["double_colon_tags_escaped"],
            1,
        )


class OpfHygieneEndToEndTests(unittest.TestCase):
    """The four OPF-hygiene flags (issue #70 item 4), driven from argv
    through the unmocked core like FlagEndToEndTests."""

    def _fixes_for(self, flag: str) -> dict:
        entries, _ = _fixtures()[flag]
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.epub"
            dst = Path(td) / "out.epub"
            out = Path(td) / "out.json"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
                if "META-INF/container.xml" not in entries:
                    z.writestr("META-INF/container.xml", CONTAINER)
                for entry, data in entries.items():
                    z.writestr(entry, data)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(
                    [
                        "repair",
                        str(src),
                        str(dst),
                        flag,
                        "--no-validate",
                        "--json",
                        str(out),
                    ]
                )
            self.assertEqual(rc, 0, f"{flag}: main() returned {rc}: {buf.getvalue()}")
            record = json.loads(out.read_text())
        self.assertEqual(record["status"], "unvalidated", flag)
        return record["fixes"]

    def test_fix_ncx_ref(self):
        self.assertGreaterEqual(self._fixes_for("--fix-ncx-ref")["spine_toc_wired"], 1)

    def test_dedupe_opf_entries(self):
        self.assertGreaterEqual(
            self._fixes_for("--dedupe-opf-entries")["manifest_dupes_removed"], 1
        )

    def test_strip_empty_identifiers(self):
        self.assertGreaterEqual(
            self._fixes_for("--strip-empty-identifiers")["empty_identifiers_stripped"],
            1,
        )

    def test_fix_spine_mimes(self):
        self.assertGreaterEqual(
            self._fixes_for("--fix-spine-mimes")["spine_mimes_normalized"], 1
        )


if __name__ == "__main__":
    unittest.main()
