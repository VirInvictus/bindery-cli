"""Shared EPUB fixtures. Malformed tests control the order and compression."""

import json
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile, ZipInfo

CONTAINER = (
    '<?xml version="1.0"?><container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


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


def write_epub(
    path: Path, files: dict[str, str | bytes], *, dirs: tuple[str, ...] = ()
) -> Path:
    """An archive holding exactly `files`, after the mimetype and, unless
    `files` brings its own, a container that names OEBPS/content.opf."""
    with ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        if "META-INF/container.xml" not in files:
            z.writestr("META-INF/container.xml", CONTAINER)
        for name in dirs:
            z.writestr(name, b"")
        for name, data in files.items():
            z.writestr(name, data)
    return path


@cache
def epubcheck_usable() -> bool:
    exe = shutil.which("epubcheck")
    if not exe:
        return False
    try:
        probe = subprocess.run([exe, "--version"], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def _epubcheck_report(path: Path) -> dict:
    with TemporaryDirectory() as tmp:
        out = Path(tmp) / "report.json"
        subprocess.run(
            ["epubcheck", str(path), "--json", str(out)],
            capture_output=True,
            timeout=120,
        )
        return json.loads(out.read_text(encoding="utf-8"))


def epubcheck_messages(path: Path) -> list[tuple[str, str]]:
    """Every fatal and error as an (ID, severity) pair."""
    return [
        (m["ID"], m["severity"])
        for m in _epubcheck_report(path).get("messages", [])
        if m.get("severity") in ("FATAL", "ERROR")
    ]


def epubcheck_findings(path: Path) -> tuple[int, int, int, set[str]]:
    """(fatals, errors, warnings, the IDs behind them)."""
    report = _epubcheck_report(path)
    checker = report["checker"]
    codes = {
        m["ID"]
        for m in report.get("messages", [])
        if m.get("severity") in ("FATAL", "ERROR", "WARNING")
    }
    return checker["nFatal"], checker["nError"], checker["nWarning"], codes


def epubcheck_codes(path: Path) -> tuple[int, int, set[str]]:
    """(fatals, errors, the IDs behind them)."""
    report = _epubcheck_report(path)
    codes = {
        m["ID"]
        for m in report.get("messages", [])
        if m.get("severity") in ("FATAL", "ERROR")
    }
    return report["checker"]["nFatal"], report["checker"]["nError"], codes


def fake_repair(report):
    """A repair_epub stand-in: writes a candidate and returns `report`."""

    def repair(source: Path, destination: Path, **_kwargs):
        destination.write_bytes(b"candidate for " + source.read_bytes())
        return report

    return repair


def gate_verdict(report, before, after, flags=None):
    """process_book with the repair and both oracle measurements mocked."""
    from unittest import mock

    from bindery.cli import process_book

    with (
        TemporaryDirectory() as directory,
        mock.patch("bindery.cli.repair_epub", side_effect=fake_repair(report)),
        mock.patch("bindery.cli.run_epubcheck", side_effect=[before, after]),
    ):
        book = Path(directory) / "x.epub"
        book.write_bytes(b"not a zip")
        work = Path(directory) / "work"
        work.mkdir()
        return process_book(book, work, validate=True, flags=flags)
