"""Pieces shared by the three single-file Java epubcheck launchers."""

import os
import re

_LAUNCHER_JAR_RE = re.compile(
    r"""java\s+(?:-[^ ]+\s+)*-jar\s+["'\\]*([^\s"'\\]+\.jar)"""
)


def jar_from_launcher(script: str) -> str | None:
    match = _LAUNCHER_JAR_RE.search(script)
    return os.path.expandvars(match[1]) if match else None


# CheckingReport uses aggregated checker counters. Keep the same parser in
# the daemon and both census modes so they measure on the repair gate's scale.
JAVA_COUNT_FIELD = """
    static int field(String json, String name) {
        int i = json.indexOf(name);
        while (i != -1) {
            int j = i + name.length();
            while (j < json.length() && (json.charAt(j) == ' '
                    || json.charAt(j) == ':' || json.charAt(j) == '"')) {
                j++;
            }
            if (j < json.length() && Character.isDigit(json.charAt(j))) {
                int k = j;
                while (k < json.length() && Character.isDigit(json.charAt(k))) {
                    k++;
                }
                return Integer.parseInt(json.substring(j, k));
            }
            i = json.indexOf(name, i + 1);
        }
        return -1;
    }
"""
