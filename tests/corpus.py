"""The conformance corpus (#318): one synthetic book per shape the review
commands must handle. `CORPUS` maps each name in `_capabilities.FIXTURE_PLAN`
to the function that writes it. All text here is original."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from tests.helpers import PNG_BYTES

XHTML = "application/xhtml+xml"
IDPF_OBFUSCATION = "http://www.idpf.org/2008/embedding"
AES = "http://www.w3.org/2001/04/xmlenc#aes256-cbc"
IDENTIFIER = "urn:uuid:6f0d8c52-3c1e-4f0a-9a53-0d7f4a1b2c3d"


@dataclass
class Page:
    """One content document. `spine` is the itemref's `linear` value, or None
    for a document the spine does not list."""

    name: str
    body: str
    title: str = "Page"
    properties: str = ""
    spine: str | None = "yes"
    head: str = ""
    attrs: str = ""
    overlay: str = ""


@dataclass
class Sample:
    """A book under construction, written by `write`."""

    pages: list[Page]
    version: str | None = "3.0"
    nav: list | None = field(default_factory=list)
    ncx: list | None = None
    metadata: str = ""
    items: str = ""
    spine_attrs: str = ""
    guide: str = ""
    extra: Mapping[str, str | bytes] = field(default_factory=dict)
    nav_extra: str = ""
    page_targets: str = ""
    language: str = "en"

    @property
    def epub3(self) -> bool:
        return (self.version or "").startswith("3")

    def write(self, path: Path) -> Path:
        return write_archive(path, self.entries())

    def entries(self) -> dict[str, str | bytes]:
        files: dict[str, str | bytes] = {
            "META-INF/container.xml": container("OEBPS/content.opf"),
            "OEBPS/content.opf": self.package(),
        }
        if self.nav is not None:
            files["OEBPS/nav.xhtml"] = nav_document(self.nav, self.nav_extra)
        if self.ncx is not None:
            files["OEBPS/toc.ncx"] = ncx_document(self.ncx, self.page_targets)
        for page in self.pages:
            files[f"OEBPS/{page.name}"] = xhtml(
                page.body,
                page.title,
                head=page.head,
                attrs=page.attrs,
                epub3=self.epub3,
            )
        files.update(self.extra)
        return files

    def package(self) -> str:
        items = [
            f'<item id="p{i}" href="{page.name}" media-type="{XHTML}"'
            + (f' properties="{page.properties}"' if page.properties else "")
            + (f' media-overlay="{page.overlay}"' if page.overlay else "")
            + "/>"
            for i, page in enumerate(self.pages, 1)
        ]
        if self.nav is not None:
            items.append(
                f'<item id="nav" href="nav.xhtml" media-type="{XHTML}" properties="nav"/>'
            )
        toc = ""
        if self.ncx is not None:
            items.append(
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            )
            toc = ' toc="ncx"'
        refs = "".join(
            f'<itemref idref="p{i}"'
            + (' linear="no"' if page.spine == "no" else "")
            # a page outside the spine has no itemref at all
            + "/>"
            for i, page in enumerate(self.pages, 1)
            if page.spine is not None
        )
        modified = (
            '<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
            if self.epub3
            else ""
        )
        version = "" if self.version is None else f' version="{self.version}"'
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<package xmlns="http://www.idpf.org/2007/opf"{version} '
            'unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:opf="http://www.idpf.org/2007/opf">'
            f'<dc:identifier id="uid">{IDENTIFIER}</dc:identifier>'
            "<dc:title>Sample</dc:title>"
            f"<dc:language>{self.language}</dc:language>{modified}{self.metadata}"
            f"</metadata><manifest>{''.join(items)}{self.items}</manifest>"
            f"<spine{toc}{self.spine_attrs}>{refs}</spine>{self.guide}</package>"
        )


def write_archive(path: Path, files: Mapping[str, str | bytes]) -> Path:
    """`files` after a stored mimetype, compressed, in the order given."""
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", ZIP_STORED)
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def container(*packages: str) -> str:
    rows = "".join(
        f'<rootfile full-path="{name}" media-type="application/oebps-package+xml"/>'
        for name in packages
    )
    return (
        '<?xml version="1.0"?><container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        f"<rootfiles>{rows}</rootfiles></container>"
    )


def xhtml(
    body: str, title: str = "Page", *, head: str = "", attrs: str = "", epub3=True
) -> str:
    doctype = (
        "<!DOCTYPE html>"
        if epub3
        else '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
    )
    ops = ' xmlns:epub="http://www.idpf.org/2007/ops"' if epub3 else ""
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>{doctype}'
        f'<html xmlns="http://www.w3.org/1999/xhtml"{ops}{attrs}>'
        f"<head><title>{title}</title>{head}</head><body>{body}</body></html>"
    )


def nav_document(entries: Iterable, extra: str = "") -> str:
    """`entries` are (label, href) or (label, href, children) rows."""

    def rows(nodes: Iterable) -> str:
        return "".join(
            f'<li><a href="{node[1]}">{node[0]}</a>'
            + (f"<ol>{rows(node[2])}</ol>" if len(node) > 2 else "")
            + "</li>"
            for node in nodes
        )

    return xhtml(
        f'<nav epub:type="toc" id="toc"><h1>Contents</h1><ol>{rows(entries)}</ol></nav>'
        + extra,
        "Contents",
    )


def ncx_document(entries: Iterable, page_targets: str = "") -> str:
    order = 0

    def points(nodes: Iterable) -> str:
        nonlocal order
        out = ""
        for node in nodes:
            order += 1
            out += (
                f'<navPoint id="np{order}" playOrder="{order}"><navLabel>'
                f'<text>{node[0]}</text></navLabel><content src="{node[1]}"/>'
                + (points(node[2]) if len(node) > 2 else "")
                + "</navPoint>"
            )
        return out

    def depth(nodes: Iterable) -> int:
        return max((1 + depth(n[2]) if len(n) > 2 else 1 for n in nodes), default=1)

    entries = list(entries)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head>'
        f'<meta name="dtb:uid" content="{IDENTIFIER}"/>'
        f'<meta name="dtb:depth" content="{depth(entries)}"/>'
        '<meta name="dtb:totalPageCount" content="0"/>'
        '<meta name="dtb:maxPageNumber" content="0"/></head>'
        "<docTitle><text>Sample</text></docTitle>"
        f"<navMap>{points(entries)}</navMap>{page_targets}</ncx>"
    )


def chapter(number: int, *, element: str = "h1") -> str:
    """A heading with its id, and two paragraphs no other chapter shares."""
    return (
        f'<{element} id="ch{number}">Chapter {number}</{element}>'
        f"<p>Lantern {number} was lit before the ferry left.</p>"
        f"<p>Nobody on the quay counted past {number} that evening.</p>"
    )


def chapter_pages(count: int = 3) -> list[Page]:
    return [
        Page(f"c{i}.xhtml", chapter(i), f"Chapter {i}") for i in range(1, count + 1)
    ]


def chapter_entries(count: int = 3) -> list[tuple[str, str]]:
    return [(f"Chapter {i}", f"c{i}.xhtml") for i in range(1, count + 1)]


def clean_epub2(path: Path) -> Path:
    return Sample(
        chapter_pages(),
        version="2.0",
        nav=None,
        ncx=chapter_entries(),
        guide='<guide><reference type="text" title="Start" href="c1.xhtml"/></guide>',
    ).write(path)


def clean_epub3(path: Path) -> Path:
    return Sample(chapter_pages(), nav=chapter_entries()).write(path)


def ncx_only(path: Path) -> Path:
    nested = [("Part One", "c1.xhtml", chapter_entries()[1:])]
    return Sample(chapter_pages(), version="2.0", nav=None, ncx=nested).write(path)


def nav_and_ncx(path: Path) -> Path:
    landmarks = (
        '<nav epub:type="landmarks" id="landmarks"><h2>Landmarks</h2><ol><li>'
        '<a epub:type="bodymatter" href="c1.xhtml">Start</a></li></ol></nav>'
        '<nav epub:type="page-list" id="pages"><h2>Pages</h2><ol>'
        '<li><a href="c1.xhtml#ch1">1</a></li><li><a href="c2.xhtml#ch2">2</a></li>'
        "</ol></nav>"
    )
    return Sample(
        chapter_pages(),
        nav=chapter_entries(),
        ncx=chapter_entries(),
        nav_extra=landmarks,
    ).write(path)


def fallback_chain(path: Path) -> Path:
    """One foreign resource with a working fallback, and a pair whose
    fallbacks name each other."""
    items = (
        '<item id="data" href="data.json" media-type="application/json" fallback="p1"/>'
        '<item id="a" href="a.bin" media-type="application/x-one" fallback="b"/>'
        '<item id="b" href="b.bin" media-type="application/x-two" fallback="a"/>'
    )
    extra = {"OEBPS/data.json": "{}", "OEBPS/a.bin": b"a", "OEBPS/b.bin": b"b"}
    return Sample(
        chapter_pages(), nav=chapter_entries(), items=items, extra=extra
    ).write(path)


def monolith(path: Path) -> Path:
    body = "".join(chapter(i) for i in range(1, 7))
    entries = [(f"Chapter {i}", f"book.xhtml#ch{i}") for i in range(1, 7)]
    notes = Page(
        "notes.xhtml", '<p>See <a href="book.xhtml#ch4">the fourth</a>.</p>', "Notes"
    )
    return Sample(
        [Page("book.xhtml", body, "Whole book"), notes], nav=entries, ncx=entries
    ).write(path)


def chapter_spanning_chunks(path: Path) -> Path:
    pages = [
        Page("c1.xhtml", chapter(1), "Chapter 1"),
        Page("c1b.xhtml", "<p>The ferry was still crossing at noon.</p>", "Chapter 1"),
        Page("c1c.xhtml", "<p>It tied up after dark.</p>", "Chapter 1"),
        Page("c2.xhtml", chapter(2), "Chapter 2"),
    ]
    return Sample(pages, nav=chapter_entries(2), ncx=chapter_entries(2)).write(path)


def nonlinear_notes(path: Path) -> Path:
    first = (
        '<h1 id="ch1">Chapter 1</h1><p>The bell rang twice.'
        '<a epub:type="noteref" id="r1" href="notes.xhtml#n1">1</a></p>'
    )
    notes = (
        '<section epub:type="endnotes"><h1>Notes</h1><ol><li epub:type="endnote" '
        'id="n1"><p>Once by mistake. <a href="c1.xhtml#r1">Back</a></p></li></ol>'
        "</section>"
    )
    return Sample(
        [
            Page("c1.xhtml", first, "Chapter 1"),
            Page("c2.xhtml", chapter(2), "Chapter 2"),
            Page("notes.xhtml", notes, "Notes", spine="no"),
        ],
        nav=chapter_entries(2),
    ).write(path)


def moved_headings(path: Path) -> Path:
    """Every entry resolves to a file, but the ids it names have gone, and
    the labels of the last two are swapped."""
    entries = [
        ("Chapter 1", "c1.xhtml#start"),
        ("Chapter 3", "c2.xhtml#old2"),
        ("Chapter 2", "c3.xhtml#old3"),
    ]
    return Sample(chapter_pages(), nav=entries).write(path)


def missing_nav_content_present(path: Path) -> Path:
    """Three intact chapters. The package lists no navigation, and the spine
    leaves out the second chapter."""
    pages = chapter_pages()
    pages[1].spine = None
    return Sample(pages, nav=None).write(path)


def truly_missing_content(path: Path) -> Path:
    """The package, spine and contents all name a chapter the file lacks."""
    sample = Sample(chapter_pages(), nav=chapter_entries())
    files = sample.entries()
    del files["OEBPS/c2.xhtml"]
    return write_archive(path, files)


def duplicate_id(path: Path) -> Path:
    body = chapter(1) + '<p id="ch1">A second element claims the same id.</p>'
    items = (
        '<item id="p2" href="extra.css" media-type="text/css"/>'
        '<item id="img" href="dot.png" media-type="image/png"/>'
    )
    return Sample(
        [Page("c1.xhtml", body, "Chapter 1"), Page("c2.xhtml", chapter(2), "Two")],
        nav=chapter_entries(2),
        items=items,
        extra={"OEBPS/extra.css": "p { margin: 0 }", "OEBPS/dot.png": PNG_BYTES},
    ).write(path)


def rich_text_profiles(path: Path) -> Path:
    verse = (
        '<section epub:type="z3998:verse"><h1 id="ch1">Tide Song</h1>'
        "<p>Low water,<br/>slow water,</p><p>the <em>rope</em> goes slack.</p></section>"
    )
    code = (
        '<h1 id="ch2">Listing</h1><pre><code class="language-python">'
        "def tide(h):\n    if h &lt; 0:\n\treturn None\n    return h  # metres\n"
        "</code></pre><p>Call <code>tide(3)</code> and press <kbd>Enter</kbd>.</p>"
    )
    hebrew = (
        '<h1 id="ch3">\u05e9\u05dc\u05d5\u05dd</h1><p>\u05d4\u05e1\u05e4\u05d9\u05e0\u05d4 '
        '\u05e2\u05d2\u05e0\u05d4 <span lang="en" dir="ltr" xml:lang="en">at noon'
        "</span>.</p><table><tr><th>\u05d9\u05d5\u05dd</th><td>1</td></tr></table>"
        '<p lang="ja" dir="ltr" xml:lang="ja"><ruby>\u6e2f<rt>\u307f\u306a\u3068</rt>'
        "</ruby></p>"
    )
    return Sample(
        [
            Page(
                "c1.xhtml",
                verse,
                "Tide Song",
                attrs=' epub:prefix="z3998: '
                'http://www.daisy.org/z3998/2012/vocab/structure/#"',
            ),
            Page("c2.xhtml", code, "Listing"),
            Page("c3.xhtml", hebrew, "RTL", attrs=' lang="he" xml:lang="he" dir="rtl"'),
        ],
        nav=[
            ("Tide Song", "c1.xhtml"),
            ("Listing", "c2.xhtml"),
            ("\u05e9\u05dc\u05d5\u05dd", "c3.xhtml"),
        ],
    ).write(path)


def fixed_layout(path: Path) -> Path:
    viewport = '<meta name="viewport" content="width=600, height=800"/>'
    pages = [
        Page(
            f"c{i}.xhtml",
            f'<div style="position:absolute;left:{i}0px;top:40px">'
            f'<img src="dot.png" alt="Plate {i}"/></div>',
            f"Plate {i}",
            head=viewport,
        )
        for i in (1, 2)
    ]
    return Sample(
        pages,
        nav=[("Plate 1", "c1.xhtml"), ("Plate 2", "c2.xhtml")],
        metadata='<meta property="rendition:layout">pre-paginated</meta>',
        items='<item id="dot" href="dot.png" media-type="image/png"/>',
        extra={"OEBPS/dot.png": PNG_BYTES},
    ).write(path)


def svg_mathml(path: Path) -> Path:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink='
        '"http://www.w3.org/1999/xlink" viewBox="0 0 10 10"><title>Buoy</title>'
        '<image xlink:href="dot.png" width="10" height="10"/>'
        '<a xlink:href="c2.xhtml#ch2"><text x="1" y="9">Two</text></a></svg>'
    )
    math = (
        '<math xmlns="http://www.w3.org/1998/Math/MathML" alttext="x squared">'
        "<msup><mi>x</mi><mn>2</mn></msup></math>"
    )
    return Sample(
        [
            Page("c1.xhtml", chapter(1) + svg, "Chapter 1", properties="svg"),
            Page("c2.xhtml", chapter(2) + f"<p>{math}</p>", "Two", properties="mathml"),
        ],
        nav=chapter_entries(2),
        items='<item id="dot" href="dot.png" media-type="image/png"/>',
        extra={"OEBPS/dot.png": PNG_BYTES},
    ).write(path)


def encryption(target: str, algorithm: str) -> str:
    return (
        '<?xml version="1.0"?><encryption xmlns="urn:oasis:names:tc:opendocument:'
        'xmlns:container" xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
        f'<enc:EncryptedData><enc:EncryptionMethod Algorithm="{algorithm}"/>'
        f'<enc:CipherData><enc:CipherReference URI="{target}"/></enc:CipherData>'
        "</enc:EncryptedData></encryption>"
    )


def font_obfuscated(path: Path) -> Path:
    return Sample(
        chapter_pages(1),
        nav=chapter_entries(1),
        items='<item id="font" href="face.otf" media-type="font/otf"/>',
        extra={
            "OEBPS/face.otf": bytes(range(256)) * 8,
            "META-INF/encryption.xml": encryption("OEBPS/face.otf", IDPF_OBFUSCATION),
        },
    ).write(path)


def encryption_descriptor(path: Path) -> Path:
    return Sample(
        chapter_pages(),
        nav=chapter_entries(),
        extra={"META-INF/encryption.xml": encryption("OEBPS/c2.xhtml", AES)},
    ).write(path)


def malformed_zip(path: Path) -> Path:
    """A complete archive whose second chapter no longer matches its
    checksum: the central directory is intact, one member is not."""
    clean_epub3(path)
    with ZipFile(path) as archive:
        info = archive.getinfo("OEBPS/c2.xhtml")
    data = bytearray(path.read_bytes())
    name_length = int.from_bytes(data[info.header_offset + 26 :][:2], "little")
    extra_length = int.from_bytes(data[info.header_offset + 28 :][:2], "little")
    start = info.header_offset + 30 + name_length + extra_length
    for offset in range(start, start + 24):
        data[offset] ^= 0xFF
    path.write_bytes(data)
    return path


def smil_overlays(path: Path) -> Path:
    smil = (
        '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body><par id="a">'
        '<text src="c1.xhtml#ch1"/><audio src="a.mp3" clipBegin="0s" clipEnd="2s"/>'
        "</par></body></smil>"
    )
    pages = chapter_pages(2)
    pages[0].overlay = "smil"
    return Sample(
        pages,
        nav=chapter_entries(2),
        metadata='<meta property="media:duration" refines="#smil">2s</meta>'
        '<meta property="media:duration">2s</meta>',
        items='<item id="smil" href="c1.smil" media-type="application/smil+xml"/>'
        '<item id="mp3" href="a.mp3" media-type="audio/mpeg"/>',
        extra={"OEBPS/c1.smil": smil, "OEBPS/a.mp3": b"ID3" + bytes(64)},
    ).write(path)


def scripted_item(path: Path) -> Path:
    body = chapter(1) + "<script>document.title = 'ran';</script>"
    return Sample(
        [
            Page("c1.xhtml", body, "Chapter 1", properties="scripted"),
            Page("c2.xhtml", chapter(2), "Chapter 2"),
        ],
        nav=chapter_entries(2),
    ).write(path)


def remote_resource(path: Path) -> Path:
    body = (
        chapter(1) + '<p><audio src="https://example.org/tide.mp3" controls="controls">'
        "No audio.</audio></p>"
    )
    return Sample(
        [Page("c1.xhtml", body, "Chapter 1", properties="remote-resources")],
        nav=chapter_entries(1),
        items='<item id="tide" href="https://example.org/tide.mp3" '
        'media-type="audio/mpeg"/>',
    ).write(path)


def multiple_rootfiles(path: Path) -> Path:
    files = Sample(chapter_pages(), nav=chapter_entries()).entries()
    files["OEBPS/second.opf"] = files["OEBPS/content.opf"]
    files["META-INF/container.xml"] = container("OEBPS/content.opf", "OEBPS/second.opf")
    return write_archive(path, files)


def version_grammar_contradiction(path: Path) -> Path:
    return Sample(
        chapter_pages(), version="2.0", nav=chapter_entries(), ncx=chapter_entries()
    ).write(path)


def advisory_version_34(path: Path) -> Path:
    return Sample(chapter_pages(), version="3.4", nav=chapter_entries()).write(path)


CORPUS: dict[str, Callable[[Path], Path]] = {
    function.__name__.replace("_", "-"): function
    for function in (
        clean_epub2,
        clean_epub3,
        ncx_only,
        nav_and_ncx,
        fallback_chain,
        monolith,
        chapter_spanning_chunks,
        nonlinear_notes,
        moved_headings,
        missing_nav_content_present,
        truly_missing_content,
        duplicate_id,
        rich_text_profiles,
        fixed_layout,
        svg_mathml,
        font_obfuscated,
        encryption_descriptor,
        malformed_zip,
        smil_overlays,
        scripted_item,
        remote_resource,
        multiple_rootfiles,
        version_grammar_contradiction,
        advisory_version_34,
    )
}
