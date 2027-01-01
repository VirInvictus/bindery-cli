#!/usr/bin/env python3
"""Build the Bindery Repair Calibre plugin zip from the repo tree.

The plugin vendors bindery-cli's gate-safe repair core: the modules named in
VENDOR_MODULES (byte-identical copies;
the zip root is a package, so their relative imports resolve unchanged) plus
plugin/__init__.py with the version tuple substituted from
src/bindery/__init__.py. A `plugin-import-name-bindery_repair.txt` marker
names the import package calibre_plugins.bindery_repair.

stdlib only; a release-time tool (publish.yml runs it against the tag), not
part of the repair contract.

Rebuild contract (issue #199): member order, names, and payload bytes are a
pure function of the source tree, and every member carries a fixed ZIP
timestamp (1980-01-01) with 0644 permissions, so two builds from one source
match byte-for-byte regardless of clock time. The promise holds across
matched runtime/compression tooling: the DEFLATE streams come from the
interpreter's zlib, so a different zlib version may produce different
(equally valid) bytes.

Example:
  python scripts/build_plugin.py --out dist/BinderyRepair-v0.36.0.zip
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGIN_ENTRY = REPO / "plugin" / "__init__.py"
VENDOR_MODULES = (
    "transforms.py",
    "_css_repairs.py",
    "_epub2_markup.py",
    "_markup_repairs.py",
    "_text_uri_repairs.py",
    "_references.py",
    "_package_xml.py",
    "_ncx_repairs.py",
    "_opf_repairs.py",
    "epub.py",
    "pagination.py",
    "watermark.py",
    "reserialize.py",
    "_checks.py",
    "_archive.py",
    "_protection.py",
)
IMPORT_NAME_MARKER = "plugin-import-name-bindery_repair.txt"

# Issue #199: every member carries this stamp and plain 0644 permissions, so
# a rebuild from the same source compares byte-for-byte with the release
# asset instead of diverging at the first wall-clock ZIP time field. The
# promise is scoped to matched runtime/compression tooling: the DEFLATE
# streams come from the interpreter's zlib, so a different zlib can produce
# different (equally valid) bytes.
ZIP_STAMP = (1980, 1, 1, 0, 0, 0)


def _fixed_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=ZIP_STAMP)
    info.external_attr = 0o644 << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


# Keep in sync with __PLUGIN_VERSION__ in plugin/__init__.py.
_VERSION_LINE = re.compile(r"^__PLUGIN_VERSION__ = .*$", re.MULTILINE)


def repo_version() -> tuple[int, int, int]:
    """The single source of truth: src/bindery/__init__.py's VERSION."""
    text = (REPO / "src" / "bindery" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"$', text, re.MULTILINE)
    if not match:
        sys.exit('error: no VERSION = "X.Y.Z" line in src/bindery/__init__.py')
    return tuple(int(part) for part in match.groups())


def plugin_entry_bytes(version: tuple[int, int, int]) -> bytes:
    text = PLUGIN_ENTRY.read_text(encoding="utf-8")
    if "__PLUGIN_VERSION__ = " not in text:
        sys.exit("error: plugin/__init__.py carries no __PLUGIN_VERSION__ line")
    substituted = _VERSION_LINE.sub(f"__PLUGIN_VERSION__ = {version!r}", text, count=1)
    return substituted.encode("utf-8")


def build(out: Path) -> Path:
    version = repo_version()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(_fixed_info(IMPORT_NAME_MARKER), "bindery_repair\n")
        z.writestr(_fixed_info("__init__.py"), plugin_entry_bytes(version))
        for name in VENDOR_MODULES:
            src = REPO / "src" / "bindery" / name
            z.writestr(_fixed_info(name), src.read_bytes())
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="output zip path (default: dist/BinderyRepair-v<VERSION>.zip)",
    )
    args = ap.parse_args()
    version = repo_version()
    out = (
        args.out or REPO / "dist" / f"BinderyRepair-v{'.'.join(map(str, version))}.zip"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    build(out)
    print(f"wrote {out} (Bindery Repair v{'.'.join(map(str, version))})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
