# AGENTS.md (bindery-cli)

Per-project guidance. Overrides the global file where they conflict.

This file is for human programmers and AI agents alike. It carries rules, decisions,
and constraints, stated in the present tense. How a rule came to be, and the specimen
behind it, is in `patchnotes.md` under the release that shipped it. The behavior each
rule protects is specified in `spec.md`.

## What this is

A focused EPUB repair and diagnostic tool: deterministic well-formedness fixes, gated
by epubcheck by default, with atomic in-place replacement in a Calibre library. It absorbed the
retired oceanstrip tool as the lossy `--strip-watermarks` flag; any instruction that
runs `python -m oceanstrip` is dead.

## Hard constraints

- **Minimal dependencies.** Runtime deps are exactly `tqdm` (progress), `vir-tui`
  (shared TUI rendering, `>=2.20.0`) and `cquarry` (read-only Calibre `metadata.db`
  access and opt-in writes, `>=3.15.0`). The last two carry `; python_version >= '3.14'` markers because
  every release they publish requires 3.14. The package floor is 3.12: a 3.12/3.13
  install supports repair, directory sweeps, observe, fast-sweep, doctor,
  config, `audit quality`, and the workbench verbs (`inspect`, `capabilities`,
  `verify`, `render`, `listings`, `search`, `plan`, `split`, `restructure`, `recover`, `deltas`, `repair-plan`). The other audit
  modes, phase1, phase3, Calibre ID resolution via `library --id`,
  native format installation, `review`, and catalog-write recovery
  (`library --recover` / `--acknowledge-held`) use the full stack. `cli.py`
  reports missing stack modules through its dispatch guard. `html5lib`
  is the one approved heavy-parsing exception, imported lazily and used only by
  `--reserialize`. Tests use `unittest`. epubcheck is an external CLI expected on
  `PATH`. `--install-to-calibre` needs no external binary; it goes through cquarry's
  write module. Before adding any further Python package, stop and ask.
- **CLI surface contract.** bindery is the reference implementation of the workspace
  CLI machine-surface contract (`~/.gitrepos/AGENTS.md`, Throughlines). Machine help
  carries exit contracts and gate annotations (`--help-json`). Errors are one clean
  line on stderr, never a traceback. Missing-input paths are usage-class errors on
  stderr. User-facing surfaces are additive-only after 1.0 (spec-stated).
- **Semantics-preserving by default; everything else behind a flag.** The always-on
  core is exactly five well-formedness fixes (prolog junk, duplicate `xmlns`, bare
  `&`, named entities, void self-closing), the NCX pipeline, and the mimetype fix.
  Every core fix must render identically to the author's intent: never add, remove,
  or reorder visible content. Everything else is opt-in (84 structural repairs, four
  lossy strips, six safe opt-ins; the inventory is `_REPAIR_FLAG_TABLE`
  and spec.md). A new fix never touches content without its own flag. If a candidate
  repair cannot be made deterministically safe, it does not belong here: report it
  for manual repair instead.
- **The gate is the safety contract.** The selected oracle measures both sides
  of the gate. Apply a validated repair only when that gate accepts it. Respect
  the two-mode logic in `validate.gate` (fatal-fixing tolerates
  error unmasking; error-cleanup does not). The lossy strips, `--fix-cover`,
  `--encode-url-spaces`, `--fix-media-types`, and the four OPF hygiene repairs
  use `validate.no_worse` or its promotion. Their gains lie outside the fatal
  and error counts. So do nine later repairs; `RepairSpec.acceptance` is the full
  list, and `tests/test_flags_wiring.py` pins the README and spec.md to it.
  `--encode-ref-delims` rides its own keyed bar. Changing any bar, or
  the veto, means re-running the library dry run.
- **Library writes are sacred.** Replacement stays atomic (a temp file in the same
  directory, then `os.replace`), touches only the `.epub`, preserves mode, and is
  dry-run by default. Never write to the library without `--apply`. Test every
  change on `/tmp` copies first.

## Validation workflow

The library is real data. The loop is always: dry run on `/tmp` copies, inspect the
report, then apply with backups. `--backup DIR` is opt-in on `bindery library
--apply`, so compose it into every apply. epubcheck is the default oracle. A repaired book
that still has fatals is `partial` and is left for manual work, never auto-applied.

## Tests

`./run_tests.sh` runs ruff (CI's pin) and the `unittest` suite. The suite builds its
own synthetic EPUBs and needs no Calibre library.

When a verification needs real book files rather than the synthetic fixtures, copy
them into an in-repo `testing_facility/` scratch directory and remove it when the work
lands; never point a test or smoke check at the live Calibre library. This is the
house convention for live-library-free testing across the Calibre CLI repos
(codified 2026-12-17 after it kept being reinvented in audit sessions).

| Module | Pins |
|---|---|
| `test_transforms.py` | Every text transform, the shared duplicate-id rename, the playOrder contract |
| `test_matcher_hardening.py` | The possessive and disjoint catch-all rules, with alarm-guarded spin shapes |
| `test_epub.py` | End-to-end repairs per flag, the prune cascades, the encodes, the declarer, `RepairFlags` caller immutability |
| `test_flags_wiring.py` | The flag inventory reflected against argparse dests and `_flags_from_args`; README, spec.md, and this file against the live flags, verbs, and modules |
| `test_flags_real_core.py` | Every flag driven from argv through the unmocked core (`--no-validate`) |
| `test_spine_guard.py` | The spine-resolution veto's arms and the keyed promotions |
| `test_validate.py` | `gate`, `no_worse`, the oracle budget, retry then `OracleTimeout` |
| `test_pagination.py`, `test_watermark.py`, `test_reserialize.py` | The lossy strips' nets and refusals; the html5lib rebuild |
| `test_iterative.py` | `--iterative`: what it keeps, retries, and refuses, its budgets, and library installs |
| `test_library.py` | Atomic replace, backups, `CalibreIdResolver`, the recovery refusal and receipt emission |
| `test_cli.py` | The parser surface, the two help levels, the JSON records, exit codes |
| `test_help.py` | The closed-Calibre doors and `--help-json` |
| `test_doctor_json.py` | `doctor --json`: the schema, tool probes, and capability readiness |
| `test_observe.py` | The `.observe` artifact schema and trend blocks |
| `test_opf_hygiene.py` | The OPF-hygiene transforms (issue #70 item 4): toc= wiring, the dedupe, the empty-identifier strip, the spine mimes, the Nook reorder |
| `test_nav_uid_repairs.py` | NCX structure completion (`#297`), OPF UID recovery from NCX (`#298`), and empty optional nav/guide pruning (`#303`), including real EPUBCheck verification |
| `test_ocf_metadata_repairs.py` | OPF metadata lexemes/empty optional DC (`#299`), byte-verified media types (`#309`), OCF hygiene (`#310`), and version grammar (`#311`), including real EPUBCheck verification |
| `test_css_repairs.py` | CSS syntax EOF/charset (`#293`), legacy EPUB 2 CSS (`#294`), and missing CSS image / inline font-face repairs (`#295`), including real EPUBCheck verification |
| `test_markup_repairs.py` | SVG/FXL viewport casing (`#296`), XHTML lang/dir (`#300`), malformed nested lists (`#301`), and narrowly invalid legacy attrs (`#302`), including real EPUBCheck verification |
| `test_text_uri_repairs.py` | Missing local scripts (`#304`), CSS/XHTML charset encoding (`#305`), unterminated entities (`#306`), EPUB 2 NFC (`#307`), and extended URI / external links (`#308`), including real EPUBCheck verification |
| `test_protection.py` | The signed and encrypted refusals at every entry point, and the font exceptions |
| `test_a11y.py` | The advisory a11y analyzer: the alt census, the root-language check, the metadata absence, the link-hygiene shapes |
| `test_inspect.py` | The inspection graph and `inspect` verb: manifest/spine/nav trees, references, orphans and duplicates, the digest-bound JSON, the exit contract; runs on the 3.12/3.13 core-compat leg |
| `test_chapters.py` | The chapters census: the grammar, the nav+NCX dedupe, multi-chapter and spanned mappings, the unlisted-heading candidates, the advisory contract and JSON `result` records |
| `test_corpus.py` | The sample books in `tests/corpus.py` (#318): each one's profile, validity, and the fact it exists to show, and that every review command reads it |
| `test_recover.py` | `recover` (#318): only files that match a recorded checksum are kept, damage at many positions, refusals, and that the source is never changed |
| `test_workflow.py` | The whole workflow on scratch books (#318): recover, inspect, plan, review, build, verify, install, restore |
| `test_capabilities.py` | The workbench contract: profiles and holds, the matrix derived from the registry, which reviewed-surgery rows ship |
| `test_verify.py` | The preservation proof: text alignment, markup, links, nav and NCX, images, split books, the strict gate |
| `test_render.py` | `render` (#321): edits that keep the words and change the look, intended changes, what stays unproven, and the browser's isolation (the layout tests need Chrome or Chromium) |
| `test_passages.py` | `search`: locators, bounds, and no match versus did not look |
| `test_listings.py` | `listings` (#322): what is code and what is a guess, digests and notes, captions, companion files and links, and that no code is printed unasked |
| `test_quality.py` | `audit quality`: profiles, fatal overrides, unknown conformance, determinism |
| `test_splitplan.py` | `plan` and `split`: authoring, refusals, multi-document plans, reference remapping, boundary placement |
| `test_monolith.py` | Splitting a document without usable headings (#292): the block evidence, continuations, the repeated wrapper, elements that depend on each other, and leaving a document whole |
| `test_structure.py` | `plan structure` and `restructure` (#316): restoring, moving and joining documents, the refusals, the books no structural edit accepts, and `verify --locations` |
| `test_contents.py` | The `contents` and `mappings` of a structure plan (#316): one approved list written to the nav document and the NCX, tables a book lacks, broken guide, landmark, and page-list targets, and how `verify` compares each table |
| `test_effects.py` | The command contracts in `--help-json` (#323): every command and writing flag covered, and the stated effects and fields checked against real runs |
| `test_api.py` | `bindery.api` (#323): the statuses, exact bytes, what is never called clean, and that calls only read |
| `test_review.py` | `review` (#317): only accepted rows are applied, the command line builds the same copy, cancellation, the separate install and its refusals, a small real terminal |
| `test_deltas.py` | `deltas` and repair plans: classification, unmasking, consent, drafts from validator reports, the `repair --plan` gate |
| `test_upgrade.py` | The 2.0-C readiness ports: the guide-to-landmark map and the root `xml:lang` to `lang` sync |
| `test_fastsweep.py` | The fast-sweep module: the `.caltrash` exclusion, the classpath, the summary aggregation, and the JEP 330 run (skipped without a Java toolchain) |
| `test_audit.py`, `test_contamination.py`, `test_cover_tocdrift.py`, `test_comment_hyphens.py`, `test_space_renames.py`, `test_xml_hardening.py` | The analyzers, the comment fix, the space renames, the XML hardening and the unpacked size limits |
| `test_plugin.py` | The plugin build's byte-equality drift and its run behavior under Calibre stubs |
| `test_version.py` | The version carriers, the syntax-floor grammar guard, the newest patchnotes heading |
| `test_repairs_doc.py` | `docs/repairs.md` equals the live flag table |

CI runs five jobs (`.github/workflows/ci.yml`): `lint` and `test` on 3.14 (the
whole suite), `core-compat` on 3.12 and 3.13 (a hand-listed set of stack-free
modules in `ci.yml`; a new stack-free test module joins that list),
`plugin-compat` (the built zip byte-compiled under 3.11 to 3.14), and the
JVM-gated `integration` job, which exercises the epubcheck-gated tests
against a SHA-pinned EPUBCheck 5.4.0. The suite count goes into the
patchnotes entry as `Suite: N tests.`,
written last, after the final count is known.

### Environment traps

- `uv run --python X` rebuilds `.venv` for interpreter X, and the version markers
  then gate `vir-tui` and `cquarry` out of it below 3.14. After an interpreter
  experiment, rebuild with `uv run --python 3.14` before running the suite.
- A plain `uv sync` strips the `reserialize` extra. Use `uv sync --extra
  reserialize`.
- `uv.lock`'s root version lags a bump until the next `uv run` or `uv lock`.
- Restoring a path from Git discards every uncommitted edit to
  that file, including your own from earlier in the session. Commit or stash work
  in progress before any command that resets a path.

### Adding a flag

1. Add the transform and its `RepairFlags` field, and thread it through
   `repair_epub`.
2. Add the `RepairSpec` row with its field mapping, report counters, and the
   parts of the book it `edits`.
   Single-book retries use those counters to identify which opt-ins fired.
   Then run
   `.venv/bin/python scripts/render_repairs_doc.py`.
3. Add the spec.md entry and a test in the module that owns the behavior, plus a
   fixture in `test_flags_real_core.py`, which runs every fixture from argv.
4. If the flag needs a gate promotion, pin it in `test_spine_guard.py`.

## Release flow

Implementation or review alone is not release authorization. Confirm the branch, version, and which pushes, tags, publications, and issue closures are in scope. Verify CI on the exact release commit before tagging and verify publication before closing issues as shipped.


Commit and push verified work (the standing push grant; force-pushes still need
approval), wait for CI to go green, then tag: an annotated `vX.Y.Z` at the release
commit, with that release's patchnotes entry verbatim as the message
(`--cleanup=verbatim`; the full tag procedure is in the global file). The tag drives
`publish.yml`: the PyPI push and the Bindery Repair plugin zip attached to the
GitHub release.

The patchnotes heading is `## vX.Y.Z (YYYY-MM-DD): Title`. The title names
the change. Prose on what changed and why follows, ending with
`Suite: N tests.` Older entries that predate the pattern are frozen with their tags.

## Docs layout (decided 2026-11-24)

- **README.md** is all user-facing documentation: the manual a Calibre user reads. It
  is the only home for behavior prose aimed at users. No version numbers, issue
  numbers, or internal history in it.
- **docs/repairs.md** is generated from `_REPAIR_FLAG_TABLE` in `src/bindery/_repair_options.py`
  by `scripts/render_repairs_doc.py`, and pinned to the live table by
  `tests/test_repairs_doc.py`. It is the same text `--help-repairs` prints. Never
  edit it by hand. Edit the table, then re-run the script, in any change that touches
  a flag's short or long text.
- **docs/audits.md**, **docs/plugin.md**, **docs/api.md**, and **docs/workbench.md** (the single-book
  review verbs) are hand-written reference detail.
- **spec.md** is the contract: present-tense behavior, never stale. A behavior change
  that ships without its spec line is an incomplete change.
- **roadmap.md** is the plan plus the shipped ledger, collapsed every pass (the global
  rule). Its Open section is the only living part. A release is not a phase and earns
  no ledger row.
- **patchnotes.md** is the versioned record: one entry per release, tied one-to-one to
  its annotated tag (the tag message is the entry), so a published entry is frozen.
- **docs/research/** keeps dated research reports that other docs cite (evidence
  archives, not living documentation).
- **AGENTS.md** (this file) carries programmer-facing rules, decisions, and
  constraints only. The detailed rules and decisions are in
  [docs/programmer-contracts.md](docs/programmer-contracts.md). Version narratives
  do not belong here either.
- **CONTRIBUTING.md** is the short contributor guide: setup, where the rules
  live, how to report a bug. It states no rule that spec.md and this file do
  not carry, so when a rule changes, those two change first.

When the code and a documented rule disagree, the documentation states what the code
does and the gap gets an issue. Never leave a rule in the docs that the code does not
implement.

## Layout

| Path | Owns |
|---|---|
| `src/bindery/transforms.py` | Pure `str -> (str, int)` text transforms, the regex matchers, and the matcher hardening rules |
| `src/bindery/epub.py` | `RepairFlags`, `RepairReport`, the archive rewrite, the per-file repair pipelines, `spine_resolution`, and the census each repair reads. Re-exports the repairs from the four modules below |
| `src/bindery/_opf_repairs.py` | Repairs to the package document and container.xml: metadata, manifest, spine, and guide (vendored) |
| `src/bindery/_ncx_repairs.py` | Repairs to the NCX, and the stub entries of an EPUB 3 navigation document (vendored) |
| `src/bindery/_package_xml.py` | The tag and attribute matchers, namespaces, and strict parses those repairs share (vendored) |
| `src/bindery/_references.py` | Href decoding, space renames, and the bracket and delimiter encodings (vendored) |
| `src/bindery/pagination.py` | The page-number strip, and the canonical roman and number grammar (audit imports from it; it vendors into the plugin) |
| `src/bindery/watermark.py` | The watermark strip |
| `src/bindery/reserialize.py` | The html5lib rebuild |
| `src/bindery/upgrade.py` | The 2.0-C readiness ports (the guide-to-landmark map, the root `xml:lang` to `lang` sync); pure functions, no flag consumes them yet |
| `src/bindery/validate.py` | Validator wrappers, `gate`, `no_worse`, `oracle_timeout_for`, the epubcheck daemon |
| `src/bindery/_epub2_markup.py` | The table, blockquote, body-run, anchor, legacy-markup, landmark and body-role repairs, and the stylesheet check they rely on (vendored) |
| `src/bindery/_css_repairs.py` | Token-aware CSS syntax, legacy EPUB 2 CSS, and missing CSS image repairs (vendored) |
| `src/bindery/_markup_repairs.py` | SVG/FXL viewport casing, XHTML lang/dir, malformed nested lists, and narrowly invalid legacy attribute repairs (vendored) |
| `src/bindery/_text_uri_repairs.py` | Missing local scripts, CSS/XHTML charset encoding, unterminated named entities, EPUB 2 Unicode NFC, and extended URI / external link repairs (vendored) |
| `src/bindery/__main__.py` | `python -m bindery` |
| `src/bindery/_config.py` | The saved per-user repair oracle |
| `src/bindery/_archive.py` | Archive access, the unpacked size limits, bounded source text caching, `resolve_href`, file digests, and `safe_xml_parse` |
| `src/bindery/_protection.py` | The signature and encryption preflight shared by repair and audit |
| `src/bindery/_checks.py` | Validator counts and the shared acceptance comparison |
| `src/bindery/_oracle_launcher.py` | Discover validators and share the Java census runner and report parsing |
| `src/bindery/_reports.py` | Repair outcomes, structured records, the review verbs' JSON envelope, plan digests, and the checks on report destinations |
| `src/bindery/_iterative.py` | The one-flag-at-a-time retry behind `--iterative` |
| `src/bindery/_ui.py` | Terminal palette, theme selection, and progress import |
| `src/bindery/library.py` | The Calibre walk, `atomic_replace`, `make_backup`, `CalibreIdResolver`, `install_format` |
| `src/bindery/audit.py` | The read-only audit runners and the analyzer registry. Re-exports the names below that callers and tests use |
| `src/bindery/_audit_book.py` | `Book`, `load_book`, and the bounded XML and image-header reads |
| `src/bindery/_audit_language.py`, `src/bindery/_audit_prose.py`, `src/bindery/_audit_shape.py` | The content analyzer; page numbers and OCR; empty, monolithic, completeness, shell, and image-page checks |
| `src/bindery/_audit_navigation.py`, `src/bindery/_audit_contamination.py`, `src/bindery/_audit_analyzers.py` | Cover and ToC drift; fan-bundle contamination; accessibility, archive, and spine checks |
| `src/bindery/_graph.py` | The authoritative inspection graph (#312): manifest, spine, nav/NCX trees, the tolerant contents reader, cover paths, outlines, references, orphans, duplicates; pure evidence over one loaded `Book`, stack-free |
| `src/bindery/_audit_chapters.py` | The chapter-structure census (#289) built on the graph: the deduped nav/NCX anchor census, the document mappings, and the unlisted chapter-grammar boundary candidates; advisory |
| `src/bindery/_capabilities.py` | The workbench contract (#318): profile detection, the operation matrix derived from the repair registry, the reviewed-surgery rows, the fixture plan |
| `src/bindery/_verify.py` | `verify` (#314): the source and candidate preservation proof |
| `src/bindery/_browser.py` | An optional installed Chrome or Chromium over its debugging pipe: isolation, and serving a book's files from memory (#321) |
| `src/bindery/_render.py` | `render` (#321): the before and after layout comparison |
| `src/bindery/_passages.py` | `search` (#313): bounded passage search and its coverage |
| `src/bindery/_recover.py` | `recover` (#318): reading a damaged archive, and the new EPUB of its proven files |
| `src/bindery/_listings.py` | `listings` (#322): the inventory of code samples, companion files, and links to code |
| `src/bindery/_quality.py` | `audit quality` (#288): the versioned rubric, profiles, and grade |
| `src/bindery/_splitplan.py` | `plan` (#290): drafting and validating a split plan |
| `src/bindery/_splitengine.py` | `split` (#291): executing a valid plan into a new candidate |
| `src/bindery/_structure.py` | `plan structure` and `restructure` (#316): the reading-order plan, its checks, and the candidate it writes |
| `src/bindery/_contents.py` | The table-of-contents half of a structure plan (#316): the draft's evidence, the checks, and the nav, NCX, and reference edits |
| `src/bindery/api.py` | The typed read-only calls for other programs (#323). Public, and additive only |
| `src/bindery/_effects.py` | The command contracts that `--help-json` prints (#323). A new command or writing flag needs its row here |
| `src/bindery/_review.py` | `review` (#317): the terminal decisions, the edited copy, and the separate install. Builds only through the `repair`, `split`, and `restructure` commands |
| `src/bindery/_deltas.py` | `deltas`, `repair-plan` and its drafts from validator reports, and the `repair --plan` gate (#315, #383) |
| `src/bindery/_audit_report.py`, `src/bindery/_audit_sections.py` | Verdict lines and the JSON report; the library console sections and the `_LazyUI` proxy |
| `src/bindery/observe.py` | The whole-library census harness and the `.observe` artifact |
| `src/bindery/cli.py` | The parser, `process_book`, and the repair, library, run, audit, and sweep verbs |
| `src/bindery/_cli_workbench.py` | The single-book review verbs: loading, output, and exit codes. Stack-free |
| `src/bindery/_doctor.py` | `doctor`: tool probes and command readiness |
| `src/bindery/_help_json.py` | `--help-json` and the per-verb exit contracts |
| `src/bindery/_repair_options.py`, `src/bindery/_phase_reports.py` | Flag registration, help, keyed acceptance metadata, and acquisition summaries |
| `plugin/__init__.py`, `scripts/build_plugin.py` | The Bindery Repair Calibre plugin and its builder |
| `scripts/render_repairs_doc.py` | Regenerates `docs/repairs.md` |
| `src/bindery/fastsweep.py` | The multi-core JVM sweep (`bindery fast-sweep`); the FastSweep.java source is an embedded string launched JEP 330-style from a tempdir, no javac |

## Conventions

- Python style follows the global conventions: type hints,
  `from __future__ import annotations`, ruff for lint and format.
- `VERSION` lives in `src/bindery/__init__.py` and is mirrored in `pyproject.toml`.
  Bump both.
- No em-dashes in anything a reader sees rendered: README, spec, roadmap,
  patchnotes, tag messages, commit messages, PR text, issue replies. En-dashes in
  numeric ranges are correct and stay.

## Programmer reference

Read the relevant [working invariants and decisions](docs/programmer-contracts.md) before changing repair behavior, gates, CLI output, or library writes.
