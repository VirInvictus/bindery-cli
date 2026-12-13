"""Pieces shared by the three single-file Java epubcheck launchers."""

import os
import re

_LAUNCHER_JAR_RE = re.compile(
    r"""java\s+(?:-[^ ]+\s+)*-jar\s+["'\\]*([^\s"'\\]+\.jar)"""
)


def jar_from_launcher(script: str) -> str | None:
    match = _LAUNCHER_JAR_RE.search(script)
    return os.path.expandvars(match[1]) if match else None


# All three launchers read the aggregated checker counters from the same
# CheckingReport field. Jackson is bundled on the epubcheck classpath.
JAVA_REPORT_FIELDS = """
    static final ObjectMapper REPORT_JSON = new ObjectMapper();

    static int countField(JsonNode checker, String name) {
        JsonNode count = checker.path(name);
        return count.isIntegralNumber() && count.canConvertToInt() ? count.intValue() : -1;
    }

    static int messageOccurrences(JsonNode message) {
        return Math.max(1, message.path("locations").size()
                + message.path("additionalLocations").asInt(0));
    }
"""
