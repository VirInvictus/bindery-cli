"""The one styling surface (issue #66): vir-tui's theme verbs on 3.14+, a
NO_COLOR-aware stdlib fallback below it.

Every ANSI code bindery emits originates here, pre-gated (empty strings when
color is off) because the renderers interpolate the constants directly into
their lines. The palette is the default one either way: vir-tui's theme
presets style the surfaces that go through its own formatters (the `hacker`
prefixes via audit's `ui` proxy, VIR_TUI_THEME or --theme selected), not
these constants. On 3.12/3.13 vir-tui is marker-gated out of the install,
so the guarded import degrades to the local shapes instead of making the
package unimportable (LOAD_GLOBAL never consults module __getattr__, so
audit.py's _LazyUI proxy remains the lazy shape for its own namespace).
tqdm is an unconditional dependency here and everywhere.
"""

from __future__ import annotations

import os
import sys

try:
    from vir_tui import available_themes as _available_themes
    from vir_tui import configure_theme as _configure_theme

    _HAS_VIR_TUI = True
except ImportError:  # 3.12/3.13: the marker-gated stack is absent
    _HAS_VIR_TUI = False

# NO_COLOR per no-color.org: any non-empty value disables color, an empty
# NO_COLOR="" does not; a stdout that is not a TTY never gets codes (the
# --json and CSV surfaces write to pipes and files).
USE_COLOR = not os.environ.get("NO_COLOR") and sys.stdout.isatty()

RED = "\033[31m" if USE_COLOR else ""
YELLOW = "\033[33m" if USE_COLOR else ""
GREEN = "\033[32m" if USE_COLOR else ""
BOLD = "\033[1m" if USE_COLOR else ""
RESET = "\033[0m" if USE_COLOR else ""

from tqdm import tqdm  # noqa: E402  (unconditional dependency, last for clarity)

__all__ = [
    "BOLD",
    "GREEN",
    "RED",
    "RESET",
    "USE_COLOR",
    "YELLOW",
    "available_themes",
    "configure_theme",
    "tqdm",
]


def configure_theme(preset: str | None = None) -> None:
    """Pin vir-tui's theme preset when the stack is present; a no-op below
    3.14, where the constants are the default palette by definition."""
    if _HAS_VIR_TUI:
        _configure_theme(preset=preset)


def available_themes() -> tuple[str, ...]:
    """Theme preset names --theme accepts; ("default",) below 3.14."""
    if _HAS_VIR_TUI:
        return _available_themes()
    return ("default",)
