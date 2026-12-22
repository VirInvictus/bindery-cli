"""Oracle discovery and the shared Java report readers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

_LAUNCHER_JAR_RE = re.compile(
    r"""java\s+(?:-[^\s]+\s+)*-jar\s+(?:"(?P<dq>[^"\n]+\.jar)"|'(?P<sq>[^'\n]+\.jar)'|(?P<uq>(?:\\.|[^\s"'\\])+\.jar))"""
)


def jar_from_launcher(script: str) -> str | None:
    match = _LAUNCHER_JAR_RE.search(script)
    if not match:
        return None
    if match["sq"] is not None:
        return match["sq"]
    if match["dq"] is not None:
        raw = match["dq"]
        if "$(" in raw or "`" in raw:
            return None
        return os.path.expandvars(raw)
    raw = match["uq"]
    if "$(" in raw or "`" in raw:
        return None
    unescaped = re.sub(r"\\(.)", r"\1", raw)
    return os.path.expandvars(unescaped)


class OracleSetupError(RuntimeError):
    """The selected validator could not be located or initialized."""


def find_epubcheck_jar(explicit: str | None = None) -> Path:
    """Locate epubcheck.jar: the explicit path, EPUBCHECK_JAR, or the epubcheck
    launcher's own java line. Raises OracleSetupError with the one-line reason."""
    jar: Path
    if explicit:
        jar = Path(explicit).expanduser()
    elif env := os.environ.get("EPUBCHECK_JAR"):
        jar = Path(env).expanduser()
    elif launcher := shutil.which("epubcheck"):
        jar_path = jar_from_launcher(Path(launcher).read_text())
        if jar_path is None:
            raise OracleSetupError(
                f"cannot find a jar path in the epubcheck launcher {launcher}"
            )
        jar = Path(jar_path).expanduser()
    else:
        raise OracleSetupError("epubcheck not found; install it or pass --jar")
    if not jar.is_file():
        raise OracleSetupError(f"no such epubcheck jar: {jar}")
    return jar.absolute()


def classpath(jar: Path) -> str:
    """epubcheck.jar resolves its own lib/ dependencies when launched via -jar,
    but a straight classpath invocation needs them spelled out."""
    lib = jar.parent / "lib" / "*"
    return os.pathsep.join((str(jar), str(lib)))


MIN_EPUBVERI_VERSION = (0, 55, 0)
MIN_EPUBVERI_VERSION_TEXT = ".".join(map(str, MIN_EPUBVERI_VERSION))


def probe_epubveri() -> tuple[str, str] | None:
    """Return the executable and version line for a supported epubveri install."""
    configured = os.environ.get("EPUBVERI_BIN")
    binary = shutil.which(configured or "epubveri")
    if binary is None and configured and Path(configured).exists():
        binary = str(Path(configured).absolute())
    if binary is None:
        return None
    try:
        probe = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise OracleSetupError("epubveri --version could not run") from exc
    version = probe.stdout.strip()
    match = re.fullmatch(
        r"epubveri[ \t]+(\d+\.\d+\.\d+)(-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?",
        version,
    )
    if probe.returncode != 0 or match is None:
        raise OracleSetupError(
            "epubveri --version failed or returned an unrecognized version"
        )
    release = tuple(map(int, match[1].split(".")))
    if release < MIN_EPUBVERI_VERSION or (release == MIN_EPUBVERI_VERSION and match[2]):
        raise OracleSetupError(
            f"epubveri {MIN_EPUBVERI_VERSION_TEXT} or newer is required (found {version})"
        )
    return binary, version


def find_epubveri() -> str | None:
    install = probe_epubveri()
    return install[0] if install else None


# All three launchers read the aggregated checker counters from the same
# CheckingReport field. Jackson is bundled on the epubcheck classpath.
JAVA_REPORT_FIELDS = """
    static final ObjectMapper REPORT_JSON = new ObjectMapper();

    static int countField(JsonNode checker, String name) {
        JsonNode count = checker.path(name);
        return count.isIntegralNumber() && count.canConvertToInt() ? count.intValue() : -1;
    }

    static String messageID(JsonNode message) {
        return message.path("ID").asText("");
    }

    static int messageOccurrences(JsonNode message) {
        return Math.max(1, message.path("locations").size()
                + message.path("additionalLocations").asInt(0));
    }
"""


JAVA_PARALLEL_REPORT = """
    static List<String> readPaths() {
        List<String> paths = new ArrayList<>();
        try (Scanner scanner = new Scanner(System.in, "UTF-8")) {
            while (scanner.hasNextLine()) {
                String path = scanner.nextLine().trim();
                if (!path.isEmpty()) paths.add(path);
            }
        }
        return paths;
    }

    static JsonNode validateBook(File epub, boolean uncapped) throws Exception {
        StringWriter writer = new StringWriter();
        PrintWriter output = new PrintWriter(writer);
        CheckingReport report = new CheckingReport(output, epub.getName());
        report.initialize();
        if (uncapped) {
            // Observe compares with historical uncapped reports. The setter
            // only exists on EPUBCheck 5.4 and newer.
            try {
                report.getClass().getMethod("setMaxOfEachMessage", int.class)
                      .invoke(report, Integer.MAX_VALUE);
            } catch (ReflectiveOperationException ignored) {
                // Older EPUBCheck reports already have no per-message cap.
            }
        }
        new EpubCheck(epub, report).doValidate();
        report.generate();
        output.flush();
        return REPORT_JSON.readTree(writer.toString());
    }
"""
