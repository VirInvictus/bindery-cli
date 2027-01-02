<div align="center">
  <img src="https://raw.githubusercontent.com/VirInvictus/bindery-cli/main/logo.svg" width="96" height="96" alt="bindery logo: an open book with a sewn gutter"/>
  <h1>bindery-cli</h1>
  <p>Command-line EPUB inspection, quality assessment, repair and restoration workbench.</p>
</div>

<p align="center">
  <img src="https://raw.githubusercontent.com/VirInvictus/bindery-cli/main/docs/screenshots/library-sweep.png" alt="bindery-cli's dry-run library sweep: per-book epubcheck results and a summary table ending in 'no files written'">
</p>

Bindery is a command-line EPUB inspection, quality assessment, repair and restoration workbench. Diagnose structural, navigation, text-quality, completeness and accessibility problems; search passages and compare a source EPUB with an edited copy for content preservation. Create reviewed repair and chapter-splitting plans, run deterministic repairs measured against EPUBCheck or epubveri, and track validation findings across library-wide scans. Changes are preview-first, with backed-up Calibre library replacement available when explicitly requested. Structured reports support scripts and AI-assisted curation.

**Status: stable (1.0).** The flag surface is additive from here. New opt-in flags may
appear; existing flags keep their names and documented behavior; the gate and the JSON
record shapes are the contract. The details are in the
[1.0 stability contract](https://github.com/VirInvictus/bindery-cli/blob/main/spec.md#the-10-stability-contract-2026-11-05).

bindery is part of a small family of Calibre tools; [Which Calibre tool do I
need?](https://virinvictus.github.io/calibre-tools/) compares them.

## Contents

- [Quick start](#quick-start)
- [Automation quickstart](#automation-quickstart)
- [What it fixes](#what-it-fixes)
- [The safety contract](#the-safety-contract)
- [Install](#install)
- [Choosing a repair oracle](#choosing-a-repair-oracle)
- [Repairing a book](#repairing-a-book)
- [Sweeping a library](#sweeping-a-library)
- [Auditing](#auditing)
- [Reviewing and restructuring one book](#reviewing-and-restructuring-one-book)
- [Observing a library](#observing-a-library)
- [Run slices](#run-slices)
- [The Calibre plugin](#the-calibre-plugin-bindery-repair)
- [Which flag for which epubcheck error](#which-flag-for-which-epubcheck-error)
- [Exit codes](#exit-codes)
- [Troubleshooting](#troubleshooting)
- [Fast sweeps](#fast-sweeps)
- [Development](#development)
- [Related projects](#related-projects)
- [License](#license)
- [Support](#support)

## Quick start

```sh
uv tool install --python 3.14 bindery-cli   # full library stack; epubcheck must be on PATH
bindery doctor                              # checks the installation; always exits 0
bindery repair broken.epub                  # probe: report what a repair would change
bindery repair broken.epub fixed.epub       # write the repaired file
bindery inspect broken.epub                 # read-only structure report
bindery verify broken.epub fixed.epub --strict               # read-only proof that no content was lost
bindery library ~/MyLibrary --only fatals --sweep             # dry run over a Calibre library
bindery library ~/MyLibrary --only fatals --sweep --apply --backup ~/bindery-backups
```

Writing requires an output path (`repair`) or `--apply` (`library`). The repair
gate uses epubcheck by default.

## Automation quickstart

For scripts or agents, discover the CLI contract and the local prerequisites before
touching a book. The following examples assume a disposable directory
`./synthetic-epubs` containing a test EPUB called `sample.epub` and a separate,
writable working directory for the reports. They never write to the source EPUBs.

```sh
bindery --help-json
bindery doctor --json
bindery repair ./synthetic-epubs/sample.epub --json repair-preview.json
bindery library ./synthetic-epubs --sweep --limit 5 --json library-preview.json
```

- From Python, `bindery.api` has typed, read-only calls for inspecting, auditing, and
  validating a book. See
  [docs/api.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/api.md).
- `--help-json` says what each command can change, which flags cause it, and what each
  exit code means. Exit 0 does not always mean a clean book.
- Read the per-verb exit contracts in `--help-json`. `doctor --json` writes
  one JSON object to stdout and exits 0 even if a prerequisite is missing.
  Inspect `repair_oracle.available` and `capabilities.repair.ready` before a
  default validated preview. For directory sweeps inspect
  `capabilities.directory_library_sweep.ready`. A false readiness value has
  a `reasons` list; an empty `problems` list does not establish that every
  optional capability is ready.
- Doctor's readiness reports detected prerequisites, not validation of any
  particular book, proof that a JAR works, a catalogue integrity check, or
  permission to write. A missing version/path or an unchecked JAR is `null`,
  not zero. Catalogue-dependent readiness assumes the discovered current
  library; commands accepting an explicit path can use a different one.
  The diagnosis includes local paths: review/redact them before sharing.
- `repair` without a destination is a preview. Read the separate JSON report's
  `status`, `applied`, `before`/`after` and structured fixes. Exit 0 includes
  a **partial** result: the candidate still has fatals and needs human review.
  An **equal** candidate showed no gate improvement and is not written.
  `reject` means the gate refused the candidate (exit 1); do not apply it.
  A null before/after measurement is unknown, not proof of a clean result.
- The repair preview is limited to five candidates; the initial sweep may
  validate the entire directory. It is dry-run without
  `--apply`. Its exit 2 reports trouble, including partial or rejected books
  and measured equal/no-change residual findings. Exit 1 indicates an invocation
  problem. Scope and inspect the per-book records before any further action.
- The selected oracle must be available for validated repairs. Ordinary
  EPUBCheck repair can use its executable without a discoverable JAR; the JVM
  census and fast-sweep need the Java 11+ source launcher and the JAR. Observe using epubveri needs the
  supported epubveri executable, not the JVM.
- Obtain explicit user consent before enabling `--all` (it includes lossy
  strips), applying a repair to a library with `--apply`, or bypassing
  validation with `--no-validate`. A preview is not permission to modify a
  book. `repair-plan` records which repairs a person approved, and
  `repair --plan` [refuses anything else](#reviewing-and-restructuring-one-book). Keep validation enabled, use backups on any authorized library apply,
  and respect the closed-Calibre requirement for database writes.

## What it fixes

bindery-cli makes accidentally broken markup well-formed again. It does not rewrite or
reflow content. The **default pass** applies only a small set of deterministic,
semantics-preserving well-formedness fixes that real-world EPUBs (especially Calibre
conversions) trip over. Nothing else changes without an explicit flag:

- **Unclosed void elements** (`<link>`, `<br>`, `<img>`, ...) get self-closed.
- **Undeclared named entities** (`&nbsp;`, `&deg;`, `&eacute;`, ...) become numeric
  character references that every XML parser understands.
- **Bare `&`** (common in `toc.ncx`) is escaped to `&amp;`.
- **Junk before the XML prolog** (BOM, stray bytes) is stripped.
- **Duplicate `xmlns`** on the root `<html>` is collapsed to one.
- **NCX-001**: `toc.ncx` `dtb:uid` is synced to the OPF unique identifier. Duplicated
  NCX `playOrder` values are resequenced whenever the NCX is processed.
- **mimetype** is rewritten first and stored. A missing entry is added, and wrong or
  whitespace-padded content is normalized.

### Opt-in repairs

The remaining 95 fixes are opt-in: off until their flag is passed, or all at once via
`--all`. They go further than well-formedness (altering structure or adding minimal
content), so they never run by default. They group the way the CLI help groups them:

- **Safe opt-ins** (6): `--fix-ids`, `--add-img-alt`, `--reserialize`,
  `--strip-bad-attrs`, `--escape-unknown-entities`, `--fix-double-colon-tags`.
- **Structural repairs: markup and nesting** (33): from `--fix-empty-body`,
  `--fix-missing-title` (which prefers the book's own titles), and `--fix-id-colons`
  to the mis-nest, unclosed-tag, stray-close, and
  unterminated-attribute family, `--wrap-bare-xhtml` for a page that is only a fragment, the EPUB 2 downgrades that preserve caption paragraphs and remove
  unsupported EPUB 3 attributes, and `--strip-presentational-attrs`. Two
  EPUB 2 repairs wrap inline blockquote content and move empty Calibre
  anchors from tables into the preceding row's final cell. Two more wrap text placed
  directly in the body and remove empty anchors there, and `--fix-nested-anchors`
  separates a link from a target nested with it. `--convert-legacy-markup` replaces
  HTML 4 leftovers such as `strike` and `<br clear>` with the same look in CSS.
  In EPUB 3, `--dedupe-landmarks` removes repeated landmarks, `--prune-empty-nav`
  drops strictly empty optional navigation sections and empty guides, `--fix-body-role`
  moves a section role from the body into its `epub:type`, and `--fix-nav-aria-name`
  carries a navigation document `nav`'s ARIA name into its `title`, where the
  schema allows it. `--fix-css-syntax` and
  `--fix-legacy-css` close EOF stylesheet blocks, normalize UTF-8 `@charset`, and
  normalize equivalent legacy EPUB 2 CSS. `--fix-svg-casing`, `--fix-lang-dir`,
  `--fix-nested-lists`, and `--fix-legacy-attrs` restore SVG and fixed-layout
  viewport casing, fix language/direction attributes, attach malformed nested
  lists, and clean narrowly invalid legacy attributes. `--fix-unterminated-entities`
  recovers unambiguous named entities missing a semicolon, and
  `--normalize-epub2-nfc` applies Unicode NFC normalization to verified EPUB 2
  prose and metadata surfaces.
- **Structural repairs: references and resources** (18): the prune, declare, and
  encode family, from `--prune-missing-resources` and `--encode-url-spaces` to
  `--prune-missing-css-imports`, `--fix-css-images`, `--fix-missing-scripts`,
  `--fix-uri-refs`, `--rename-case-collisions`,
  `--strip-dead-font-faces` and the `--prune-dead-spine` shell repair.
  Use `--repoint-missing-paths` and `--repoint-moved-fragments` to recover
  links with a unique target before pruning.
- **Structural repairs: package wiring** (34): `--fix-container` (the gateway
  defect), `--fix-media-types`, `--declare-missing-items`, `--fix-cover`,
  `--fix-unique-identifier`, the OPF version, doctype, and guide family, and
  `--fix-opf-scheme` (the EPUB 2 identifier attribute on an EPUB 3 package).
  The OPF-hygiene four finish the group: `--fix-ncx-ref` (wire the spine's
  `toc=` onto the single NCX), `--dedupe-opf-entries`,
  `--strip-empty-identifiers`, and `--fix-spine-mimes`. `--fix-opf-dates` corrects the
  separator in a package date. `--fix-ncx-structure` completes missing NCX version,
  IDs, UID, and stale spine `toc` wiring, and `--recover-uid-from-ncx` restores a
  missing package identifier from a single NCX. `--fix-opf-metadata`,
  `--normalize-media-types`, `--fix-ocf-hygiene`, and `--fix-version-grammar` cover
  empty optional DC elements and UTC/locale lexemes, byte-verified media types,
  reserved manifest rows, empty ZIP directories, leading-slash rootfiles, and
  redundant cross-version OPF attributes.
- **Lossy strips** (4), which stand apart because they delete converter-injected
  content rather than correct XML:

  - **`--strip-pagination`**: remove print page numbers and running headers that a
    PDF or OCR conversion baked into the body text as literal paragraphs (so they
    reflow into the middle of a sentence: "where the hay cart **16** was taking him").
    Roman chapter numbers, page-list anchors, and years are preserved. Every removal
    requires prose flow, and four safety nets guard every edit.
  - **`--strip-broken-tags`**: remove incomplete HTML closing tags (for example
    `/p>`) from prose. Complete escaped tags, code examples, and script data stay
    intact.
  - **`--strip-watermarks`**: remove known producer and distributor watermarks
    (OceanofPDF, ABC Amber LIT Converter) and stray marker files, deleting only
    wrappers whose entire visible text is the stamp. Embedded media, XML
    comments, and CDATA are preserved.
  - **`--strip-stub-docs`**: drop spine documents whose whole body is the same short
    placeholder repeated across the spine (the Bookmate-style export), and cascade the
    drop through the archive, manifest, spine, and table of contents. A book whose
    *every* spine document is the stub is refused: it needs a re-source, never a repair.

[docs/repairs.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/repairs.md) is the full reference for every flag: its rules, its
refusals, and where it runs. It is the same text `bindery repair --help-repairs`
prints, and `bindery repair --help` lists the one-line summaries.

## The safety contract

The selected validator measures both the original and the repaired copy. The
acceptance rule has two modes to account for a fatal parse error masking further
findings. [epubcheck](https://github.com/w3c/epubcheck) is the default.

- If a book **had fatals**, success means **fewer fatals**. The error count may rise as
  previously hidden errors become visible once the file parses. That is the book going
  from "will not open" to "opens with nits", not a regression.
- If a book had **no fatals**, an error increase is a real regression, so a strict
  error decrease is required.

Introducing a new fatal is always rejected. The lossy strips cannot show a gain to
epubcheck (a baked-in page number is valid markup), so they are accepted when the
result is **no worse** instead: no new fatals, no new errors. The same bar applies to
these flags, whose gains fall outside the fatal and error counts:

- Package: `--fix-cover`, `--fix-media-types`, `--normalize-media-types`,
  `--fix-ncx-ref`, `--dedupe-opf-entries`, `--strip-empty-identifiers`,
  `--fix-spine-mimes`, `--fix-ocf-hygiene`.
- References and encoding: `--encode-url-spaces`, `--fix-uri-refs`,
  `--fix-charset-encoding`, `--normalize-epub2-nfc`.
- Markup and styles: `--fix-legacy-css`, `--fix-svg-casing`, `--fix-lang-dir`,
  `--fix-legacy-attrs`.

One structural check rides above the counts. The repairer compares how much of the
book's spine resolves before and after (reading-order entry, to manifest item, to
archive file). A candidate whose spine resolves worse than the original is rejected
whatever the counts say: one that leaves more reading-order entries dangling, or, after
a dead-spine prune, one that resolves less than half the documents the original did.
A repair that throws away broken documents can look like an error reduction, and that
check is what stops it.

If the selected validator fails to run (crash, timeout, unparsable output), the book is
reported as an error and never applied. Only an explicit `--no-validate` skips the
gate. Originals are never modified except by an explicit `--apply`, and even then only
after the gate accepts the result.

## Install

Use Python 3.14 or later for every command. Python 3.12–3.13 support repair and filesystem-only sweeps. Install epubcheck on `PATH` for the default gate. Dependencies: `tqdm` for progress
output, plus the VirInvictus libraries `vir-tui` (TUI rendering) and `cquarry`
(Calibre database access: read-only, except for the opt-in writes named under
[Exit codes](#exit-codes)), which install on Python 3.14+ only. `html5lib` is
an optional extra, needed only for `--reserialize`.

```sh
uv tool install --python 3.14 bindery-cli              # full library stack
uv tool install --python 3.14 "bindery-cli[reserialize]"             # incl. --reserialize
```

epubcheck (W3C's conformance checker) is the default repair oracle. Install it
separately with a Java runtime. Any of these works:

- your package manager, where it ships: `apt install epubcheck` (Debian/Ubuntu),
  `brew install epubcheck` (macOS), `epubcheck` in the AUR (Arch); or
- the release zip from [w3c/epubcheck](https://github.com/w3c/epubcheck/releases).
  The zip ships `epubcheck.jar` and its companion libraries but no launcher
  script, so unzip it somewhere and put a small wrapper on your `PATH` (quote
  the jar path; an install directory with spaces is fine):

  ```sh
  # ~/.local/bin/epubcheck  (chmod +x)
  #!/bin/sh
  exec java -jar "/path/to/epubcheck-5.4.0/epubcheck.jar" "$@"
  ```

Verify with `epubcheck --version`. A repair that selects epubcheck and cannot
find it exits 1 with "epubcheck not found".

The batch commands (`fast-sweep`, `observe`) need the JAR itself, not just the
wrapper: they take the jar from `EPUBCHECK_JAR` when it is set, or read the
jar path out of the launcher. If your wrapper builds the path at runtime, or
discovery cannot parse it, set `EPUBCHECK_JAR` to the `epubcheck.jar` path
(or pass `--jar` to `fast-sweep`). Ordinary repair never needs this; it
falls back to the wrapper.

`bindery doctor` runs all of these checks for you. It reports the Python stack tier,
the epubcheck version, Java, optional epubveri and html5lib, and whether a Calibre
library is discoverable from the current directory. It looks for epubveri using
`EPUBVERI_BIN` or `PATH` and reports its version when available. It also shows
the configured repair oracle. When the epubcheck executable is found on
PATH, doctor also checks that the batch verbs can discover the JAR behind
it and names `EPUBCHECK_JAR` when they cannot. An explicitly configured JAR
is checked even without the launcher. The command always exits 0. Add
`--json` to receive the same discovery as structured diagnostics on stdout.

On Python 3.12–3.13 you can use `repair`, `observe`, `fast-sweep`, `doctor`,
`config`, `library` scans of a directory (including `library DIR --sweep`),
`audit quality`, and every command under
[Reviewing and restructuring one book](#reviewing-and-restructuring-one-book).
Every other `audit` mode, `run phase1`, `run phase3`, and the `library` options
`--id`, `--apply --install-to-calibre`, `--recover`, and `--acknowledge-held`
require the full stack.

For the audit console, put `--theme PRESET` before the subcommand
(for example, `bindery --theme hacker audit all ~/MyLibrary`). Set
`VIR_TUI_THEME` to choose a preset by default. A non-empty `NO_COLOR` disables
color. The stack-free install accepts the `default` preset.

## Choosing a repair oracle

Install epubveri 0.55.0 or newer and put it on `PATH`, or set `EPUBVERI_BIN` to its executable.
[epubveri releases](https://github.com/veripublica/epubveri/releases)

```sh
bindery config --oracle epubveri           # save epubveri as the default
bindery config                            # show the default and config path
bindery repair book.epub --oracle epubcheck  # use epubcheck for this command
bindery config --oracle epubcheck          # restore the default
```

The setting is `oracle` under `[repair]` in `~/.config/bindery/config.ini`,
or in `$XDG_CONFIG_HOME/bindery/config.ini` when `XDG_CONFIG_HOME` is an
absolute path. `--oracle` also works on `library`, `observe`, `run phase1`, and `run phase3`.
The gate uses the selected engine for every measurement and stops if it is
unavailable. When using epubveri, select library candidates with `--sweep`.
Existing `--audit` CSV files contain epubcheck counts and require `--oracle epubcheck`.

## Repairing a book

Repair one book to a new file. The gate runs, and an accepted repair is written to
the output path; a result the gate measures as no gain is reported and nothing is
written. Without an output path the
command is a probe: the gate still
runs, the report says what would change, and nothing is written.

```sh
bindery repair broken.epub                              # probe: nothing written
bindery repair broken.epub --all --json report.json     # probe with a machine-readable record
bindery repair broken.epub --all --bisect-on-reject     # try a smaller repair if the gate rejects
bindery repair broken.epub fixed.epub --all --iterative # keep every repair that passes by itself
bindery repair broken.epub fixed.epub                   # write the repaired file
bindery repair scanned.epub --strip-pagination          # also remove baked-in page numbers
bindery repair stubs.epub --strip-stub-docs             # drop repeated placeholder chapters
bindery repair broken.epub fixed.epub --force           # overwrite an existing output
```

`repair --json FILE` writes one record in the same per-book vocabulary `library --json`
uses: `status`, `applied`, the before and after counts, the fix `summary`, and a
structured breakdown of every fix that fired. It is written on every outcome,
including nothing-to-do and rejected. On a probe, `output` is null and `applied` is
false. A report pointed at the input or the output path is refused instead of
overwriting a book, and a forced replacement is staged beside the output and
renamed into place, so a failed write never truncates the file it was replacing.

`--bisect-on-reject` is available for single-book repairs with validation.
If a candidate is rejected after at least two opt-in fixes fired, Bindery
tries up to six alternatives, each omitting one of those flags. It keeps the
first alternative the same gate accepts. The report identifies the omitted
flag in `reverted_flags`. Repairs that pass on the first attempt use the
usual two validator calls.

`--iterative` is a slower way to rescue a stubborn book, for `repair` and `library`.
It starts only when the combined repair is rejected, still has fatals, or gains nothing
while errors remain. Bindery then tries each flag you enabled by itself, starting from the
best version so far, and keeps every one that passes the gate. A flag that failed is tried
again after another one has changed the book. It stops when nothing more helps, after 24
validations, or after 15 minutes. The `--json` record lists each attempt under
`iterative`. It never turns on a flag you did not choose, and it cannot be combined with
`--bisect-on-reject` or `--no-validate`.

`--evidence` adds the validator's first fatal or error finding to the `--json`
record when a repair is rejected, so you can see what the candidate broke. The
`evidence` field holds the code, the severity, and the file inside the book, with either
validator. It is null when the validator reported only counts. The flag needs
validation, so it cannot be combined with `--no-validate`.

Use `--diff` to preview added, deleted, renamed, and edited text entries.
Binary additions, deletions, and renames appear by name. The preview works
with or without an explicit output path.

## Sweeping a library

Scan a Calibre library and see what would be fixed, writing nothing:

```sh
bindery library ~/MyLibrary --only fatals --sweep
```

Apply accepted repairs in place, atomically, with backups:

```sh
bindery library ~/MyLibrary --only fatals --sweep --apply --backup ~/bindery-backups
```

Repair a few books by Calibre id, including the lossy strips, and register the result
with Calibre (close Calibre first):

```sh
bindery library ~/MyLibrary --id 5071,5072 --sweep --only all --apply --all --install-to-calibre
```

- `--only {fatals,ncx,all}` restricts the candidate set. `fatals` needs `--sweep` or
  `--audit`; `ncx` targets the NCX-001 mismatch.
- `--id IDS` limits the sweep to a comma-separated list of Calibre book ids from that
  library. Omit `--id` for the whole-library sweep; an explicitly empty value is an
  error, never a silent fallback to the whole library.
- `--sweep` selects candidates with a live check by the selected validator and reuses each result as
  that book's "before" measurement, so no book is checked twice. `--audit CSV` takes
  the `fatals,errors,warnings,path` file a previous sweep produced instead to choose
  the books; each chosen book is checked again before it is judged (the file is read as
  UTF-8; an undecodable or unreadable census is a clean usage error). A CSV that
  matches nothing triggers a loud warning instead of silently selecting zero books.
- `--limit N` processes at most N candidates. `--workers N` runs that many validator
  checks at once during the sweep; the repair step itself is always serial, because
  that is where files are replaced.
- `--all` turns on every opt-in flag, including the four lossy strips.
- `--apply` is required to write; the default is a dry run. Only the `.epub` is
  replaced, atomically (a temp file in the same directory, then a rename), with the
  file's mode preserved. `metadata.opf`, `cover.jpg`, and `metadata.db` are left for
  Calibre to reconcile.
- `--backup DIR` mirrors originals there before replacing, one directory per source
  book (`DIR/<book folder>--<digest>/file.epub`, so two same-named books never share
  backups); `--backup-inplace` writes `file.epub.bak` beside each file instead. The
  first backup of a book is never overwritten. `--backup-keep N` (minimum 2) bounds
  the rotation to N backup files per book, so repeated applies cannot pile up backup
  files. The first `.bak` is never deleted.
- A book that changes while the sweep is running is never overwritten or backed up. The
  sweep reports an error for it and gives the location of the repaired copy, and the next
  run starts from the new file.
- `--install-to-calibre` registers the repaired EPUB as the book's format in
  `metadata.db` instead of only replacing the file, so Calibre's stored size stays
  truthful. A verified catalogue file and its format row change together. If the
  transaction fails, the sweep reports an error and gives the location of the
  repaired copy. A loose EPUB or case-variant stray is saved in place without
  updating the catalogue. Close Calibre before using this option.
- `--json FILE` writes a machine-readable report of the whole run, and
  `--manual-list FILE` writes the paths of every book that was not auto-repaired, one
  per line, ready for manual follow-up.
- A per-book progress line goes to stderr (stdout stays a clean report); `--quiet`
  suppresses it. A corrupt or unreadable book is reported and skipped, never aborting
  the sweep.
- If a catalog write to this library was interrupted (a crash or power cut
  mid-write leaves a journal beside `metadata.db`), the affected installs refuse
  with a diagnosis instead of writing over the pending state. `--recover` lists every interrupted write with its
  verdict (dry run); `--recover --apply` finishes the ones that safely replay (close
  Calibre first). A journal held for a human decision is never replayed
  automatically: read it, then `--acknowledge-held TX --apply` releases that one
  record.
- `--receipts LEDGER.jsonl` (with `--install-to-calibre`) appends one
  preservation receipt per committed install to the ledger: which bytes were there
  before, which bytes were installed, and which book and library they belong to.
  The ledger is plain JSON lines and appends only; a ledger problem warns, it never
  fails the install it describes. A ledger path that names a book, `metadata.db`, or
  another report is refused before the sweep starts.

## Auditing

`bindery audit` inspects EPUB body text for flaws epubcheck cannot catch, without
touching anything. Its reports tell you which books to repair and which to re-source.

```sh
# Detect non-English content (e.g., Cyrillic or CJK in an English library)
cd ~/MyLibrary && bindery audit content

# Find books with hardcoded print page numbers interrupting the text
bindery audit pagenumbers ~/MyLibrary

# Find books that are empty or severely truncated
bindery audit emptytext ~/MyLibrary

# Find books with severe OCR damage (garbage characters, excessive hyphenation)
bindery audit ocr ~/MyLibrary

# Flag books where a single content document is too large for readers to render
bindery audit monolithic ~/MyLibrary

# Spot-check completeness: prose coverage, first/middle/last excerpts, trailing ToC
bindery audit completeness ~/MyLibrary

# Cover-art wiring and ToC drift between the NCX and the EPUB 3 nav (advisory)
bindery audit cover ~/MyLibrary
bindery audit tocdrift ~/MyLibrary

# Fan-bundle contamination: foreign-title template stamps, ad pages, review paste
bindery audit contamination ~/MyLibrary

# Detect shell books: a manifest that names mostly files the archive never carried
bindery audit shell ~/MyLibrary

# Detect page-scan and fixed-layout books: a spine of full-page images
bindery audit imagescan ~/MyLibrary

# Check alternative text, document language, and link targets (advisory)
bindery audit a11y ~/MyLibrary

# Census logical chapters and find chapter headings the ToC never lists (advisory)
bindery audit chapters ~/MyLibrary

# Run every audit and report to the console
bindery audit all ~/MyLibrary

# Grade one book, or every book in a folder, from A to F
bindery audit quality book.epub
```

A directory of loose `.epub` files works too (`bindery audit pagenumbers
/path/to/loose/epubs`), and one or more library books can be audited by Calibre id
(`cd <library> && bindery audit all --id 1234,1235`). `--json FILE` writes the
verdicts machine-readably.

Tagging is the audit's only write path, and it is opt-in. `--tag "Audit Flagged"` tags
every flagged book, and the write is refused with exit 1 while Calibre is running:
close Calibre and re-run. Tagging is catalog-backed: it scopes through the whole-library
or `--id` modes, and a directory of loose files combined with `--tag` is refused
(directory mode never tags).

`audit quality` is separate from `audit all`. It combines the other checks into one
grade, never flags a book, and cannot be used with `--tag`.

The analyzer detail (thresholds, the `--json` shape, spine and archive integrity
verdicts, the tagging contract, the grading rules) is in [docs/audits.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/audits.md).

## Reviewing and restructuring one book

These commands look closely at a single EPUB. None of them changes the source file
or your library.

```sh
bindery inspect book.epub                             # structure, contents, references
bindery search "the hay cart" book.epub               # find a passage and where it is
bindery render original.epub edited.epub              # compare how the pages look, in Chrome
bindery listings book.epub                            # code samples and sample files
bindery verify original.epub edited.epub --strict     # exit 1 if the edit lost content
bindery deltas before.json after.json                 # compare two epubcheck reports
bindery capabilities book.epub                        # what is safe to do to this book
```

A book with many chapters in one file can be split. You draft a plan, approve each
cut by hand, and Bindery writes a new EPUB with its links and contents updated:

```sh
bindery plan draft book.epub --doc OPS/a.xhtml --json plan.json
# edit plan.json: approve each boundary and name yourself as approver
bindery plan check plan.json book.epub
bindery split book.epub --plan plan.json --output split.epub
bindery verify book.epub split.epub --strict
```

A book can also hold chapters that its reading order leaves out, or lists in the wrong
place. A structure plan puts them back where you say, and can rebuild the table of
contents to match:

```sh
bindery plan structure book.epub --json plan.json     # also lists what is missing
# edit plan.json: change documents or contents entries, and approve each change
bindery plan check plan.json book.epub
bindery restructure book.epub --plan plan.json --output new.epub
bindery verify book.epub new.epub --strict --locations map.json
```

For a long document without usable headings, `bindery plan draft --blocks` lists every
place it can be cut, and you choose. A plan can also say to leave the document whole.

If the file itself is damaged, for example after a download that stopped early, start
with `bindery recover`. It writes a new EPUB of the files that are provably intact, and
lists what is missing. It never fills a gap:

```sh
bindery recover damaged.epub --output recovered.epub
```

To decide in the terminal, use `bindery review`. It shows the repairs that fit what the
validator found, each with an explanation and a diff, and applies only what you accept, to
a copy. Replacing the book is a second command that keeps a backup:

```sh
bindery review book.epub --work review/ --reviewer "Your Name"
bindery review book.epub --work review/ --install --backup backups/
```

`bindery repair-plan` records which repairs a person approved for one exact file, and
`bindery repair --plan` refuses to run anything else. Add `--from-validator REPORT` to
draft the plan from an EPUBCheck or epubveri JSON report.

What each command reports, and when it refuses, is in
[docs/workbench.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/workbench.md).

## Observing a library

`bindery observe` uses the saved validator for the whole-library census and the
optional repair preview. Use `--oracle` to override it for one run. The `.observe`
file records the validator, its version, severity totals, and finding IDs for each
book, including clean books.

```sh
bindery observe ~/MyLibrary --oracle epubcheck -o ~/observe/check.observe
bindery observe ~/MyLibrary --oracle epubveri -o ~/observe/veri.observe --against ~/observe/check.observe
```

- Strictly read-only: the only file written is the `.observe` file, and the writer
  refuses to put it inside the scanned folder. The default output is
  `observe-<timestamp>.observe` in the current directory.
- `--limit N` samples the first N EPUBs in path order for the census and preview.
- The repair preview (on by default; `--no-preview` skips it) measures what a dry-run
  `library` sweep with the default flags would do to each candidate. It never writes.
- `--against FILE` reports a trend for runs from the same validator. For different
  validators it lists each engine's totals and the finding IDs unique to either
  engine on each matched book. Books are matched by path relative to the scanned
  folder. An unsupported artifact schema is a usage error.
- EPUBCheck counts aggregated JSON messages and separately tallies their locations.
  epubveri counts individual findings. The artifact records these scales so you can
  interpret the totals side by side.
- `--workers N` controls concurrent checks in the epubveri census and the repair
  preview. The EPUBCheck census uses its own warm JVM; an epubveri census works
  without Java. A failed census refuses to write a partial artifact. `.caltrash` is
  skipped.

## Run slices

`bindery run` composes the EPUB steps of an acquisition pipeline. The two verbs add no
repair classes of their own: they run the shipped audit and library commands in the
documented order, and both speak `--json` for a calling program.

**`run phase1 DIR`** vets a directory of loose files before import. It runs every
audit analyzer plus the archive and spine checks in one pass per book, then the gated
repair sweep over the same directory. The verb is read-only until `--apply-lossy` is
passed. Keep `--backup DIR` outside the vetted directory to mirror originals
before replacement. A preview records `apply_lossy` when an accepted repair
uses a lossy strip or removes dead `@font-face` declarations. A preview records
`apply` for other accepted repairs. These decisions are in `decisions_needed`
in the JSON report. The command always completes without prompting, and
`--non-interactive` makes that contract explicit for callers.

An accepted repair can leave validation errors. For example, a cover fix
can pass the gate while navigation errors remain. Phase 1 marks the book
as a problem and lists the remaining error count with the preview. When
available, it also shows an EPUBCheck code and location. After applying
the repair, check `manual_repair` for books that still need attention.

The `before` and `after` counts in the JSON report are EPUBCheck's aggregated
unique-message counts, and each carries per-site totals beside it in the
matching `*_occurrences` fields: a record reading `2e` against a direct
`epubcheck` run reading `3e` reconciles through the occurrences (the same
defect at three sites is one aggregated message). The report's `counting`
block states both scales.

```sh
bindery run phase1 ~/Downloads --json phase1-report.json               # read-only
bindery run phase1 ~/Downloads --apply-lossy --backup /tmp/phase1-backups
```

**`run phase3 --ids IDS`** (from the library directory) is the scoped repair after
import: exactly `library <that library> --id IDS --sweep --only all --apply --all
--install-to-calibre`, plus a before-and-after validation summary. It refuses an
unscoped library-wide sweep with exit 2 (a full-library sweep is a dedicated hours-long
task, never a verb call), and books left partial or unreadable surface as
`decisions_needed` in the JSON. The summary totals carry per-site occurrence
counts beside the aggregated ones when EPUBCheck supplied them for every
swept book.

```sh
cd ~/MyLibrary && bindery run phase3 --ids 5071,5072 --json phase3-report.json
```

## The Calibre plugin (Bindery Repair)

Each release also ships **BinderyRepair-v\<VERSION\>.zip**, attached to the
[GitHub release](https://github.com/VirInvictus/bindery-cli/releases/latest).
Load it through Calibre's Preferences, Plugins, "Load plugin from file".

The plugin runs the default repair pass on import. It supports Linux on
Calibre 7.0 and later. See the plugin reference for configuration and optional
epubcheck validation. [Plugin reference](https://github.com/VirInvictus/bindery-cli/blob/main/docs/plugin.md)

## Which flag for which epubcheck error

Run a probe (`bindery repair book.epub`) or a dry-run sweep to see a book's codes,
then start with the flag that addresses them. When in doubt, `--all` turns on every
opt-in flag: the gate rejects any candidate that does not improve the book, so nothing
is applied unless the gate accepts it.

| epubcheck says | Start with |
|---|---|
| OPF-002: the package document cannot be found (`container.xml` missing or naming the wrong file) | `--fix-container` |
| RSC-016: XML parse error in the OPF ("prefix is not bound") | `--fix-unbound-prefix` |
| RSC-016: parse error in a content document | `--fix-double-colon-tags`, `--fix-comment-double-hyphen`, `--fix-unterminated-attr`, `--fix-stray-close`, `--fix-unclosed-inline`, `--wrap-bare-xhtml` |
| RSC-005: invalid or duplicate id | `--fix-ids`, `--fix-id-colons`, `--fix-duplicate-ids` |
| RSC-005: element or attribute not allowed | `--add-img-alt`, `--unwrap-block-in-inline`, `--strip-invalid-value`, `--unwrap-illegal-tags` |
| RSC-005: inline content in an EPUB 2 blockquote | `--wrap-blockquote-inline` |
| RSC-005: text, inline content, or an empty anchor directly in an EPUB 2 body | `--wrap-body-inline`, `--strip-empty-body-anchors` |
| RSC-005: an `a` element inside another | `--fix-nested-anchors` |
| RSC-005: empty Calibre anchor between EPUB 2 table rows | `--relocate-table-filepos` |
| RSC-005: HTML 4 markup in an EPUB 2 book (`strike`, `clear`, `name`, `hidden`, stray `type`) | `--convert-legacy-markup` |
| RSC-005: malformed nested `ol`/`ul`, invalid `lang`/`dir`, or narrowly invalid legacy attributes | `--fix-nested-lists`, `--fix-lang-dir`, `--fix-legacy-attrs` |
| HTM-046 / RSC-005: mis-cased SVG names or fixed-layout viewport meta casing | `--fix-svg-casing` |
| RSC-005: "Another landmark was found" (EPUB 3) | `--dedupe-landmarks` |
| RSC-005: empty optional EPUB 3 `nav` or empty OPF `guide` | `--prune-empty-nav` |
| RSC-005: invalid `role` on an EPUB 3 `body` | `--fix-body-role` |
| RSC-005: `aria-label` or `aria-labelledby` on a `nav` in the navigation document | `--fix-nav-aria-name` |
| RSC-005: EPUB 3 markup in an EPUB 2 book | `--strip-epub3-attrs`, `--downgrade-epub3-tags` |
| RSC-007: referenced resource not found | `--repoint-missing-paths`, `--prune-missing-resources`, `--prune-dangling-ncx-targets`, `--strip-dead-font-faces`, `--fix-css-images`, `--fix-missing-scripts` |
| RSC-008: resource not declared in the manifest | `--declare-missing-items` |
| RSC-001: file not found (a `#` or `?` inside the file name) | `--encode-ref-delims` |
| RSC-020 / PKG-010: invalid URL (spaces, brackets, braces) | `--encode-url-spaces`, `--encode-ref-brackets`, `--fix-uri-refs` |
| RSC-020 / RSC-012: broken fragment link | `--repoint-moved-fragments`, `--strip-broken-anchors` |
| OPF-053 / OPF-054: a space between a date and its time | `--fix-opf-dates` |
| OPF-092: underscore locale separator in `dc:language` | `--fix-opf-metadata` |
| OPF-001: unparsable EPUB version | `--fix-package-version`, `--fix-version-grammar` |
| OPF-049: extra spine reference without a possible target | `--prune-orphaned-spine` |
| RSC-011: linked XHTML missing from the spine | `--recover-auxiliary-spine` |
| OPF-060: case-colliding archive paths | `--rename-case-collisions` |
| OPF-029: wrong media type | `--fix-media-types`, `--normalize-media-types` |
| PKG-014 / RSC-026: empty ZIP directories or leading-slash container rootfile | `--fix-ocf-hygiene` |
| RSC-032: JPEG, PNG, or GIF stored as an unknown binary | `--fix-media-types` |
| OPF-030: unique identifier not found | `--fix-unique-identifier`, `--rewire-package-uid`, `--recover-uid-from-ncx` |
| OPF-050: spine `toc` references a non-NCX item | `--fix-ncx-structure` |
| OPF-014: property should be declared (EPUB 3) | `--fix-item-properties` |
| OPF-015: stale scripting declaration (EPUB 3) | `--prune-stale-scripted` |
| RSC-016: unbound XLink prefix in standalone SVG | `--fix-svg-xlink` |
| OPF-032: guide reference is not a content document | `--prune-invalid-guide-refs` |
| OPF-031 with RSC-007: guide reference to a file the book does not have | `--prune-invalid-guide-refs` |
| HTM-004: irregular DOCTYPE | `--fix-doctype` |
| CSS-008: premature end of file in a stylesheet | `--fix-cdata-terminator`, `--fix-css-syntax` |
| CSS-004: non-UTF-8 CSS stylesheet | `--fix-charset-encoding` |
| RSC-016: missing semicolon on a named entity | `--fix-unterminated-entities` |
| NCX-001: `dtb:uid` mismatch | none: the default pass syncs it |

Three shapes are not repair errors. A **shell book** (half or more of the manifest names
files the archive never carried) has lost its content; `bindery audit shell` names it
and it needs a re-source. If those files are present but their references carry a raw
`#` or `?`, the fix is `--encode-ref-delims`, not a re-source. An `aria-label` or
`aria-labelledby` on a `nav` in EPUB 3 navigation is valid HTML that epubcheck 5.4.0
rejects, and only `aria-expanded` is allowed there; `--fix-nav-aria-name` moves the
name into the `nav`'s `title`, which the schema does allow, and leaves every nav whose
name it cannot resolve or would otherwise change. The [code index](https://github.com/VirInvictus/bindery-cli/blob/main/docs/repairs.md#repairs-by-epubcheck-code)
lists every repair for a code. Each flag's rules and
refusals are in [docs/repairs.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/repairs.md).

## Exit codes

| Command | 0 | 1 | 2 | 3 |
|---|---|---|---|---|
| `repair` | clean, probed, or written (a partial repair writes its output too) | trouble: gate-rejected, validator failure, unreadable input, or a usage problem | never | |
| `library` | clean | usage problem | any book rejected, errored, unreadable, or partial; a no-change or equal book whose sweep measurement found errors or fatals (a flagged finding with no applied or measurably improving repair is reported, not passed as clean) | |
| `library --recover`, `--acknowledge-held` | no interrupted write remains | no `metadata.db`, or Calibre is running | interrupted writes remain, or the record was refused | |
| `audit` | clean | findings | usage or environment error | findings, and the `--json` or `--tag` write failed |
| `audit quality` | graded, whatever the grade | a book could not be opened, or the report could not be written | usage error | |
| `inspect` | reported, damaged books included | the file could not be read | usage error | |
| `search` | searched, with or without a match | the file could not be read, or the report could not be written | usage error | |
| `listings` | listed, or the chosen listing was printed | the file could not be read, or the report could not be written | usage error, or no listing has that id | |
| `verify` | compared | content lost under `--strict`, or a file could not be compared | usage error | |
| `render` | compared | a difference under `--strict`, or a file could not be read or written | usage error | nothing was compared: no browser was found, or it failed |
| `plan` | drafted, or the plan is valid | the plan is not valid, the book could not be read, or the plan could not be written | usage error | |
| `recover` | not damaged, or nothing is missing | nothing usable is left, refused, or a file could not be read or written | usage error | part of the book is missing |
| `review` | finished, stopped, or cancelled | the edited copy did not pass its checks, or a step failed | usage error, or no terminal | |
| `split` | new EPUB written | refused, or a file could not be read | usage error | |
| `restructure` | new EPUB written | refused, or a file could not be read | usage error | |
| `deltas` | written | the report could not be written | usage error, or a record that is not EPUBCheck JSON | |
| `repair-plan` | written | the book could not be read, or the plan could not be written | usage error, an unknown repair name, or an unusable validator report | |
| `capabilities` | reported | the book could not be read | usage error | |
| `observe` | artifact written | usage problem | the census failed mid-run | |
| `run phase1` | clean | usage problem | any book flagged, rejected, partial, errored, or unreadable, an accepted repair with remaining errors, or a no-change or equal book with measured errors or fatals | |
| `run phase3` | clean | usage problem | as `library`, or the sweep was unscoped | |
| `fast-sweep` | swept | invocation or output problem | never | |
| `doctor` | always | | | |
| `config` | setting shown or saved | config file error | | |

Misused command-line syntax exits 2 everywhere, before anything is validated. These
commands write to Calibre's database and are refused with exit 1 while Calibre is
running: `audit --tag`, `library --apply --install-to-calibre` (and `run phase3`, which
uses it), `library --recover --apply`, and `library --acknowledge-held TX --apply`. A book that is
still broken after its best repair (a **partial** result) counts as trouble in every
library and run verb: a book that still needs a human is reported, not passed.
`bindery --help-json` carries this table machine-readably.

## Troubleshooting

**"epubcheck not found" (exit 1).** Install epubcheck and make sure it is on `PATH`
([Install](#install)). `bindery doctor` shows what is missing. `--no-validate` skips
the gate for a single-file repair; the result is then unverified.

**"epubveri is selected but unavailable" (exit 1).** Put epubveri on `PATH`,
set `EPUBVERI_BIN` to its executable, or run with `--oracle epubcheck`.
`bindery doctor` reports the configured validator and installed binaries.

**Exit 1 with a message that Calibre is running.** `audit --tag`,
`--install-to-calibre`, and `--recover --apply` write through `metadata.db`. Close
Calibre and re-run.

**A book comes back `partial`.** The repair improved it, but the validator still reports a
fatal, so nothing was applied to your library. The book is on the `--manual-list`; it
needs a person, or a re-source.

**A book comes back `reject`.** The gate refused the candidate: it did not improve the
book, or it damaged the spine. The summary names the reason, for example
`(spine collapse)` or `(spine halved)`. Add `--iterative` to keep the repairs that pass by
themselves, or try the single flag for its error class
([above](#which-flag-for-which-epubcheck-error)) instead of `--all`.

**A book is refused because of what it unpacks to.** Bindery reads at most 1 GiB of
unpacked data per book, 128 MiB for one image, font, audio or video file, and 32 MiB for
any other file. Real books stay far below that, so a refusal usually means a damaged or
hostile file. Get a fresh copy.

**A book comes back `reject` with `protected:`.** It is digitally signed, or its
`encryption.xml` covers something other than embedded fonts. Any rewrite could break the
signature or the protected files, so bindery leaves the book alone and no flag overrides
that. Books that only obfuscate their fonts are repaired normally.

**`(epubcheck timeout)` or `(epubveri timeout)`.** The validator did not finish inside the book's budget. Large
and entry-heavy books get a larger budget automatically (up to 30 minutes). Run the
book on its own, without `--workers`, and try again.

**A command reports that it needs `vir_tui` or `cquarry` (exit 2).** Install
Bindery on Python 3.14 or later for that command. The installation section
lists the commands available on Python 3.12–3.13.

**`--reserialize` reports html5lib missing.** Install the extra:
`uv tool install --python 3.14 "bindery-cli[reserialize]"`.

## Fast sweeps

`bindery fast-sweep` runs a multi-core JVM epubcheck census: one warm JVM over every
EPUB under a root, paying JVM startup once instead of once per book (from a subprocess
loop epubcheck costs about three seconds a book, roughly six hours for a 7,000-book
library; this verb turns that census into minutes). Paths ride the same walker the
library commands use, so `.caltrash` is never swept.

- `--mode=audit` (the default) emits the `fatals,errors,warnings,path` CSV that
  `bindery library --audit` reads, with aggregated epubcheck counts for the epubcheck gate. Paths with
  commas or quotes in them are csv-quoted, so every book stays one row. A book the JVM cannot read produces
  no row, stays a candidate, and the warning names the count.
- `--mode=extract` emits per-book error codes; `--summary` prints the per-code report.
- `--epubveri` compares the census with a user-installed epubveri 0.55.0 or newer. Set `EPUBVERI_BIN`
  to select the executable, or put `epubveri` on `PATH`. With `--mode extract --summary`,
  the report lists where the validators disagree and counts the extra IDs by book
  and occurrence. `--oracle-out PATH` saves the epubveri results, including exit codes.
  If epubveri is missing, the sweep warns and continues with the epubcheck census.

The epubcheck jar is located from the `epubcheck` launcher or from `EPUBCHECK_JAR`
(`--jar` overrides). `java` must be on `PATH`; there is no javac step.

```sh
bindery fast-sweep ~/MyLibrary --mode audit --out census.csv
bindery library ~/MyLibrary --audit census.csv --only fatals
bindery fast-sweep ~/epubs --mode extract --summary
bindery fast-sweep --from-file epub-paths.txt --mode extract --summary --epubveri --oracle-out epubveri.txt
```

Use `--from-file PATH` for a UTF-8 list with one EPUB path per line. It replaces the
directory argument, so pass one or the other.
Use `--from-file -` to read the list from standard input.
Both output flags refuse destinations that point to the scanned library's
`metadata.db`.

## Development

```sh
./run_tests.sh        # ruff (CI's pin) + the unittest suite
```

The suite builds its own synthetic EPUBs and needs no Calibre library. The contract is
[spec.md](https://github.com/VirInvictus/bindery-cli/blob/main/spec.md); programmer-facing rules and the module map are in
[AGENTS.md](https://github.com/VirInvictus/bindery-cli/blob/main/AGENTS.md), and recorded decisions in
[docs/programmer-contracts.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/programmer-contracts.md); [roadmap.md](https://github.com/VirInvictus/bindery-cli/blob/main/roadmap.md) holds the plan. Setup and the
ground rules for changes are in [CONTRIBUTING.md](https://github.com/VirInvictus/bindery-cli/blob/main/CONTRIBUTING.md).

Reference pages: [docs/repairs.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/repairs.md) for every opt-in flag,
[docs/audits.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/audits.md) for the audit analyzers,
[docs/workbench.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/workbench.md) for reviewing and splitting one book, and
[docs/plugin.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/plugin.md) for the Calibre plugin.

## Related projects

Barış von Kayadelen and the veripublica contributors build tools for checking and
repairing EPUBs. Barış also helped check the message IDs behind Bindery's validator
comparison. [Veripublica](https://github.com/veripublica)

- A fast EPUB validator written in Rust, with a browser edition that checks files
  locally. [epubveri](https://github.com/veripublica/epubveri) · [Browser edition](https://veripublica.github.io/epubveri/)
- EPUB repairs driven by epubveri findings, with confirmation for each change.
  [epubsana](https://github.com/veripublica/epubsana)
- epubveri validation from calibre and Sigil. [epubveri plugins](https://github.com/veripublica/epubveri-plugins)
- Small EPUB fixtures that each test a specific behavior. [epub-test-books](https://github.com/veripublica/epub-test-books)

## License

MIT. See [LICENSE](https://github.com/VirInvictus/bindery-cli/blob/main/LICENSE).

## Support

If bindery-cli is useful to you and you'd like to chip in:

- liberapay: [liberapay.com/bdkl](https://liberapay.com/bdkl/)
- bitcoin
  ```
  bc1qkge6zr45tzqfwfmvma2ylumt6mg7wlwmhr05yv
  ```
