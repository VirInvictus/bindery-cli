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

## Docs layout (decided 2026-11-24)

- **README.md** is all user-facing documentation: the manual a Calibre user reads. It
  is the only home for behavior prose aimed at users. No version numbers, issue
  numbers, or internal history in it.
- **docs/repairs.md** is generated from `_REPAIR_FLAG_TABLE` in `src/bindery/_repair_options.py`
  by `scripts/render_repairs_doc.py`, and pinned to the live table by
  `tests/test_repairs_doc.py`. It is the same text `--help-repairs` prints. Never
  edit it by hand. Edit the table, then re-run the script, in any change that touches
  a flag's short or long text.
- **docs/audits.md** and **docs/plugin.md** are hand-written reference detail.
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
  constraints only. Version narratives do not belong here either.
- **CONTRIBUTING.md** is the short contributor guide: setup, where the rules
  live, how to report a bug. It states no rule that spec.md and this file do
  not carry, so when a rule changes, those two change first.

When the code and a documented rule disagree, the documentation states what the code
does and the gap gets an issue. Never leave a rule in the docs that the code does not
implement.

## Hard constraints

- **Minimal dependencies.** Runtime deps are exactly `tqdm` (progress), `vir-tui`
  (shared TUI rendering, `>=2.6.0`) and `cquarry` (read-only Calibre `metadata.db`
  access, `>=1.31.0`). The last two carry `; python_version >= '3.14'` markers because
  every release they publish requires 3.14. The package floor is 3.12: a 3.12/3.13
  install runs the stack-free repair core, and the audit, library, and run surfaces
  degrade through `cli.py`'s dispatch guard instead of failing resolution. `html5lib`
  is the one approved heavy-parsing exception, imported lazily and used only by
  `--reserialize`. Tests use `unittest`. epubcheck is an external CLI expected on
  `PATH`. `--install-to-calibre` needs no external binary; it goes through cquarry's
  write module. Before adding any further Python package, stop and ask.
- **CLI surface contract.** bindery is the reference implementation of the workspace
  CLI machine-surface contract (`~/.gitrepos/CLAUDE.md`, Throughlines). Machine help
  carries exit contracts and gate annotations (`--help-json`). Errors are one clean
  line on stderr, never a traceback. Missing-input paths are usage-class errors on
  stderr. User-facing surfaces are additive-only after 1.0 (spec-stated).
- **Semantics-preserving by default; everything else behind a flag.** The always-on
  core is exactly five well-formedness fixes (prolog junk, duplicate `xmlns`, bare
  `&`, named entities, void self-closing), the NCX pipeline, and the mimetype fix.
  Every core fix must render identically to the author's intent: never add, remove,
  or reorder visible content. Everything else is opt-in (36 structural repairs, four
  lossy strips, five safe opt-ins, plus `--reserialize`; the inventory is `_REPAIR_FLAG_TABLE`
  and spec.md). A new fix never touches content without its own flag. If a candidate
  repair cannot be made deterministically safe, it does not belong here: report it
  for manual repair instead.
- **The gate is the safety contract.** The selected oracle measures both sides
  of the gate. Apply a validated repair only when that gate accepts it. Respect
  the two-mode logic in `validate.gate` (fatal-fixing tolerates
  error unmasking; error-cleanup does not). The lossy strips, `--fix-cover`,
  `--encode-url-spaces`, and `--fix-media-types` are accepted by `validate.no_worse`
  or its promotion, because their gain is invisible to epubcheck, so it only forbids
  a regression. `--encode-ref-delims` rides its own keyed bar. Changing any bar, or
  the veto, means re-running the library dry run.
- **Library writes are sacred.** Replacement stays atomic (a temp file in the same
  directory, then `os.replace`), touches only the `.epub`, preserves mode, and is
  dry-run by default. Never write to the library without `--apply`. Test every
  change on `/tmp` copies first.

## Working invariants

The rules that bite. Each states the rule and the one reason behind it.

### Text matching (transforms.py, epub.py)

- **Every greedy loop in a quote-aware tag matcher is possessive (`*+`).** The
  alternation (`"..." | '...' | [^>]`) overlaps, because `[^>]` matches quotes too,
  so a plain `*` re-partitions exponentially on a failing candidate. This is why `re`
  3.11+ is the floor. Lazy siblings use the disjoint catch-all `[^>"']`, so an
  unterminated quote fails to match rather than pairing across markup. Attribute
  values use the tempered-quote idiom `(["'])((?:(?!\1).)*)\1`.
  `tests/test_matcher_hardening.py` pins the census of every site; a new matcher
  joins it.
- **An attribute matcher must not match inside a longer name.** Use the
  `(?<![\w:.-])attr=` lookbehind or a whitespace anchor. `data-id`, `data-value`,
  `data-class`, `data-fallback`, `data-toc`, `data-content`, `data-name`,
  `data-version`, and `data-type` have each been mistaken for the real attribute.
- **An id rename syncs its IDREF attributes.** `fix_id_colons` renames the
  ARIA and form references (`aria-labelledby`, `aria-describedby`,
  `headers`, label/output `for`) in the same document with the id, token by
  token through the walker; a token with no rename here survives. IDREF is
  same-document by definition, so the rename map is the whole graph (issue
  #70's item 1).
- **Anchor id sets include `xml:id`.** `ids_by_doc` collects through
  `_ANCHOR_ID_RE`, and the id matchers (`_ITEM_ID_RE`, `_XML_ID_RE`) carry the
  `(?<![\w:.-])` lookbehind. In-tag attribute reads go through `walk_attrs`
  (the sequential attribute walker, issue #47): a name spelled inside another
  attribute's quoted value is never an attribute, and a whole-document
  attribute regex never runs over display text. epubcheck resolves
  fragments against `xml:id`, so dropping it from the anchor set would strip links
  the oracle never flagged. A `data-id` is not an id: counting one renamed real ids
  away from their fragments. OPF edge attributes (`fallback`, `media-overlay`,
  `spine toc`, the cover `meta content`) are never namespaced, so their matchers are
  unprefixed-only.
- **CSS comment spans are whole-comment intersections.** `_CSS_COMMENT_SPAN_RE`
  spans are intersected over the whole match. A `}` inside a comment truncates a
  flat-brace match, and a start-keyed drop would leave comment garbage in the
  stylesheet.
- **Rewrite only inside real start tags and processing instructions.** Comments,
  CDATA, and display text are never touched. A book that teaches HTML carries
  `href="..."` in its prose, and a bare attribute regex pairs the phantom quote with
  the next real tag. `transforms._outside_protected_map` is the wrapper and
  `_START_TAG_OR_PI_RE` the matcher.
- **The content dispatch is gated, and one predicate owns it.** `.xml` is
  in `CONTENT_SUFFIXES` for the XHTML-with-an-xml-extension shape, but a
  non-HTML `.xml` sidecar (page-map.xml, the iBooks display options) never
  receives the HTML transforms: the default `self_close_void` rewrote any
  sidecar element whose local name matches an HTML void tag into broken XML
  (issue #55). A `.xml` entry is content only when the manifest declares it
  XHTML/HTML or its own bytes carry an `<html` root in the first 2 KiB
  (unmanifested carriers only; a longer prelude leaves the entry untransformed)
  ; `META-INF/` entries are never content. The strip's collection and the copy
  loop's dispatch read the same `_is_content_doc` closure, so their views
  cannot disagree.
- **CDATA and comments are never rewritten**, except comment bodies under the opt-in
  `--fix-comment-double-hyphen`. `_PROTECTED_RE` protects the Calibre
  `/*<![CDATA[*/ ... /*]]>*/` wrapper as one unit: a bare CDATA span ends inside the
  closing `/*]]>`, which exposes the trailing `*/` to the prolog strip.
- **Decode before you resolve.** `_resolve_href` decodes the five predefined XML
  entities and numeric character references, then splits the fragment. `_norm_fragment`
  decodes a fragment the same way before any anchor-cleaner existence check.
  Attribute text arrives escaped and archive entries are raw.
- **Package matchers accept a namespace prefix.** `<opf:item>`, `<opf:package>`, and
  `<ncx:meta>` are legal spellings, and a bare `<package` or `</manifest>` literal
  reads a prefixed file as absent. `_MANIFEST_CLOSE_RE` handles prefixed and
  whitespace close tags. `package_version()` reads a prefixed package element.
- **OPF and NCX passes run in a fixed order, and later passes read the text as it
  stands.** The manifest prune derives its spine protection from the text it prunes,
  never from a snapshot taken before `fix_manifest_ids` renames ids ahead of it. The
  anchor pass runs last. `_prepare_anchor_documents` indexes IDs from the
  actual `_content_fix_pipeline` output, then the archive copy consumes that
  same text. Prepared text spills to temporary storage beyond 4 MiB. Every
  new pre-anchor content fix joins the pipeline once.
  `fix_ncx_playorder` is contract-gated and re-runs after any NCX structural change
  (the fragment strip, the dangling-target prune, the dead-spine prune). It compares
  values with quotes stripped, because regex groups carry the quote characters.
- **Existence checks consult the layout the text is written in.** With
  `--encode-url-spaces` active, a raw-space href whose file exists in the source is rename material, never prune material: the manifest prune and the dead-spine count read `present_src`, and the rename and encode passes keep the full sets. The delimiter and bracket encodes run AFTER the space-rename rewrite (issue #49): their existence checks read `present` (the renamed layout), so the references they judge must already carry that layout, and their lookups resolve against the output directory. The rename rewrite writes XML attribute text, so the rebuilt path is escaped (`&` -> `&amp;`): a renamed entry whose raw name carries a literal `&` emitted it bare and manufactured an RSC-016 fatal the source never had (issue #74); the CSS url() variant is standalone text and stays raw. The rewrite itself falls back to the whole value when the fragment split misses: a raw `#` can belong to the filename (`Ch #01.xhtml`), and the split read a phantom fragment that left the space encoded around an unrewritten reference. The undeclared-resource census reads `present_src` -- its declared items are written in source spelling and rewritten by the co-firing rename half; membership itself needs no extra decoding, because `_norm_path` already percent-decodes both sides. When
  `--strip-stub-docs` drops documents, the prune's existence set (`anchor_present`)
  excludes them, so `--prune-missing-resources` strips links into dropped stubs
  instead of leaving them dangling.
- **A scope walk aborts rather than guesses.** `strip_ncx_dangling_targets` is
  node-exact over a balanced stack scanner. An unbalanced walk returns its input
  unchanged, and a prune that would empty a container refuses, because an empty
  navMap is itself an RSC-005. `_scan_doctype_span` refuses an unterminated
  declaration.

### Lossy strips

- `--strip-pagination` needs four nets to pass on every edit: character
  conservation; `p`/`a` balance plus the all-tag delta net (`_tag_deltas` compares
  per-element deltas, not absolute counts); prose flow (`_in_prose_flow`,
  `_flat_run`); and the `no_worse` gate. A self-closing start tag never opens a
  block. Only `id` and `xml:id` are navigation anchors; `data-id` is not.
  `collect_internal_numbering` flags any document whose standalone-number values are
  25% or more shared with other documents, and the strip takes no numbers from a
  flagged document, because stanza and section numbering is text-shape-identical to
  page numbers. epub.py passes the per-document verdict through a by-name
  lookup (`doc_index_by_name`): a positional counter desynchronized on every
  `continue` the copy loop takes before the content branch (a dropped stub, a
  replaced container, a non-UTF-8 skip) and shifted the verdicts (issue #46,
  found 2026-11-30: the shift defeated the #38 guard and stripped canto 1's
  stanza numbers).
- `--strip-watermarks` deletes the outermost wrapper whose entire visible text is
  the stamp. An inline stamp link with no wrapper is deleted only under the
  fallback's two conditions: it is the only `<a>` in the match and its body is
  tag-free text of at most 120 normalized characters that carries the stamp's own
  text (issue #40: a short sentence inside a stamp href is display text), or its
  visible text is exactly the watermark. Anything larger is refused, counted in
  `RepairReport.watermark_refusals`, and surfaced by `run phase1` as a
  `manual_watermark_repair` decision.
- `--strip-stub-docs` keys on identical body text across at least three documents
  and 30% of the spine, pooled from the `<body>` span. A page carrying an `<img>` or
  `<image>` is exempt whatever short text it holds. A book whose whole spine is the
  stub is refused: it is empty and needs a re-source. The drop cascades through
  archive entries, manifest, spine, NCX navPoints, nav toc entries, and the OPF
  guide references (`prune_guide_refs_to`, wired on all three prune cascades).

### The gate (validate.py, cli.py `process_book`)

- The spine-resolution veto rides above every verdict path, promotions included.
  Arm one: a candidate whose dangle count rises is `reject` with `(spine collapse)`.
  Arm two: a `dead_spine_items_pruned` candidate resolving less than half the
  documents the source resolved is `reject` with `(spine halved)`. The comparison is
  strict and counts documents that resolve on both sides. `spine_resolution` returns
  None on an unreadable package: the veto needs evidence and never fires on a probe
  failure.
- Masked-axis rule: a gate `noop` on a book that started and stayed fatal is
  reclassified `partial`, because epubcheck's per-file halt hides whatever the fix
  cleared below it. Application behavior is unchanged, and clean books are untouched.
- `refs_delim_encoded` promotes through the missing-file mask bar: net-new fatals
  reject, a still-fatal candidate stays partial, and a fatal-free candidate accepts
  whatever the unmasking did to the error count. Its override reaches exactly the
  gate's own error-rise rejection; a fired no_worse bar's rejection stands over it
  (`no_worse_rejected`, issue #68: the delims bar used to overwrite the strip bars'
  reject). The veto still overrides.
- The no-worse promotion keys on fired counters, not on flags. In a candidate where
  one of those fixes fired, every fix in the candidate is judged by the no-worse bar.
- `oracle_timeout_for` scales the budget on decimal MB and on archive entry count:
  a 300 s base, plus 60 s per started 10 MB above 10 MB, plus 60 s per started 500
  entries above 1,000, capped at 1,800 s. One subprocess retry follows a timeout;
  a daemon roundtrip that timed out counts as the first attempt, so the subprocess
  oracle gets one try (issue #63: daemon + two subprocess attempts cost three
  budgets on one stuck book). Only a double timeout raises `OracleTimeout`, which
  reads `(epubcheck timeout)` and keeps the book a candidate. A daemon timeout
  tears down its JVM but never exhausts the pool: a slow book is not a broken
  toolchain, and the next book gets a fresh warm daemon.

### Archive writing (epub.py)

- Repeated source text passes share a bounded cache keyed by `ZipInfo` identity.
  Raw and decoded values share the 24 MiB budget, and binary payloads bypass it.
  A forgiving decode never supplies the text for a strict rewrite.
- **Every `zout.writestr` gets a private `ZipInfo`** (a `copy.copy` of the source's,
  a fresh one on a rename). `writestr` stamps the info it is handed with the
  destination's offsets. A shared info repoints the open source archive's name
  lookups into the output file mid-loop, and one drifted probe reads whole books as
  unreadable. The media-type `peek` catches `BadZipFile` too.
- `mimetype` is written first and stored, with the constant-epoch timestamp and a
  fresh `ZipInfo`. Repairing a book twice must produce identical bytes.
- The placeholder image repair plans its signature-confirmed rename and MIME edit together.
  Probe the source spelling and feed the combined rename map into the same source and
  destination layouts as space repairs, so an ambiguous or refused rename licenses no
  media-type change.
- A document that is not valid UTF-8 is copied byte-for-byte and counted
  (`non_utf8_docs_skipped`), never decoded with replacement. The same guard covers
  the stylesheet branches that the reference encodes select.

### Audit (audit.py)

- Audit is read-only. The only write path is `--tag`, through
  `cquarry.write.WritableCalibreDB`, and it is lock-class (refused with exit 1 while
  Calibre runs). The scan loop reuses `tag` as its per-book display column, so the
  argument is captured as `audit_tag` at function entry. Do not collapse them.
- `run_directory` and `run_single` dispatch analyzers through `_dir_dispatch`, one
  entry per analyzer in `ALL` (twelve as of the a11y analyzer, issue #70 item 5).
  `tests/test_contamination.py` pins the key set.
- Advisory analyzers (`completeness`, `cover`, `tocdrift`, `contamination`, `shell`,
  `a11y`) never flag a book and never move the exit code.
- Untrusted metadata XML goes through `_safe_xml_parse`: DOCTYPE and ENTITY
  declarations are refused before `xml.etree` sees them (the scan covers the whole
  blob in ASCII and both UTF-16 spellings, not a prefix), and a refused metadata file
  yields the shell book. A single entry above `_MAX_ENTRY_BYTES` (32 MiB) is refused
  before decompression and lands in `book.corrupt`: the refusal must surface in the
  archive verdict, never in a list nothing reads (the 2026-11-30 sweep found the
  discard reading oversized books as CLEAN). The blob cache keeps only text surfaces:
  suffix-matched text files, plus spine and manifest-declared content docs by
  membership, because an extensionless XHTML spine doc has no suffix to key on
  (issue #75) and the suffix-only gate read a full novel as EMPTY. Images and
  fonts are read for the CRC sweep and dropped. `Book.extra_docs` retains
  non-spine html under a 64 MiB cap.
- The library mode's archive collection is verdict-driven (`_corrupt_verdict` says
  problem), not `corrupt_r["n"]`-driven: an encrypted or broken-obfuscated-font book
  has `n == 0` and must still print, fail the run, and take the tag. The corrupt
  hit carries the verdict's own lines, so the section renders the ENCRYPTED story.
- `analyze_cover` resolves manifest hrefs against the OPF's directory
  (`Book.opf_path`), not the archive root.
- The console renderer loads through the module-level `_LazyUI` proxy. A plain
  `import vir_tui` at module level would make 3.12/3.13 installs unimportable, and
  `LOAD_GLOBAL` never consults a module `__getattr__`, so a proxy object is the lazy
  shape that works. `_ui.py` is the other sanctioned shape: its guarded try-import
  degrades to local constants below 3.14, and every ANSI code bindery emits
  originates there (#66).

### CLI (cli.py)

- `_REPAIR_SPECS` is the flag inventory. `_REPAIR_FLAG_TABLE` projects its display
  fields for three renderings: the compact
  `--help` groups, the `--help-repairs` page, and `docs/repairs.md`. Long text is
  plain sentences with backticked code and blank lines between paragraphs. It is
  printed in a terminal and rendered as markdown, so it carries no em-dashes, no
  double-hyphen stand-ins, and no version or issue numbers. The preamble and the
  acceptance section live in the `_REPAIRS_DOC_*` and `_REPAIR_REFERENCE_PREAMBLE`
  constants beside it.
- **`RepairFlags` is immutable in a caller's hands.** The all-off instance is the
  default pass, and a bare `repair_epub(src, dst)` builds exactly that. The EPUB 2
  version gate swaps in a `dataclasses.replace` copy and never mutates the caller's
  instance (`tests/test_epub.py`, `TestVersionGateKeepsFlagsIntact`).
- `_flags_from_args` maps argparse names onto `RepairFlags` fields from each
  `RepairSpec`, including `--all`. The same inventory records the counters that
  trigger special acceptance bars and lossy consent. The run verbs drive the
  shipped `run_library` through the real
  parser, so no flag can drift between a verb and the command it wraps.
- `--help-repairs` is a custom argparse Action, deliberately not `store_true`, so the
  wiring test's selection count ignores it. Its colors come from argparse's own
  `_colorize.can_colorize` detection, so the two help levels always agree. Colored
  output with codes stripped must equal plain output byte for byte.
- `_require_closed_calibre` (pgrep, fail-closed, exit 1) guards `audit --tag` and
  `library --apply --install-to-calibre`. `run phase3` reaches the second
  transitively.
- The single-file verb without an output path is a probe: the gate runs and nothing
  is written. Writing needs an explicit DST, and an `equal` result writes under no
  form (the `equal` branch sits in `run_repair`, before the copy).
- `library --workers N` parallelizes only the sweep's candidate pass, in windows of
  N consumed in order so `--limit` stays lazy. The repair phase is never parallel:
  it owns the shared workdir and the atomic-replacement contract.
- `main()` turns a missing `vir_tui` or `cquarry` into one stderr line and exit 2.
  Anything else missing still raises.
- `_phase1_decisions` reads the structured record fields (`fixes`,
  `ncx_uid_synced`, `watermark_refusals`), never the rendered `summary`.
  CalibreQuarry's lossy-consent mirror reads the same fields, so the fix-breakdown
  keys are contract.
- `run phase3`'s summary sums real post-run states only: applied repairs at their
  after counts, unapplied books at their before counts. A refused candidate's
  projected after-state is its own labeled `rejected_projection` line, never summed
  into the totals.
- The optional `fast-sweep --epubveri` comparison reads `messages[].ID` verbatim.
  A missing side of the join is unavailable, since an empty ID set requires a
  completed report. This comparison is advisory and independent of the explicitly
  selected epubveri repair gate. Both routes use epubveri as an external process.
- `probe_epubveri` owns the external validator's version floor for doctor,
  repair, observe, and fast-sweep. When adopting a newer minimum, verify its
  CLI and machine reports with a repair and an observe fixture, then update the
  shared floor, version tests, README, and spec together.
- `observe --against` treats unmarked artifacts as epubcheck. Across validators,
  compare finding ID sets by relative book path and label each engine's totals.
  Error-mass deltas require the same validator because the counting scales differ.

### Library replacement (library.py)

- The book id comes from `metadata.db` through one lazy path-to-id map per run
  (`CalibreDB.format_path_index()`, re-normalized with `resolve().lower()`). The
  `(id)` directory-name regex is only the no-catalog fallback. Never reintroduce
  directory-name guessing as the primary source: a renamed directory would replace
  the wrong book. A guessed id drives a row update only when `_verify_guess` finds
  the book row, the file in the book's own directory, and the catalogued
  `data.name`.
- `make_backup` never overwrites the first backup, which is the only copy of the
  author original. Later ones rotate `.bak2`, `.bak3`, and so on. `--backup-keep N`
  (minimum 2) bounds the rotation and never deletes the original `.bak`, and a
  book over the cap trims down to it. The copy runs before any rotation move: a
  failed copy leaves every existing backup in place. Mirrored slots are keyed by
  the resolved source path (`<book dir>--<digest>`), so two same-named books in
  different subtrees never share a rotation and a symlinked root keeps the same
  slots as its real path (issue #59); pre-1.3.1 layout directories are never
  adopted or deleted.

### Plugin compatibility (plugin/, scripts/build_plugin.py)

- The vendored modules (`transforms.py`, `epub.py`, `pagination.py`,
  `watermark.py`, `reserialize.py`, `_checks.py`, `_archive.py`) are byte-identical to `src/bindery/`, and a
  drift test pins the equality. The zip root is a package, so their relative imports
  resolve unchanged.
- **Grammar floor: everything Calibre embeds must parse these modules.** Calibre 7.x
  and 8.x embed Python 3.11, and 9.0+ embeds 3.14. So: parenthesized `except (A, B):`
  tuples everywhere (PEP 758's bare form is a `SyntaxError` on 3.11); ruff's
  `target-version = "py312"` pin (inference from requires-python would rewrite the
  parens back off); the parse guard in `tests/test_version.py`; and CI's
  `plugin-compat` job byte-compiling the built zip under 3.11 to 3.14. Any new
  syntax in a vendored module clears that job before it ships.
- `minimum_calibre_version` is `(7, 0, 0)` and `supported_platforms` is
  `["linux"]`. Both state what is verified, no more.
- The plugin runs only the default pass, never raises, is byte-idempotent, and
  `testzip()`-verifies its output. Load it in tests through the
  `tests/test_plugin.py` stubs (the `calibre` namespace in `sys.modules`, a two-dir
  `__path__`), which is the shape of Calibre's zipplugin loader.

## Layout

| Path | Owns |
|---|---|
| `src/bindery/transforms.py` | Pure `str -> (str, int)` text transforms, the regex matchers, and the matcher hardening rules |
| `src/bindery/epub.py` | `RepairFlags`, `RepairReport`, the archive rewrite, the NCX pipeline, `spine_resolution`, and every opt-in repair's package-level plumbing |
| `src/bindery/pagination.py` | The page-number strip, and the canonical roman and number grammar (audit imports from it; it vendors into the plugin) |
| `src/bindery/watermark.py` | The watermark strip |
| `src/bindery/reserialize.py` | The html5lib rebuild |
| `src/bindery/upgrade.py` | The 2.0-C readiness ports (the guide-to-landmark map, the root `xml:lang` to `lang` sync); pure functions, no flag consumes them yet |
| `src/bindery/validate.py` | Validator wrappers, `gate`, `no_worse`, `oracle_timeout_for`, the epubcheck daemon |
| `src/bindery/_config.py` | The saved per-user repair oracle |
| `src/bindery/library.py` | The Calibre walk, `atomic_replace`, `make_backup`, `CalibreIdResolver`, `install_format` |
| `src/bindery/audit.py` | The read-only audit runners, book loading, and the `_LazyUI` console proxy |
| `src/bindery/_audit_analyzers.py`, `src/bindery/_audit_report.py` | Accessibility and archive checks, verdict formatting, and structured audit reports |
| `src/bindery/observe.py` | The whole-library census harness and the `.observe` artifact |
| `src/bindery/cli.py` | The parser, exit contracts, `process_book`, and the run verbs |
| `src/bindery/_repair_options.py`, `src/bindery/_phase_reports.py` | Flag registration, help, keyed acceptance metadata, and acquisition summaries |
| `plugin/__init__.py`, `scripts/build_plugin.py` | The Bindery Repair Calibre plugin and its builder |
| `scripts/render_repairs_doc.py` | Regenerates `docs/repairs.md` |
| `src/bindery/fastsweep.py` | The multi-core JVM sweep (`bindery fast-sweep`); the FastSweep.java source is an embedded string launched JEP 330-style from a tempdir, no javac |

## Tests

`./run_tests.sh` runs ruff (CI's pin) and the `unittest` suite. The suite builds its
own synthetic EPUBs and needs no Calibre library.

| Module | Pins |
|---|---|
| `test_transforms.py` | Every text transform, the shared duplicate-id rename, the playOrder contract |
| `test_matcher_hardening.py` | The possessive and disjoint catch-all rules, with alarm-guarded spin shapes |
| `test_epub.py` | End-to-end repairs per flag, the prune cascades, the encodes, the declarer, `RepairFlags` caller immutability |
| `test_flags_wiring.py` | The flag inventory reflected against argparse dests and `_flags_from_args` |
| `test_flags_real_core.py` | Every flag driven from argv through the unmocked core (`--no-validate`) |
| `test_spine_guard.py` | The spine-resolution veto's arms and the keyed promotions |
| `test_validate.py` | `gate`, `no_worse`, the oracle budget, retry then `OracleTimeout` |
| `test_pagination.py`, `test_watermark.py`, `test_reserialize.py` | The lossy strips' nets and refusals; the html5lib rebuild |
| `test_library.py` | Atomic replace, backups, `CalibreIdResolver` |
| `test_cli.py` | The parser surface, the two help levels, the JSON records, exit codes |
| `test_help.py` | The closed-Calibre doors and `--help-json` |
| `test_observe.py` | The `.observe` artifact schema and trend blocks |
| `test_opf_hygiene.py` | The OPF-hygiene transforms (issue #70 item 4): toc= wiring, the dedupe, the empty-identifier strip, the spine mimes, the Nook reorder |
| `test_a11y.py` | The advisory a11y analyzer: the alt census, the root-language check, the metadata absence, the link-hygiene shapes |
| `test_upgrade.py` | The 2.0-C readiness ports: the guide-to-landmark map and the root `xml:lang` to `lang` sync |
| `test_fastsweep.py` | The fast-sweep module: the `.caltrash` exclusion, the classpath, the summary aggregation, and the JEP 330 run (skipped without a Java toolchain) |
| `test_audit.py`, `test_contamination.py`, `test_cover_tocdrift.py`, `test_comment_hyphens.py`, `test_space_renames.py`, `test_xml_hardening.py` | The analyzers, the comment fix, the space renames, the XML hardening |
| `test_plugin.py` | The plugin build's byte-equality drift and its run behavior under Calibre stubs |
| `test_version.py` | The version carriers, the syntax-floor grammar guard, the newest patchnotes heading |
| `test_repairs_doc.py` | `docs/repairs.md` equals the live flag table |

CI runs three legs: `test` on 3.14 (the whole suite), `core-compat` on 3.12 and 3.13
(a hand-listed set of stack-free modules in `ci.yml`; a new stack-free test module
joins that list), and `plugin-compat` (the built zip byte-compiled under 3.11 to
3.14). The suite count goes into the patchnotes entry as `Suite: N tests.`,
written last, after the final count is known.

### Environment traps

- `uv run --python X` rebuilds `.venv` for interpreter X, and the version markers
  then gate `vir-tui` and `cquarry` out of it below 3.14. After an interpreter
  experiment, rebuild with `uv run --python 3.14` before running the suite.
- A plain `uv sync` strips the `reserialize` extra. Use `uv sync --extra
  reserialize`.
- `uv.lock`'s root version lags a bump until the next `uv run` or `uv lock`.
- A bare `git checkout -- <file>` in a tool call discards every uncommitted edit to
  that file, including your own from earlier in the session. Commit or stash work
  in progress before any command that resets a path.

### Adding a flag

1. Add the transform and its `RepairFlags` field, and thread it through
   `repair_epub`.
2. Add the `RepairSpec` row, with its field mapping and any acceptance or consent
   counters, then run
   `.venv/bin/python scripts/render_repairs_doc.py`.
3. Add the spec.md entry and a test in the module that owns the behavior, plus a
   row and fixture in `test_flags_real_core.py` when the flag changes bytes.
4. If the flag needs a gate promotion, pin it in `test_spine_guard.py`.

## Conventions

- Python style follows the global conventions: type hints,
  `from __future__ import annotations`, ruff for lint and format.
- `VERSION` lives in `src/bindery/__init__.py` and is mirrored in `pyproject.toml`.
  Bump both.
- No em-dashes in anything a reader sees rendered: README, spec, roadmap,
  patchnotes, tag messages, commit messages, PR text, issue replies. En-dashes in
  numeric ranges are correct and stay.

## Validation workflow

The library is real data. The loop is always: dry run on `/tmp` copies, inspect the
report, then apply with backups. `--backup DIR` is opt-in on `bindery library
--apply`, so compose it into every apply. epubcheck is the default oracle. A repaired book
that still has fatals is `partial` and is left for manual work, never auto-applied.

## Release flow

Commit and push verified work (the standing push grant; force-pushes still need
approval), wait for CI to go green, then tag: an annotated `vX.Y.Z` at the release
commit, with that release's patchnotes entry verbatim as the message
(`--cleanup=verbatim`; the full tag procedure is in the global file). The tag drives
`publish.yml`: the PyPI push and the Bindery Repair plugin zip attached to the
GitHub release.

The patchnotes entry pattern is `## vX.Y.Z (YYYY-MM-DD)`, then one `###` headline
naming the change, then prose on what changed and why, ending with
`Suite: N tests.` Older entries that predate the pattern are frozen with their tags.

## Decisions

Recorded calls that constrain the work. The reasoning behind each is in the
patchnotes entry that shipped it.

- **Docs layout (2026-11-24).** The roles listed at the top of this file. One flag
  text is canonical (the CLI table), and the page and the terminal reference are
  renderings of it.
- **The plugin shape (2026-08-09, corrected 2026-09-05).** A `FileTypePlugin` with
  `on_import`. `run(path)` returns a `temporary_file()` replacement before the file
  lands, so the original on disk is never touched and `metadata.db` is never
  written. A raising plugin cannot abort an import and cannot lose the file, but the
  failure would be silent, so the plugin never raises and keeps its own log. The
  hook also fires on `add_format`, so the plugin is byte-idempotent. The active set
  is the default pass only, because epubcheck cannot gate inside Calibre (no JVM,
  seconds-per-book latency). This latency ruling also keeps the plugin off upgrades.
- **Exit-code contracts (2026-09-10, "unify on trouble").** Argparse-level misuse
  exits 2 before the tool's validation. The tool's own usage errors exit 1. Trouble
  (rejected, errored, unreadable, partial books) exits 2 in `library` and both run
  slices. `audit` inverts the repair shape (findings exit 1), and a failed
  `--json` or `--tag` write on top of findings exits 3. `repair` never exits 2.
- **The daemon: reconcile, not retire (2026-09-10).** epubcheck's human summary
  counts occurrences while its JSON counts aggregated messages, and the gate has
  always measured the aggregated scale. So the daemon reads the JSON that
  epubcheck's own `CheckingReport` serializes and matches the subprocess by
  construction. It launches through Java's single-file source launcher (no javac,
  no version skew).
- **Tag policy (2026-09-11).** Every release from v0.27.0 on is tagged at its
  release commit with the full patchnotes entry as the tag message. The 39 entries
  from v0.1.0 to v0.26.0 are untagged by decision (v0.16.3 and v0.17.0 excepted):
  no backfill tags. patchnotes and PyPI carry them.
- **requires-python 3.12 with markers.** Every `cquarry` and `vir-tui` release on
  PyPI declares 3.14, so the pins carry version markers. A 3.14 install is
  byte-identical, and 3.12/3.13 installs run the stack-free repair core with a
  one-line dispatch guard. `minimum_calibre_version` is `(7, 0, 0)`.
- **The metadata-validity carve-out (2026-09-12).** Invalid dc: metadata (OPF-085
  and the thin date/language tail) routes to cquarry and CalibreQuarry. bindery's
  side is closed, and dc: metadata stays a non-goal.
- **Privacy record.** `testing_facility/top500candidates/REPORT.md` is untracked,
  forward-only. The local book collections never enter git: `testing_facility/` is
  gitignored and `test_facility/` is untracked, because most of their contents are
  commercial books.
- **One number grammar.** `pagination.py` is the canonical home of the roman and
  number logic. It vendors into the plugin and audit imports from it. Never write a
  third copy.
- **Ecosystem parity dispositions (2026-09-29).** In the Calibre-parity program,
  bindery's lane is the repair and acceptance domain, where it is past parity
  (ebook-polish has no acceptance oracle, no determinism contract, and no atomic
  library replacement). Conversion between formats stays out permanently: the
  Calibre conversion engine is orchestration-lane territory (CalibreQuarry). The
  ebook-polish content-improving actions bindery lacks stay declined: embed and
  subset fonts, jacket, smarten punctuation, remove-unused-css, compress-images,
  upgrade-book, download-external-resources, the OPF rewrite, cover. A bindery-side
  book-metadata write-back is also declined. The planned EPUB 2 to EPUB 3 upgrade
  lane (roadmap.md, the 2.0 program) is neither of those: it is EPUB-to-EPUB
  migration by bindery's own gated transforms, and its charter amendment lands with
  its first flag.
- **Non-goals kept with reasons.** ToC synthesis is out of the repair charter
  permanently (`tocdrift` is detector-only). Bulk RSC-005 repair is rejected;
  narrowly bounded sub-cases stay opt-in under their own flags. No spine-item
  manifest pruning, because missing spine documents mean a corrupt archive or
  broken fragments. No text deletion in anchor unwrapping: character conservation is
  absolute. No auto-split of monolithic documents and no auto-trim of bloated ToCs
  (flag, and re-source). No repair of corrupt archive entries (re-source). No PDF or
  DJVU work. `--add-img-alt` stays opt-in, because `alt=""` asserts "decorative".
  `defusedxml` stays declined: `_safe_xml_parse` delivers the entity protection,
  and the vendored-plugin cost was the objection. The plugin never gates on
  epubcheck. bindery has no manifest format ownership (CalibreQuarry owns
  `acquisition-manifest` and the orchestration).
- **A documented caveat is kept, not hidden (2026-11-04).** `--strip-presentational-attrs`
  changes rendering in readers that honor presentational hints. The flag ships with
  that caveat stated in its reference text, by the maintainer's decision.
