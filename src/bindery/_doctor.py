"""`bindery doctor`: which tools are installed and which commands can run."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys

from . import __version__, fastsweep
from ._config import ConfigError, configured_oracle
from ._oracle_launcher import (
    MIN_EPUBVERI_VERSION_TEXT,
    OracleSetupError,
    probe_epubveri,
)
from .audit import resolve_library_root
from .validate import epubcheck_available

_JAVA_VERSION_RE = re.compile(r'(?:openjdk|java) version "(\d+)(?:\.(\d+))?')


def _probe_version(cmd: list[str], timeout: int = 15) -> str | None:
    """Return the version line, never a JVM environment preamble."""
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if r.returncode:
        return None
    lines = [
        line.strip()
        for stream in (r.stdout, r.stderr)
        for line in stream.splitlines()
        if line.strip()
    ]
    if cmd[0] == "java":
        # JAVA_TOOL_OPTIONS, JDK_JAVA_OPTIONS and _JAVA_OPTIONS can precede
        # the actual version on stderr, and may contain sensitive arguments.
        return next((line for line in lines if _JAVA_VERSION_RE.match(line)), None)
    return next(
        (
            line
            for line in lines
            if not line.startswith(("Picked up ", "NOTE: Picked up "))
        ),
        None,
    )


# Verbs that need neither the Calibre stack nor a validator.
_REVIEW_VERBS = (
    "audit_quality",
    "capabilities",
    "deltas",
    "inspect",
    "listings",
    "plan",
    "recover",
    "render",
    "repair_plan",
    "restructure",
    "search",
    "split",
    "verify",
)


def _doctor_capabilities(diagnosis: dict) -> dict:
    """Report prerequisites, not a promise that a particular book/run will work."""
    tools = diagnosis["tools"]
    selected = diagnosis["repair_oracle"]
    stack = diagnosis["stack"]
    missing = stack["missing"]
    library = diagnosis["library"]["found"]

    core = [] if stack["python_supported"] else ["Python 3.12 or newer required"]
    oracle = [] if selected["available"] else ["selected repair oracle unavailable"]
    batch = [
        *(
            ["Java version probe unavailable"]
            if not tools["java"]["available"]
            else []
            if tools["java"]["source_launcher"] is True
            else ["Java 11+ source launcher not established"]
        ),
        *([] if tools["epubcheck_jar"]["available"] else ["epubcheck JAR unavailable"]),
    ]
    full = [f"missing {name}" for name in missing]
    catalogue = [] if library else ["no discovered metadata.db"]

    def capability(*requirements: list[str]) -> dict:
        reasons = [reason for group in requirements for reason in group]
        return {"ready": not reasons, "reasons": reasons}

    census = batch if selected["name"] == "epubcheck" else oracle
    # The default run also previews repairs, which needs the validator command.
    preview = oracle if selected["name"] == "epubcheck" else []
    return {
        "repair": capability(core, oracle),
        "directory_library_sweep": capability(core, oracle),
        "reserialize": capability(
            core,
            oracle,
            [] if tools["html5lib"]["available"] else ["html5lib unavailable"],
        ),
        "fast_sweep": capability(core, batch),
        "observe": capability(core, census, preview),
        "observe_no_preview": capability(core, census),
        "warm_epubcheck": capability(core, batch),
        "audit": capability(core, full),
        "calibre_library_id": capability(core, full, catalogue, oracle),
        "calibre_install": capability(core, full, catalogue, oracle),
        "review": capability(core, full, oracle),
        "run_phase1": capability(core, full, oracle),
        "run_phase3": capability(core, full, catalogue, oracle),
        **{name: capability(core) for name in _REVIEW_VERBS},
    }


def _collect_doctor() -> dict:
    """Take one read-only snapshot; both doctor renderers consume it."""
    problems: list[str] = []
    try:
        selected = configured_oracle()
    except ConfigError as exc:
        selected = None
        problems.append(str(exc))

    py = sys.version.split()[0]
    python_supported = tuple(int(part) for part in py.split(".")[:2]) >= (3, 12)
    missing = [
        module
        for module in ("vir_tui", "cquarry")
        if importlib.util.find_spec(module) is None
    ]
    if not missing:
        tier = "full"
    elif py.startswith(("3.12", "3.13")):
        tier = "core"
    else:
        tier = "incomplete"
        problems.append(
            f"Missing {', '.join(missing)}. Install Bindery with its full Python 3.14+ dependencies."
        )

    # An executable on PATH is distinct from a successful version probe.
    # Keep unknown values as null rather than fabricating a version or path.
    check_found = epubcheck_available()
    check_path = shutil.which("epubcheck") if check_found else None
    check_version = _probe_version(["epubcheck", "--version"]) if check_found else None
    check_error = None
    if check_found and check_version is None:
        check_error = "epubcheck is on PATH but its version probe failed."
        problems.append(check_error)
    elif not check_found:
        check_error = "epubcheck not found on PATH"
        if selected == "epubcheck":
            problems.append(
                "epubcheck is the selected repair oracle and was not found on PATH. "
                "Install it or select epubveri."
            )

    # An explicit EPUBCHECK_JAR can make batch commands usable even when the
    # launcher is absent. Otherwise keep the historical skipped-probe behavior.
    jar = None
    jar_error = None
    jar_checked = check_found or bool(os.environ.get("EPUBCHECK_JAR"))
    if jar_checked:
        try:
            jar = str(fastsweep.find_jar(None))
        except (fastsweep.FastSweepError, OSError, UnicodeError) as exc:
            jar_error = str(exc)
            problems.append(
                "The batch verbs cannot discover the epubcheck JAR behind the "
                "launcher. Set EPUBCHECK_JAR to the epubcheck.jar path, or "
                "pass --jar to fast-sweep. Ordinary repair does not need it."
            )

    verifier = None
    veri_error = None
    try:
        verifier = probe_epubveri()
    except OracleSetupError as exc:
        veri_error = str(exc)
        if selected == "epubveri":
            problems.append(veri_error)
    if verifier is None and veri_error is None and selected == "epubveri":
        problems.append("epubveri is the selected repair oracle and was not found")

    java_path = shutil.which("java")
    java_version = _probe_version(["java", "-version"]) if java_path else None
    java_error = None
    if java_path and java_version is None:
        java_error = "java is on PATH but its version probe failed."
        problems.append(java_error)

    # Batch and warm modes use JEP 330's Java 11+ single-source launcher.
    # An unrecognized version line is not evidence of this prerequisite.
    java_major = None
    if java_version:
        match = _JAVA_VERSION_RE.match(java_version)
        if match:
            java_major = int(match[2] if match[1] == "1" and match[2] else match[1])

    html5lib = importlib.util.find_spec("html5lib") is not None
    root = resolve_library_root()
    tools = {
        "epubcheck": {
            "found": check_found,
            "available": check_version is not None,
            "path": check_path,
            "version": check_version,
            "problem": check_error,
        },
        "epubcheck_jar": {
            "checked": jar_checked,
            "available": jar is not None if jar_checked else None,
            "path": jar,
            "problem": jar_error,
        },
        "epubveri": {
            "found": verifier is not None or veri_error is not None,
            "available": verifier is not None,
            "path": verifier[0] if verifier else None,
            "version": verifier[1] if verifier else None,
            "problem": veri_error,
        },
        "java": {
            "found": java_path is not None,
            "available": java_version is not None,
            "path": java_path,
            "version": java_version,
            "major": java_major,
            "source_launcher": java_major >= 11 if java_major is not None else None,
            "problem": java_error,
        },
        "html5lib": {"available": html5lib},
    }
    diagnosis = {
        "schema": "bindery.doctor.v1",
        "tool": "bindery",
        "version": __version__,
        "python": {"version": py, "executable": sys.executable, "minimum": "3.12"},
        "stack": {
            "tier": tier,
            "missing": missing,
            "python_supported": python_supported,
        },
        "tools": tools,
        "repair_oracle": {
            "name": selected,
            "available": tools[selected]["available"]
            if selected is not None
            else False,
            "version": tools[selected]["version"] if selected is not None else None,
        },
        "library": {
            "found": root is not None,
            "root": str(root) if root is not None else None,
        },
        "problems": problems,
    }
    diagnosis["capabilities"] = _doctor_capabilities(diagnosis)
    return diagnosis


def _print_doctor(diagnosis: dict) -> None:
    """Render the existing human-readable diagnostic from the same snapshot."""
    py = diagnosis["python"]
    stack = diagnosis["stack"]
    tools = diagnosis["tools"]
    selected = diagnosis["repair_oracle"]["name"]
    print("bindery doctor")
    print()
    print(f"python:      {py['version']} (floor 3.12)  [{py['executable']}]")
    if stack["tier"] == "full":
        print("stack:       full (vir_tui + cquarry importable)")
    elif stack["tier"] == "core":
        print("stack:       stack-free core (vir_tui and cquarry install on 3.14+)")
        print(
            "             repair, observe, fast-sweep, config, and directory library sweeps are available"
        )
        print(
            "             audit, run phase1/phase3, library --id, and native Calibre install need the full stack"
        )
    else:
        print("stack:       MISSING (see note)")
    print()

    check = tools["epubcheck"]
    if check["found"]:
        print(
            f"epubcheck:   {check['version'] or '(version probe failed)'}  [{check['path'] or ''}]"
        )
    elif selected == "epubcheck":
        print("epubcheck:   NOT FOUND (selected repair oracle)")
    else:
        print("epubcheck:   NOT FOUND (required for fast-sweep and epubcheck runs)")
    jar = tools["epubcheck_jar"]
    if jar["checked"]:
        if jar["available"]:
            ready = diagnosis["capabilities"]["fast_sweep"]["ready"]
            status = "batch verbs ready" if ready else "batch prerequisites incomplete"
            print(f"epubcheck jar: {jar['path']} ({status})")
        else:
            print(f"epubcheck jar: not discoverable ({jar['problem']})")

    veri = tools["epubveri"]
    if veri["problem"] is not None:
        print(f"epubveri:    unavailable ({veri['problem']})")
    elif veri["available"]:
        print(f"epubveri:    {veri['version']}  [{veri['path']}]")
    else:
        print(
            f"epubveri:    not found (optional, requires {MIN_EPUBVERI_VERSION_TEXT}+)"
        )
    print(f"repair oracle: {selected or 'unavailable (invalid config)'}")
    print()

    java = tools["java"]
    if java["found"]:
        print(f"java:        {java['version'] or '(version probe failed)'}")
    else:
        print(
            "java:        not found (optional: runs fall back to the per-book "
            "epubcheck subprocess)"
        )
    if tools["html5lib"]["available"]:
        print("html5lib:    present (--reserialize works)")
    else:
        print(
            "html5lib:    not installed (optional: only --reserialize needs it; "
            'uv tool install "bindery-cli[reserialize]")'
        )
    print()

    library = diagnosis["library"]
    if library["found"]:
        print(f"library:     {library['root']} (metadata.db found)")
    else:
        print(
            "library:     no metadata.db in this directory (run audit/library "
            "from a Calibre library, or pass a directory to audit)"
        )
    print()
    problems = diagnosis["problems"]
    if problems:
        for problem in problems:
            print(f"problem: {problem}")
        print(f"\n{len(problems)} problem(s) found; everything else works.")
    else:
        print("no problems found for this installation.")


def run_doctor(args) -> int:
    """Diagnose the environment without installing, writing, or failing on findings."""
    diagnosis = _collect_doctor()
    if getattr(args, "json_output", False):
        print(json.dumps(diagnosis, indent=2))
    else:
        _print_doctor(diagnosis)
    return 0
