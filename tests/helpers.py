"""Shared EPUB fixtures. Malformed tests control the order and compression."""

from collections.abc import Iterable, Mapping
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo


def write_zip(
    path: Path,
    entries: Iterable[tuple[str, str | bytes]],
    *,
    compression: int = ZIP_STORED,
) -> Path:
    with ZipFile(path, "w", compression) as archive:
        for name, data in entries:
            if name == "mimetype":
                # OCF: the mimetype entry is always ZIP_STORED. Issue #220
                # made a layout violation a counted repair, so a fixture
                # built with a non-stored archive default would otherwise
                # carry an incidental mimetype fix; a test that wants a
                # broken layout builds its own ZipInfo.
                info = ZipInfo("mimetype")
                info.compress_type = ZIP_STORED
                info.external_attr = 0o600 << 16
                archive.writestr(info, data)
            else:
                archive.writestr(name, data)
    return path


def build_epub(
    path: Path,
    opf: str,
    entries: Mapping[str, str | bytes],
    *,
    opf_path: str = "content.opf",
) -> Path:
    container = (
        '<?xml version="1.0"?><container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
        f'<rootfile full-path="{opf_path}" media-type="application/oebps-package+xml"/>'
        "</rootfiles></container>"
    )
    return write_zip(
        path,
        (
            ("mimetype", "application/epub+zip"),
            ("META-INF/container.xml", container),
            (opf_path, opf),
            *entries.items(),
        ),
    )
