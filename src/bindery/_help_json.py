"""`--help-json`: every command, option, and exit code as JSON."""

from __future__ import annotations

import argparse
import json

from . import __version__
from ._effects import CONTRACT_VERSION, EFFECTS, OUTCOMES, command_contracts
from ._repair_options import _REPAIR_SPECS
from .api import API_VERSION, STATUSES
from .api import __all__ as API_CALLS


class _HelpJsonAction(argparse.Action):
    """The machine surface: dump the complete CLI surface as JSON and exit.
    Like _HelpRepairsAction, deliberately not a store_true dest, and never
    colored: the output must stay valid JSON under any environment."""

    def __init__(
        self,
        option_strings,
        dest=argparse.SUPPRESS,
        default=argparse.SUPPRESS,
        help=None,
    ):
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            default=default,
            nargs=0,
            help=help,
        )

    def __call__(self, parser, namespace, values, option_string=None):
        payload = {
            "tool": "bindery",
            "version": __version__,
            "exit_contract": {
                "0": "clean (repair: also probed or written, including partial)",
                "1": "repair: trouble (refused/failed/unreadable) or "
                "invocation problem; library/run slices: invocation problem; "
                "audit: FINDINGS (the inverse contract, per spec.md); "
                "lock-class refusals (Calibre open at a metadata.db door)",
                "2": "library/run slices: trouble found (rejected/error/"
                "unreadable/partial books; a no-change or equal book whose "
                "sweep measurement found errors or fatals, warnings-only "
                "stays clean; unscoped phase3 "
                "sweep); audit: usage/environment errors; argparse usage "
                "errors; missing vir_tui/cquarry on Python < 3.14",
                "3": "audit: findings PLUS a failed --json/--tag write",
                "130": "interrupted",
                "per_verb": {
                    "config": "0 displayed or saved; 1 configuration error",
                    "doctor": "0 always; the output reports diagnostics",
                    "repair": "0 clean/probed/written (a probe writes "
                    "nothing, not even the sibling; partial writes, exit 0); "
                    "1 trouble or invocation problem; never 2",
                    "audit": "0 clean; 1 findings; 2 usage/environment; "
                    "3 findings + failed report write",
                    "library": "0 clean; 2 trouble (rejected/error/"
                    "unreadable/partial; a measured no-change or equal "
                    "residual; recovery mode: unresolved journals remain "
                    "or a guard refused); "
                    "1 invocation problem (recovery: the environment "
                    "blocks the door)",
                    "run phase1": "0 clean; 2 trouble (audit-flagged, "
                    "rejected, partial, measured no-change or equal residual, "
                    "accepted repair with remaining errors, error, "
                    "unreadable); 1 invocation",
                    "observe": "0 artifact written; 1 invocation problem "
                    "(no EPUBs, toolchain missing, output inside the scanned "
                    "root, --against schema mismatch); 2 the census harness "
                    "failed mid-run",
                    "run phase3": "the library contract: 0 clean; 2 trouble "
                    "(rejected/error/unreadable/partial; the library's "
                    "measured no-change or equal residual rule) and an "
                    "unscoped sweep; 1 invocation problem",
                    "fast-sweep": "0 swept (a missing audit row warns on "
                    "stderr; the books stay candidates; missing optional epubveri "
                    "warns and falls back to epubcheck); 1 invocation problem "
                    "(including a failed epubveri version probe)",
                    "inspect": "0 inspected (a damaged book reports as "
                    "evidence, not a failure); 1 could not inspect "
                    "(unreadable archive); 2 usage (missing path, --doc "
                    "naming no inspected document)",
                    "verify": "0 compared with no unapproved loss; 1 loss "
                    "under --strict (unless the candidate digest is "
                    "approved) or a file that cannot be compared; 2 usage "
                    "(missing path, --json naming a directory or a "
                    "non-directory parent)",
                    "render": "0 compared; 1 under --strict an unexpected or "
                    "unproven difference, or a file that could not be read or "
                    "written; 2 usage; 3 nothing was compared, because no "
                    "browser was found or it failed",
                    "capabilities": "0 emitted the contract; 1 could not "
                    "open the book; 2 usage (path is not a file)",
                    "search": "0 searched (no-match is a valid answer, "
                    "coverage says so, and lists what a slow --regex left "
                    "unsearched); 1 could not open the book or write --json; 2 "
                    "usage (path is not a file, pattern does not compile)",
                    "listings": "0 listed, or the chosen listing was printed; 1 "
                    "could not open the book or write --json; 2 usage (path is "
                    "not a file, no listing has that id)",
                    "recover": "0 not damaged, or nothing is missing; 1 nothing "
                    "usable is left, refused, or a file could not be read or "
                    "written; 2 usage; 3 part of the book is missing",
                    "review": "0 finished, stopped, or cancelled; 1 the copy did "
                    "not pass its checks, or a step failed; 2 usage (including "
                    "no terminal)",
                    "plan": "draft: 0 written, 1 the book could not be read or "
                    "the plan written; structure: the same, and 1 for a book that "
                    "cannot be restructured; check: 0 valid, 1 invalid or unreadable; "
                    "2 usage",
                    "split": "0 the new EPUB was written; 1 refused, or a file "
                    "could not be read or written; 2 usage (including an "
                    "--output that exists)",
                    "restructure": "0 the new EPUB was written; 1 refused, or a "
                    "file could not be read or written; 2 usage (including an "
                    "--output that exists)",
                    "deltas": "0 compared; 1 the --json report could not be "
                    "written; 2 usage (including a missing record or one that "
                    "is not EPUBCheck JSON)",
                    "repair-plan": "0 written; 1 the book could not be read or "
                    "the plan written; 2 usage (including an unknown repair "
                    "name, a repair without consent, or an unusable validator "
                    "report)",
                    "audit quality": "0 graded, whatever the grade; 1 a book "
                    "could not be opened or the report written; 2 usage "
                    "(unlike the other audits, 1 never means findings)",
                },
            },
            "calibre_gates": [
                "audit --tag",
                "library --apply --install-to-calibre",
                "run phase3 (transitively: it wraps library --apply "
                "--install-to-calibre)",
                "library --apply --recover",
                "library --acknowledge-held TX --apply",
            ],
            "contracts": {
                "contract_version": CONTRACT_VERSION,
                "effects": EFFECTS,
                "outcomes": OUTCOMES,
                "commands": command_contracts(),
            },
            "api": {
                "module": "bindery.api",
                "api_version": API_VERSION,
                "statuses": STATUSES,
                "calls": [name for name in API_CALLS if name.islower()],
            },
            "subcommands": [],
            "repair_reference": [
                {
                    "group": title,
                    "flags": [
                        {
                            "dest": spec.dest,
                            "summary": spec.summary,
                            "reference": spec.reference,
                            "codes": list(spec.codes),
                        }
                        for spec in rows
                    ],
                }
                for title, rows in _REPAIR_SPECS.items()
            ],
        }
        subparsers = next(
            (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        sub_helps = (
            {pa.dest: pa.help for pa in subparsers._choices_actions}
            if subparsers
            else {}
        )

        def sub_flags(subparser):
            out = []
            for group in subparser._action_groups:
                for action in group._group_actions:
                    if action.dest in ("help",):
                        continue
                    entry = {
                        "flags": list(action.option_strings) or [action.dest],
                        "dest": action.dest,
                        "help": " ".join((action.help or "").split()),
                    }
                    if action.metavar:
                        met = action.metavar
                        entry["metavar"] = (
                            " ".join(met) if isinstance(met, tuple) else met
                        )
                    if action.choices:
                        entry["choices"] = [str(c) for c in action.choices]
                    out.append(entry)
            return out

        for name, sub in subparsers.choices.items() if subparsers else []:
            payload["subcommands"].append(
                {
                    "name": name,
                    "help": " ".join((sub_helps.get(name) or "").split()),
                    "description": " ".join((sub.description or "").split()),
                    "flags": sub_flags(sub),
                    "flag_groups": [
                        {
                            "title": group.title,
                            "flags": [
                                " ".join((a.help or "").split())
                                for a in group._group_actions
                                if a.dest != "help"
                            ],
                        }
                        for group in sub._action_groups
                        if group.title
                    ],
                }
            )
            nested = next(
                (a for a in sub._actions if isinstance(a, argparse._SubParsersAction)),
                None,
            )
            if nested is None:
                continue
            nested_helps = {pa.dest: pa.help for pa in nested._choices_actions}
            entry = payload["subcommands"][-1]
            entry["subcommands"] = [
                {
                    "name": child_name,
                    "help": " ".join((nested_helps.get(child_name) or "").split()),
                    "flags": sub_flags(child),
                }
                for child_name, child in nested.choices.items()
            ]
            if name == "run":
                # The name this list had before `plan` also had subcommands.
                entry["slices"] = entry["subcommands"]
        print(json.dumps(payload, indent=1, sort_keys=True))
        raise SystemExit(0)
