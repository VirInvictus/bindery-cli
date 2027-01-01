"""Bindery Repair: repair EPUBs on import with bindery-cli's gate-safe pass.

A Calibre FileTypePlugin running bindery-cli's always-on core pass (the five
well-formedness transforms, the NCX pipeline, and the mimetype fix) on EPUB
files as they are imported. The structural repairs and lossy strips are
available through the CLI. Plugin validation is optional.

The on_import contract: run(path) returns the path to a repaired copy built
with the plugin's own temporary_file(), and Calibre imports that instead. The
original on disk is never touched and nothing writes to metadata.db. No
exception ever escapes run(): a raising plugin cannot abort an import (Calibre
falls back to the original silently), so every failure returns the original
path and logs one line. The plugin is byte-idempotent: an already-clean book
yields zero fixes and the original path, which db.add_format's
run_hooks=True re-entry requires.

Configuration is the plain site_customization string, parsed as JSON::

    {"log": true, "log_path": "/path/bindery_repair.log",
     "max_size_mb": 150, "max_log_mb": 2, "epubcheck_path": null}

log_path defaults to <calibre config dir>/bindery_repair.log. The size cap
refuses absurd files rather than stalling an import; 150MB is the recorded
default. The log itself rotates at max_log_mb (default 2, one .old
generation; 0 disables rotation). epubcheck_path accepts an executable path
or a command name on PATH for experimental validation. The repaired copy is
re-measured with that epubcheck executable and refused unless
it is no worse than the original (the CLI's no_worse bar). It defaults to
off, keeping the import fast; the default pass is safe without a gate.

The vendored bindery modules ride in this zip as submodules of the plugin
package (their relative imports resolve unchanged), so the zip's module bytes
are identical to the repo's src/bindery/ sources; scripts/build_plugin.py
generates the zip at release and the suite's drift test pins the equality.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import zipfile
from pathlib import Path

__PLUGIN_VERSION__ = (0, 0, 0)  # substituted by scripts/build_plugin.py

# The vendored bindery modules load as submodules of this plugin package
# (calibre_plugins.bindery_repair.epub and siblings), so their own relative
# imports resolve unchanged.
from calibre.customize import FileTypePlugin

from . import epub as _bindery_epub
from ._archive import ArchiveTooLarge
from ._checks import CheckResult, counts_from_json, no_worse
from ._protection import ProtectedBook

DEFAULT_MAX_SIZE_MB = 150
DEFAULT_MAX_LOG_MB = 2
_EPUB_SUFFIXES = (".epub",)


def _numeric_cap(value: object, default: int) -> int | float:
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return default


class BinderyRepair(FileTypePlugin):
    name = "Bindery Repair"
    description = (
        "Repair well-formedness defects in EPUB files as they are imported, "
        "running bindery-cli's epubcheck-safe default pass"
    )
    author = "Brandon LaRocque"
    version = __PLUGIN_VERSION__
    # (7, 0, 0), not (2, 0, 0): the vendored core must at least PARSE under
    # the interpreter the target Calibre embeds, and CI byte-compiles the
    # built zip under 3.11/3.12/3.13/3.14. Released Calibre embeds 3.11
    # through the whole 8.x series and 3.14 from 9.0 (bypy sources.json),
    # so 7.x is the oldest series the compatibility job actually covers;
    # 2.x-6.x embed interpreters nothing verifies and the claim was hollow.
    # The syntax floor is pinned by tests/test_version.py.
    minimum_calibre_version = (7, 0, 0)
    supported_platforms = ["linux"]
    type = "File type"
    file_types = {"epub"}
    on_import = True
    priority = 1

    # ---- run() never raises: the contract is the original path on trouble

    def run(self, path_to_ebook):
        try:
            return self._run(path_to_ebook)
        except Exception as e:
            # the last-resort sink re-reads the config, whose parsing is
            # itself exception-safe; run() must never raise
            self._log(
                f"errored: {path_to_ebook}: {type(e).__name__}: {e}",
                self._resolve_log_path(self._config()),
            )
            return path_to_ebook

    def _run(self, path_to_ebook: str) -> str:
        src = Path(path_to_ebook)
        if src.suffix.lower() not in _EPUB_SUFFIXES:
            return path_to_ebook
        cfg = self._config()
        log_path = self._resolve_log_path(cfg)
        try:
            size_mb = src.stat().st_size / (1024 * 1024)
        except OSError as e:
            self._log(f"errored: {src}: {e}", log_path)
            return path_to_ebook
        cap = _numeric_cap(cfg.get("max_size_mb"), DEFAULT_MAX_SIZE_MB)
        if 0 < cap < size_mb:
            self._log(
                f"refused: {src.name}: {size_mb:.0f}MB over the {cap:g}MB cap",
                log_path,
            )
            return path_to_ebook

        with self.temporary_file(".epub") as tf:
            dst = Path(tf.name)
            keep = False
            try:
                try:
                    report = _bindery_epub.repair_epub(src, dst)
                except ProtectedBook as e:
                    self._log(f"refused: {src.name}: protected: {e}", log_path)
                    return path_to_ebook
                except ArchiveTooLarge as e:
                    self._log(f"refused: {src.name}: too large: {e}", log_path)
                    return path_to_ebook
                except Exception as e:
                    self._log(
                        f"errored: {src.name}: repair failed: {type(e).__name__}: {e}",
                        log_path,
                    )
                    return path_to_ebook
                if not report:
                    self._log(f"no fixes: {src.name}", log_path)
                    return path_to_ebook
                with zipfile.ZipFile(dst) as z:
                    damaged = z.testzip()
                if damaged is not None:
                    self._log(
                        f"refused: {src.name}: rewritten archive failed testzip() at {damaged}",
                        log_path,
                    )
                    return path_to_ebook
                epubcheck = cfg.get("epubcheck_path")
                if isinstance(epubcheck, str) and (epubcheck := epubcheck.strip()):
                    if self._epubcheck_no_worse(src, dst, epubcheck) is False:
                        self._log(
                            f"refused: {src.name}: epubcheck measured a regression; "
                            "keeping the original",
                            log_path,
                        )
                        return path_to_ebook
                detail = ", ".join(f"{k}={v}" for k, v in sorted(report.fixes.items()))
                if report.ncx_uid_synced:
                    detail = (detail + ", " if detail else "") + "ncx_uid_synced"
                self._log(f"fixed: {src.name}: {detail}", log_path)
                keep = True
                return str(dst)
            finally:
                if not keep:
                    dst.unlink(missing_ok=True)

    # ---- configuration and logging

    def _config(self) -> dict:
        raw = getattr(self, "site_customization", None)
        if not raw:
            return {}
        try:
            cfg = json.loads(raw)
        except ValueError:
            # a broken config lands one line in the default log and the run
            # proceeds on the defaults; an import must never be lost to config
            self._log(
                "config: site_customization is not valid JSON; using defaults",
                self._default_log_path(),
            )
            return {}
        return cfg if isinstance(cfg, dict) else {}

    def _resolve_log_path(self, cfg: dict) -> str | None:
        if not cfg.get("log", True):
            return None
        path = cfg.get("log_path") or self._default_log_path()
        return path if isinstance(path, str) else None

    def _default_log_path(self) -> str | None:
        try:
            from calibre.constants import config_dir

            return os.path.join(config_dir, "bindery_repair.log")
        except Exception:
            return None

    def _log(self, line: str, log_path: str | None) -> None:
        """One line per book, appended; logging must never break an import.

        The log rotates at max_log_mb (default 2MB; 0 disables), one `.old`
        generation kept. The append-only file used to grow without bound in
        Calibre's config directory. Rotation reads the config quietly (no
        logging inside logging: a broken-config warning that logged through
        here would recurse)."""
        if not log_path:
            return
        try:
            cap = _numeric_cap(self._cfg_quiet().get("max_log_mb"), DEFAULT_MAX_LOG_MB)
            if (
                cap > 0
                and os.path.exists(log_path)
                and os.path.getsize(log_path) >= cap * 1024 * 1024
            ):
                os.replace(log_path, log_path + ".old")
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line.rstrip() + "\n")
        except (OSError, UnicodeError):
            pass

    def _cfg_quiet(self) -> dict:
        """The parsed site_customization, with no logging on bad JSON: the
        rotation path consults it, and logging inside logging must never
        happen."""
        raw = getattr(self, "site_customization", None)
        if not raw:
            return {}
        try:
            cfg = json.loads(raw)
        except ValueError:
            return {}
        return cfg if isinstance(cfg, dict) else {}

    # ---- experimental external epubcheck validation (default off)

    def _epubcheck_no_worse(self, src: Path, dst: Path, epubcheck: str) -> bool | None:
        """Measure both files with the epubcheck binary; True when the repair
        is no worse (no net-new fatals, no new errors unless fatals masked
        them), False when it regressed, None when the binary cannot answer
        (an unanswered check never refuses the repair; the pass is safe)."""
        before = self._epubcheck_counts(src, epubcheck)
        after = self._epubcheck_counts(dst, epubcheck)
        if before is None or after is None:
            return None
        return no_worse(before, after)

    def _epubcheck_counts(self, path: Path, epubcheck: str) -> CheckResult | None:
        try:
            proc = subprocess.run(
                [epubcheck, "--json", "-", str(path.absolute())],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        return counts_from_json(proc.stdout)

    # ---- plugin housekeeping

    def customization_help(self, gui=False):
        return (
            'Enter a JSON object: {"log": true, "log_path": ..., '
            '"max_size_mb": 150, "max_log_mb": 2, "epubcheck_path": null}. '
            "max_log_mb is the log rotation cap in MB (default 2, one .old "
            "generation kept, 0 disables). epubcheck_path enables the "
            "experimental validation with an epubcheck executable path or PATH command "
            "(slow; off by default)."
        )
