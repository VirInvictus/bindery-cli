"""bindery-cli: deterministic, validator-gated EPUB repair and content auditing.

The repair side: an always-on core of five well-formedness fixes plus the NCX
pipeline and the mimetype fix, with the structural repairs, the four lossy
strips (page numbers, broken tags, watermarks, stub documents), and the safe opt-ins behind
explicit flags. The audit checks body text and archive structure. Observe
runs the selected validator and writes a versioned census artifact. The
library sweep, acquisition slices, and Bindery Repair Calibre plugin share
the repair core.

Single source of truth for the version. pyproject.toml must match VERSION below.
"""

VERSION = "1.47.11"
__version__ = VERSION

from .epub import RepairReport, repair_epub  # noqa: E402

__all__ = ["VERSION", "__version__", "RepairReport", "repair_epub"]
