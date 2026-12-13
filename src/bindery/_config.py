"""Persistent user settings for the repair gate."""

from __future__ import annotations

import configparser
import os
import tempfile
from pathlib import Path

ORACLES = ("epubcheck", "epubveri")


class ConfigError(RuntimeError):
    """A configuration error suitable for the CLI's one-line diagnostic."""


def config_path() -> Path:
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    root = xdg if xdg.is_absolute() else Path.home() / ".config"
    return root / "bindery" / "config.ini"


def _read(path: Path) -> configparser.ConfigParser:
    settings = configparser.ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8") as file:
            settings.read_file(file)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError, configparser.Error) as exc:
        raise ConfigError(
            f"cannot read Bindery config {path} ({type(exc).__name__})"
        ) from exc
    return settings


def configured_oracle() -> str:
    path = config_path()
    selected = _read(path).get("repair", "oracle", fallback="epubcheck")
    if selected not in ORACLES:
        raise ConfigError(f"invalid repair oracle in {path}; use epubcheck or epubveri")
    return selected


def save_oracle(selected: str) -> Path:
    path = config_path()
    temporary = None
    try:
        target = path.resolve()
        try:
            settings = _read(target)
        except ConfigError as exc:
            if isinstance(exc.__cause__, (UnicodeError, configparser.Error)):
                raise ConfigError(
                    f"{exc}. Fix the file or move it aside, then rerun bindery config --oracle."
                ) from exc
            raise
        if not settings.has_section("repair"):
            settings.add_section("repair")
        settings.set("repair", "oracle", selected)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            settings.write(file)
        os.replace(temporary, target)
    except OSError as exc:
        raise ConfigError(
            f"cannot save Bindery config {path} ({type(exc).__name__})"
        ) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path
