# bindery-cli Patch Notes

## v1.58.0 (2027-01-02): Recover readable content from damaged EPUB files

`bindery recover BOOK` reads an EPUB that is cut short or damaged, and with `--output` saves
what is left as a new EPUB (#318).

- **Works without the archive's file list.** A download that stopped early loses that list,
  and readers then refuse the whole book. Bindery searches for the files themselves.
- **Only proven files are kept.** A file's contents must match its recorded checksum. Cut,
  damaged, and conflicting files are left out and named.
- **Nothing is made up.** The report lists what is missing and whether it was part of the
  reading order. Only `mimetype` and `container.xml`, whose contents are fixed, are
  written again.
- **The damaged file is never changed**, and an undamaged one gets no copy.

If the package document is lost, no book can be made. The report still shows which files
are intact.

A new test runs the whole workflow on scratch books: recover, inspect, plan, review, build,
verify, install, and restore from the backup.

Suite: 2155 tests.

## v1.57.0 (2027-01-02): Review and approve repairs in the terminal

`bindery review BOOK` goes through a book's possible repairs one by one, applies what you
accept to a copy, and replaces the book only when you ask in a second step (#317).

- **Only repairs that matter.** It offers a repair if it fits something the validator found
  and changes something in this book. Each has an explanation and a diff.
- **Plans too.** `--plan FILE` goes through the cuts of a split plan or the changes of a
  structure plan.
- **Nothing is assumed.** A row that you did not accept is not applied. Cancelling writes
  nothing.
- **The copy is checked.** You see the validator's counts before and after, what each
  repair cleared, and whether any content was lost. A copy that fails a check cannot be
  installed.
- **Installing is separate.** `--install --backup DIR` builds the copy again, compares it
  with the one you reviewed, asks you to type `INSTALL`, and keeps the original.

Reviewing needs Python 3.14 and a terminal. The `vir-tui` requirement rises from 2.8.0 to
2.20.0.

Suite: 2131 tests.

## v1.56.0 (2027-01-02): Describe every command's effects and results for programs

A program that runs Bindery can now find out what a command will change before it runs
one, and can tell "nothing found" from "not checked" (#323).

- **A table of effects.** `bindery --help-json` lists, for each command, what it can change
  and which flags cause it, what each exit code can mean, its JSON fields, and the fields
  that say an answer is incomplete.
- **A Python module.** `bindery.api` has typed calls to inspect, search, audit, validate,
  and compare books. They only read: nothing is repaired, tagged, installed, or saved.
- **Exact bytes.** You name a file and its digest. Each call works on a private copy, and
  says `stale` if the file has changed.
- **No false all-clear.** A missing validator, a timeout, an unreadable report, and a
  partly checked book each have their own answer. None of them is `clean`.

Existing commands, exit codes, and JSON fields are unchanged. See
[docs/api.md](https://github.com/VirInvictus/bindery-cli/blob/main/docs/api.md).

Suite: 2109 tests.

## v1.55.0 (2027-01-02): Compare how pages look before and after an edit

An edit can keep every word and still change the page: a cut can restart list numbers,
move a drop cap, or lose a font. `bindery render BEFORE AFTER` finds those changes (#321).

- **The same passages, side by side.** It lays out the documents an edit touched and
  compares fonts, indents, margins, alignment, direction, generated numbers, and picture
  sizes. Fixed-layout books are also compared by position and page order.
- **Intended changes.** `--expect font-size` marks a kind of change as planned. `--strict`
  fails on anything else, and on any passage that could not be compared.
- **Pictures on request.** `--screenshots DIR` saves before and after images of changed
  passages.
- **Optional and offline.** It uses Chrome or Chromium if you have one, and says it was
  skipped if you do not. Scripts are off, and a book cannot reach the network or your
  files.

The result is evidence from one browser, not proof for every reading app.

Suite: 2085 tests.

## v1.54.0 (2027-01-02): List code samples and companion files

`bindery listings BOOK` shows what a technical book presents as code, without printing the
code itself (#322).

- **Every listing in one place.** Each has its position, chapter, caption, line count, and a
  digest of its exact text. The language and file name appear only when the book states
  them.
- **Guesses are marked.** A plain `pre`, text that only looks like code, and a picture of a
  listing are reported as uncertain.
- **Notes on what breaks copied code.** No-break spaces, curly quotes, tabs mixed with
  spaces, line numbers in the text, and marks for wrapped lines.
- **Sample files and links.** It lists files in the book that look like samples, links to
  code sites and downloads, and links that are broken or unsafe. It opens none of them.
- `--show L3` prints one listing that you choose.

Suite: 2071 tests.

## v1.53.0 (2027-01-02): Split long documents that have no usable headings

Some books arrive as one enormous file whose chapters are marked only by their look.
You can now choose the cuts yourself, and `verify` reads the text of such books.

- **See where a document can be cut (#292).** `bindery plan draft --blocks` lists every
  block with its first words, its length, and the contents entries and links that lead
  to it. It does not guess which one is a chapter.
- **Cut at any block (#292).** A boundary no longer needs a heading. Mark it as a
  `continuation` when a long chapter only goes on in a new file. A plain `div` around the
  whole document no longer prevents a split.
- **See the result first (#292).** `bindery plan check` shows each document before and
  after, with the links that will lead to each new file.
- **Leave it alone on purpose (#292).** A plan can record that a document stays whole, or
  that the book needs another copy.
- **Changed: a split that breaks a dependency is refused.** An image map, a label, or a
  description must stay in the same file as the element that uses it.
- **Fixed: `verify` missed text outside paragraphs.** Text placed directly in a `div` was
  not compared, so its loss was not reported. In 4 of 120 books tried, that was most of
  the text. If you checked an edit of such a book, run `verify` again.

Suite: 2058 tests.

## v1.52.0 (2027-01-02): Rebuild the table of contents from a reviewed plan

A structure plan now also holds the table of contents, so you can add missing chapters,
group them into parts, and repair entries that lead nowhere.

- **One list, both tables (#316).** Edit `contents.entries` in the plan from
  `bindery plan structure`, and approve each change. `bindery restructure` writes the
  list to the navigation document and to the NCX. Entries you did not touch keep their
  own markup. A book that has no table of contents gets one.
- **See what is missing (#316).** The draft lists headings that no entry reaches, entries
  that only the NCX has, and entries whose file or place does not exist. Bindery does not
  turn any of them into an entry by itself.
- **Repair other references (#316).** The plan also lists broken targets in the guide, the
  landmarks, and the page list. Give each one a new target and approve it.
- **Changed: `verify` checks more.** It compares the navigation document and the NCX
  separately, and the page list too. An entry lost from any of them now counts as a loss.
  The same entries in another order or at other levels are no longer called identical.

Plans from v1.51.0 still work.

Suite: 2047 tests.

## v1.51.0 (2027-01-02): Restore, reorder and merge chapters from a reviewed plan

A book can contain a chapter that its reading order leaves out, or list chapters in the
wrong place. You can now fix that with a plan that you edit and approve.

- **Draft a plan (#316).** `bindery plan structure BOOK --json FILE` writes the current
  reading order, and lists each document it leaves out with what the book says about it:
  its heading, what links to it, and where the table of contents places it. Bindery does
  not suggest a position.
- **Write the new book (#316).** `bindery restructure BOOK --plan FILE --output NEW`
  restores, moves and joins documents. Every changed row needs its own approval. Nothing
  can be dropped, a document with the same text as a listed one is refused, and files are
  joined only when the book shows that they are one unit. The table of contents is not
  changed yet.
- **See where passages went.** `bindery verify OLD NEW --locations FILE` writes a map from
  each block of text to its new place, for carrying bookmarks and notes over. Text that
  occurs more than once is marked as ambiguous instead of guessed.
- **Changed: `split` refuses more books.** Books with scripts, synchronized audio, or more
  than one package file are now refused. `capabilities` already rated them as unsafe to
  split. `capabilities` also notices scripts that a book does not declare.
- **Fixed: false losses in `verify`.** When the same words occurred as a heading and as
  plain text, moving one of them was reported as a lost heading.

Suite: 2029 tests.

## v1.50.1 (2027-01-02): Test the review commands against a shared set of sample books

`inspect` and `audit quality` no longer crash on a book with a chapter that cannot be
read. A new set of test books found the problem.

- **Damaged chapters are reported.** When one chapter's data was corrupt, both commands
  stopped with a Python traceback. They now name the chapter and describe the rest of
  the book.
- **24 sample books (#318).** The tests now build one small EPUB for every shape the
  review commands must handle, such as a missing chapter, notes outside the reading
  order, right-to-left text, fixed layout, and audio narration. Every review command
  runs on every one.
- **`capabilities` lists all 24 as built.** Before this release, it listed 3.

Suite: 2008 tests.

## v1.50.0 (2027-01-02): Preserve navigation landmark names when repairing EPUB 3

- **`--fix-nav-aria-name` (#409).** EPUBCheck 5.4.0 rejects `aria-label` and
  `aria-labelledby` on the navigation document's `nav` elements. This opt-in
  carries a simple label into the permitted `title` attribute rather than
  dropping it. It is also included in `--all`, and remains validator-gated.
- Unresolved or duplicate identifiers, existing titles, multiple naming
  attributes, scripts, richer accessible-name markup and CSS that can affect
  the label are left alone. XML entities and adjacent inline text retain their
  decoded meaning; heading text, links and other markup are untouched.
- Thanks to @Mohith-Kumar28 for the contribution and the real EPUBCheck
  integration fixture (#410).

Suite: 1998 tests.

## v1.49.0 (2027-01-01): Draft repair plans from validator reports and cap unpacked size

`repair-plan` can now start from what a validator found, and a file built to fill memory
or disk when unpacked is refused before anything is read.

- **Draft a plan from a report (#383).** `bindery repair-plan BOOK --from-validator
  REPORT --json FILE` reads an EPUBCheck or epubveri JSON report. It selects a repair
  only when no other repair clears that code. Codes that many repairs share, such as
  `RSC-005`, list their repairs as candidates instead. The draft also names the repairs
  this book's profile rules out and the codes no opt-in repair clears. Nothing in a
  draft is approved, so `repair --plan` refuses it until a person adds consent.
- **Limits on unpacked size (#384).** A book may unpack to 1 GiB in total, 128 MiB for
  one image, font, audio or video file, and 32 MiB for any other file. `repair`,
  `library`, `split` and the Calibre plugin refuse a book over a limit. A sweep reports it
  as `unreadable (too_large)` and continues. Audits still describe a book with one
  oversized file.
- **Large images are no longer reported as damage.** Audits and `verify` used to hold
  images and fonts to 32 MiB as well.

Suite: 1977 tests.

## v1.48.2 (2027-01-01): Split the command line and repair core into smaller modules

The two largest source files are smaller, which makes changes easier to review (#386).
Commands, output and repaired files are unchanged.

- **`cli.py` drops from 4,647 to 3,228 lines.** The single-book review commands,
  `doctor` and `--help-json` each have their own module.
- **`epub.py` drops from 8,765 to 4,672 lines.** Package repairs, table of contents
  repairs, and reference handling moved out. The code is the same, and every repair can
  still be imported from `bindery.epub`.
- **The Calibre plugin includes the four new repair modules.**
- **Five test modules share their book builders and EPUBCheck helpers** instead of each
  keeping a copy.

Suite: 1962 tests.

## v1.48.1 (2027-01-01): Read book structure through one parser

The review commands now share one reader for a book's manifest, links and table of
contents, so `inspect`, `verify` and `split` cannot drift apart. Their output and exit
codes are unchanged: old and new code gave the same results on 151 test books.

- **One reader (#385).** `verify` and `split` had their own copies of the manifest,
  cover, link and navigation parsing. They now use the one behind `inspect`. It still
  reads the table of contents of a damaged book, so a repair that loses an entry is
  reported.
- **Less memory for repair plans (#385).** `repair-plan` and `repair --plan` loaded the
  whole book to compute its checksum. They now read it in pieces, like the other
  commands.
- **Less duplicate code (#385, #387).** File checksums, plan checksums, the parser for
  untrusted XML and the JSON wrapper of the review commands each have one definition.
  `--fix-ncx-ref` and `--fix-ncx-structure` share the code that links the table of
  contents. Helpers that nothing used are gone.

Suite: 1962 tests.

## v1.48.0 (2027-01-01): Complete the machine-readable help and limit regex searches

Scripts can now discover every command and its exit codes from
`bindery --help-json`, and a slow pattern can no longer hang `bindery search`.

- **Regex searches stop after 5 seconds (#380).** A pattern such as `(a+)+b` could
  run for hours on one paragraph, although the documentation said the search was
  bounded. Regex matching now runs in a helper process. When time runs out, the
  hits found so far are kept and the documents that were not searched are listed,
  on screen and in the JSON `coverage` block. Every Python pattern is still
  accepted, and plain text searches are unchanged.
- **`--help-json` covers every command (#379).** `plan draft` and `plan check` list
  all their arguments under `subcommands`. `run` has the same key and keeps
  `slices`. `plan`, `split`, `deltas`, `repair-plan` and `audit quality` now state
  their exit codes.
- **`doctor --json` covers the review commands (#379)**, which need only a supported
  Python.
- **`doctor --json` is stricter about `observe` (#379).** The default run previews
  repairs, so with EPUBCheck selected it now reports ready only when the
  `epubcheck` command is found. The new `observe_no_preview` entry has the old
  meaning.
- **cquarry 3.15.0 or newer is required on Python 3.14 (#364).** It carries fixes
  for recovering an interrupted catalog write. Python 3.12 and 3.13 installs do not
  use cquarry.

Suite: 1960 tests.

## v1.47.12 (2027-01-01): Report unreadable files cleanly and stop promptly on Ctrl-C

The single-book review commands no longer print a Python traceback when a file
cannot be read, and option combinations that were quietly ignored are now
refused (#377).

- **Unreadable files give one line.** `inspect`, `capabilities`, `search`,
  `audit quality`, `plan draft`, `plan check` and `split` name the file and the
  reason, then exit 1. `audit quality` on a folder still grades the other books.
  `deltas` refuses JSON that is not a validator record with exit 2. `plan draft`
  exits 1 rather than 2 for some damaged books, to match the others.
- **Reviewed plans stay reviewed.** `repair --plan` refuses `--iterative` and
  `--bisect-on-reject`, which try sets of repairs nobody approved. An empty
  `--plan` value, such as an unset shell variable, is refused; it used to run the
  repair with no plan at all. `repair-plan` refuses an empty `--flags` and names
  that are not repairs.
- **`library --recover` and `--acknowledge-held` refuse repair options.** `--id`,
  `--limit`, `--backup` and the other options that choose, back up, install or
  list books had no effect there, so a run could look narrower than it was.
- **`verify --max-rows` refuses negative numbers**, which hid the last rows.
- **Ctrl-C stops the validator at once.** Interrupting `observe` could wait up to
  a minute for Java to finish. Interrupting while the validator was starting
  could leave a Java process and a temporary folder behind.

`repair --plan` still accepts `--no-validate`, as documented.

Suite: 1953 tests.

## v1.47.11 (2027-01-01): Classify protected books correctly and keep each repair to its own flag

`bindery capabilities` now rates a book by what `repair` and `split` would
really do with it, and `--fix-missing-scripts` no longer edits documents it
was not asked about.

- **`capabilities` sees protected books (#374).** A signed book, a book with
  encrypted content, and a book whose protection files are unreadable or
  contradict each other now lower every rating, because `repair` and `split`
  refuse them. Obfuscated fonts still do not.
- **Versions and layouts are read properly (#374).** `3.0.1` and `2.0.1` count
  as EPUB 3 and EPUB 2. A book that declares `rendition:layout` as `reflowable`
  is no longer called fixed-layout. A missing, unreadable, or unsupported
  version, or an EPUB 2 book with a nav document, now lowers the ratings of
  package and navigation repairs.
- **Each operation lists every part of the book it edits (#374).** Most markup
  repairs did not say they touch markup, so a book with scripts left their
  ratings alone. The `edges` lists in the JSON are longer as a result, and more
  repairs are rated `inspect-only` on books with scripts or media overlays. These
  ratings are advice: `repair` accepts exactly what it did before.
- **`--fix-missing-scripts` stays in its lane (#376).** On EPUB 3 it used to
  remove stale `scripted` declarations across the whole book. It now considers
  only documents it removed a script from. It also clears the declaration on a
  document that needed a default repair first, which it used to miss.
- **Two smaller fixes (#376).** `--fix-legacy-attrs` keeps a `<wbr/>` that an
  external stylesheet selects, and `--fix-svg-casing` no longer mistakes
  `data-property` for a fixed-layout declaration.
- **Faster on odd stylesheets (#378).** Two patterns slowed down sharply on
  very long text with no CSS rules in it. They now read it once.

The tests now run every repair flag from the command line, cover all twelve
modules shared with the Calibre plugin, and check six more test modules on
Python 3.12 and 3.13 (#378).

Suite: 1941 tests.

## v1.47.10 (2026-12-31): Apply quality profiles and verify validator evidence

`bindery audit quality` now selects the layout profile before scoring
(#373). Fixed-layout image pages and short captions no longer lose text
volume or image-carrier points; real placeholder signatures, repeated
stubs, corruption, OCR damage, and contamination still count. A
prose-monolith advisory alone no longer recommends structural repair.

Conformance accepts EPUBCheck and epubveri reports, explicit counts,
and Bindery repair measurements (prefer after, fall back to before when
unmeasured). It rejects ambiguous, malformed, conflicting, or suppressed
findings instead of grading them as clean. Empty finding arrays need
supporting counts; a single validator report is refused on directories.
Quality sweeps include uppercase EPUB extensions and omit `.caltrash`;
`--id` is refused. Grading remains read-only.

Existing reports may score differently on the same bytes; compare reports
made using the same Bindery version. No grading weights or letter cutoffs
changed.

Thanks to @4onv for the original fix and regression coverage (#400).

Suite: 1921 tests.

## v1.47.9 (2026-12-31): Grade heading structure from spine outlines

`bindery audit quality` no longer deducts five structure points when every
chapter is listed in the table of contents (#396). It uses the inspection
graph's spine-document outlines rather than the list of unlisted chapter
boundaries. Headings at any level from h1 to h6 count; headings outside the
spine do not. The separate deduction for multiple chapters in a document is
unchanged. Existing reports may grade differently on the same EPUB; compare
reports made with the same Bindery version. No EPUB bytes are changed.

Thanks to @wudi341 for the fix and regression tests (#398).

Suite: 1907 tests.

## v1.47.8 (2026-12-30): Bring the documentation up to date

The manual had fallen behind the program. The commands for working on a single
book were barely mentioned, and several lists were incomplete (#381, #382).

- **A guide to the single-book commands.** `docs/workbench.md` covers `inspect`,
  `search`, `verify`, `plan`, `split`, `deltas`, `repair-plan`, and
  `capabilities`, with a worked example of splitting a long document. The README
  has a short section that links to it.
- **`audit quality` is documented** in the README and `docs/audits.md`: what each
  part of the grade measures, the letter cutoffs, and what a missing validator
  report means.
- **Complete reference lists.** The README now has the exit codes for every
  command, everything that works on Python 3.12 and 3.13, and every repair that
  is accepted when the result is no worse.
- **`bindery capabilities` reports splitting correctly.** `chapter-split` was
  still listed as planned. It is now `supported-after-review`, in the JSON too.
- **Clearer help and messages.** `verify --strict` help lists every kind of loss
  it catches, `repair-plan` says the replay needs the same flags, and several
  console messages are reworded. A script that matches the old "dry run --" text
  needs updating.
- **The spec matches the program.** It records `--normalize-epub2-nfc` as an
  approved change to book details, because the text it writes is equivalent. It
  also says that loose text and inline markup in an EPUB 2 body are repaired
  only by their own opt-in flags.

Tests now fail when the README exit codes, the no-worse lists, or the module
tables in `AGENTS.md` fall behind the code. Repairs themselves are unchanged.

Suite: 1903 tests.

## v1.47.7 (2026-12-29): Keep links and markup intact in reviewed splits

All of these are in the reviewed split: `bindery plan` and `bindery split`
(#368).

- **Links follow the content they point to.** Links between the pieces of a
  split were left pointing at the deleted file, links from another folder
  lost their folder, and two split documents that shared an id could swap
  targets. Links are now worked out per document and written relative to
  the file that holds them. The NCX and the guide are updated too, and the
  report counts every link that moved.
- **A split no longer breaks markup.** A heading inside a `<div>` or
  `<section>` is not a safe place to cut, and cutting there produced broken
  XHTML. `plan check` and `split` now refuse it. `plan draft` leaves those
  headings out and says how many it skipped, so books that wrap every
  chapter in a `<div>` may get no split points.
- **Book details survive a split.** The package file was rewritten in a way
  that dropped the `opf:` prefix, which made author roles, sort names, and
  identifier types invalid in EPUB 2 books. Only the entries for the split
  document change now.
- **Signed and encrypted books are refused** before any file is created.
- **A failed split leaves nothing behind.** The new book appears only when
  it is complete.
- **`plan draft` and `plan check` agree.** Uppercase headings and file
  names with spaces are accepted, and a boundary that would create an empty
  first chapter or falls outside the body is refused. So is splitting the
  book's own navigation page.
- The report now gives each piece its own title. Titles were off by one.
- `bindery verify` recognizes a piece with no text, such as an image before
  the first heading, as part of the page it was cut from. Removing a cover
  page passes `--strict` again when its image has alt text; 1.47.6 counted
  that as lost text.

Suite: 1900 tests.

## v1.47.6 (2026-12-29): Verify NCX navigation and split books correctly

All of these are in `bindery verify`, the proof that a changed book kept its
content (#367).

- **EPUB 2 tables of contents are now compared.** The NCX was never read, so
  a book could lose its whole table of contents and still pass `--strict`.
  Each entry is matched with its own label and target.
- **A clean split passes `--strict`.** Links into a split document, and
  links out of every piece but the first, were reported as lost. A document
  that only moved in the reading order is recognized too.
- **Closing a `<br>` no longer looks like lost verse.** An unclosed void
  tag made the text after a verse section count as verse, so the repaired
  copy failed.
- **Two real losses are now caught:** the outer tag of nested formatting,
  such as the `<code>` in `<code><em>x</em></code>`, and the alt text of a
  paragraph that holds only an image.
- **A damaged or oversized image is one error line** instead of a
  traceback. Images are read with the same 32 MiB limit as the rest of the
  book.

A strict check that passed on an earlier version can fail on this one when
the candidate really did lose a table of contents entry or alt text.

Suite: 1884 tests.

## v1.47.5 (2026-12-29): Enforce repair-plan consent and match search text in any case

- **`bindery search` finds capitalized text** (#365). The default search
  ignored case in the query but not in the book, so "hello" never found
  "Hello" and the report said there was no match. Offsets still slice the
  exact text, and the nearest heading is now right after characters such
  as "ß".
- **`--all` cannot widen a repair plan** (#366). `repair --plan` checked
  the flags as typed, so adding `--all` ran every repair, lossy strips
  included, under a plan that approved one. It now checks what would run.
- **A plan is held to the installed validator** (#366). The version is read
  from EPUBCheck or epubveri itself. `--oracle-version` is no longer needed
  on a validating run, and a value that disagrees with the installed
  validator is refused. It is still needed with `--no-validate`.
- **Plan files fail cleanly** (#366). A missing or malformed plan is one
  error line. Flags recorded as false are accepted, and blank consent is
  refused both when the plan is written and when it is used.
- **`bindery deltas` labels new errors correctly** (#366). An error is
  NEW-UNMASKED only when the fatal that hid it is gone, and only within the
  same code family (`NCX` no longer matches `NAV`). Records with more than
  400 messages are counted in full.

Suite: 1871 tests.

## v1.47.4 (2026-12-29): Keep repaired attributes, scripts, and stylesheets well-formed

Several opt-in repairs could damage a book that was fine before they ran.

- **Rewritten attributes are escaped** (#371). `--fix-missing-scripts`,
  `--fix-charset-encoding`, and `--fix-uri-refs` wrote `&` and quotes
  straight into the tag, which made the page unparseable (RSC-016).
- **Script and style contents are left alone** (#371).
  `--fix-unterminated-entities` rewrote `&copy=2` inside JavaScript
  strings, and the inline CSS repairs edited `<style>` text and `style`
  attributes spelled inside a script. A displayed URL such as
  `?a=1&copy=2` now keeps its query key too.
- **Image names are not colors** (#372). `--fix-legacy-css` turned
  `url(pink.png)` into `url(#ffc0cb.png)`. It also no longer reduces
  `border: currentColor !important` to a bare `!important`.
- **Protocol-relative images are remote** (#372). `--fix-css-images`
  replaced `url("//host/a.png")` with `none`.
- **Transcoded stylesheets stay transcoded** (#372). When another CSS
  repair ran in the same pass, a cached copy of the original text
  overwrote the UTF-8 version while the report still counted the fix.

Suite: 1859 tests.

## v1.47.3 (2026-12-29): Refuse report overwrites and empty recovery selectors

Two ways a mistyped or unset argument could destroy data are closed.

- **Report destinations are checked before any work** (#369). `audit
  quality`, `search`, `deltas`, `repair-plan`, `plan draft`, `split`, and
  `verify` wrote `--json` straight over whatever the path named, so
  `bindery search TEXT book.epub --json book.epub` replaced the book with a
  report. They now refuse an input, the split candidate, or `metadata.db`,
  directly or through a symlink, and leave the file untouched. Unwritable
  paths give one error line instead of a traceback, and a failed write
  keeps the previous report. `repair --json` also refuses its `--plan` file.
- **`library --receipts` gets the same check** (#369). It refuses scanned
  books, `metadata.db`, the audit CSV, and the other reports. The ledger is
  appended to in place, so hard links are refused too. `~` now expands.
- **An empty `--acknowledge-held` is refused** (#370). `library DIR
  --acknowledge-held "$TX" --apply` with `TX` unset skipped recovery mode
  and started a repair sweep of the whole library. It is now a usage error
  (exit 2). `fast-sweep --from-file ""` is refused the same way instead of
  walking the directory.
- `audit quality DIRECTORY --json FILE` is now an error. It used to grade
  the directory and silently never write the file.

Suite: 1846 tests.

## v1.47.2 (2026-12-29): Correct inspection anchors and chapter spans

- `bindery inspect` ignores surrounding whitespace on references and
  recognizes literal or once-percent-decoded fragment IDs without altering
  the recorded target. Unreadable destinations remain unknown.
- `bindery audit chapters` includes the parent navigation target in its
  spanning-document census and retains nav/NCX deduplication.

Thanks to @bbckfy for the fix and regression coverage (PR #388, issue #375).

Suite: 1835 tests.

## v1.47.1 (2026-12-28): Update the pinned GitHub release action

Refresh the release workflow's SHA-pinned `softprops/action-gh-release`
from 3.0.6 to 3.1.1 (Dependabot #355). The update improves release asset
verification and publication recovery without changing the Bindery CLI
or the plugin's behavior.

Suite: 1833 tests.

## v1.47.0 (2026-12-28): Verify markup semantics, links, and nav (#314 slice 2)

`bindery verify` grew the three surfaces slice 1 declared as coverage,
because "markup not compared" and "references not compared" are exactly
where a derivation can damage a book that clean validators and equal
counts never catch:

- **Markup semantics on aligned pairs** (#314): every pair the text
  aligner already trusts -- 1:1 matches and split/merge runs whose
  collapsed joins agree -- now compares its formatting fingerprint: the
  block tag, the formatted runs (em/i/strong/b as one emphasis class,
  code, ruby, sub/sup, alt text as accessibility content), and the
  code/verse reading flags. A FULL semantic loss gates: emphasis
  stripped, inline code flattened, a pre turned prose, a verse section
  whose verse type is gone, a heading demoted to a paragraph or shifted
  a level, alt text deleted. Re-wrapping is a reported change, never a
  veto (retagging em to strong, redistributing one of two emphasized
  runs). Heading order is evidence: lost/added/reordered counts,
  reported, never gated.
- **Linked target equivalence** (#314): internal links compare as
  resolved target documents, normalized through the movement map the
  text alignment builds (which candidate document holds each source
  document's preserved content). A link whose target document the
  candidate lost, or whose source document's links no longer reach the
  mapped target, is a loss and gates. Fragments are deliberately not
  compared -- the reviewed split re-anchors them; that is coverage.
- **Nav mapping** (#314): the reading TOC (EPUB 3 nav toc, falling back
  to toc.ncx navMap) compares as (label, mapped target) multisets. A
  lost nav entry gates; added entries are reported; fragment-only
  differences are re-anchoring, not compared. The ncx body reads from
  the archive directly (it is not a content document the loader keeps).
- **Image multiplicity** (#314): how many manifest items reference each
  distinct image digest, per side. Usage edits are reported, never
  gated; only the bytes themselves gate, as in slice 1.

`--strict` now vetoes any of the new gate classes too, and
`--approve-candidate` binds the whole pass -- text, markup, links, nav,
assets -- to one candidate SHA-256, so a reviewed repair with an
approved loss still passes while any other file refuses. Coverage flags
updated honestly: markup and references moved from "not compared" to
compared-with-coverage; rendering fidelity stays not-compared.

Suite: 1833 tests.

## v1.46.0 (2026-12-28): Multi-document split plans (#292/#316 slice)

A plan may name SEVERAL spine documents: the #292 monolith-
restructuring and #316 spine-restoration slices now execute in ONE
reviewed run instead of one plan per document.

- `bindery plan draft` still drafts one document at a time; the JSON
  schema takes multiple `splits` rows, and `bindery plan check`
  validates them together.
- Plans execute strictly in SPINE ORDER: a plan naming documents out
  of order, or the same document twice, refuses with the reason -- the
  reading sequence is never reordered.
- Each planned document validates exactly as before (sha256 binding,
  context fingerprints, per-boundary approval, named approvers).
- Outputs tie explicitly to their planned document (no stem-prefix
  guessing), fragment references remap across ALL outputs from ALL
  planned documents, and the manifest item and spine itemref fan out
  per document at each original position. Every other archive entry
  stays byte-identical.

The engine still stops at the candidate; install remains the separate
gated conversation.

Suite: 1819 tests.

## v1.45.0 (2026-12-28): Finding deltas and source-bound repair plans (#315)

The repair-evidence issue's seams become a contract:

- **`bindery deltas BEFORE AFTER`**: per-code/severity/occurrence
  finding deltas between two validator records -- RESOLVED, NEW,
  PERSISTING -- with fatal-masking detection: a NEW finding whose
  family had a fatal before is NEW-UNMASKED, because the fatal hid it
  and its reappearance is not a new defect. Bounded rows with truthful
  truncation; identical records delta to persisting, not clean.
- **`bindery repair-plan`**: exports a reviewed plan bound to the
  source sha256, the oracle identity and version, the exact flag
  selection, per-flag expected codes, and per-flag NAMED human
  consent. The module never sets consent itself.
- **`bindery repair --plan`**: gates the repair on that plan before
  any transform runs -- stale bytes, changed oracle or version,
  unplanned flags, or unconsented flags refuse with the reason. The
  plan gate narrows what may run; it changes no default gate, bar, or
  veto.

The consent refusal, stale-plan, unplanned-flag, and fatal-masking
cases are pinned by tests; the gate refusals run before a single
transform touches the book.

Suite: 1815 tests.

## v1.44.0 (2026-12-28): The reviewed split: plan authoring and execution (#290/#291)

The un-parked surgery family's core arrives behind an explicit human
contract:

- **`bindery plan draft`** (#290) drafts a split plan from a
  document's h1-h3 anchors -- every boundary UNAPPROVED, the
  document's first heading excluded (it is the start, not a split
  point; a boundary there would cut an empty first chapter). A human
  edits titles and approves per boundary; there is no approve-all in
  any code path.
- **`bindery plan check`** validates the plan against the exact
  source bytes: sha256 binding, per-boundary context fingerprints
  re-verified against the decoded text, heading-start offsets, named
  approvers. Stale or hand-edited plans refuse with the reason.
- **`bindery split --plan --output`** (#291) executes a validated
  plan into a NEW candidate EPUB: whole-element cuts sharing the
  original head (nothing is ever cut inside an element), fragment
  references remapped to the output that now holds each target --
  including the nav's own links -- the manifest item and spine
  itemref fanned out at the original position, and every other
  archive entry byte-identical. The engine stops at the candidate by
  design; install stays the separate gated conversation.

Slice 1 refuses multi-document plans, reordering, and merges with
stated messages; nav hierarchy rebuilds belong to #316's reviewed
surface. The receipt carries output digests, remap counts, the plan
digest, and the candidate sha256.

Suite: 1800 tests.

## v1.43.0 (2026-12-28): The profile-aware technical quality grade (#288)

`bindery audit quality` grades a book by a versioned rubric over the
audit battery's own single-pass evidence: six weighted dimensions
(archive, structure, content, navigation, presentation, and an optional
validator conformance dimension), each with deduplicated evidence and
reasons, one weighted score, and a letter grade.

The honesty rules: a missing validator record leaves conformance
UNKNOWN and lowers the reported confidence -- never a clean finding;
fatal content (unreadable spine, placeholder/DRM stub floods, corrupt
text) forces F regardless of the average; and four profiles exist so
valid nonstandard books are not punished -- reflowable, epub2-legacy
(an EPUB 2 with an NCX loses nothing for lacking a nav document),
fixed-layout (auto-detected; text-volume penalties suppressed), and
prose-monolith (poetry/reference/technical works: the monolith signal
is advisory, not a penalty). `--profile` overrides are transparent and
recorded. Recommendations name repair, manual review, or re-source;
the envelope is deterministic and digest-bound. Grading is read-only;
--tag is refused in this mode.

Suite: 1785 tests.

## v1.42.0 (2026-12-28): Bounded passage search with evidence locators (#313)

`bindery search QUERY PATH` queries one book's rendered spine text
(read-only, stack-free like inspect) and answers with bounded hit rows:
archive member, spine index, codepoint offsets into the document's
visible text, a bounded context window, and an advisory heading. Every
locator is tied to the searched file's sha256 in the envelope.

The honesty rules do the heavy lifting: "no match" and "did not look"
are different answers -- the coverage block names documents scanned,
skipped undecodable, and never reached because the hit cap stopped the
scan mid-book. Literal substring by default (case-insensitive unless
--case-sensitive), --regex compiles a length-capped pattern (compile
errors are strict usage errors). Bounds: max-hits 1..500 (default 100),
context 1..400 characters (default 120). `--json FILE` carries the
digest-bound envelope with every hit; the human view shows the first 40
plus the coverage footer.

Locators are member + spine index + visible-text offsets; element-id
and DOM-node locators, off-spine documents, and OCR uncertainty classes
are later slices on the same engine (declared in the module and the
spec section so nobody mistakes this slice for the whole issue).

Suite: 1773 tests.

## v1.41.0 (2026-12-28): The restoration-workbench capability contract (#318)

The preservation-architecture issue's first deliverable: the contract, on
the CLI and in the spec. `bindery capabilities [PATH] [--json]` emits one
read-only machine document:

- **Profiles**: declared-version and grammar detection from the loader's
  own evidence (the one-parser rule holds for classification too): the
  `epub2`/`epub3`/`mixed-legacy`/`undecidable` vocabulary, variants for
  fixed layout, scripted content, media overlays and multiple rootfiles,
  contradiction holds (declared 2.0 with a nav document; a legacy guide
  under a declared 3), advisory holds above the 3.3 stable baseline
  (a declared 3.4 CRD never drives edits), and encryption/multi-rootfile
  holds. Unknown is a hold, never a clean bill.
- **The operation x feature impact matrix**: one row per operation,
  DERIVED from the repair registry (a new RepairSpec needs no edit
  here), each naming flag, classification, acceptance bar, feature
  edges, write set, evidence required, and proof instrument; the
  reviewed surgical families (#290/#291/#292/#316/#321) are declared
  inspect-only planned rows with owning issues, required plan
  contracts, and the proof each must carry before it exists.
- **Holds freeze surgery** (as reporting, not enforcement): a scripted
  or overlay hold freezes markup-level edits; an encryption hold
  freezes protected payloads; a multiple-rootfile hold freezes package
  surgery. `effective_classification` downgrades per book and never
  upgrades; the repair engine's gates are unchanged.
- **The fixture plan**: the minimal supported conformance corpus, each
  fixture with a status and an owning test or lane (obfuscated fonts,
  encryption descriptors and the damaged-ZIP case are shipped; the rest
  name their lanes). Fixtures stay synthetic or licensed; no private
  collection content ships.

New contract tests: profile classification over synthetic fixtures,
matrix derivation pinned to the repair registry, the no-upgrade
downgrade direction, and the document shape. The formerly parked
surgery issues (#291, #292, #316, #317, #321) now build against the
shipped contract.

Suite: 1766 tests.

## v1.40.0 (2026-12-28): Add the source/candidate preservation proof (verify verb)

Spine A of the 2026-12-27 ecosystem unlock plan (issue #314, slice 1: the batch shape; slice ownership, scope, and the modify_epub consumption bridge decided with Brandon, 2026-12-28). Validator counts and resolved-spine counts never proved unchanged reading content; the new `bindery verify SOURCE CANDIDATE` verb reports what a derived copy actually did to it, and `--strict` turns loss into a refused candidate.

- **Ordered text alignment.** Every spine document's block-level text becomes a comparison unit in spine order (text never crosses a block boundary; inline markup is transparent, which is why markup semantics are explicitly a later slice and reported as coverage, not proof). `<pre>` blocks compare byte-exact so interior whitespace damage cannot hide; prose blocks compare on collapsed inner whitespace. Alignment is patience-style: unique-block anchors pin the spine and difflib settles the gaps, so chapter-length books stay fast. Content that moved between files is not loss; split/merge (deleted and inserted runs whose collapsed joins agree) and matched-but-swapped content (matched pairs outside the longest increasing subsequence) report as restructured/reordered rather than lost.
- **Asset inventory.** Every image-format entry on both sides is hashed; missing, added, and changed entries are named. Cover-marked entries (EPUB 2 `meta[name=cover]` and EPUB 3 `cover-image`, resolved to archive members) are reported separately: cover resize/replacement is a reviewable change, strict gates only on noncover missing images.
- **Package metadata** (title, creator, language, identifier, EPUB version) compares as strings and reports, never gates.
- **Strict gate and digest binding.** `--strict` exits 1 on a loss verdict; `--approve-candidate SHA256` binds the pass to one exact candidate digest, so an approval cannot stretch to a different file (the reviewed-watermark case). Verdicts: identical / loss / changed. Exit contract: 0 compared with no unapproved loss, 1 strict loss or an incomparable file, 2 usage.
- **Surface.** Stack-free like inspect (the 3.12/3.13 core install runs it), read-only, never prompts; bounded human summary on stdout, `--json FILE` writes the digest-bound envelope with full coverage flags (unit-budget truncation named, markup semantics and rendering fidelity declared not-compared). spec.md gains the Verify subcommand section; README quick start gains the verify line.
- **Tests:** 14 new: identical books, the same-count changed chapter (the issue's core complaint), lost paragraph under strict and non-strict, split and merge restructures, swapped paragraphs reporting reordered, byte-exact pre whitespace, content moving between files, missing noncover image gating, cover resize reported not gated, metadata differences reported, the approved-digest pass plus a different candidate still refusing, usage and refusal exits, and the JSON envelope's digest binding.

Spec: the new Verify subcommand section carries the compare contract; the README quick start gains the verify line; roadmap re-sequenced (2026-12-28 design decision: the proof precedes expanded surgery and the modify_epub bridge).

Suite: 1752 tests.

## v1.39.0 (2026-12-27): Adopt cquarry write recovery, preservation receipts and the OPF identity signal

bindery-cli rides cquarry 3.6/3.7's write-journal and evidence surfaces
natively now. The dependency floor rises to `cquarry>=3.6.0`, and the lock
refreshes to cquarry 3.7.0 and vir-tui 2.10.0 (the control-neutralization
rendering rides along).

- **Catalog-write recovery.** A catalog install that cquarry refuses over an
  unresolved write journal is a clean diagnosed refusal, never a traceback
  and never a fallback write: a pending journal holds deferred file
  operations for the book, and saving bytes underneath one could desync the
  replay. The refusal carries cquarry's read-side plan and names the new
  `bindery library --recover` / `--acknowledge-held TX` surface. The dry run
  lists every interrupted journal with its verdict; `--recover --apply`
  replays the journals classified as converged; a held record is never
  replayed automatically and stays until `--acknowledge-held TX --apply`
  releases exactly that record after a person has read it.
- **Preservation receipts.** `--receipts LEDGER.jsonl` (with
  `--install-to-calibre`) appends one `cquarry.preservation` receipt per
  committed install: `repair` for a replaced catalogued EPUB with the prior
  and repaired SHA-256 digests, `format_created` for a registered stray with
  the accepted candidate's digest, each carrying the book and library UUIDs,
  bindery's tool identity, and the completion instant. A batch that rolls
  back never becomes a receipt, and ledger trouble warns without failing the
  install it describes.
- **The OPF identity signal.** `inspect`'s graph carries the sidecar's
  declared Calibre book id, read through `cquarry.opf`'s grammar so the
  ecosystem shares one parse: the identity signal cquarry's recovery scan
  uses to detect copied sidecars. The key is always present; the value is
  honest about absence (no declaration, an unparseable OPF, or the stack-free
  3.12/3.13 leg).

Spec: the native-install and metadata-db-doors sections carry the recovery
contract, and the inspect section the identity evidence line.

Suite: 1738 tests.

## v1.38.0 (2026-12-27): Add the shared EPUB inspection graph and chapter-boundary detection

The first two read-only foundations of the restoration-workbench program: an
authoritative per-book structure report, and the chapter census the reviewed
split workflow will plan from.

- `bindery inspect PATH` (#312) reports one book's structure as pure
  evidence, bound to the file's sha256: every container rootfile, the full
  manifest with resolution states, spine itemrefs with linear flags, the nav
  and NCX hierarchies as nested label/target trees, per-document heading
  outlines, and every outbound reference (links, images, stylesheets, nav,
  NCX, guide) with its resolution state, plus orphans, unlisted entries,
  duplicates, and a coverage block naming what could not be parsed. Nothing
  in it is a verdict: a damaged book is inspected like any other, and its
  damage is evidence. `--json` prints the machine envelope; bounded list
  sections carry explicit truncation flags and truthful counts, while the
  spine and per-document rows stay complete.
  The verb is stack-free, so the 3.12/3.13 core install runs it.
- `bindery audit chapters` (#289) joins the analyzer registry as the
  chapter-structure census, advisory by contract like completeness. It
  dedupes the nav and NCX tables of contents into one logical-anchor census
  (an EPUB 3 book describes its chapters twice), reports the mappings the
  evidence shows (documents carrying multiple chapter targets, sections
  spanning documents, ToC depth, the largest document with its target
  count), and derives the boundary candidates: chapter-grammar headings
  (`Chapter 12`, `XII`, `Prologue`) no navigation entry addresses. A
  no-fragment target names the top of its document by convention, so it
  lists that document's first heading; later grammar headings there are the
  split-plan evidence. In `audit --json` the `chapters` verdict carries the
  full census under `result`, the one structured verdict; every other
  verdict keeps its exact shape.
- Both build on one new structural parser (`_graph.py`), per the one-parser
  rule recorded in the programmer contracts; the loader now retains every
  container rootfile for the graph. Planned next: #313 + #288, then #290 +
  #315; the surgical half parks behind #318's contract.

Suite: 1716 tests.

## v1.37.0 (2026-12-26): Expand encoding, entity, NFC, URI, and missing-script repairs

Five opt-in repairs covering unavailable local scripts, CSS and XHTML charset
encoding, missing-semicolon named entities, EPUB 2 Unicode NFC normalization,
and extended RFC 3986 URI encoding plus corroborated external link recovery.

- `--fix-missing-scripts` repoints a local `<script src>` pointing to an
  absent archive member when a unique `.js`/`.mjs` member shares the basename
  elsewhere in the archive, or removes the element only when it is strictly
  empty, executable JS/module, carries no `id`/`xml:id`/`role`/`integrity`/
  `nonce`, no fallback content, no comments, and no remote or ambiguous URL.
  On EPUB 3, re-evaluates `properties="scripted"` via `prune_stale_scripted`
  so live scripts, forms, or event handlers keep the declaration while
  now-inert documents drop it (issue #304).
- `--fix-charset-encoding` transcodes standalone `.css` files with verified
  UTF-16 BOMs or declared legacy single-byte `@charset` encodings
  (`iso-8859-1`, `windows-1252`, `latin1`, `us-ascii`) to UTF-8 with
  round-trip verification (refusing ambiguous non-ASCII UTF-8 bytes under
  legacy labels and never emitting U+FFFD), and reconciles stale legacy
  `<meta charset>` and `<meta http-equiv="Content-Type">` labels in verified
  UTF-8 XHTML documents to `utf-8` (issue #305).
- `--fix-unterminated-entities` runs before bare-ampersand escaping to recover
  unambiguous legacy HTML named entity references missing a trailing `;` at
  safe boundaries in text and non-URL attributes, converting them to XML-valid
  numeric character references or XML predefined entities while refusing DTD
  internal subsets, protected spans, word prefixes, `=`-followed attribute
  references, and URL query strings (issue #306).
- `--normalize-epub2-nfc` applies Unicode NFC canonical normalization on
  EPUB 2 packages (inert on EPUB 3) strictly to verified XHTML prose text
  nodes, safe SVG `<text>`/`<tspan>`/`<title>`/`<desc>` elements, and
  human-readable OPF Dublin Core metadata, preserving identifiers, hrefs,
  code/pre, scripts, styles, comments, CDATA, entity syntax, and leading
  combining marks (issue #307).
- `--fix-uri-refs` percent-encodes disallowed literal RFC 3986 path characters
  (`{`, `}`, `|`, `^`, `` ` ``, `\`, `<`, `>`, `"`) in local OPF, NCX, XHTML,
  SVG, and CSS references when the archive member uniquely exists and decoding
  preserves the exact path, and recovers clearly malformed external `<a href>`
  destinations when the anchor's visible label independently corroborates the
  exact address (email-as-HTTP to `mailto:`, or swept-up trailing sentence
  punctuation omitted by the visible URL label) (issue #308).

Suite: 1675 tests.

## v1.36.1 (2026-12-26): Deduplicate resolved EPUB paths in fast-sweep

`fastsweep.run` now deduplicates expanded and resolved EPUB paths while
preserving first-seen order, matching `run_comparison`. Repeated path entries
and symlink aliases in `--from-file` lists are sent to EPUBCheck once instead
of duplicating audit rows, missing-book warnings, or per-code book and
occurrence totals in `--mode extract --summary`. Distinct files that share a
basename continue to count separately, and multiple findings inside one book
retain their full occurrence counts.

Thanks to @baoxiaohanly-cmd for the fix, specification update, and regression
test (PR #340).

Suite: 1668 tests.

## v1.36.0 (2026-12-26): Repair SVG casing, XHTML language/direction, nested lists, and legacy markup

Four opt-in markup and attribute repairs covering SVG and fixed-layout
viewport casing, XHTML/SVG language and direction consistency, malformed
nested lists, and narrowly invalid legacy attributes.

- `--fix-svg-casing` restores recognized camelCase SVG element and attribute
  names (`viewBox`, `preserveAspectRatio`, `linearGradient`, `clipPath`,
  filter primitives, and peers) in both standalone `.svg` documents and
  inline `<svg>` subtrees, and normalizes a single non-lowercase
  `<meta name="VIEWPORT">` tag on EPUB 3 fixed-layout XHTML documents when
  explicit `width` and `height` dimensions are already present. Lookalikes in
  non-SVG namespaces, canonical attribute collisions, scripted documents,
  CSS-selected names, and ambiguous multiple viewport records stay untouched
  (issue #296).
- `--fix-lang-dir` repairs version-aware XHTML and SVG language and direction
  attributes: lowercases case-only invalid `dir` values (`ltr`/`rtl` on
  EPUB 2; `ltr`/`rtl`/`auto` on EPUB 3), removes empty disallowed
  `xml:lang=""`/`lang=""` on EPUB 2 when no ancestor sets a language to reset,
  promotes valid bare `lang` to `xml:lang` on EPUB 2, and synchronizes paired
  `lang`/`xml:lang` on EPUB 3 when one value is valid BCP 47 and the other is
  empty. Intentional language resets, conflicting populated pairs, scripted
  documents, and CSS-selected attributes stay untouched (issue #300).
- `--fix-nested-lists` attaches malformed direct-child `<ol>`/`<ul>` sub-lists
  inside another list to their immediately preceding `<li>` sibling by moving
  `</li>` past the consecutive sub-list run, preserving attributes, comments,
  IDs, and numbering. Orphan sub-lists, self-closing `<li/>`, scripted
  documents, and stylesheets using structural list selectors or CSS list
  counters are refused (issue #301).
- `--fix-legacy-attrs` removes `target` on non-link `<a>` elements (and EPUB 2
  `<a>` elements), removes invalid `is` attributes on EPUB 2 (and
  non-hyphenated `is` on static EPUB 3), strips `xsi:*` schema validation
  hints from XHTML nodes, normalizes obsolete
  `<meta name="Adept.resource" value="...">` to `content="..."` (refusing
  conflicting values), drops EPUB 2 `<wbr/>` only at whitespace, punctuation,
  or element boundaries, and removes `<body link/vlink/alink>` only when the
  document has no links (issue #302).

Suite: 1667 tests.

## v1.35.0 (2026-12-26): Add CSS syntax, legacy EPUB 2 CSS, and missing CSS image repairs

Three opt-in stylesheet and inline-style repairs covering CSS syntax recovery,
equivalent EPUB 2 CSS normalization, and missing local CSS image and inline
font-face references.

- `--fix-css-syntax` normalizes malformed initial UTF-8 `@charset`
  declarations on standalone stylesheets (keeping non-UTF-8 encodings
  untouched) and closes provably unterminated CSS rule or nested at-rule
  blocks at EOF in standalone stylesheets and inline `<style>` elements.
  Unterminated strings, comments, or URLs, stray closing braces, unbalanced
  parentheses or brackets, and truncated trailing declarations are refused
  (issue #293).
- `--fix-legacy-css` normalizes provably equivalent CSS constructs on EPUB 2
  packages (inert on EPUB 3) across standalone stylesheets, inline `<style>`
  blocks, and inline `style` attributes: CSS3 double-colon
  `::before`/`::after`/`::first-line`/`::first-letter` pseudo-elements to
  single-colon CSS 2.1 syntax, CSS3 named colors outside CSS 2.1's 17-color
  table to exact hex values, redundant `currentColor` tokens inside
  `border`/`outline` shorthands when width or style tokens remain,
  unreferenced prefixed top-level `@namespace` statements, and obsolete CSS
  Fonts Level 4 descriptors inside `@font-face`. Vendor extensions,
  meaningful RTL declarations, cascades, comments, and strings stay untouched
  (issue #294).
- `--fix-css-images` recovers missing local CSS image URLs in
  `background-image`, `background`, `list-style-image`, and `list-style`
  across standalone stylesheets, inline `<style>` blocks, and inline `style`
  attributes when a unique case-insensitive raster or SVG image exists
  elsewhere in the archive; otherwise replaces only the dead `url(...)` layer
  with `none` (or removes only the dead URL token in shorthand) while
  preserving multilayer alignment, positions, repetitions, colors, and
  fallbacks. Remote URLs, `data:` URLs, live undeclared assets, ambiguous
  basenames, masks, filters, cursors, and `content:` URLs stay untouched.
  Also extends proven dead `@font-face` stripping to inline `<style>` blocks
  while preserving `local()` and usable alternative sources (issue #295).

Suite: 1656 tests.

## v1.34.0 (2026-12-26): Expand OCF, OPF metadata, media type, and version-grammar repairs

Four opt-in package and container repairs covering Dublin Core lexemes and
empty optional elements, byte-verified media types, OCF archive hygiene, and
cross-version OPF grammar.

- `--fix-opf-metadata` removes truly empty optional `<dc:*>` elements while
  preserving required fields, Unicode whitespace such as NBSP, and elements
  carrying IDs or semantic attributes, normalizes equivalent UTC suffixes
  (`+00:00`, `-00:00`, `+0000`, `-0000`, `z`) to `Z` on EPUB 3
  `dcterms:modified`, and normalizes `_` to `-` in `dc:language` when the
  result is valid BCP 47 syntax (issue #299).
- `--normalize-media-types` verifies manifest member bytes and updates
  mismatched `media-type` declarations for well-formed XHTML (including
  extensionless and non-spine resources), conclusive raster PNG/JPEG/GIF
  images with stale extensions (without renaming files), and nonpreferred
  legacy font MIME types on unobfuscated fonts. Fallback chains, external
  URLs, obfuscated fonts, and malformed HTML stay untouched (issue #309).
- `--fix-ocf-hygiene` removes unreferenced manifest items pointing to
  `mimetype` or `META-INF/*`, omits genuinely empty optional ZIP directory
  entries (`PKG-014`), and strips an erroneous leading `/` on
  `META-INF/container.xml` `rootfile full-path` attributes when the relative
  path uniquely names an archive member (issue #310).
- `--fix-version-grammar` strips redundant EPUB 3 attributes from EPUB 2 OPF
  packages (`properties="cover-image"` when `<meta name="cover">` already
  names the item, and `page-progression-direction="default"` on `<spine>`
  while keeping `rtl`/`ltr`), and recovers missing or unrecognized package
  versions (never OEB 1.x) only when package structure unanimously proves
  `2.0` or `3.0` (issue #311).

Suite: 1648 tests.

## v1.33.0 (2026-12-26): Complete NCX, package identifier, and empty navigation repairs

Three opt-in repairs for deterministic NCX wiring, missing package identifier
recovery, and strictly empty optional navigation containers.

- `--fix-ncx-structure` completes missing NCX `version="2005-1"`, generates
  unique IDs for `navPoint`, `pageTarget`, and `navTarget` elements missing
  one, renames unreferenced duplicate NCX IDs (first occurrence keeps its
  name), inserts a missing `dtb:uid` meta into `<head>` when a unique OPF
  identifier is known, and repairs a missing, dangling, or non-NCX
  `<spine toc>` attribute when the manifest declares one NCX item. Conflicting
  multiple `dtb:uid` declarations are left for human review (issue #297).
- `--recover-uid-from-ncx` restores a missing or empty package
  `<dc:identifier>` verbatim from the sole associated NCX document's `dtb:uid`
  value. Existing nonempty identifiers, encrypted or signed archives, multiple
  container rootfiles, multiple NCX candidates, and conflicting spine targets
  are refused (issue #298).
- `--prune-empty-nav` removes strictly empty optional EPUB 3 navigation
  sections (`landmarks`, `page-list`, `loa`, `loi`, `lot`, `lov`) in the
  navigation document and strictly empty OPF `<guide>` containers. The
  mandatory `toc` nav, visible headings, IDs, comments, and live entries stay
  intact (issue #303).

Suite: 1637 tests.

## v1.32.3 (2026-12-26): Move page cover declarations to their image

`--fix-cover` now corrects a cover declaration that names the cover page.

Before v1.32.2 the repair itself could write such a declaration, and some
publishers do too. It names a real manifest item, so the repair left it alone.
It now moves to the image when the page shows exactly one, and stays as it was
otherwise.

Suite: 1623 tests.

## v1.32.2 (2026-12-26): Keep cover declarations on the image

`--fix-cover` no longer points a cover declaration at the cover page.

A dangling `<meta name="cover">` often carries the image's file name where an
id belongs. Bindery followed the guide instead, which usually names an XHTML
page, so tools that read the declared cover found no image (issue #331).

- The repair now uses the image the declaration names, then the image the guide
  names, then the only image on the cover page.
- When those do not settle on one image, the declaration is left as it was. It
  is still removed when nothing names a file in the manifest.

Suite: 1621 tests.

## v1.32.1 (2026-12-26): Split the audit module and unify shared helpers

The audit is easier to work on, and a few helpers that had drifted apart now
agree.

- `audit.py` keeps the runners and the analyzer registry. Book loading, the
  analyzers and the report text moved to private `_audit_*` modules, and the
  names that other code uses are still available from `bindery.audit`
  (issue #257).
- One resolver finds the file an href names, for the spine, contents, cover
  and image checks. An image reference with an entity in it, such as
  `a&amp;b.png`, now resolves in the image-page audit.
- `audit content` decodes character references, so text written as numeric
  entities is judged by its real script.
- `library --id` and `audit --id` share one parser, and a catalogue problem
  during `--install-to-calibre` has one fallback.

Suite: 1614 tests.

## v1.32.0 (2026-12-26): Add bounded iterative repair

A stubborn book no longer loses all its good repairs to one bad one.

- `repair` and `library` accept `--iterative`. When the combined repair is
  rejected, still has fatals, or gains nothing while errors remain, Bindery
  tries each enabled flag by itself on the best version so far and keeps every
  one that passes the gate. A flag that failed is tried again after another one
  has changed the book (issue #275).
- The result must also pass the gate and the spine checks against the original
  book. The run is limited to 24 validations and 15 minutes per book, never
  tries a flag that was not enabled, and costs nothing when the combined repair
  is accepted.
- The JSON record lists each attempt with its counts, its fixes, the reason for
  a refusal and the validator finding, and says why the run stopped.

Suite: 1614 tests.

## v1.31.0 (2026-12-26): Expose validator codes, epubveri evidence and accessibility metadata states

Reports now say more about what a validator found and which repair to try.

- `repair --evidence` works with epubveri. The finding comes from the report
  the gate already read, so no extra validation runs (issue #254).
- Each repair declares the EPUBCheck codes it can clear. `--help-json` lists
  them as `codes`, and the repairs reference ends with an index by code. The
  codes were measured with EPUBCheck 5.4.0, and a test keeps the README table
  in agreement (issue #255).
- `audit a11y` names each of the four EPUB Accessibility properties that the
  package leaves out or declares empty. The EPUB 2 spelling now counts, an
  empty declaration no longer does, and a link to another host written as
  `//example.com` is no longer reported as root-absolute (issue #256).

Suite: 1597 tests.

## v1.30.0 (2026-12-26): Repair EPUB 3 landmarks, body roles and dead guide targets

Three EPUB 3 and package repairs for elements that name something twice, in
the wrong place, or not at all.

- `--prune-invalid-guide-refs` also removes a guide reference to a file that
  is in neither the manifest nor the book. It stays when a file of the same
  name is elsewhere in the book. Any guide prune now removes a guide that it
  empties (issue #269).
- `--dedupe-landmarks` removes a landmark that repeats an earlier one in the
  same list. Entries with a different target, type, label or attribute stay
  (issue #281).
- `--fix-body-role` moves a section role such as `doc-dedication` from an
  EPUB 3 body, which cannot carry it, into the `epub:type` of the same name
  (issue #282).

An `aria-labelledby` on a navigation list is kept. EPUBCheck 5.4.0 rejects it
in the navigation document and accepts it everywhere else, and HTML allows
both. Removing it would take the list's name from screen readers, so the
documentation now lists it as a validator finding to leave alone (issue #283).

Suite: 1594 tests.

## v1.29.0 (2026-12-26): Repair legacy EPUB 2 attributes without losing presentation

EPUB 2 books converted from old HTML carry markup that XHTML 1.1 dropped.
These repairs replace it with the same look instead of deleting it.

- `--convert-legacy-markup` turns `strike`, `s` and `u` into a styled
  `span`, `hidden` into `display: none`, `<br clear>` into the CSS `clear`,
  and an anchor's `name` into its `id`. It removes a `type` from elements
  that have no such attribute, and `start` from a list that starts at 1. A
  conversion is skipped when a stylesheet could show the difference (issues
  #280, #285, #287).
- A list that starts at any other number keeps its `start` and its
  validator error. EPUB 2 readers do not count reliably in CSS, and a wrong
  number is worse than an invalid attribute.
- `--strip-epub3-attrs` also removes an `epub:prefix` that no attribute
  uses any more (issue #271).
- `--fix-opf-dates` corrects the separator between a `dc:date`'s date and
  time. The date, the time and the offset never change (issue #287).

Suite: 1586 tests.

## v1.28.0 (2026-12-26): Repair EPUB 2 body-level inline content and nested anchors

Three opt-in repairs for inline content and anchors that EPUB 2 and XHTML do
not allow where converters leave them. Text and reading order never change.

- `--wrap-body-inline` puts a `div` around text and inline elements placed
  directly in an EPUB 2 body (issue #273).
- `--strip-empty-body-anchors` removes anchors there that have no
  attributes, no content and no text beside them (issue #270).
- `--fix-nested-anchors` separates a link from a target nested with it: the
  target becomes a `span` with the same id. Two links are never merged
  (issue #274).

All three read the book's stylesheets first and leave a document alone when
the change could show, or when it contains a script.

Suite: 1579 tests.

## v1.27.0 (2026-12-26): Repair unclosed inline elements and bare XHTML fragments

Two more fatal parse errors that can be repaired without guessing, each
behind its own flag (issue #267).

- `--fix-unclosed-inline` ends a formatting tag where its block ends
  (`<p><b>Text</p>`), and moves one that crosses its only block inside that
  block (`<i><p>Text</i></p>`). Links are never closed this way, and the
  document is left alone when a later end tag could be the missing one.
- `--wrap-bare-xhtml` puts the declaration, DOCTYPE, head and body around a
  manifest XHTML file that holds body markup and nothing else. It reads the
  file before the core pass, so no leading text can be lost.

The omnibus from the report goes from 2 fatals to none.

Suite: 1571 tests.

## v1.26.4 (2026-12-26): Correct the manual, contracts and PyPI links

The manual, the contracts and the package page, corrected against the code.
No behavior changes.

- Links and images in the README are absolute, so the PyPI page no longer
  sends readers to files that do not exist there. The package now lists
  its product page, documentation and issue tracker beside the repository
  and changelog, and a test keeps relative links out (issue #276).
- The README covers `--evidence`, says that cquarry also handles the two
  opt-in library writes, and describes the full `run phase1` audit. The
  spec gains the missing `a11y` analyzer, `--bisect-on-reject`, `--quiet`
  and help-surface lines, the catalogue refusal for `audit --json`, and the
  plugin's full module list. The audit guide names every check that feeds
  `--tag` (issue #252).
- The contributor docs drop removed symbol names, a bug that was already
  fixed, local paths, and a decision listed twice (issue #253).

Suite: 1564 tests.

## v1.26.3 (2026-12-26): Balance nested span unwrapping and check sweep options up front

Three failures that a run could only discover at the end, or by damaging the
document it was repairing.

- `--unwrap-block-in-inline` pairs tags with a stack walk. The old pattern
  could take an inner `</span>` for the outer one, which left nested
  documents unparseable and the repair rejected. Nested spans now unwrap in
  one pass and the result does not change on a second run. The span's `id`
  moves to its block instead of disappearing. A span whose tags cross, or
  whose block already has an id, is left alone (issue #286).
- `library`, `observe`, `fast-sweep`, `run phase1` and `run phase3` refuse a
  report destination that is a directory, has no parent, or is not writable
  before they measure any book. `observe` also checks for the `epubcheck`
  command its preview needs. `library` still writes `--json` when
  `--manual-list` fails, and both text reports now replace their file whole.
  `fast-sweep` refuses a directory combined with `--from-file`, and its
  epubveri budget grows with the book as the repair gate's does (issue #250).
- `audit` reports usage errors before it checks whether Calibre is running,
  and audits a repeated `--id` once. Its `ERROR:` lines move from stdout to
  stderr, like every other command's (issue #251). A script that read them
  from stdout needs to read stderr.

Suite: 1562 tests.

## v1.26.2 (2026-12-26): Refuse repairs on signed or contradictorily encrypted books

A repair could rewrite a signed book, or one whose `encryption.xml` covered
its chapters. Only `--rewire-package-uid` looked at the descriptor, and the
audit called any entry benign once it was declared under a font-obfuscation
algorithm, even when the entry was a chapter (issue #320).

- Repair now reads both descriptors before it creates a candidate. A signed
  book, a malformed descriptor, a non-font algorithm, or a font algorithm on
  something that is not a font is refused with a `protected:` summary. This
  holds for `repair`, `library`, the run verbs, and the Calibre plugin, and
  no flag overrides it.
- Books that only obfuscate their fonts are still repaired. Those fonts now
  keep their archive names under `--encode-url-spaces` and the other
  renames, because `encryption.xml` names them by path. The package
  identifier is their key, so `--fix-unique-identifier` joins
  `--rewire-package-uid` in standing down.
- `bindery audit` reports the contradiction as CONFLICT, which fails the run.
  A signed book, or a readable entry declared encrypted, is an advisory.

Nothing is decrypted, and no descriptor is edited or removed.

Suite: 1550 tests.

## v1.26.1 (2026-12-26): Bind library installs to the bytes that were validated

An apply could replace a book with a repair of bytes that were no longer
there. The run measured the live file, built a candidate from it, and took
the digest it handed to cquarry at install time, which only proved what was
on disk at that moment. A file swapped during a long sweep was overwritten
by a repair of its earlier contents, and its new bytes could be filed as the
author original.

- Each book is copied to a private snapshot first. The repair, both oracle
  measurements, and the spine check read that snapshot, so they always
  describe the same bytes (issue #319).
- Backups, in-place replacement, and every `--install-to-calibre` route
  check the reviewed source digest and the accepted candidate digest before
  anything moves. A mismatch is an `error` record: the book and its backups
  are untouched and the candidate is kept in a named temporary directory.
- A `--sweep` measurement is reused only while the book still matches the
  digest it was taken from. An `--audit` CSV carries no digest, so it still
  selects books, but the gate measures each candidate's source again. That
  costs one more validator run per repaired book on that route.
- The JSON records gain `source_sha256` and `candidate_sha256`.
- The Python 3.14 `cquarry` floor rises to 2.21.0 for its staged candidate
  check, which `replace_format_file` and `add_format_file` now receive
  (issue #324).

The checks do not lock out other writers. A change that lands between the
last check and the rename is not detected.

Suite: 1538 tests.

## v1.26.0 (2026-12-24): Structured doctor diagnostics and automation quickstart

`bindery doctor --json` emits a single versioned diagnostic object while
retaining the default text renderer and exit-zero diagnostic contract.
Both renderers share one discovery snapshot: tool and validator availability,
Java/JAR readiness, optional html5lib, Python stack tier, library discovery,
and per-capability prerequisites. Unknown measurements remain null.
Explicit EPUBCHECK_JAR works for discovery without a launcher.

The automation quickstart documents read-only previews, structured reports,
exit contracts, and consent before lossy flags, validation bypass or writes.
Version probes ignore JVM option preambles rather than misreading them as
version strings or exposing their contents; the text renderer does not
claim the batch tools are ready when the JVM prerequisite is unmet.

Thanks to @bhumika-231206 (Bhumika Gupta) for the implementation, documentation
and regression tests (PR #279, issue #277).

Suite: 1531 tests.

## v1.25.7 (2026-12-24): Fix atomic replacement of long filenames

`atomic_replace` now uses a short, hashed temporary filename beside the
book when appending `.bindery.tmp` would exceed the 255-byte filename
limit. Repairs to valid long filenames no longer fail with `Errno 36`;
short names retain the existing temporary name. Same-directory atomic
replacement, mode preservation, fsync and failure cleanup are unchanged
(issue #266). Regression tests cover both path selection and actual
on-disk replacement.

Thanks to @nobody-fullstack for the fix and regression tests (PR #268).

Suite: 1515 tests.

## v1.25.6 (2026-12-22): Fix audit URI, tocdrift, and duplicate-entry reporting; bump vir-tui floor

Audit correctness fixes, internal dead-code cleanup, and a `vir-tui` floor
bump:

- `audit.load_book` percent-decodes and path-normalizes `encryption.xml`
  `CipherReference` URIs so encoded and `./`-prefixed entries match archive
  members, and restricts `Book.obfuscated` to members actually present in
  the archive. `analyze_tocdrift` resolves NCX and EPUB 3 nav link targets
  relative to each document's own directory (preserving `#fragment`) so
  cross-directory packages no longer report false drift. `_corrupt_verdict`
  surfaces standalone duplicate ZIP entries (`dup_entries > 0` with zero
  CRC damage) as a non-flagging `ADVISORY` and appends the duplicate note
  when paired with `OBFUSCATED` (issue #246).
- Removed three unused internal surfaces: the dead `audit._dir_dispatch`
  shim (pinning `audit._ANALYZERS` directly in tests), the unused
  `USE_COLOR` export in `bindery._ui.__all__`, and the unreachable
  `except ET.ParseError:` handler in `audit.load_book` (issue #258).
- Raised the Python 3.14+ `vir-tui` floor from `>=2.6.0` to `>=2.8.0` in
  `pyproject.toml` and relocked `uv.lock`, picking up automatic ASCII
  locale fallback, hacker header/summary fixes, and PEP 561 typing while
  keeping the 3.12/3.13 stack-free core unchanged (issue #262).

Suite: 1513 tests.

## v1.25.5 (2026-12-22): Fix OPF pass ordering, comment shielding, and transform edge cases

Repair-core correctness fixes across `epub.py` and `transforms.py`, plus CI
and release workflow dependency bumps:

- `_rewrite_opf` now runs XML-parseability and version-normalization passes
  (`fix_comment_double_hyphen`, `fix_unbound_prefixes`, `fix_package_version`)
  before `ET.fromstring`-based structural passes (`rewire_package_uid`,
  `prune_orphaned_spine`, `recover_auxiliary_spine`, `prune_package_self_refs`,
  `prune_stale_scripted`), and `_read_repair_profile` applies the same
  pre-pass (plus `strip_empty_identifiers` before `fix_unique_identifier_wiring`)
  so combined OPF and NCX repairs converge in a single pass (issue #243).
- OPF and NCX transforms (`declare_missing_manifest_items`, `sync_ncx_uid`,
  `ncx_uid_mismatch`, `fix_ncx_ids`, `fix_pagelist_class`, `fix_opf_scheme`,
  `strip_page_map`, `prune_missing_manifest_items`, `prune_dead_spine_items`,
  `prune_invalid_guide_refs`, `fix_manifest_item_properties`,
  `strip_stub_manifest`, and `collect_undeclared_resources`) now mask or skip
  XML comments and CDATA spans instead of inserting into or rewriting inside
  commented-out markup (issue #244).
- Fixed five surgical transform edge cases (issue #248):
  `strip_missing_file_hrefs` and `strip_missing_media_refs` walk attributes
  with `walk_attrs` and preserve original tag-name casing; `_resolve_href`
  strips surrounding whitespace before URL scheme detection and
  `_local_archive_path` rejects exact `".."`; `fix_id_colons` tracks taken
  IDs so colliding invalid IDs receive unique deterministic names synced to
  same-document fragments and IDREFs; `fix_missing_title` scopes its existing
  `<title>` check to `<head>` and excludes self-closing `<svg/>` from SVG
  masking; and `strip_broken_tags` clears adjacent broken tags in one
  idempotent pass.
- Updated GitHub Actions pins in CI and release workflows:
  `softprops/action-gh-release` 3.0.5 to 3.0.6 (PR #234) and
  `actions/setup-java` 5.7.0 to 6.3.0 (PR #235).

Suite: 1508 tests.

## v1.25.4 (2026-12-22): Harden archive, oracle, and evidence handling

Six stability and diagnostic fixes across archive reading, oracle launchers,
phase-1 decisions, and the test suite:

- Corrupted DEFLATE streams (`zlib.error` and `EOFError`) are caught across
  `epub.py` and `cli.py` safe-read paths: `spine_resolution` fails open with
  `None`, `ncx_uid_mismatch` returns `False`, `bindery repair` exits 1 with
  one clean stderr line and a JSON error record, and `bindery library`
  classifies damaged books as `unreadable` (`corrupt_entry`) instead of
  aborting or filing them as oracle crashes (issue #242).
- `bindery repair --evidence` requests and reads the rejected candidate
  (`after`) measurement instead of the source (`before`), passes `evidence`
  through the warm EPUBCheck daemon (`FastDaemon`), and declares `evidence`
  on `RepairRecord` (issue #236).
- Static EPUBCheck launcher JAR discovery supports double-quoted,
  single-quoted, and backslash-escaped paths containing spaces while still
  rejecting dynamic shell command substitutions (issue #238).
- Subprocess invocations in `validate.py`, `observe.py`, `fastsweep.py`,
  `_oracle_launcher.py`, and `plugin/__init__.py` force UTF-8 encoding with
  replacement (plus `-Dfile.encoding=UTF-8` and UTF-8 stdin decoding on the
  JVM runners). The Calibre plugin strips whitespace around `epubcheck_path`
  and passes `path.absolute()` to `epubcheck` (issue #247).
- `_phase1_decisions` scopes watermarked pending counts to `accept` and
  `partial` outcomes so rejected, equal, or errored watermarked books no
  longer emit bogus `apply_lossy` consent decisions (issue #245).
- Added direct unit tests for `first_finding` and `--evidence`, isolated
  ambient `XDG_CONFIG_HOME` and `EPUBVERI_BIN` in `tests/test_cli.py`,
  verified `find_epubcheck_jar()` inside JVM-gated test guards, and fixed
  direct-module `tests.test_library` imports (issue #249).

Suite: 1502 tests.

## v1.25.3 (2026-12-22): Preserve embedded media and XML literals during watermark removal

`--strip-watermarks` refuses stamp links that carry embedded media and
keeps their contents intact for manual repair. Watermark scans skip
comments and CDATA, and wrapper removal preserves those spans byte for
byte (issue #240).

Suite: 1486 tests.

## v1.25.2 (2026-12-22): Preserve DTD entities and repair spaced void tags

The default entity repairs check for a DOCTYPE internal subset before
splitting around comments and CDATA, so they preserve DTD-defined
entities throughout the document (issue #239). The void-tag repair
normalizes a slash with whitespace before `>` to a single `/>` and
preserves slashes in quoted attributes (issue #241).

Suite: 1482 tests.

## v1.25.1 (2026-12-22): Protect the Calibre catalog from fast-sweep output

Fast-sweep refuses either output destination when it points to the scanned
library's `metadata.db`, including symlinks and hard links (issue #237).
The check runs before validator setup. The root, input list, list entries,
and both outputs now expand `~` consistently.

Suite: 1480 tests.

## v1.25.0 (2026-12-20): Bounded validator evidence on rejected repairs

A rejected single-book repair carries counts and a fix summary but no
candidate location: identifying which chapter or package member needs
manual work meant re-running the oracle by hand and diffing message lists
(issue #226's forensics, and #21 before it).

The opt-in `--evidence` flag (requires validation) adds one bounded
`evidence` field to the reject record: the oracle's first FATAL or ERROR
finding from the measurement the gate rejected against, carrying its code,
severity, the archive member, and a positive line when available. The code
is the stable part, so a finding without a usable location still answers
with a null member; a counts-only measurement (the summary-regex fallback,
or a JSON document without messages) and the epubveri oracle, whose
evidence starts unavailable, both record null. The field rides the
already-selected oracle measurement: no second oracle run, no gate
arithmetic change, the record's other fields are unchanged, and no
rejected candidate is ever retained. The existing `--bisect-on-reject`
diagnostic stays complementary: it narrows which opt-in fired, the
evidence names what the oracle objected to.

Suite: 1477 tests.

## v1.24.5 (2026-12-20): Correct guard and fast-sweep paths; sync contributor docs

The audit wave's remaining small corrections, all reproduced on v1.24.4 and
fixed in one release:

- The Calibre process probe reads pgrep's own contract (issue #217): 0 is a
  match and 1 is no match; any other completed status (a 2 or 3, a killed
  probe) says nothing about Calibre and reads "can't tell", which the
  fail-closed guard answers as running. It used to read any completed
  nonzero status as "closed".
- `audit --tag` with a directory argument is refused as a usage error
  (exit 2, before the closed-Calibre guard and the scan) instead of running
  the guard and then tagging nothing; the tag writer is wired to the
  catalog-backed runners only (issue #218, the issue's Option A). README,
  spec, and the flag help carry the scope.
- The fast-sweep JVM feed resolves every path while the caller's working
  directory is current (issue #216): the JVM runs inside a tempdir, so a
  relative root or stdin line resolved against the tempdir and produced no
  row (the comparison route already resolved).
- The epubcheck-only fallback names a requested `--oracle-out` sidecar it
  skipped instead of staying silent (issue #225).
- The internal phase reports ride an in-memory capture (issue #227):
  `run phase1`, `run phase3`, and `observe` stopped round-tripping their
  reports through a temp JSON file, and the capture can no longer collide
  with a user path. The public `--json` writer and every exit contract are
  unchanged.
- Contributor docs carry the real CI shape (issue #223): AGENTS.md and
  CONTRIBUTING.md name all five jobs, including the JVM-gated integration
  job against the SHA-pinned EPUBCheck 5.4.0, and link
  `.github/workflows/ci.yml`. The roadmap opening links the archived prose
  by commit and points the standing rules at their owning documents instead
  of restating them, retiring the false absolute "never gates" (issue #224).

Suite: 1473 tests.

## v1.24.4 (2026-12-20): Stop DTD text rewrites and NCX UID corruption in the repair core

The audit wave's repair-core findings, all reproduced on v1.24.3 and fixed
in one release:

- The two default entity repairs skip documents with a DOCTYPE internal
  subset, exactly as the opt-in `--escape-unknown-entities` always has
  (issue #221). A subset can declare a name the tables treat as unknown, or
  redefine one they treat as known (`&copy;` became the copyright sign
  instead of the DTD's own expansion), and the bare-amp matcher read a
  declared underscore name as bare. The guard runs inside the transforms,
  so the HTML core, the NCX/OPF XML transforms, and the plugin share it.
  The documented trade-off: a genuine undeclared entity inside an
  internal-subset document is left for manual repair, because any
  table-driven answer could contradict the DTD.
- The NCX dtb:uid sync compares decoded values and encodes the decoded
  uid once for the destination quote (issue #222). The OPF identifier is
  element text, where a raw quote is legal; inserted raw into the NCX
  attribute it produced `content="ID "edition A""` (invalid XML), and the
  prefix-span matcher then re-wrote the attribute on every further pass,
  accumulating another copy each time while reporting success. The uid's
  serialized spelling is decoded first, so an escaped identifier
  (`&amp;`) lands as its value's minimal attribute encoding instead of a
  double-encoded one that never measured equal. The synced attribute is
  now a fixed point, and `ncx_uid_mismatch` (the `--only ncx` selector's
  probe) reads the same comparison.
- The internal-subset skip scans the DOCTYPE span through the shared
  span scanner, honouring quoted system and public literals, instead of a
  naive `[^>\[]*` scan that a `>` inside a quoted literal defeated and a
  `[` inside one false-triggered (issue #221 review).
- A mimetype layout violation is recorded in the report
  (`mimetype_layout`, issue #220): the rebuild always re-stores a deflated
  entry, moves a misplaced one first, and strips an extra field, but the
  repair was silent, so the gate had nothing to evaluate and the sweep and
  the plugin read "no fixes" on books whose archives did change. The
  recorded fix makes the gate measure the write; the compressed variant
  still measures no epubcheck delta and stays gate-refused on the measured
  counts.

Suite: 1468 tests.

## v1.24.3 (2026-12-20): Guard report destinations against library state and census inputs

The audit wave's report-integrity findings, all reproduced on v1.24.2 and
fixed in one release:

- A `--json` or `--manual-list` report destination that resolves onto the
  library catalogue (`metadata.db`) is refused before any book is touched,
  on `library` with and without `--id`, on `run phase3`, and on both audit
  runners. The #193 collision work protected books and the census CSV; the
  catalogue itself stayed reachable through a report path (issue #213).
- `--manual-list` and `--json` given the same path refuse with exit 1
  instead of the second write silently replacing the first report
  (issue #215).
- `library --audit CSV` warns on stderr when it rejects malformed census
  rows, naming the rejected count; the producer's header line is not a
  rejection. A partially corrupt census no longer silently excludes its
  damaged rows' books from `--only` selection (issue #214).
- `observe --against` baselines are validated before the census runs:
  undecodable UTF-8, a missing or wrongly-typed `library`, `severity`,
  `codes`, or `codes.books`, a non-object `tool`, or a malformed `books`
  row each get one clean stderr line and exit 1 instead of a TypeError or
  KeyError traceback mid-run (issue #219).

Suite: 1456 tests.

## v1.24.2 (2026-12-20): Bump the cquarry floor to 2.18.0

The cquarry floor rises from 2.14.0 to 2.18.0 (issue #210). cquarry
v2.17.1 and v2.18.0 changed `batch()` failure semantics: a failed batch
now trims the deferred-op queue to the batch-entry watermark instead of
clearing it, preserving committed retry tails across an unrelated
failure. bindery's two `batch()` call sites in `library.py` were
verified safe against the new behavior (the second runs as a fresh
writer after an aborted batch), so no code changes were needed; the
floor now states the version the suite runs against, and `uv.lock`
resolves cquarry 2.18.0.

Suite: 1446 tests.

## v1.24.1 (2026-12-20): Rebuild the plugin ZIP byte-identically

Issue #199, from the 2026-12-20 audit wave, studied against Standard
Ebooks' reproducible-EPUB tooling: the plugin builder let every archive
member carry the wall clock, so the release asset and a rebuild from the
same tagged source diverged at the first ZIP time field even though all
ten member names, their order, and every payload byte already matched.
Reviewers verifying a release had to compare members individually to
tell packaging noise from real drift.

`build_plugin.py` now stamps every member through an explicit `ZipInfo`
with the fixed 1980-01-01 timestamp the ZIP format defines as zero, plus
plain 0644 permissions, in the same fixed member sequence as before. Two
builds from one source now compare byte-for-byte regardless of clock
time. The promise is deliberately scoped to matched runtime and
compression tooling: the DEFLATE streams come from the interpreter's
zlib, so a different zlib produces different (equally valid) bytes; the
rebuild contract in `docs/plugin.md` and the spec tells reviewers to
compare member payloads across toolchains. Paths, the embedded version
substitution, the import-name marker, and the vendored byte-equality the
suite pins are all unchanged, and timestamps on release assets carry no
information they ever promised to carry.

Suite: 1446 tests.

## v1.24.0 (2026-12-20): Doctor diagnoses undiscoverable EPUBCheck JARs; the ZIP setup route documented

Issues #197 and #198, from the 2026-12-20 audit wave: the two halves of one
setup story, a diagnostic that lied and an instruction that could not be
followed.

`bindery doctor` reported a healthy installation whenever the `epubcheck`
launcher answered a version probe, but the batch verbs (`fast-sweep`,
`observe`) need the JAR behind that launcher, and a launcher that quotes a
jar path with spaces (or computes the path at runtime) passes the probe
while every batch run fails with "could not find the JAR path". Doctor now
reports the two halves separately: when the epubcheck executable is found
on PATH it also probes the batch JAR discovery, prints the resolved jar,
and an undiscoverable one (including a launcher that cannot be read or
decoded) is a batch-only problem naming the `EPUBCHECK_JAR`
setting (or `fast-sweep --jar` for one invocation). Ordinary repair is
unaffected either way, static discovery is unchanged, and doctor still
always exits 0: a diagnosis is not a failure. The README's doctor
paragraph names the check.

The same README told upstream-ZIP users to "put its `epubcheck` launcher
script somewhere on `PATH`", but the v5.4.0 zip contains no launcher: it
ships the jar and its companions, and upstream invokes `java -jar`. The
install section now shows the wrapper that a ZIP install actually needs
(with the jar path quoted for install directories with spaces), documents
the `EPUBCHECK_JAR` route the batch verbs take when discovery needs help,
and keeps the package-manager route unchanged. Working it through requires
only the upstream zip and a Java runtime, in a clean directory.

Suite: 1444 tests.

## v1.23.2 (2026-12-20): Share the measured-residual rule and document equal residuals

Issues #201 and #196, from the 2026-12-20 audit wave. One is a refactor that
makes the next bug cheaper; the other is the documentation the previous
release owed.

The measured-residual rule (#62, extended to `equal` by #191) lived in two
hand-maintained copies: the library runner's exit tally over `Outcome`
objects and phase 1's classification over serialized records. When #191
extended the rule from `nochange` to `equal`, both copies had to be found
and changed in step, and a third surface (the machine help) still said
`nochange` only. The rule now lives once, as `_reports.measured_residual`:
a no-change or equal record whose sweep measurement carried errors or
fatals. The library runner and the phase reports adapt their own
representations to it and both keep exercising it through their normal
entry points; no JSON field, exit value, acceptance bar, or default repair
changed.

The stale words caught up: `--help-json`'s exit legend and the library,
phase 1, and phase 3 verb entries now name the no-change or equal
measured residual (with the warnings-only carve-out), and the spec's
phase-1 exit paragraph agrees with the library rule. The runtime behavior
was already correct; this release changes what the contracts say about it.

Suite: 1441 tests.

## v1.23.1 (2026-12-20): Quote fast-sweep CSV paths and report unreadable audit files

Issues #194 and #195, from the 2026-12-20 audit wave: two defects at either
end of the documented census-to-repair handoff, the `fatals,errors,warnings,
path` CSV that `fast-sweep` writes and `library --audit` reads.

The producers built each row by plain concatenation, so a book whose path
carried a comma split the row in two and the consumer silently dropped it:
a `--only fatals` pass skipped a book whose census row contained a fatal,
with no warning. Both writers now quote through the rule csv.reader answers
(the embedded JVM audit row gained a `csvQuote` helper; the Python comparison
route rides the csv writer), and a regression test walks a fatal-bearing
comma-named book through the real JEP 330 sweep into the selector.

The consumer opened the census with the platform default encoding and no
error handling, so a file that existed but could not be decoded raised
`UnicodeDecodeError` as a traceback from the middle of the run. The census is
now read as UTF-8 (what the producer writes), and an undecodable or
unreadable file is one clean usage error naming the path, returned before
any book runs: with `--apply` nothing has been touched.

Suite: 1437 tests.

## v1.23.0 (2026-12-20): Refuse report collisions and stage forced repair copies

Issues #193 and #200, found by the 2026-12-20 audit wave: two ways a repair
invocation could destroy the very file it was reporting on.

The JSON report writer resolves its destination and replaces it wholesale, but
nothing checked that destination against the inputs a verb reads. `bindery
repair sample.epub --json sample.epub` replaced the input with the report while
the console said nothing was written; a library dry run could overwrite a
scanned EPUB the same way, and a report sharing a path with the repaired output
replaced the fresh EPUB. Every report-writing verb now refuses a destination
that resolves onto something it reads, before any work runs: `repair` guards
its input and output, `library` guards `--json` and `--manual-list` against the
scan and the `--audit` CSV it consumes, `run phase1` and `run phase3` guard
against their scanned and scoped books, `audit` guards all three of its
runners, and `observe` refuses an `--output` that resolves onto its `--against`
baseline. The comparison resolves paths, matching the writer's
alias-following behavior.

Separately, `repair SRC DEST --force` copied the accepted bytes straight onto
the destination, so a copy that failed mid-write left a truncated EPUB where
the caller's file had been. The copy now stages beside the destination and
installs with a rename, the same contract the library's own replacement has
always had: a failed write leaves the previous bytes in place, a fresh
destination absent, and no staging file behind. A symlinked destination keeps
its old semantics (the link survives, the referent is replaced), and the
shared replacement helper now treats a rejected directory fsync as best-effort
instead of failing a rename that already happened.

Suite: 1431 tests.

## v1.22.1 (2026-12-19): Extend the #62 residual rule to equal repair records

Issue #191: the measured-residual rule from #62 guarded only `nochange`
records, so a book whose sweep fired fixes but measured no oracle gain
(status `equal`) passed phase 1 as `clean` even when its `before`
measurement carried errors, and `library --sweep` exited 0 with a flagged
book unrepaired. Same mis-triage class, one status over: the sweep selected
the book because the oracle flagged it, the fired fixes did not measurably
improve it, and the report named neither fact.

`_measured_residual` now fires for `equal` beside `nochange`, and the sweep's
trouble exit counts both lanes. An equal book with measured fatals or errors
reports phase-1 `problem` and drives exit 2. An equal book on a clean or
warnings-only measurement stays clean, matching the #62 carve-out, and the
standalone `repair` probe still never exits 2. An equal record cannot carry
fatals in practice (the masked-axis rule routes gate-noop-with-fatals to
`partial`), so the rule reaches equal through its errors arm.

Suite: 1416 tests.

## v1.22.0 (2026-12-18): Record occurrence counts beside the oracle's aggregated counts

Issue #188: a phase-1 repair record's `before`/`after` counts are epubcheck's
aggregated unique-message counts, while epubcheck's own summary line counts
occurrences, so a report reading 2e against a direct run reading 3e looked
like a mis-tally (batch 38: three `RSC-005` sites over two distinct messages
recorded 2e; four identical nested-`a` sites recorded 1e). The gate was never
affected, since it compares like with like, but any consumer comparing the
report against epubcheck had to rediscover the scale first.

The repair oracle now records both scales. `CheckResult` carries
`fatals_occurrences`/`errors_occurrences`/`warnings_occurrences`: per-site
sums over each JSON message entry's `locations` array plus its
`additionalLocations` overflow (epubcheck 5.4's per-message cap), the same
rule observe pinned in the #13 schema. FastDaemon emits them beside the
aggregated counters it already answered (six counters now; the gate still
reads only the aggregated three), the subprocess `--json` oracle parses the
same sums, and the `library`, `repair`, `run phase1`, and `run phase3`
records carry the fields whenever the oracle reported them. The acquisition
payloads state the two scales in a `counting` envelope block, the phase-3
before/after totals gain occurrence sums when every swept book reported the
scale (mixed coverage states no total rather than a partial sum), and a
scale the oracle did not report (epubveri, the summary-line fallback) stays
absent rather than reading as zero. Console lines are unchanged, and the aggregated f/e/w
remain the only numbers any gate or bar measures.

Suite: 1413 tests.

## v1.21.2 (2026-12-18): Install through cquarry's transactional format APIs

`library --apply --install-to-calibre` finishes issue #169's write half on
cquarry 2.14.0's new write-handle surfaces. A book whose EPUB row was lost
registers through `add_format_file(adopt_untracked=True)`: the repaired file
stages over the untracked stray inside the write batch, so row and file
commit together and a failed batch restores the stray. The replace branch
resolves the catalogued path through `catalogued_format_path()` instead of
raw `metadata.db` reads. cquarry derives the registered name from the book's
own catalog (the first catalogued format's name, else constructed from the
title and author), so the adopt verifies it landed on the stray itself; a divergent
name (an edited title, a hand-named stray) aborts the batch and re-runs the
guarded two-step, registering the file under its own name as before. The
stem preflight from v1.20.1 is unchanged, and one narrow `books.path` read
remains for the guess-verification path, which no public cquarry API covers.
The dependency floor rises to `cquarry>=2.14.0`.

Suite: 1400 tests.

## v1.21.1 (2026-12-18): Retire the audit's raw metadata.db queries

`audit --library` reads its book census through cquarry's public bulk
readers (`get_all_books` and `get_format_path`) instead of raw
`db.conn.cursor()` SQL, so the audit door no longer reaches past cquarry
to the metadata.db schema. The reader swap carries one visible change:
a book's display tag is now the alphabetically-first tag rather than the
first row in link-table insertion order, which is deterministic across
audits of the same library. Issue #169's library-write half stays open:
the registering branch's transactional adoption needs an adopt-untracked
mode `add_format_file` does not have yet (it refuses destinations where
an untracked file already exists, which is that branch's normal shape),
and the replace branch's identity proof needs a public path reader on
the write handle. Both are gated on cquarry API additions.

Suite: 1396 tests.

## v1.21.0 (2026-12-18): Keep name-anchor note links when stripping broken anchors

`--strip-broken-anchors` no longer removes links whose target is an
`<a name="x">` anchor. Before the id census, name-only anchors gain a
matching `id` when the value is a valid XML name that no existing id or
already-converted name claims, so the link keeps resolving; the new
`anchor_name_ids_added` counter reports the conversions. On EPUB 3 the
obsolete `name` attribute drops in the same edit; EPUB 2 keeps both
spellings. A name that cannot convert (a duplicate, or not a valid XML
name) keeps the plain behavior: its inbound hrefs strip as unresolvable.
Word's HTML export names every note anchor `name`-only, so the strip used
to remove all of a book's note links; the shape and the fix design were
reported by Dmitry Verkhoturov (paskal) in #179.

Suite: 1396 tests.

## v1.20.1 (2026-12-18): Preflight the format-stem guard before placing the file

`library --apply --install-to-calibre` registering a fresh EPUB row now
refuses, before the file is copied into the book directory, any stem
cquarry's format-name guards would refuse (evaluated on the stripped stem:
empty, the format's own extension, an unsafe single path component, any
colon spelling) and any stem whose stripped form differs from itself, since
registration strips first and the row must name the placed file. cquarry 2.10.1 made `add_format()`
raise on such stems, so the previous place-then-register order left an
unregistered copy behind; the preflight keeps the refusal ahead of the copy
and the existing warning path (repaired file saved in place, catalog row
untouched) as the failure shape. The shared warning message now says the
Calibre catalog was not updated, since a refused fresh registration has no
prior row to go stale. The cquarry floor rises to 2.10.1 and the lock
resolves 2.12.1.

Suite: 1393 tests.

## v1.20.0 (2026-12-15): Retry rejected single-book repairs with fewer flags

`repair --bisect-on-reject` tries up to six alternatives after the gate
rejects a candidate with more than one opt-in fix. Each attempt omits one
flag and reuses the original validator measurement. The first candidate
that passes the same gate is reported with the omitted flag. The JSON
record includes it in `reverted_flags`.

Suite: 1389 tests.

## v1.19.1 (2026-12-15): Share validator discovery and census code

The EPUBCheck census commands share the Java validation runner and report
parser. Validator discovery and library traversal use the same helpers
across commands. Repair verdicts and spine vetoes live in the validator
module. The commands keep their output formats and acceptance rules.

Suite: 1383 tests.

## v1.19.0 (2026-12-15): Recover document titles and broken local links

Fill missing titles from the TOC, document heading, or package title.
Use Unknown only when the book supplies none of them.

Two opt-in repairs recover references with unique targets.
`--repoint-missing-paths` checks the filename and target type.
`--repoint-moved-fragments` finds a surviving ID in another content
document. Both run before the corresponding prune or strip.

Suite: 1382 tests.

## v1.18.2 (2026-12-15): Share reference rewriting across repair passes

Use the same reference scanner for path renames and URL encodes. Bracket
and delimiter encodes now skip CSS comments, and markup rewrites leave
attribute-like text inside other attribute values alone. Package, SVG,
and stylesheet repairs use their own rewrite stages and count changes
once per archive entry.

Suite: 1378 tests.

## v1.18.1 (2026-12-15): Use one registry for audit analyzers

The audit command uses one registry for its choices, verdicts, and report
sections across library, directory, and single-book scans. Each mode keeps
its archive and spine checks and its existing output and exit codes.

Remove unused helpers from the audit, repair, and census code.

Suite: 1377 tests.

## v1.18.0 (2026-12-15): Repair EPUB 2 blockquote and table markup

`--wrap-blockquote-inline` wraps direct text and inline children of EPUB
2 blockquotes without moving existing blocks. `--relocate-table-filepos`
moves empty Calibre anchors into the preceding row's final cell, keeping
their IDs and fragment links. Both repairs preserve the original text
and run only on well-formed XHTML in EPUB 2 books.

Suite: 1376 tests.

## v1.17.0 (2026-12-15): Replace catalogue EPUBs transactionally

Use cquarry 2.1.5 or later on Python 3.14 and above. A verified catalogue
EPUB and its format row now change together, keeping the file mode and
updating the recorded size and rescan queues. If the transaction fails,
the original stays in place and the report shows where to find the
repaired EPUB. Loose EPUBs still use atomic in-place replacement.

Suite: 1372 tests.

## v1.16.1 (2026-12-15): Fix EPUB 2 captions and contamination advisories

Downgrade EPUB 2 figure captions to divs so the paragraphs inside them
stay valid. The EPUB 2 attribute scrub also removes unsupported ARIA
label and description references. EPUB 3 packages retain them.

Recognize the book's short title in publisher headers such as
`Notes, Beyond Belief`. Match the full suffix so other works that
share words with the book title still appear in the advisory.

Suite: 1371 tests.

## v1.16.0 (2026-12-13)

### Repair unambiguous spine references and verify the EPUB corpus

Recover linked XHTML as an auxiliary spine item without moving any linear
chapter. Remove extra spine references only when no plausible document
matches and the original readable spine survives. Record both gated
results for the 948 pinned EPUB test books.

Suite: 1370 tests.

## v1.15.0 (2026-12-13)

### Repair case-colliding paths and missing local CSS imports

Rename unambiguous case-colliding resources and follow their exact-case
references without losing either payload or changing spine positions. The
separate stylesheet repair prunes missing local imports while keeping
working imports, comments, and following rules.

Suite: 1365 tests.

## v1.14.0 (2026-12-13)

### Repair SVG XLink and scripted properties

Bind a missing standard XLink prefix in standalone SVG without changing any
link targets. Declare scripted content for real event handlers and standalone
SVG scripts. The separate stale declaration repair preserves other properties
and leaves ambiguous documents for review.

Suite: 1362 tests.

## v1.13.0 (2026-12-13)

### Normalize EPUB encodings and ZIP compression

`--normalize-zip-compression` repacks readable non-OCF members with
Deflate and sets the required extraction version. Every entry keeps its
name, order, and uncompressed bytes.

`--transcode-xml-utf8` converts reliably declared ISO-8859-1 and
Windows-1252 package and XHTML documents to UTF-8. It preserves their
characters and refuses conflicting or ambiguous encodings.

Suite: 1359 tests.

## v1.12.0 (2026-12-13)

### Repair package identifiers and remove unused package self-references

`--rewire-package-uid` points a missing or dangling package UID to its
one unambiguous Dublin Core identifier. It preserves identifier values
and synchronizes the NCX UID. Duplicate IDs and encryption metadata
keep the package out of this repair.

`--prune-package-self-refs` removes an unused manifest row when its
href is empty, fragment-only, or points back to its own package.
Referenced rows are kept, along with the actual package and rootfile.

Suite: 1354 tests.

## v1.11.0 (2026-12-13)

### Repair package and container metadata without dropping renditions

`--fix-container-version` corrects the supported OCF version mistakes
in a readable container. It preserves the full rootfile list, including
alternate renditions. `--fix-package-version` also recognizes EPUB 2's
`2.0.1` and EPUB 3's `3.1` package version spellings.

`--dedupe-guides` keeps the first EPUB 2 guide when all guide blocks
are identical. It preserves the guide references and the existing
reading order.

Suite: 1349 tests.

## v1.10.0 (2026-12-13)

### Improve repair previews and command diagnostics

The repair diff shows added, removed, and renamed entries, including
extensionless content. It lists binary additions, removals, and renames
without reading their content.

Phase 1 checks repair prerequisites before it audits the books. Both
phases omit the results summary when the sweep fails at setup. JSON
reports are replaced atomically. An unusable EPUBVeri report gives the
reason for the validation failure.

Doctor reports failed validator version probes. Scoped sweeps handle
relative paths and close progress displays when a limit stops the scan.
Audit rejects out-of-range Calibre IDs and reads accessibility attributes
from actual elements. The config command leaves a malformed settings
file intact and tells the user how to recover it.

Suite: 1344 tests.

## v1.9.12 (2026-12-13)

### Keep EPUB reference repairs and plugin imports consistent

Space renames update existing container paths for the EPUB and any
alternate renditions. Guide fragments use the renamed package directory.
Unrelated XML sidecars stay intact. A changed stylesheet counts once,
even when more than one repair edits it.

The Calibre plugin removes discarded temporary files and handles invalid
validator settings and limits. The CLI reports missing validators,
failed output writes, and empty ID selections with clean errors.
A failed original measurement skips candidate validation.

Pseudo-tag repair preserves escaped ampersands, and the language helper
preserves an existing unquoted attribute. Audits read image dimensions
during the archive integrity pass, and the stray-closer repair scans
script and style boundaries without copying the trailing text.

Suite: 1333 tests.

## v1.9.11 (2026-12-13)

### Keep validator counts accurate and clean up failed runs

The EPUBCheck sweeps keep the finding IDs reported in JSON, including
underscore and suffix IDs, and count additional locations. The daemon
and sweeps read severity totals from the checker object.

Parallel workers track a timeout against the book that used the budget.
A stopped daemon closes its streams and reaps its JVM. Observe reports
bad sampling options, missing preview results, and failed artifact
writes. Both census engines keep the scanned path for symlinked books.

Suite: 1319 tests.

## v1.9.10 (2026-12-13)

### Report accessibility findings and preserve audit exit codes

Run `bindery audit a11y` by itself or as part of `audit all` in every audit
mode. The library report and JSON include its advisory findings.

Single-analyzer directory scans show damaged archives and missing spine
content. The table of contents comparison includes nested NCX chapters
and uses only the EPUB 3 table of contents. Books with every declared
spine document missing receive the shell advisory.

A failed audit report write returns exit 2, or 3 when the audit also
found a problem. Declared foreign-language content remains advisory
in JSON. Single-book tagging skips low-resolution fixed layouts.

Suite: 1311 tests.

## v1.9.9 (2026-12-13)

### Strengthen compatibility checks and refresh the Calibre lock

The Python 3.12 and 3.13 CI jobs now exercise seven more modules without
the Calibre stack. Plugin behavior tests load the built zip in isolation,
and a local grammar check covers every module shipped in it on Python
3.11. Direct test-file runs now reach all their test cases.

Added command-line coverage for presentational-attribute stripping and
fixture coverage for SVG references, media pruning, and watermark
refusals. The help and repair reference describe the shipped options.

The development lock resolves cquarry 2.1.0 on Python 3.14 and above.
Bindery keeps its existing supported cquarry range.

Suite: 1304 tests.

## v1.9.8 (2026-12-12)

### Preserve audit counts and report remaining validation errors

Library runs now reuse the counts from an audit CSV when the library path
is relative or goes through a symlink. Unchanged books with recorded
validation errors are reported as problems instead of clean results
([#151](https://github.com/VirInvictus/bindery-cli/pull/151)).

Phase 1 now reports validation errors that remain after the repair gate
accepts a candidate. It returns exit status 2 for those books and shows an
EPUBCheck error code and location when available. The repair gate and
navigation markup are unchanged
([#152](https://github.com/VirInvictus/bindery-cli/pull/152)).

Thanks to @baoxiaohanly-cmd for both fixes.

Suite: 1297 tests.

## v1.9.7 (2026-12-11)

### Preserve EPUB reading order and alternate renditions

Bindery keeps the first occurrence of a repeated chapter reference within
each spine. A reference shared by separate spines is left alone. This
repair does not remove or reorder spines. ([#137](https://github.com/VirInvictus/bindery-cli/pull/137))

Bindery selects the EPUB package by media type even when a PDF rendition
is listed first. With container repair enabled, renaming the package or
PDF updates the affected paths without dropping alternate renditions.
([#136](https://github.com/VirInvictus/bindery-cli/pull/136))

Both fixes were contributed by [@Numxhaux](https://github.com/Numxhaux).

Suite: 1290 tests.

## v1.9.6 (2026-12-11)

### Preserve authored EPUB examples and infer manifest properties from markup

The broken-tag strip removes incomplete closing fragments in prose.
Escaped closing tags, code examples, and script data stay intact, even when
a validator would accept a change to them.

Manifest repair reads element and attribute boundaries. JavaScript and
modules still trigger the scripted declaration. Script data blocks and
prose quoting a resource URL no longer add manifest properties.

Suite: 1287 tests.

## v1.9.5 (2026-12-11)

### Document the shipped commands and audit findings

The manual now covers repair diffs, the audit console theme, bounded
observation, fast-sweep path lists, and the commands available on Python
3.12 and 3.13. Doctor and help give the same guidance. The audit reference
explains the evidence and verdicts for each analyzer.

The run phase 1 documentation records the consent decision for dead-font
cleanup. Plugin documentation describes the optional epubcheck executable.
The spec, module notes, roadmap, and command examples reflect the shipped
behavior.

Suite: 1283 tests.

## v1.9.4 (2026-12-11)

### Keep references intact when renaming assets and cleaning markup

Space and placeholder-image renames update matching inline CSS URLs in
style attributes and style blocks, including CDATA wrappers. CSS comments
keep their original text. Anchor cleanup keeps entity-escaped targets
and ignores ids that appear only in comments, literal text, or other
attribute values.

OPF version and NCX UID checks read real package and identifier attributes.
Dangling edges with apostrophes or a self-closing spine are removed without
touching protected markup. Default namespace deduplication and the
presentational strip preserve unrelated attribute values. A synthetic EPUB
with a placeholder image and dead anchor went from two epubcheck errors
to zero.

Suite: 1282 tests.

## v1.9.3 (2026-12-11)

### Preserve live navigation and page targets during cleanup

Stub cleanup prunes nested NCX and EPUB 3 TOC entries while keeping live
children of a dropped parent. The EPUB 3 cleanup is confined to the
manifest-declared TOC, so chapter list prose and landmark lists survive.
The inline unwrap keeps self-closing spans intact. Cover metadata reorders
real attributes with either quote style and counts the swap only if the
tag survives. Pagination removes the visible number while preserving page
targets on anchors, spans, and other inline markup. A synthetic EPUB 3
page-list still resolves after the strip and epubcheck reports zero errors.

Suite: 1274 tests.

## v1.9.2 (2026-12-11)

### Keep XML comments and multiline attributes out of repair decisions

NCX playOrder and dangling-target pruning work across comments, including
namespace-prefixed navigation. IDREFs follow renamed targets across comments,
and a comment inside an XHTML head cannot cause a duplicate title. The EPUB 2
attribute strip reports each edit once.

OPF repairs read real quoted attributes, including multiline values. The NCX
reference repair skips a missing spine and keeps a self-closing spine valid.
The OPF hygiene, DOCTYPE, and HTML reserialization checks ignore markup in
comments and CDATA. On a synthetic EPUB with a prefixed NCX, epubcheck
reported four errors before repair and zero afterward.

Suite: 1268 tests.

## v1.9.1 (2026-12-11)

### Warn before lossy library writes and handle report errors cleanly

Library apply warns about lossy strips when `--all` selects them and neither
backup option is set. Repair reports and manual lists give a clean invocation
error when the destination cannot be written. Phase 1 accepts directories and
backup names that begin with a dash. Fast sweep rejects unreadable lists and
refuses to overwrite a swept EPUB or its path list.

Suite: 1254 tests.

## v1.9.0 (2026-12-04)

### Observe uses the selected validator and compares findings between engines

`bindery observe` uses the saved repair oracle for the census and dry-run
preview, with a per-run `--oracle` override. Artifacts record the validator,
its version, and its counting scale. `--against` keeps trend deltas for runs
from the same engine. Across engines it shows totals side by side and lists
the finding IDs unique to each validator on matched books. Older artifacts
without validator metadata are read as epubcheck runs.

Bindery requires epubveri 0.55.0 or newer for repairs, observe, and the
fast-sweep comparison. `bindery doctor` reports an installed version below
the shared floor.

Suite: 1247 tests.

## v1.8.0 (2026-12-04)

### epubveri is an optional repair oracle

`bindery config --oracle epubveri` saves the choice for single-book repairs,
library sweeps, and acquisition runs. Each of those commands also accepts a
per-run `--oracle` override. epubcheck remains the default. The selected
validator checks both copies under the existing acceptance and spine rules.
epubveri runs fail closed on invalid or missing results and use live sweeps
instead of cached epubcheck CSV counts.

`bindery doctor` detects epubveri through `EPUBVERI_BIN` or `PATH` and reports
its version and the configured oracle. The README credits Barış von Kayadelen
and links the Veripublica EPUB projects.

Suite: 1242 tests.

## v1.7.5 (2026-12-04)

### The anchor census and archive writer use the same prepared document

Package profiling, content selection, reference layouts, package censuses,
and OPF and NCX rewrites have named stages. The anchor census indexes the
prepared text and the archive writer uses that result, so the pre-anchor
pipeline runs once per document. Prepared text spills to a temporary file
beyond 4 MiB. Shared text helpers preserve the audit and repair callers'
existing extraction rules.

Across 147 default, individual-flag, and all-flag runs, candidate bytes
and repair reports matched the v1.7.0 baseline (#69).

Suite: 1234 tests.

## v1.7.4 (2026-12-04)

### Overlapping repairs reuse source text reads

The archive reader caches source text by ZIP member identity. Raw and
decoded values share a 24 MiB limit, and binary payloads still pass
through the copy loop. Strict reads preserve the non-UTF-8 refusal even
when a census has already read the same document with replacement
characters. Combining three overlapping text passes reduced the chapter
decompressions from four to one in the regression fixture (#69).

Suite: 1233 tests.

## v1.7.3 (2026-12-04)

### Repair flag selection and acceptance share one inventory

The specification for each repair flag supplies its parser mapping, help
text, and any counters that trigger a special acceptance bar or lossy
consent. Acquisition summaries and audit verdicts have their own modules.
The daemon and census tools share the existing launcher and count-reading
code. The command surface, report fields, and gate behavior stay compatible
with the 1.0 contract (#69).

Suite: 1230 tests.

## v1.7.2 (2026-12-04)

### The CLI and Calibre plugin share the epubcheck comparison

The CLI and the plugin's optional epubcheck mode use the same structured
count parser and regression predicate. The plugin still applies its
default-only repair set, with the same timeout and handling for an
unanswered check. Its zip vendors the shared helper byte-identically
with the repair core (#69).

Suite: 1229 tests.

## v1.7.1 (2026-12-04)

### Repair reports share their fields and EPUB tests share their fixtures

The single-file and library repair reports serialize the same structured
measurements through one implementation. Tests pin the fields consumed
by the acquisition workflow and their existing JSON order. Audit and
observe use the same JSON writer. Common EPUB test fixtures share an
archive builder that preserves the entry order and compression each
test needs (#69).

Suite: 1228 tests.

## v1.7.0 (2026-12-04)

### Fast sweeps can compare epubcheck with epubveri

`fast-sweep --epubveri` runs a user-installed second validator. Save its
per-book result with `--oracle-out`, or use `--mode extract --summary` to
see disagreements and count the extra findings on each side (#76).

The comparison reads epubcheck's structured message IDs as written. An
underscore or a letter suffix can distinguish two findings. A missing
validator leaves an epubcheck-only sweep, and a book without a result
from both validators is marked unavailable in the comparison. epubcheck
remains the sole authority for accepting repairs.

Suite: 1228 tests.

## v1.6.1 (2026-12-04)

### Placeholder titles stay quiet and mislabeled images get their extensions back

The contamination audit skips Calibre's repeated `Unknown` chapter title.
A longer head title containing that word still gets the usual foreign-title
check (#78).

`--fix-media-types` recognizes JPEG, PNG, and GIF signatures in
`application/octet-stream` items with an `.unknown` or missing extension.
The archive entry, manifest MIME type, and references move together.
Ambiguous names and non-UTF-8 reference documents refuse the rename.
EPUBCheck 5.4.0 cleared the specimen's single `RSC-032` error with zero
new findings (#77).

Suite: 1222 tests.

## v1.6.0 (2026-12-02)

### The OPF-hygiene flags, an advisory accessibility lens, and a window into the diff

The second half of #70's deepening, on the maintainer's discrete charter
approval: four narrowly-bounded opt-in OPF repairs, the Nook cover
attribute swap riding `--fix-cover`, the advisory `a11y` analyzer, and a
`--diff` preview on the repair verb.

- **The OPF-hygiene four (#70 item 4).** Each targets one bounded defect
  and rides the no-worse bar, because none is a schema finding epubcheck
  scores. `--fix-ncx-ref` wires a spine that carries no `toc` attribute
  onto the manifest's single NCX (exactly one is required; a spine that
  already carries the reference is never touched). `--dedupe-opf-entries`
  removes duplicate manifest hrefs and duplicate spine idrefs, all but
  the first in document order, self-closing items only, with the gate and
  the spine veto guarding the edges. `--strip-empty-identifiers` removes
  empty `dc:identifier` shells in both shapes, never the element the
  `unique-identifier` names, and never an identifier's value (the dc:
  metadata carve-out stands). `--fix-spine-mimes` normalizes
  spine-carried HTML documents' media-type to `application/xhtml+xml`,
  narrowed to HTML-shaped targets so a genuinely non-HTML spine item is
  never mislabeled.
- **The Nook cover swap rides `--fix-cover`.** A cover meta whose
  `content` attribute is spelled before its `name` has the two moved
  where `name` comes first; some readers only recognize the cover in
  that order.
- **The `a11y` analyzer (#70 item 5).** Advisory by contract like
  completeness and the shell: images missing alt (decorative roles
  excluded), documents whose root carries no language, the EPUB
  accessibility metadata's absence, and the link-hygiene shapes a string
  check can name. It never flags a book and never moves an exit code.
- **`--diff` previews the candidate (#70 item 6).** The repair verb
  prints a unified diff of every text entry the candidate changed,
  probe or written run alike, per-entry output capped so a reserialized
  monolith cannot flood the terminal. Display material; the gate never
  sees it.

Suite: 1220 tests.

## v1.5.0 (2026-12-02)

### The resource graph sees the whole book, and a renamed id stops stranding its accessibility references

The first half of the polish-parity deepening (#70's part 1): four pieces,
all behind existing flags, plus the migration lane's first deterministic
ports.

- **A renamed id keeps its IDREF attributes (#70 item 1).** `--fix-id-colons`
  renamed ids and their fragment references but left `aria-labelledby`,
  `aria-describedby`, the table `headers` list, and label/output `for`
  pointing at the old spelling: a dangling accessibility reference the
  oracle never names. The rename now syncs those attributes in the same
  document, token by token; a token naming no renamed id survives
  verbatim, and `data-aria-*` spellings are not the ARIA attributes.
- **The reference census and the prune see the media elements (#70 item
  2).** `audio`/`video`/`source` `src`, video `poster`, `object` `data`,
  and SVG `image` `href`/`xlink:href` reference archive files exactly the
  way an `img src` does, and every pass that reads references missed
  them: `--declare-missing-items`' census never saw the files (the RSC-008
  repair never fired), the rename and encode rewrites never repointed
  them (a renamed entry's old references dangled), and
  `--prune-missing-resources` never stripped them. The census and the
  reference passes now cover the kinds, in markup and in `.svg` files,
  and the prune takes the attribute while the element stays: video and
  object fallback content is text the author wrote.
- **Bare CSS imports join the graph (#70 item 2).** `@import "sheet.css"`
  without a `url()` wrapper rode outside the stylesheet scans; the census
  and the stylesheet-side rewrite and encodes read it now.
- **`mathml` and `switch` properties declare themselves (#70 item 3a).**
  The whole-book census behind `--fix-item-properties` detected
  `scripted`, `svg`, and `remote-resources` but not the `<math>` element
  or an `epub:switch`, so a book carrying either read OPF-014 (the
  property is required when the feature is present). Both tokens ride the
  existing EPUB 3 gate.
- **The 2.0 migration's first ports land (#70 item 3b).** `bindery.upgrade`
  carries the OPF guide to landmark `epub:type` mapping (the one
  Calibre's upgrade ships, `notes` mapping to no landmark) and the root
  `xml:lang` to `lang` sync, as pure functions with their tests. No flag
  consumes them yet; the 2.0-C flags inherit green paths when they land.

Suite: 1187 tests.

## v1.4.0 (2026-12-02)

### The sweep folds into the tool, the styling gets one surface, and the hot loops stop rescanning

The first minor release of the 2026-12-01 issue sweep's second half: a new
verb, a new flag, and the performance work from the vir-tui adoption audit
(#66, #67).

- **`bindery fast-sweep` (#67).** The multi-core JVM census folded out of
  `scripts/` into the installed package, so a PyPI user gets minutes-scale
  full-library sweeps without a checkout. The harness launches through the
  same JEP 330 single-file source launcher as the oracle daemon: the JVM
  compiles the embedded source in memory from a tempdir, so there is no
  javac step, no `--release 25` requirement, and no write into
  site-packages. Path collection rides the library walker, so `.caltrash`
  is never swept. `--mode audit` (the default) prints the CSV that
  `bindery library --audit` consumes; `--mode extract --summary` prints
  the per-code profile. The retired scripts were removed;
  `build_plugin.py` and `render_repairs_doc.py` stay as maintainer
  tooling.
- **One styling surface (#66).** Every ANSI code bindery emits now comes
  from `bindery._ui`: the constants are `NO_COLOR`-aware (any non-empty
  value disables color everywhere; previously the audit console ignored
  it), cli.py's direct tqdm import routes through the adapter, and the
  new tool-level `--theme` flag pins vir-tui's theme preset (`hacker`
  included; `VIR_TUI_THEME` selects the same way when the flag is absent)
  for the styled surfaces. On 3.12/3.13 the adapter degrades to local
  shapes under the same gate. The vir-tui floor moves 2.5.4 to 2.6.0 in
  this batch: the theme verbs it needs shipped there.
- **The hot loops stop rescanning (#66).** The watermark strip's ancestor
  walk ran a fresh tag scan from offset 0 per stamp occurrence; on a
  monolithic document with hundreds of per-page stamps that was quadratic.
  The scan now runs once per pass and snapshots the open-element stack at
  each stamp's position, with the same covered-match skip rule the lazy
  scan's advance carried. The watermark close-tag scanner and the
  pagination balance net compile their patterns once per name instead of
  once per call.
- **The oracle budget stops reopening archives (#66).** The gate computes
  its epubcheck budget twice per book (before and after), and each
  computation opened the file once more just to count entries. The repair
  now reports the totals its own archives already held, and
  `oracle_timeout_for` accepts them; budgets are unchanged, and a count
  of 0 (an unreadable archive) earns no entry term exactly as the failed
  open always did.

Suite: 1154 tests.

## v1.3.5 (2026-12-01)

### The rename rewrite escapes the ampersands its rebuilt references carry

Diagnosed from the sweep's five rejecting books (issue #74): every candidate
that renamed a space-bearing entry whose name also carries a literal `&`
manufactured exactly one fatal and was rejected for the regression.

- **The rebuilt reference is attribute text again (#74).** The space-rename
  rewrite resolves each reference the way the XML parser does (entities
  decoded), matches the renamed spelling, and writes the rebuilt path into
  the attribute. A filename can carry a literal `&` alongside the space the
  rename targets (`Title B&W.png`; the Designers & Dragons series' image
  and chapter names, Thieves' World's spine documents), and the author's
  original value escaped it. Writing the renamed entry's raw spelling
  emitted `&W.png`, which epubcheck parses as an unterminated entity
  reference (RSC-016 fatal): five books went from 0f/Xe to 1f/0e and the
  gate correctly rejected every one, leaving them safely unrepaired. The
  writer's side now escapes the rebuilt path (`&amp;`, `&lt;`), the same
  shape the author's value already carried; the CSS url() variant stays raw
  because a stylesheet entry is not XML. All five books now accept: the
  three Dragons volumes land at 0f/1e/0w or better, the 80s volume fully
  clean, and Thieves' World at 0f/5e/0w.

Suite: 1134 tests.

## v1.3.4 (2026-12-01)

### Extensionless spine documents count as prose, and the dependency floors move

Three changes from the 2026-12-01 issue sweep's fourth batch: one false
verdict on a real book shape, and the two dependency floors the shared
libraries earned since the last wave.

- **The audit loader no longer reads an extensionless spine as an empty
  book (#75).** The raw cache keyed on filename suffixes alone, so a spine
  document whose archive name carries no extension (the `html_split_000`
  converter shape, declared `application/xhtml+xml` in the manifest) was
  fully decompressed in the CRC sweep and then dropped: `emptytext` counted
  5 characters on a book with about 830,000, and `completeness` reported 39
  blank spine documents on a 40-document spine. Spine and manifest-declared
  content documents are now cached by membership as well as suffix, and the
  contamination corpus picks up non-spine declared content the same way.
  The fix is loader-only: the analyzers' contracts were already correct,
  they had just been handed empty text.
- **cquarry floor 1.19.0 to 1.31.0 (#57, #73).** The write path
  (`--install-to-calibre`, `audit --tag`) gains the batch commit-integrity
  fixes: a rejected batch commit now compensates like a failed batch
  (rollback, queue drop, directory cleanup, re-raise) instead of stranding
  copied format files with no catalog row, and a per-setter savepoint
  rollback discards the file operations that setter queued. The bump also
  carries the rename-collision preservation and the `set_format` follow-up
  fix, so a repair that swaps a file's bytes without changing its size no
  longer silently skips Calibre's rescan. One behavior change arrives with
  it: a database lock that outlasts cquarry's snapshot leash (10 seconds)
  now raises an actionable error instead of serving a snapshot that can
  read uncommitted rows. The closed-Calibre doors already guard every write
  path, so only a plain audit run against a busy library can see it.
- **vir-tui floor 2.5.0 to 2.5.4 (#72).** `ui.info` keeps its ANSI color on
  plain interactive terminals (2.5.1 stopped counting import-time curses
  capability as TUI activity), and the descriptor-based TTY gate removes a
  closed-stdout import-crash class the doctor's stack probe could hit. The
  lock resolves 2.6.0; adopting the hacker theme is the next feature
  batch's floor move, deliberately not this one.

Suite: 1133 tests.

## v1.3.3 (2026-12-01)

### The oracle budget survives a slow book, and the detectors read the real formats

Six fixes from the 2026-12-01 issue sweep: no data loss in any of them, but a
sweep's throughput, two detectors' honesty, and one reporting door were on
the line.

- **A daemon timeout no longer disables the warm pool for the rest of the
  sweep (#63).** A per-book roundtrip timeout tore its JVM down and marked
  the pool exhausted, so one huge first book on a multi-thousand-book sweep
  paid cold-subprocess startup for every book after it, and the stuck book's
  budget was spent three times over (the daemon's roundtrip plus two full
  subprocess attempts). A timeout now names the book, not the toolchain: the
  pool re-arms and the next book gets a fresh warm daemon, and the daemon's
  spent budget counts as the first attempt, so the subprocess oracle runs
  once and a double timeout still raises the named `OracleTimeout`.
- **The anchorless watermark sweep reads the document, not its lowercase
  (#63).** The text-signature search ran over `html.lower()`, whose case
  folding can change the length (Turkish `'İ'.lower()` is two code points),
  shifting every later offset and slicing the wrong span, so a stamp after
  one such character survived every repair. The search runs on the document
  itself with a case-insensitive pattern, matching left to right and
  splicing right to left like the anchored sweep, which also retires the
  restart-from-zero rescan per removal.
- **`imagescan` reads what a viewport actually declares (#71).** Any
  `<meta name="viewport">` on an image carrier counted as fixed-layout
  packaging, so a reflowable book whose pages carry the responsive
  `width=device-width` markup every HTML5 converter emits read as a
  FIXED-LAYOUT book with a low-resolution problem line. The meta must now
  declare explicit pixel dimensions, and the viewport spelling elevates
  only when the carriers dominate the spine and a majority of them declare
  it: one pixel-viewport cover plate in a reflowable book is neither a
  fixed layout nor a page scan. The OPF's `rendition:layout` declaration
  works exactly as before.
- **JPEG fill bytes and truncated PNG headers (#61).** The dimension
  parser read the first `0xFF` fill byte as the marker itself (legal before
  any marker per ITU-T T.81 B.1.1.2), misread the real segment length, and
  leapt past the SOF header, so encoders that pad markers answered
  "dimensions unknown" in the fixed-layout width line. The marker scan now
  skips fill runs, stops at EOI/SOS, and skips stuffed bytes; a truncated
  PNG header answers unknown instead of a short-read height.
- **The `--audit` CSV's counts are the before measurements (#62).** The
  audit-CSV door filtered candidates with the CSV rows but never handed
  their counts to the gate, so every candidate re-measured its before live
  (double oracle work) and a no-change book on that door still carried null
  counts. Found in this sweep's bar-change dry run over the real library,
  and the no-change reporting verified against it: 20 residual books
  surfaced with their census counts on this door.
- **An out-of-range `--id` warns and skips (#65).** SQLite binds signed
  64-bit integers; Python's `int()` accepts wider decimals, and the
  binding's OverflowError aborted a whole scoped sweep with a traceback.
  The id now follows the same skip-and-warn policy as any other
  unresolvable id, and the rest of a mixed list stays eligible.

Suite: 1130 tests.

## v1.3.2 (2026-12-01)

### The sweep reports what it measured, and the acceptance bars hold their order

Two correctness fixes from the 2026-12-01 issue sweep, both in the verdict and
reporting layer the batch consumers read.

- **A no-change book keeps its sweep measurement (#62).** A sweep candidate
  whose findings no bindery fix targets (an unknown attribute, say) produced
  no repair edits, and the no-change outcome dropped the measured counts:
  `before: null, after: null`, exit 0. An operator or an automated intake
  reading the documented contract (0 = all clean) was told an unsupported
  finding was absent, and the evidence was unrecoverable from the JSON. The
  no-change outcome now carries the sweep measurement (the file is
  unchanged, so its before counts are its after counts), a measured error or
  fatal on such a book drives the trouble exit, and the JSON exposes the
  counts, and the per-book console output prints a NO-FIX line naming the
  book under its measurement. `run phase1` names such a book `problem` (a
  clean-labeled batch that still exits 2 would name nothing), and
  `--help-json`'s exit contract carries the class. Warnings-only residuals
  stay clean. The standalone `repair` probe keeps its unmeasured nochange,
  and `repair` never exits 2.
- **The acceptance bars hold their order (#68).** The
  `refs_delim_encoded` bar ran last and unconditionally, so a fired
  `no_worse` bar's rejection (a lossy strip whose candidate regressed the
  error count) was silently overwritten to `accept` whenever the encode
  also fired on a fatal-free candidate. The delimiter bar's override now
  reaches exactly the gate's own error-rise rejection, which is the
  missing-file mask promotion it exists for; a strip bar's rejection stands.
  And the `--strip-broken-anchors` id pre-pass now runs the same single
  content-doc pipeline as the repair loop, where it used to replicate a
  seven-transform subset by hand: five later transforms (the structural
  repairs' siblings, the watermark and pagination strips) could move or
  delete an id the snapshot still counted alive, leaving a dangling
  fragment the oracle never flagged. A new content-doc fix joins the
  pipeline once; both consumers pick it up.

Suite: 1120 tests.

## v1.3.1 (2026-12-01)

### The default pass keeps its text, the scope flag keeps its scope, and backups keep their books

Four correctness fixes from the 2026-12-01 issue sweep, three of them in
paths that could touch bytes they should not.

- **The prolog strip no longer deletes visible text (#58).** The prolog
  transform ran its "remove bytes before the first `<`" rule on every span
  between comments and CDATA sections, so the words between a mid-document
  comment and the next tag were amputated as "prolog". A book with an
  independent repairable error (a bare `&`) passed epubcheck after the loss
  and could be applied. The scan is document-scoped now: prolog is only the
  bytes before the document's first markup token, and a leading comment or
  CDATA section counts as a token, never as junk.
- **An explicitly empty `--id` is a usage error, never a whole-library apply
  (#64).** The flag defaulted to `""`, so `--id ''` (an unset shell variable,
  a generated argument) was indistinguishable from an omitted flag, and a
  nominally scoped `--apply` silently expanded into the unscoped tree walk.
  Omission is the sentinel now; an empty, whitespace-only, or comma-only
  value exits 1 before any candidate is measured, and the empty value no
  longer bypasses the `--id`/`--audit` conflict check.
- **Backups are keyed by source file (#59).** The mirror key was the book
  directory name alone, so two same-named books in different subtrees shared
  one rotation, and re-backing either up could delete the other's only
  original. Slots now live under
  `DIR/<book directory>--<digest of the resolved source path>/`: same-named
  books never share a rotation, a backup directory reused between input
  roots cannot confuse originals, and a symlinked library root keeps the
  same slots as its real path. Pre-1.3.1 layout directories are never
  adopted or deleted; an original that lives only under an old-layout
  directory must be recovered by hand.
- **A case-variant stray can no longer rewrite a catalog row (#60).** The id
  resolver's index keys are lowercased, so a stray EPUB whose name differed
  only by case resolved to the catalogued book, and `--install-to-calibre`
  wrote the stray's size over the catalogued row and queued the book for
  OPF regeneration. A catalog write now requires the repaired file to BE
  the catalogued file (samefile): two spellings of one file install
  normally, a case-distinct stray gets the ordinary in-place repair, and
  the row stands.

Suite: 1111 tests.

## v1.3.0 (2026-11-30)

### The intake pipeline sees page scans, asks the right consent, and reads EPUB 3 identifiers

The first MINOR release since 1.0: two additive surfaces and one decision
fix, all in the acquisition pipeline the run verbs serve.

- **`imagescan`: the page-scan and fixed-layout analyzer (#43).** An AZW3
  converted to EPUB as low-quality page images passed `bindery audit` and
  `bindery run phase1` as CLEAN and had to be found by hand after import.
  The new analyzer counts the spine documents that are full-page image
  carriers (an image carrying under 200 visible characters), reads the
  fixed-layout signals (`rendition:layout` pre-paginated, a viewport
  meta), and parses image dimensions from bounded header reads (PNG IHDR,
  GIF screen descriptor, JPEG SOF; the bytes are never retained). A spine
  that is at least 60% image carriers over at least 8 documents is flagged
  IMAGE-PAGE BOOK; a declared fixed layout stays advisory, with the median
  page-image width as the quality line and a width under 800px flagging.
- **Honest phase1 apply decisions (#44).** The dry run labeled every
  pending book `apply_lossy`, even when the queued repairs fired no lossy
  strip at all (image alt text, media types, the page-list class), and the
  documented follow-up command omitted `--all`, so it applied fewer fixes
  than the run previewed. The decision now splits: `apply_lossy` for books
  a lossy strip touched (the consent flag exists for exactly those), and
  `apply` for the rest, advising the exact stage-2 command
  (`library --sweep --only all --all --apply`). CalibreQuarry's mirror is
  unaffected: it keys on the per-book fix data and the top-level consent
  flag, not the decision label.
- **`--fix-opf-scheme`: the EPUB 3 identifier repair (#45).** `opf:scheme`
  is EPUB 2 vocabulary; under the EPUB 3 rules epubcheck rejects it
  (RSC-005, attribute not allowed here), typically after `calibredb
  embed_metadata` rewrote the package. The flag drops the attribute from
  every `<dc:identifier>`, which keeps its `id`; on an EPUB 2 package the
  attribute is legal and the flag removes nothing, and an unknown package
  version licenses nothing.

Suite: 1097 tests.


## v1.2.14 (2026-11-30)

### The rename composition: one layout, checked where it is written

Issue #49's three defects were all the same disease: a pass reading one
layout while holding the other's existence set, under `--encode-url-spaces`
co-firing with the delimiter, bracket, stub, and declaration passes.

- **The encodes run after the rewrite.** The delimiter and bracket encodes
  ran before the space-rename rewrite while checking the renamed layout, so
  an entry named `Ch #01.xhtml` was never delimiter-encoded (its raw-space
  spelling missed the renamed set), the rewrite then missed it too (the raw
  `#` split a phantom fragment), and the space encode broke the reference
  against the renamed entry. The encodes now run after the rewrite in all
  four branches (NCX, OPF, content, CSS), resolving against the output
  directory, and the rewrite itself retries the whole reference as a path
  when the fragment split misses: the reference ends up
  `Ch_%2301.xhtml` beside the entry `Ch_#01.xhtml`, and epubcheck agrees.
- **The stub subtraction reads renamed spellings.** `anchor_present` and the
  ids-by-document map carry the renamed layout, but the dropped-stub set was
  subtracted in source spelling, so a stub named `stub 1.xhtml` survived the
  subtraction and its dangling links read live. The subtraction renames the
  set to match.
- **The undeclared census reads the pre-rename layout.** The census
  inspects the archive's source references, so its existence set is the
  source layout: a percent-encoded reference (`img%201.jpg`) now resolves
  against the raw-space entry it denotes and the declaration fires. The
  raw-space reference itself stays skipped: that is the encode family's
  repair target, never a guess, and membership compares percent-decoded
  spellings on both sides, never twice.

Suite: 1087 tests.


## v1.2.13 (2026-11-30)

### Foreign content stays foreign, and the strip reads documents by name

Three fixes in how the repair engine treats entries that are not plain
XHTML, from the issue sweep.

- **The strip reads documents by name (#46).** The per-document numbering
  verdicts were consumed through a positional counter that never advanced
  when the copy loop skipped an entry early: a dropped stub, a replaced
  container, or a non-UTF-8 skip shifted every later document's verdict.
  The shift defeated the issue #38 guard and stripped the first canto's
  verse numbers (the fixture: two cantos with shared standalone numbers
  and a stale container). The lookup is by archive name now, exact however
  many entries the loop skips.
- **Non-HTML `.xml` sidecars never receive the HTML transforms (#55).**
  The default `self_close_void` rewrote any element whose local name
  matches an HTML void tag, so a `page-map.xml` carrying
  `<link>keep</link>` became `<link/>keep` -- broken XML -- under the
  default flags. Content dispatch now runs through one predicate: a `.xml`
  entry is a content document only when the manifest declares it XHTML or
  HTML, or its own bytes carry an `<html` root; `META-INF/` entries are
  never content, and the strip's collection and the copy loop read the
  same predicate.
- **`--reserialize` verifies its own round trip (#54).** A broken XHTML
  page carrying inline SVG or MathML reserialized with the reserved
  namespace bound to a generated prefix
  (`xmlns:ns1="http://www.w3.org/2000/xmlns/"`), a fatal namespace error
  every strict parser rejects. The recorded xmlns attributes in the
  reserved namespace are dropped, the standard foreign prefixes
  (svg, math, xlink, epub) are kept readable, and the rebuilt document
  must parse before the repair is claimed: a rebuild that fails its own
  parse is refused, never written.

Suite: 1083 tests.


## v1.2.12 (2026-11-30)

### The known-limitations release: five rewrites stop leaving their scope

The last batch of the sweep's matching-integrity work closes every defect the
v1.2.9 documentation pass had filed as a known limitation (#39, #40, #41) and
two more of the same class the sweep found (#47, #48). The Known limitations
section is gone from AGENTS.md because there is nothing left to list.

- **Rewrites land inside real start tags only (#47).** Three opt-in transforms
  matched attributes over whole-document text: `--fix-id-colons` renamed the
  `id="sec:1"` quoted in a paragraph of prose and inside escaped code samples;
  `--fix-duplicate-ids` (and the SVG half) read an `id='c1'` spelled inside
  another attribute's quoted value as the element's id and renamed the
  phantom; `--strip-invalid-value` deleted a `value="x"` that lived inside a
  tooltip. All three now find attributes with one sequential walker
  (`walk_attrs`), which consumes a tag's attributes in order and can never
  read inside a preceding quoted value. The NCX `content src` half of
  `--fix-id-colons` uses the same walker.
- **A self-closed script no longer derails the stray-close scan (#48).**
  `fix_stray_close` checked the raw-text rule before the self-closing rule,
  so a legal `<script src="a.js"/>` sent the walk leaping to a later
  `</script>`: every start tag in between was never pushed, and their
  closers (a real `</body>` included) were deleted as stray. The
  self-closing check runs first now.
- **The double-colon match stops at its own escaped bracket (#39).** The
  tail ran to the first raw `>`, so a pseudo-tag whose closing bracket was
  entity-escaped (`<b::c ...&gt;`) ran past it and escaped the next real tag
  too. The tail now terminates at the construct's own bracket, raw or
  escaped, and keeps the 120-character runaway budget.
- **A headless document keeps its SVG titles (#41).** The empty-title fill
  was scoped to the `<head>` only when a head existed; a document without
  one was filled document-wide, and an empty SVG `<title>` (the image's
  accessibility name) received "Unknown". The no-head path still fills
  document-wide but skips every closed SVG span.
- **The watermark fallback demands the stamp's own text (#40).** The inline
  fallback deleted any tag-free body of at most 120 normalized characters
  when the href looked like a stamp, so a short sentence that merely sat
  inside a stamp link died with it. The body must now carry the stamp's own
  text; anything else is refused and counted for manual repair, exactly like
  an oversized match.

Suite: 1076 tests.

## v1.2.11 (2026-11-30)

### The audit battery's library mode tells the truth about unreadable books

Three fixes in the audit surface, from the issue sweep. `bindery audit` stays
read-only; what changed is which books print, fail the run, and take the tag.

- **A shell advisory no longer crashes the run (#50).** The library report
  appends four-element rows (book id, title, tag, analyzer result) for every
  advisory, and `_shell_sections` unpacked three of them, so one shell book
  in the library raised `ValueError` after the whole scan and lost every
  report and tag behind it. It unpacks four now, exactly like its four
  sibling advisory sections.
- **A DRM-encrypted or broken-obfuscated-font book fails a library audit
  (#51).** The archive verdict already said `problem` and the JSON record
  carried it, but the console collection keyed on the corrupt count alone,
  so a book whose unreadable entries are all encryption declared read as
  `archive CLEAN`, exited 0, and never took `--tag`. Collection is
  verdict-driven now, and each hit carries the verdict's own lines, so an
  encrypted book prints its ENCRYPTED story instead of a corrupt count. The
  readable-obfuscation OBFUSCATED advisory stays benign.
- **An entry refused at the size cap is archive damage, not empty text
  (#52).** The 32 MiB refusal was recorded into a local list that nothing
  ever read: the book reported `archive CLEAN` and its oversized spine
  document read as empty text (`EMPTY`). The refusal lands in
  `book.corrupt` now, so the archive verdict names it. The read itself is
  bounded at the cap (a lying central-directory size cannot buy an
  unbounded decompression), the blob cache keeps only text surfaces
  (images and fonts were held in memory for nothing), and the DOCTYPE and
  ENTITY refusal scan covers the whole blob in ASCII and both UTF-16
  spellings instead of the first 4 KiB of ASCII.

Suite: 1065 tests.

## v1.2.10 (2026-11-30)

### The backup ring copies first, an equal repair writes nothing, and a failed census refuses

Three correctness fixes from the issue sweep, each in a surface that guards the
library. Also riding this release: two doc commits that landed on main after
v1.2.9 (a test pinning the patchnotes entry shape and the flag inventory in the
prose docs, and a short CONTRIBUTING.md).

- **The backup ring copies before it rotates (#56).** `make_backup` deleted the
  oldest rotating backup before copying the new bytes, so a disk-full during the
  copy destroyed a backup and wrote nothing. And `--backup-keep N` could not
  trim a book that already held more backups than the cap: it removed one file
  per run and let the set stay over the cap forever. The copy now runs first, so
  a failed copy leaves every existing backup in place; the rotation moves run
  only after the new bytes are on disk; and a book over the cap trims down to
  it. The author original `.bak` is still never touched by the cap.
- **An `equal` repair writes nothing (#42).** The rescue form (`repair SRC DST`)
  had no `equal` branch, so a candidate that changed bytes without changing the
  epubcheck counts was written and reported as `repaired`. The probe form and
  the library sweep already write and apply nothing on equal; the DST form now
  does the same, printing the measurement and exiting 0. This closes one of the
  four documented known limitations; #39, #40, and #41 remain.
- **A failed observe census refuses instead of lying (#53).** A crashed or
  misconfigured census JVM surfaced as exit 0 with a valid-looking artifact
  claiming every book unreadable: `run_census` backfilled every missing answer
  before the partial-census guard could fire, and its `timeout_s` only bounded
  the wait after the stream had already ended. A nonzero JVM exit now raises,
  and `run_observe` prints the JVM's own diagnostic tail and exits 2, the
  documented harness-failure contract. The time budget now bounds the census
  while it streams (a watchdog kills a hung JVM), and the repair preview honors
  `--limit` the same way the census does.

Suite: 1061 tests.

## v1.2.9 (2026-11-24)

### The docs pass: one flag reference, a spec without history, a README that is the manual

The documentation had grown by appending dated narrative to every file
instead of being rewritten in place. An audit on 2026-11-24 measured it.
AGENTS.md was 67 KB, with nine lines carrying 58% of it and 126 version
references. The roadmap had regrown to 60 KB, six weeks after its previous
minimization. spec.md opened "Library replacement" with an intro line and no
body, omitted `audit shell` and audit's exit 3, and said `max_log_mb: 0`
disables logging when it only disables rotation. And the flag reference
existed twice, as the CLI's long help and as docs/repairs.md, two hand-written
paraphrases that had drifted apart on six flags. This release is the cleanup.
Behavior is unchanged apart from help text and the `--help-json` payload.

- **One flag reference.** The long help in `_REPAIR_FLAG_TABLE` is now the
  canonical text for all 45 opt-in flags: both paraphrases merged, every rule
  kept, version and issue numbers left to this file. docs/repairs.md is
  generated from the table (`scripts/render_repairs_doc.py`) and pinned to it
  by tests/test_repairs_doc.py, the same pattern as the plugin zip. The six
  stale help strings are corrected: the downgrade list lacked nav and header,
  item properties lacked svg and the form trigger, pagination said three
  safety nets, id-colons described only colons, and the delimiter encode and
  the dead-font drop omitted keep rules the code enforces.
- **The reference was verified claim by claim.** An independent pass checked
  every statement against the code: 35 flags confirmed, 6 imprecise, 4 false
  against a documented safety rule. The documentation now states what the
  code does, and the four gaps are filed: #39 (`--fix-double-colon-tags` can
  escape the next real tag), #40 (the watermark fallback deletes any short
  tag-free stamp link, whatever its text), #41 (a document with no `<head>`
  fills an empty SVG title), and #42 (`repair SRC DST` writes a no-gain
  result). AGENTS.md lists them as known limitations until they are fixed.
- **spec.md states present-tense behavior only.** The hollow Library
  replacement section now carries the write contract (atomic replace,
  backups, the two metadata.db doors). `audit shell` is in the verb signature
  and described. Audit's exit 3, the oracle budget and retry, minimum Calibre
  7.0, the cover analyzer's OPF-relative resolution, and the 32 MiB entry
  refusal are stated. `--reserialize` moved into the flag inventory, and the
  acceptance bars are stated once, in the gate section.
- **README.md is the manual:** a contents list, a quick start, one section
  per command, an epubcheck-code-to-flag table, an exit-code table, and
  troubleshooting. "Nothing runs ungated" contradicted the Install section
  and is corrected. `audit shell` is documented there and in docs/audits.md.
- **AGENTS.md is rules, decisions, and constraints** (67 KB to 32 KB). It
  absorbed the roadmap's decision records and records the docs layout.
- **roadmap.md is the plan plus a one-line-per-batch ledger** (501 lines to
  280). Open items are rewritten to their current state, and the 2.0 plan's
  groundwork text no longer describes epubcheck 5.4 as side-by-side.
- **Help surfaces.** The package and audit module docstrings and audit's help
  say ten analyzers, not nine. `--help-json`'s exit contract gains observe and
  run phase3, and its exit-1 line no longer says the library and run verbs
  exit 1 on trouble (they exit 2). The new test module rides CI's 3.12 and
  3.13 leg.
- **Logo and screenshot.** The logo is an open book with a sewn gutter, gold
  thread on the Kanagawa tile. The README screenshot is a real dry run over a
  synthetic library with invented titles. The old one showed real library
  titles and Calibre ids; regenerating it had been an open roadmap item since
  September.
- **Housekeeping.** docs/OBSERVE-RESEARCH.md moved to
  docs/research/observe-error-code-surgery.md, with a stub at the old path
  because published entries below link there. project.done is removed (the
  September completion report; its decisions live in AGENTS.md). Em-dashes
  are gone from every document that is not a frozen entry.

Suite: 1046 tests.

## v1.2.8 (2026-11-24)

### The stub drop's existence set reaches the prune: links into dropped stubs read as absent (the Goldfinger ten)

The first real work v1.2.7 unblocked exposed the fifth member of the same
defect family. A scoped dry run over the ten library books whose repairs had
been gate-rejected since the stub strip shipped (Goldfinger, both Dexters, The
Eye of the World, three Robin Hobb books, The Elegant Universe, Surely You're
Joking, Mr. Feynman!) still rejected all ten: 0f/3e -> 0f/29e on Goldfinger.
The manufactured errors were never guide references on these books -- they are
surviving content documents LINKING into the dropped stub docs (split_054's
`<a href="..._split_002.html#filepos476">`): `--prune-missing-resources`
kept every one because its existence set (`present`) still described the
SOURCE archive, where the stub files exist. The drop removed the files; the
prune's set did not follow; the candidate carried one RSC-007 per dropped
doc, and the gate refused.

The fix: the prune's existence set is now the stub drop's set
(`anchor_present` / `anchor_present_src` = `present` minus `stub_hrefs`,
wired at both `prune_missing_resources_doc` call sites), and the dropped
docs' id sets leave `ids_by_doc` so no fragment cleaner reads against ids the
drop is removing. The rename/encode passes deliberately keep the full sets
(they read the SOURCE layout by design; the #10/v1.2.2 layout rule). The
href strips and the anchor text stays, which is exactly the
`--prune-missing-resources` contract.

Result: all ten books repair accepted (Goldfinger's 26 dangling links strip;
the stub shells' own malformed-XHTML mass leaves with them). Alongside, the
damage audit these books prompted answered the question that motivated it:
no library book was ever damaged by the v1.2.7 defect classes -- the only two
books a stub drop ever applied to (You Had Me at Hola, 41 docs; The Age of
Innocence, 3 docs) carry zero orphaned images, resolving cover references,
and full prose, and every candidate that manufactured errors was REJECTED by
the gate, untouched.

Suite: 1044 tests.

## v1.2.7 (2026-11-23)

### The EPUB2 fixes read a prefixed package, image carriers keep their placeholder text, and every prune drops the guide references it orphans (the Morimoto cookbook)

A new testing_facility book (Mastering the Art of Japanese Home Cooking, an
oceanofpdf-flavored EPUB 2.0 package carrying EPUB3 markup) rejected `--all`
with a rising gate: 0f/8e/0w -> 0f/11e/0w. The gate held; the repair pass
itself had manufactured the regression it was rejected for. Three defects, one
shared lesson (the book now repairs accepted, 0f/8e/0w -> 0f/3e/0w):

- **The version gate reads a namespace-prefixed package element.** The book's
  OPF declares `<opf:package version="2.0">` and `_PACKAGE_VERSION_RE` matched
  only bare `<package`, so `package_version()` returned None and
  `--strip-epub3-attrs`/`--downgrade-epub3-tags` went inert on a book whose
  uncapped error mass was 2,507 epub:type + 137 section + 5 nav + 1 hidden.
  The issue #20 matcher lesson (package matchers accept the prefix) now covers
  the version read too.
- **The stub drop keeps image carriers whatever short text they carry.** The
  v0.47.0 image-carrier exemption required EMPTY body text; the oceanofpdf
  shells stamp a one-line ad link on every page they gut, so the COVER and
  TITLEPAGE -- image carriers the book needs -- counted as the stub class and
  dropped with 74 real shells. `_stub_is_image_carrier` now keys on the
  `<img>`/`<image>` presence alone, and carriers stay out of the license count
  and the returned set (placeholder text on an image page never licenses a
  drop). The audit side deliberately keeps its empty-text rule: an ad-stamped
  gutting still reads as the placeholder class it is. The Morimoto spine: 76
  docs dropped pre-fix, 51 after -- 23 gutted-but-illustrated pages keep their
  images.
- **Every prune drops the guide references it orphans.** The stub drop removed
  the cover's manifest item while the OPF guide still named
  `text/9780062344397_Cover.xhtml`: 2x OPF-031 + 2x RSC-007, four of the
  candidate's net-new errors. The new `prune_guide_refs_to` drops guide
  `<reference>` elements whose target path a prune removed (the stub cascade)
  or whose absence a prune confirmed (the manifest prune, the shell prune),
  wired beside the id-edge rewrite on all three cascades and
  comment/CDATA-protected like the guide's own fragment fixer.
- **nav and header join the downgrade map.** nav joined on the named RSC-005
  finding ("element nav not allowed anywhere"; the toc/landmarks/page-list
  navs of the EPUB3-on-EPUB2 conversion class). header joined through the
  unmasking door: epubcheck never reported it while the enclosing illegal
  `<section>` held each file's parse, so the source census showed no header
  findings and the section->div repair surfaced 91 of them -- one gate pass
  must converge, not trade one named class for another. Both follow the
  section rules (block children kept, the semantic name lands in class,
  stylesheet protection book-wide: this book's own `nav#toc ol` protected its
  navs, so those two findings stay, honestly, beside the charter-kept
  `hidden` attribute).

Suite: 1043 tests.

## v1.2.6 (2026-11-21)

### The strip never takes a document's own numbering (issue #38: Don Juan lost 62 stanza numbers)

The pre-v1.2.5 damage audit (prompted by the All About Cake REJECT) asked which
library books the strip had ever touched and whether the old gate could have
missed damage. Structural damage never applied: five books were REJECTED on
every historical run (The Sheik 205 blocks, The Prelude 999, The Science of
Good Cooking 1,770, Strange Code 12, The Tangled Web 1). But two applied books
carry real, minor damage the gate could never see, because epubcheck measures
well-formedness, not content semantics:

- **Don Juan (62 stanza numbers, issue #38).** The verse class: stanza numbers
  sit between blank-gap paragraphs in plain prose flow, and an enjambed stanza
  (Byron's comma-ended or lowercase-started stanzas) is the exact verse
  analogue of a page-number sentence interrupt, so both baked signals fired.
  The removals were delete-only: the stanza text is 100% intact, but 62 of
  2,011 stanza numbers are gone (63 gap sites in the current copy; the
  selection-effect proof is that 0 of 1,859 surviving adjacent stanza pairs
  follow a comma-ended stanza while 45 of the 63 gap sites do).
- **Roman Blood (one welded sentence).** The source OCR had page 145 both
  glued into the sentence and duplicated as a standalone paragraph; the old
  confident-merge welded the sentence around the leftover, and the applied
  copy reads "instead it's some rich 145  man down in Rome who comes up twice
  a year to play farmer." -- one stray number embedded mid-sentence. The
  second merge in the same book ("By Hercules," / 190 / "he said") was
  correct, and v1.2.5's flat-corridor gate now refuses both shapes.

v1.2.5 does not fix the verse class: stanza numbers sit in genuine prose flow
(blank gaps), so the flow gate never fires, and no text-shape signal can tell
an enjambed stanza's number from a real page bleed. The discriminator is
book-level and order-independent: **stanza/section numbers restart per unit,
so their values reappear across documents; page numbers are unique by
construction (pages never repeat).** `collect_internal_numbering` flags every
document whose standalone-number values are substantially shared with other
documents (>= 25%), and the strip takes no numbers from a flagged document;
`detect_page_layer` excludes them from both license signals. A single-document
book can never be flagged; front matter that restarts arabic numbering at 1
gets protected at the cost of missing those page numbers, never at the cost of
stripping verse numbers. The paginated shape keeps working: Roman Blood's
per-doc page ranges are disjoint, so its docs are never flagged, and the dense
page-layer fixture (unique values between many paragraphs) is untouched.

Re-run verification against every book the strip ever touched: Don Juan 0
(19/45 canto docs flagged), Kwaidan 0, Other Worlds Than These 0, Roman Blood
0, All About Cake 0 -- no behavior change on any current library copy. Kwaidan
and Other Worlds show no damage signatures; their historical removals were
genuine page furniture. Both damaged books stay as-is per Brandon's call; the
full audit trail lives in issue #38.

Tests: the internal-numbering class (canto docs flagged, disjoint page values
never flagged, front-matter restart protects the front doc only, verse numbers
survive both strip paths, paginated prose still strips beside verse docs, the
detector self-computes its flags) and a skip-gated regression over the real
Don Juan copy asserting the strip finds nothing. Suite: 1031 tests.

## v1.2.5 (2026-11-21)

### The pagination strip refuses layout it does not own (the All About Cake cookbook)

The testing facility gained a new fixture on 2026-11-20: All About Cake
(Penguin Random House, 138 MB), and the phase-1 sweep REJECTED it. The
`--all` candidate regressed 0f/1e/0w -> 1f/2e/0w: a net-new RSC-016 fatal
(an unterminated element where a table used to open) plus new RSC-012
broken-fragment errors, and the gate correctly refused to apply it.
Isolating the fired flags one at a time pinned the whole regression on
`--strip-pagination` alone; every other fix came back clean.

The strip's text-shape signals are blind to structure, and this book is
nothing but structure. Three failures compounded:

- **The merge swallowed a table (the fatal).** A recipe-intro paragraph
  followed by the ingredient table and a lowercase cell after it read as a
  confident interrupt (`lower_cont`), and the merge splice
  `[first.start, last.end]` replaced everything between the two prose
  paragraphs with one merged `<p>` -- including the
  `<p class="rec_line"/><table><tr><td>` opener run the block model never
  saw (`_P_RE` cannot match a self-closing start, and `<table>` markup is
  not a block at all). The rest of the table survived as orphaned closers
  behind the merged paragraph. Character conservation passed (the consumed
  markup carries no visible text) and the p/a tag-balance net passed (it
  reads only two names).
- **The page layer licensed a recipe sweep.** Hundreds of bare-digit
  quantity cells (`<p class="rilf">5</p>`) satisfied the ">= 20 standalone
  arabic numbers" signal and lowercase ingredient cells satisfied the
  interrupt signal (4 "confident interrupts" book-wide), so
  `detect_page_layer` fired and the aggressive path deleted 110 blocks of
  ingredient quantities.
- **The runhead classifier harvested the cells.** `1 tsp`, `large eggs`,
  `110g`: short non-numeric text repeated >= 8 times across a cookbook is
  exactly the running-header signature, and the cascade dropped them as
  page furniture hugging the deleted digits.

The fix is one principle applied at every destructive decision point:
**prose flow**. A number block sits in prose flow when at least one of its
immediate gaps (to the previous or next block) is pure whitespace; a digit
enclosed by foreign markup on both sides (a lone table cell) is layout
content, never page furniture, and one-sided furniture (the issue #31
divider-adjacent shape) stays in scope. A confident interrupt additionally
requires a flat corridor -- every gap between the prose, the number, and
the continuation prose is whitespace -- so the merge splice can never
consume markup the block model does not own (a self-closing divider inside
the corridor now degrades the merge to delete-only instead of swallowing
the divider). The runhead cascade only reaches runheads in the number's own
prose run. On the real bytes the signals now score zero across the board,
the sweep never licenses, and the strip finds nothing to remove: the book
reads `accept`.

A fourth safety net rides in `_safe`: the splice may not change ANY
element's open/close balance (the all-tag delta net). The p/a net reads two
names; the table-opener loss sailed straight through it. The net compares
per-tag deltas, not absolute counts, so a pre-existing stray close keeps
the strip running instead of reading as a splice error.

Tests: the prose-flow gate class (the table-boundary merge refused, cell
digits never swept and never licensed as a layer, divider-adjacent numbers
still swept but never merged, the runhead cascade stays inside the prose
run and still works inside it), the delta-net class (a foreign-tag balance
change refused, a pre-existing stray close tolerated, a legitimate merge
clean), and a skip-gated regression over the real facility fixture
asserting the strip finds nothing to remove. Suite: 1024 tests.

## v1.2.4 (2026-11-20)

### The cover analyzer resolves hrefs against the OPF (issue #36)

Every EPUB whose package document lives in a subdirectory had its cover
judged `cover file absent from the archive`: the analyzer resolved the
manifest item's href against the archive root instead of the OPF's own
directory. Manifest hrefs are OPF-relative by specification, so on the
common publisher layout (`OEBPS/content.opf` with the cover at
`OEBPS/Images/cover.jpg`) the lookup missed, and 6 of 8 EPUBs in the
2026-11-18 cookbook batch read as coverless while their covers sat exactly
where the package said they were. The analyzer now resolves through the
loader's own OPF path (the same basis the spine resolution already uses),
keeping percent-decoding, fragment stripping, and path normalization. The
inverse hazard is covered by test: a root-level image can no longer satisfy
a nested package's cover reference.

Fix adopted from PR #37 (OpenDeernet) with its test matrix: both EPUB 2
meta and EPUB 3 `properties="cover-image"` wiring, nested packages,
parent-relative hrefs, percent-encoded names, fragments, and the
root-image negative case. Audit reports only; no repair or gate behavior
changes, and the record vocabulary is additive (`Book.opf_path`).

Suite: 1014 tests.

## v1.2.3 (2026-11-20)

### The census cap fix: observe against epubcheck 5.4.0

The oracle moved and the observatory had to follow it safely. epubcheck
5.4.0 caps serialized JSON message entries at 25 per ID-and-text
combination by default (the new `--maxOfEachMessage` option). The observe
census counts those entries and their summed locations, so the default cap
would have silently shrunk repetitive-code books and poisoned every
`--against` trend diff taken against 5.3.0-era artifacts, which had no cap.
ObserveSweep now pins the uncapped scale before `generate()`. The repair
gate was never exposed: its counters come from the checker totals block,
not the messages array.

The pin itself had to survive compilation. The census harness compiles
against the resolved jar's classpath, so a direct call to the 5.4-only
`setMaxOfEachMessage` setter failed compilation outright on any pre-5.4
oracle and killed the whole census JVM: every book surfaced as "unreadable"
in a clean, exit-0 artifact (live-replicated against the 5.3.0 jar: 3 real
books, clean 0, unreadable 3). The call now goes through reflection: it
compiles against any classpath, lifts the cap on 5.4 and later, and no-ops
on older oracles, which are uncapped by nature. Verified identical counts
under both the 5.3.0 and 5.4.0 jars.

The release also carries the day's records: the roadmap's 2.0 program (the
library updater, planned and decided) and the 2026-11-20 opportunities
census (four measured 1.x roads with specimens), and 2.0-A marked partially
done: epubcheck 5.4.0 is the machine's default oracle with `update_epubcheck`
added to the update suite, and the baseline observe ran under the 3.4 rules.

Suite: 1012 tests.

## v1.2.2 (2026-11-17)

### The half-spine veto (issue #35): the shell census read the wrong layout

One specimen, two fixes. The Flux amputation (live in the 2026-11-17
mega-batch: `dead_spine_items_pruned:31` on a book whose archive carried
every document, spine applied down to a lone 758-byte title page behind
which 31 content docs sat unreachable) had a root cause in the census and
a hole in the gate, and this release closes both.

- **The shell census reads the layout its hrefs are written in** (the
  v0.52.0 lesson, census edition). The `--prune-dead-spine` census checked
  each manifest href against the renamed output layout and consulted the
  raw source layout (`present_src`) only for the #26 delim variant, so
  whenever `--encode-url-spaces` co-fires, every raw-space href "misses"
  and reads dead. Flux measured a 97% shell signature (31 of 32 content
  items) on a book whose files were all present under the spellings its
  hrefs carry; the census now consults the source layout for the plain
  href before judging an item dead, because an item whose file exists in
  the layout its href is written in is the rename pass's repair class,
  never prune material. The diagnosis also explains the issue's off-by-one
  clue: pre-fix, the prune amputated the documents whose references the
  rewrite pass would have covered (30 rewritten instead of 61). Flux now
  repairs cleanly: 31 entries renamed, 61 references rewritten, zero items
  pruned, zero dangles.
- **The half-spine veto**: `process_book`'s structural veto gains its
  second arm beside the #10 spine-collapse check. The dangle-count veto is
  blind to a prune: pruning removes the dangling declarations along with
  the rest, so an amputation LOWERS the dangle count to zero while
  epubcheck measures an error win on the smaller book (Flux measured
  `0f/38e/31w -> 0f/30e/0w`). The rule, resolved-vs-resolved per the
  issue's Elminster-rule intent: a `dead_spine_items_pruned` candidate
  whose spine resolves to less than half of what resolved before the
  repair is a REJECT with `(spine halved)` in the summary, regardless of
  the epubcheck delta and regardless of which promotion produced the
  verdict (the entries_renamed no_worse promotion and the #26 missing-file
  mask both rank below it). Counting documents that RESOLVE on both sides
  keeps the genuine shell's v0.64.0 contract intact: the Wandering Inn
  prune drops only never-resolving positions, so the same documents
  resolve before and after and no veto fires; only a prune that orphans
  live documents trips the arm. A prune that leaves exactly half the
  resolution is not the class ("less than half" is strict).
- `spine_dangles` generalizes into `spine_resolution` (total, resolved,
  dangles; the old name delegates), the same fail-open probe contract as
  before: a package the probe cannot read carries no evidence and vetoes
  nothing.

Suite: 1012 tests.

## v1.2.1 (2026-11-16)

### The latent-lookbehind cleanup (issue #34)

Issue #30 (v1.1.1) fixed the three id-attribute matchers, but the pre-commit
review had also flagged two adjacent matcher families sharing the same
`\b`-fires-after-a-hyphen shape, left out of scope there and filed as issue
#34. This patch release is that cleanup: no CLI surface change, behavior
tightened to what the docs already promised.

- **`--fix-ids` edge matchers**: the `fallback=`, `media-overlay=`, spine
  `toc=`, and both `meta content=` cover matchers in `fix_manifest_ids`
  anchored on bare `\b<attr>=`, so `data-fallback="0-item"` /
  `data-media-overlay=` / `data-toc=` / `data-content=` read as the manifest
  edge attribute; a value colliding with the rename plan would have rewritten
  arbitrary data while the real edge attribute beside it stayed. All five now
  carry the `(?<![\w:.-])` guard (unprefixed-only, the `_IDREF_ATTR_RE`
  precedent: OPF edge attributes are never namespaced).
- **The NCX uid sync and the cover-meta hybrid**: `_DTB_UID_RE`,
  `_DTB_UID_RE_REV`, and `_COVER_META_RE`'s lookahead carried the same shape
  (`data-name="dtb:uid"` / `data-name="cover"` read as the real thing). The
  same guard lands there; `data-name="cover"` is no longer wired or removed
  by `--fix-cover`, and a data-attribute dtb:uid no longer answers the uid
  sync. (`_EDGE_ATTR_RES` and `_COVER_CONTENT_RE` were already
  whitespace-anchored and needed nothing.)
- **Pagination anchor guards**: `_ID_ANCHOR_RE` and `_OPEN_ID_RE` matched
  `\bid=`, so `data-id="page7"` -- arbitrary data no reader can resolve --
  over-protected a number block from the strip (kept when it should have been
  removable). The anchor is the #30 class generalized to xml:id now: `id` and
  `xml:id` both count (xml:id is an id the oracle resolves fragments against,
  per the v1.1.1 anchor-index ruling), `data-id` protects nothing.
- **The completion pass** (the v1.2.1 review probed three more same-class
  matchers that still fired, so the release is honestly "every remaining"):
  `--fix-package-version` rewrote a `data-version="1.0"` on the `<package>`
  element; the guide's cover-statement scan read `data-type="cover"` as the
  producer's cover reference (a misfire, not just conservativeness: a
  dangling cover meta was re-pointed at the data-type reference's target);
  and `fix_pagelist_class`'s satisfaction checks accepted `data-class` /
  `xml:id` as the plain `class`/`id` epubcheck demands, suppressing the
  insertion the flag exists for. All three carry the anchor now: a
  data-* attribute never satisfies or triggers, and an xml:id pageList gets
  the plain `id` inserted beside it.

Suite: 1002 tests.

## v1.2.0 (2026-11-16)

### The CSS dead-font drop (issue #27)

Found 2026-11-13 converting four azw3 cookbooks to epub with ebook-convert
before import. The converter carries the source's `@font-face` CSS
declarations but NOT the font payloads they reference: the output's
`page_styles.css` and `page_styles1.css` fill with blocks whose `src` is the
literal placeholder `url(styles/XXXXXXXXXXXXXXXX)` -- fonts named in the
source (Dante, Nexa, SourceHan, FreeSans) but never carried over. epubcheck
reports each dead reference as RSC-007 (Referenced resource could not be
found): live counts 149/316/159/450 errors across the four files, 0 fatals.
The gate's `--all` set never converges them: `--prune-missing-resources`
works the OPF manifest, and these references live in CSS `url()`, where no
item exists to prune (the OPF never declared the fonts).

- **`--strip-dead-font-faces`** (structural repair #35): for every
  `@font-face` block in a stylesheet, resolve each `url()` reference
  against the archive (the shared href resolver: XML entities, then RFC
  3986 percent-decoding, relative to the stylesheet's directory). A block
  whose every reference misses the archive is dead by construction -- the
  font never loaded, so the fallback rendering is what the file already
  does -- and drops, rendering-neutral. The semantics-preserving guards
  (the last two from the pre-commit review): one live `url()` keeps the
  whole block; a scheme, query, fragment, raw space, or empty reference
  keeps it (never guessed at: first `#`/`?` starts fragment/query, so a
  query-carrying url whose path portion exists is a LIVE reference); a
  `local()`-only block is not this class; a block with nested braces the
  flat-brace matcher cannot read exactly is refused; and comments are
  never rewritten -- XML comments and CDATA through the protected-region
  split, plain CSS comments through a span-intersection check (a `}`
  inside a comment truncates the flat-brace match short, and a drop
  keyed on the match START alone would leave comment garbage in the
  stylesheet), because dropping a commented-out block is a byte change
  epubcheck cannot measure that another flag's gain could carry into an
  applied candidate.
- **Gate behavior**: normal `gate`, like the other reference repairs --
  the RSC-007 count is the measured gain. Runs on `.css` entries only.
  When `--encode-url-spaces` renames entries, the pass judges references
  against the pre-rename layout (first in the stylesheet branch, before
  the reference rewrites), so a live font under a raw-space name can
  never read as dead.
- **Facility verification** (the two pristine converter outputs the issue
  attached): scoped-flag gate runs 0f/6e -> 0f/3e (16 blocks dropped) and
  0f/5e -> 0f/2e (25 blocks dropped), both ACCEPT, zero residual
  RSC-007 -- the remaining errors are other flags' classes (`epub:type`
  scrubs, colon ids) and clear under their own flags.

Suite: 985 tests.

## v1.1.1 (2026-11-16)

### The audit batch (issues #28-#33)

Six defects filed from the 2026-11-16 deep codebase audit, each one
live-replicated before the fix. No CLI surface changes: every fix tightens an
existing flag's behavior to what its documentation already promised.

- **`--fix-id-colons` fragment sync (#28)**: `fix_ncx_src_fragments` followed
  the old colon-only predicate, so a digit-led id (`<body id="0-25c121ec">`)
  renamed on the content side left its NCX `content src` fragment untouched
  and the ToC dangled against the id that no longer existed, and a digit-led
  COLON-bearing id translated to two different spellings (`id_1_intro` on the
  content side, `1_intro` in the NCX). The NCX half now uses the same
  `_is_invalid_ncname` predicate and `_ncname_rename` scheme as the content
  ids, and both fragment passes (the NCX `src` and the in-document `href`)
  carry the quote-tempered idiom: an apostrophe inside a double-quoted value
  (`href="c1.xhtml#Lisey's_story"`) translates whole instead of truncating
  at the apostrophe and never translating. Two guard rails came out of the
  pre-commit review: a fragment carrying an escape (a percent-escape like
  `#caf%C3%A9` or an entity reference like `#caf&eacute;`) is refused
  outright, because it names its target under decoding rather than NCName
  spelling and renaming the encoded form would manufacture a target that
  exists nowhere (undoing this release's own #29 decode match whenever both
  flags run, which `--all` always does); and both matchers are
  whitespace-anchored with the optional namespace prefix, so `data-href` and
  `data-src` values are out of scope while `xlink:href` stays covered.
- **Percent-decoded fragments (#29)**: `--strip-broken-anchors` compared raw
  attribute fragments while the wire spelling of a link to a non-ASCII id is
  percent-encoded (`href="#caf%C3%A9"` naming `<h2 id="café">`), so valid
  links lost their href; the NCX and OPF guide halves dropped the same valid
  ToC entries and landmarks the same way. All three cleaners decode the
  fragment (XML entities, then RFC 3986 percent-decoding -- the same chain
  the href resolver has always applied to the path) before the existence
  check. Cyrillic ids (`#%D1%82%D0%B5%D1%81%D1%82` naming `id="тест"`)
  survive too.
- **id-attribute lookbehind guards (#30)**: `\bid=` also fires right after a
  hyphen or colon, so `data-id` and `xml:id` read as THE id in three
  matchers: the duplicate-id rename (a `data-id="c1"` made the real
  `id="c1"` a "duplicate" and renamed it away from the fragments pointing at
  it), `fix_manifest_ids` (a manifest item's `data-id` was renamed while its
  real id stayed), and the anchor indexer (`ids_by_doc` collected data
  attributes as link targets). All three now carry the `(?<![\w:.-])` guard
  `fix_id_colons` has had since v0.32.0. The anchor index keeps a deliberate
  exception: `xml:id` is a real XML id the oracle resolves fragments against,
  so the anchor collection still reads it (a dedicated `(?:xml:)?id` pattern)
  while the strict rename matchers exclude it.
- **Self-closing paragraphs (#31)**: `--strip-pagination`'s paragraph matcher
  matched `<p class="divider"/>` as a block start; with no `</p>` of its own
  the match ran forward to the NEXT paragraph's close tag, welding divider
  and content into one block whose text could read as a page number and
  strip real markup with it. The matcher refuses a `/` immediately before
  the closing `>`.
- **The downgrade's shields (#32)**: `--downgrade-epub3-tags` ran unshielded
  `re.sub` over the whole document, downgrading markup inside commented-out
  sections and CDATA (phantom transform counts, the CDATA invariant broken);
  it runs through `outside_protected_map` like every other markup transform
  now. Its class merge matched `data-class=` and appended the semantic hook
  to arbitrary data while the element's real class stayed untouched; the
  matcher is whitespace-anchored.
- **The declarer's close tag (#33)**: `--declare-missing-items` located the
  manifest close tag by the literal string `</manifest>` and silently
  no-opped on prefixed (`</opf:manifest>`) or whitespace (`</manifest >`)
  spellings; the close-tag matcher now carries the same namespace-prefix
  tolerance as every other OPF matcher.

Suite: 972 tests.

## v1.1.0 (2026-11-09)

### The delimiter-damage repair (issue #26)

A raw `#` in a filename reference defeats its own resolution: the bookmate
conversion of Elminster: The Making of a Mage stamped `#01` into 36
filenames, every manifest href parsed as file `Elminster_` plus a fragment,
epubcheck read RSC-001 'File ... could not be found', and the archive's 38
documents sat unreachable. The defect's real danger was the gate's answer:
the ACCEPTED candidate was the shell prune dropping all 36 live documents
(0f/3e -> 0f/1e by deleting them, against the encode's 0f/3e -> 0f/6e by
opening them), a 2-doc husk shipping as an error-count win -- the inverse
of the #10 spine collapse, invisible to the dangle veto because pruning
LOWERS the dangle count.

- **`--encode-ref-delims`** (structural repair #34): percent-encode a
  literal `#`/`?` in internal src/href and stylesheet url() references,
  under two required gates -- the reference must NOT resolve as written
  (its path portion, read the way the oracle parses it: first `#`/`?`
  starts fragment/query) and the delimiter-encoded spelling MUST match an
  archive entry (the issue #19 decode-before-lookup mechanism; entries
  stay raw-spelled). Working fragments are never touched, `a`-and-`a#b`
  both-exist keeps the RFC spelling, genuinely missing files stay as
  written, numeric-entity values are refused wholesale (the entity's own
  spelling carries a raw `#`; the verbatim rewrite would corrupt a working
  reference into a malformed entity), and an empty-path value (`#intro`)
  is an in-document anchor, never filename damage.
- **The shell census guard**: the `--prune-dead-spine` dead set excludes
  delim-recoverable items (against the output layout AND the raw layout,
  closing the co-fired rename hole where output-layout names would miss
  the raw-spelled variant). The Elminster shape can never cross the 50%
  shell signature again; a mixed book prunes only the genuine dead.
- **The missing-file mask bar**: when `refs_delim_encoded` fires, the
  keyed promotion replaces the error-cleanup answer -- net-new fatals
  reject, a still-fatal candidate stays partial, a fatal-free candidate
  accepts the unmasking rise (documents epubcheck never parsed surfacing
  their own latent damage); the #10 spine veto still overrides.
- **The audit says what the archive holds**: the loader counts
  `spine_missing_delim` and the shell verdict runs on the genuine
  fraction -- the Elminster fixture reads ADVISORY naming the encode,
  never SHELL/re-source; a true shell still reads SHELL.
- **Two latent gaps closed**: the OPF branch dispatch never listed
  `--encode-ref-brackets`, so its documented OPF coverage could not fire
  on a standalone selection (now listed, pinned by a real-core row); and
  the stylesheet decode lacked the markup branches' non-UTF-8 guard once
  the reference encodes select that branch (a windows-1252 stylesheet is
  copied byte-for-byte, `non_utf8_docs_skipped`).

On the facility fixture (`elminster-hash-in-href-broken.epub`, kept
permanently): probe accepts 0f/3e/0w -> 0f/4e/0w with refs_delim_encoded:36,
no amputation, spine dangles 36 -> 0, all 38 documents resolve, and the
audit flips SHELL -> ADVISORY. Suite: 943 tests.

## v1.0.0 (2026-11-05)

### 1.0: the contract is the promise

bindery-cli is 1.0. The observatory's final cycle states the mission's
completion in numbers: the library's default-pass preview answers
accepted 0 / partial 0 / rejected 0 / equal 46 -- the arsenal has nothing
left to give on this library -- clean sits at 4,126 of 7,156, error mass
at 11,455 (from 16,182 across the session's waves), and the library
carries ZERO fatal books. 2,055 books were repaired across the session's
waves; every finding class in the census is dispositioned: repaired,
detected at intake, or leave-measured with a recorded reason.

**What 1.0 means** (the stability contract, now a section in spec.md):
the flag surface is additive from here -- new opt-in flags may appear,
existing flags' names and documented semantics do not change; the gate's
improvement/no-worse bars, the spine-collapse veto, and the shell
signature's 50% gate are stable; the JSON record vocabulary, the fix
breakdown, the exit-code contracts, and the observe schema (v2) are
stable, and downstream consumers can pin `bindery>=1.0`. Predicate
refinements ship documented in patchnotes with oracle evidence -- the
standard this session set (base-free v0.62.0, the doctype narrowing
v0.63.0, both proven against epubcheck before they moved).

**This release carries**: the shell-% denominator fix (a shell now reads
its true manifest fraction -- 75% for the Wandering Inn shape -- instead
of the resolved-spine-only denominator that read shells at over 100%),
and the 1.0 stability section in spec.md plus the README status line.
The tool itself is v0.64.0's: `--prune-dead-spine` closed the Wandering
Inn repair (both books live-applied at 0f/2e and 0f/3e from 0f/739e and
0f/742e), and the remaining census is the documented leave-measured
edge.

Suite: 917 tests.

## v0.64.0 (2026-11-05)

### --prune-dead-spine: the shell repair

The Wandering Inn feasibility dig proved the recipe on the facility
copies (0f/742e -> 0f/5e, 0 fatals, a complete coherent book of its own
chapters); this release builds it as a flag. The diagnosis falsified the
2026-10-25 "different spelling" hypothesis: Book 18 and Book 19 carry
their REAL, complete chapter ranges (730-742 and 743-755, full-size
prose docs) -- the converter shipped the right chapters and wrote the
ENTIRE serial manifest, so 738 and 736 of 755/752 manifest items name
files that were never this book's chapters. The books are not damaged
goods: they are complete books wrapped in another book's manifest.

`--prune-dead-spine` fires ONLY at the shell signature -- half or more
of the manifest's content hrefs name files the archive does not carry
(the audit battery's `shell` analyzer, v0.63.0, names the same shape).
At the signature it drops the dead manifest items and the spine itemrefs
that name them, prunes the dead NCX navPoints (the existing
dangling-target prune, coordinated on via a dataclasses.replace), and
re-sequences the surviving playOrders to 1..K. Below the signature --
a lone missing chapter, a broken fragment -- it never fires: the spine
non-goal ("missing spine documents mean corrupt archives or broken
fragments") stays in force for ordinary damage, now with a third,
measured exception: the wholesale shell.

Two live findings the build closed out:

- **The playOrder contract is not base-free on the shell shape.** The
  v0.62.0 base-free clause was built from a minimal matrix that validated
  offset runs (448..461-shaped) clean -- but epubcheck 5.3 flagged BOTH
  "playOrder sequence has gaps" AND "the first playOrder value is not 1"
  on the post-prune Wandering Inn NCX. The oracle rules: the shell
  repair re-sequences to 1..K unconditionally (a `force` parameter on
  `fix_ncx_playorder`), and the base-free clause's test matrix gains the
  shell shape as a known divergence.
- **fix_ncx_playorder gains `force`**: the shell repair's playOrder
  half must re-sequence even where the contract reads satisfied.

The proven end state on the facility copy: 0f/5e (from 0f/742e), a
complete readable book of its own chapters -- nothing real is lost; the
dropped positions never resolved in any reader.

Suite: 917 tests.

## v0.63.1 (2026-11-04)

### Two single-flag live-verification catches

Running each v0.63.0 flag alone against its real carriers caught two
wiring slips the --all-sized sweeps could never see:

- **`--encode-ref-brackets` alone was a silent no-op**: the encode reads
  `present` (the archive existence set), but `present` only fills when
  one of the prune/anchors/media-types/declare/prune-NCX flags asked for
  it -- the new flag wasn't in that guard, so the set stayed empty, every
  reference resolved to nothing, and the flag answered "no applicable
  fixes" on a book whose NCX carries 59 bracket srcs (The Given Day:
  `Dennis_Lehane_-_The_Given_Day_[html]_split_000.html`). The guard now
  includes the flag; the live apply encodes 59 NCX srcs, zero raw left.
- **The audit CLI's `--only` choices lacked `shell`**: the analyzer
  shipped in v0.63.0 but `bindery audit --only shell` died at argparse
  (invalid choice). The choice is registered.

Suite: 913 tests.

## v0.63.0 (2026-11-04)

### The harvest census: two new flags, the id scope, and the shell detector

The 2026-11-04 dig asked the honest question about the remaining 14,109
error mass, and the answer was: not entirely the floor. A stratified
family census over the RSC-005 carriers plus live diagnosis of the
RSC-001/RSC-020 populations surfaced three repairable lanes, built here
with the specimen-first discipline:

- **`--strip-presentational-attrs`** (the census's largest attribute
  family): strips the deprecated presentational hints the XHTML 1.1 DTD
  rejects wherever they appear -- `align`, `valign`, `border`, `bgcolor`,
  `vspace`, `hspace`, `compact`; body's `link`/`vlink`/`alink`/`text`/
  `background` (body-scoped; `link` on anything but `<body>` survives);
  `type` on list elements (`style`/`link`/`script` keep theirs); the
  Amazon `data-AmznRemoved` scraper junk. HONEST CAVEAT (Brandon-approved
  2026-11-04): these are presentational hints, and readers that honor
  them render differently after the strip.
- **`--encode-ref-brackets`** (RSC-020's 59-book bracket lane, 1,439
  messages): percent-encodes raw `[`/`]` in the PATH portion of internal
  references whose target exists -- the issue #19 mechanism
  (`encode-url-spaces` only does it while renaming space-bearing entries,
  so brackets without spaces were uncovered). Fragments and queries stay
  raw, entry names stay raw, external and unresolvable references stay as
  written; runs on content documents, the OPF, the NCX, and stylesheet
  `url()` tokens.
- **`--fix-id-colons` broadened**: the predicate goes from colon-bearing
  to every value `_is_invalid_ncname` rejects -- digit-led scraped ids
  (`<body id="0-25c121ec...">`, the census's 72-location family),
  apostrophe-bearing calibre ids (whose content-doc half could never hold
  the apostrophe: the value charset `[^"']+` was the issue #3 blind spot
  again; the matcher is the tempered pattern now). The rename base is the
  manifest scheme's (`id_` + sanitized), fragments sync, and the NCX half
  (`fix_ncx_src_fragments`) broadens identically.
- **The audit battery gains the `shell` analyzer** (the Wandering Inn
  detector, advisory by contract): the fraction of spine positions whose
  files the archive never carried -- 738/752 and 736/752 on the two
  shells -- at or over 50% reads SHELL: re-source, never repair. The
  manual handling of the two shells (Brandon re-sources; the spine guard
  was CORRECT to refuse) is documented in docs/OBSERVE-RESEARCH.md and the
  report.

Also moved: the XML NCName check and sanitize scheme now live in
transforms.py (the vendored base), shared by the manifest half and the
broadened content-doc half; `_sanitize_ncname` stays prefix-free with the
prefix in the callers, so the manifest scheme is single-prefixed.

Suite: 913 tests.

## v0.62.2 (2026-11-04)

### The review batch: the insert-branch fix and the inventories, closed

A three-reviewer pass over the v0.62.x range (code review, test-gap map,
docs-vs-code audit) converged on one ship-blocking defect and a set of
smaller findings; this patch carries every fix.

- **`--fix-item-properties`'s insertion branch emitted malformed XML**
  (ship-blocking): an item with no `properties` attribute got the new
  attribute appended after its self-closing solidus
  (`<item .../ properties="scripted">` -- a violation of EmptyElemTag), so
  the gate rejected every candidate on exactly the books the flag targets.
  No test had ever driven the branch: every fixture pre-carried
  `properties="nav"`. The branch now appends before the solidus
  (`properties="scripted"/>`), a fixture pins the self-closed well-formedness
  with an ElementTree parse, and the paired-item shape is covered too. The
  affected books will harvest on the next `--all` sweep.
- **`fix_missing_title`'s empty-title fill is head-scoped**: an empty
  `<title>` inside `<svg>` is the image's accessibility name and hover
  tooltip -- filling it with "Unknown" is a visible text change the gate
  cannot measure. The fill now runs inside the `<head>` section when one
  exists; a document with no head keeps the document-wide behavior.
- **`--fix-double-colon-tags`' tail is bounded** at 120 characters: a
  pseudo-tag whose own bracket was escaped (`<b::c&gt;`, only the leading
  `<` raw) would run the lazy tail to the next real tag's `>` and swallow
  prose plus markup into display text -- damage the gate cannot always see.
  Real code constructs are short; the bound keeps any failure local.
- **The on\* handler disjunct is gone from the item-properties census**:
  `\son[a-z]+=` lexically cannot tell a handler from `only=`/`once=`, and
  the handler demand was never verified against the oracle the way the
  `<form>` demand was (tag-off bisection). The census keeps the
  oracle-verified `scripted` triggers (`<script>`, `<form>`).
- **`_scan_doctype_span` refuses unterminated declarations**: a `<` met at
  bracket depth 0 before any `>` means the next tag has begun and the
  declaration's true end is unknowable -- the span must not swallow it.
- **The guide-prune docstring matches the code**: both element shapes are
  removed (self-closed and paired), not "self-closed only".
- **The documentation inventories caught up** (the drift the reviews
  measured): README's opt-in list gains the seven flags it was behind
  (two of them since v0.51/v0.59), spec.md's structural section gains the
  four v0.62.0 behavioral bullets and the safe-opt-in section for
  `--fix-double-colon-tags`, the body counts read thirty/twenty-seven, and
  AGENTS.md's inventory carries the five new flags. The v0.62.1 entry's
  claim that the spec drift was closed was true only of the intro counts;
  this entry closes the rest of it.

Suite: 895 tests.

## v0.62.1 (2026-11-04)

### --fix-double-colon-tags: the pseudo-tag escape, and the last fatal's repair

An XML name can carry at most one colon (the QName production is
`(NCName ':')? NCName`), so a pseudo-tag whose name contains `::` is
never markup -- every occurrence is unescaped author text, and the
parser dies on it with a fatal RSC-016. The Book of Debugging's C++
code samples carried exactly that: `std::vector<std::shared_ptr>` with
the template's closing bracket escaped as `&gt;` but the pseudo-tag
itself raw, at `EPUB/xhtml/part3.xhtml:399`. It was the library's one
remaining fatal after the 2026-11-03 wave.

The new opt-in flag escapes both ends of the construct, restoring
exactly the text the author wrote. Real markup is unreachable by
construction: the double colon lives in the name grammar itself, so no
legal tag can match, and prose comparisons (`a < b`) never form the
shape. Nested templates escape inner-first until stable, and the
trailing `>`s of a fully-escaped nesting stay raw -- legal text that
renders as `>`. Live on the facility specimen: `1f/15e/0w -> 0f/14e/0w`,
the gate accepts, and the book opens again. The unmasked residue
(the OPF-030/048 uid-empty family, the XHTML 1.1 strictness findings
the fatal was masking, and the `<int>`/`<dbghelp.h>` header-name
pseudo-tags, which are legal QNames and ride the content-model lane
rather than this one) is the manual list the observatory tracks.

Also closes a spec.md drift the release audit noted: the four v0.62.0
flags join the structural-repairs inventory (now thirty) and this flag
joins the safe opt-ins (now five).

Suite: 887 tests.

## v0.62.0 (2026-11-03)

### The observatory batch: three predicate repairs and four new flags

The 2026-11-03 whole-library observatory run answered the default pass's
`0/0/0` (nothing applies, nothing rejects) with two discoveries: twelve
census codes had never been triaged, and the full `--all` arsenal's 322
rejections were 283 bundles poisoned by two transforms whose firing
predicates outran what epubcheck actually polices. This release carries the
batch that came out of it, every piece verified against epubcheck 5.3 on
real specimens or minimal matrices before the code moved.

**The three predicate repairs** (the playOrder precedent repeating):

- `fix_ncx_playorder`'s contract demanded values 1..K; the oracle polices
  sharing, distinctness, and gaps and never the base (Age of Innocence
  validates clean at 0..43; singleton-2, pair-2-3, and offset-5-8 verified).
  The clause is base-free contiguous now, silencing the 107 no-op
  renumberings the observatory measured while keeping every real fix.
- `fix_pagelist_class` inserts the collision-checked id alongside the
  class: class-only insertion flipped epubcheck into demanding the id on
  the element that had just gained the class (Feel Free: bare pageList
  validates clean, `class="pages"` alone draws RSC-005 'missing required
  attribute "id"', id+class validates fully clean) -- the 215-rejection
  poison. The books that used to regress now measure flat; the ones that
  used to accept still do.
- `fix_missing_title` fills the self-closed `<title/>`: the paired-fill
  branch was unreachable dead code behind the no-op check, so every
  self-closed shape fell through to injection beside the standing tag
  (the 70-rejection poison; 84 sampled reject docs, all exactly
  `<title/>`, each gaining RSC-005 'element "title" not allowed here').

**The four new flags** (the never-triaged census lanes):

- `--fix-package-version` (OPF-001, 26 books): rewrites the literal
  `version="1.0"` on the package element to `"2.0"` -- an EPUB version
  epubcheck cannot parse. Refuses everything else: the OEB-1.0-namespace
  package with no version attribute is the designed refusal, and any other
  spelling would be a guess about the producer's intent. Audition
  validates fully clean after the bump.
- `--fix-doctype` (HTM-004, 135 books): replaces a content document's
  DOCTYPE when it carries a public identifier its package profile forbids
  -- EPUB 3 requires any DOCTYPE to be `<!DOCTYPE html>` (an XHTML 1.x
  public doctype is a spec violation), and EPUB 2's OPS content docs are
  XHTML 1.1 (the Hound-of-the-Baskervilles shape: found 1.0 Strict,
  expected 1.1). Both census shapes verified on facility copies. The
  first build also inserted a DOCTYPE when absent; the whole-library
  firing census measured that flat on ~2,400 of 2,545 firing books -- an
  absent DOCTYPE is legal in both profiles and the oracle tolerates it --
  so insertion was removed before release: the flag fires only where the
  declaration exists and is wrong. A whitespace-variant of the expected
  form is a no-op, and a DOCTYPE carrying an internal subset is never
  touched (the subset declares entities).
- `--prune-invalid-guide-refs` (OPF-032, 125 books): removes guide
  `<reference>` elements whose target is declared but is not an OPS
  content document -- the Random House `msr` guide block pointing
  cover/thumbimage references at JPEGs is the dominant fingerprint. The
  guide is furniture, so removal is content-neutral; a reference to an
  undeclared file stays OPF-031 (declare-missing's lane), as do external
  schemes and paired elements. Widdershins validates fully clean after
  the prune.
- `--fix-item-properties` (OPF-014, 74 books): a whole-book census reads
  what each content document contains and merges the tokens into the
  owning manifest item's `properties` attribute, sorted and deduplicated.
  `scripted` from a `<script>` element, an on* handler attribute, or a
  `<form>` -- epubcheck 5.3 demands scripted for form documents, proven
  by tag-off bisection on the Rustonomicon's scraped GitHub page; `svg`
  from an `<svg>` element; `remote-resources` from an absolute-scheme src
  attribute, a remote `<link href>`, or a remote CSS url(). EPUB 3
  packages only: the matrix proved declaring `properties` on an EPUB2
  item draws the illegal-attribute finding while its OPF-014 demand
  stands, so the EPUB2 carriers refuse and stay measured. The census's
  own lane specimen (Rustonomicon) cleared its OPF-014 live.

Suite: 878 tests.

## v0.61.1 (2026-11-03)

### The hex-ref href crash, and the sweep that survives it

The first whole-library `--all` dry run (the 2026-11-03 observe lane)
crashed with exit 1 forty minutes in: `_decode_numeric_refs` raised
`ValueError: invalid literal for int() with base 16: 'x2013'` inside the
prune's content-doc pass, and the exception escaped the sweep's repair
loop, killing the run and its report.

Two fixes:

- **The decoder** (epub.py): `_NUMERIC_REF_RE` captured the hex ref's `x`
  into the digits group (`&#x2013;` -> `'x2013'`) and the repl fed the
  whole capture to `int(_, 16)`. XML spells hex character references with
  a lowercase x only, so the regex was right and the int call ate the x;
  the fix strips the prefix before the int. The bug sat dormant since
  v0.58.0 shipped the decode because the resolver runs only on the opt-in
  paths (prune, anchor strip), so the default pass never met it. Library
  census: 36 hex-ref hrefs across 5 books, every one an external URL
  (en-dashes and ampersands in macmillan/tor/techcrunch query strings)
  that the decode reaches before the scheme check discards it. Five new
  tests pin the decode, the internal-href contract extended to hex, and
  the crash shape end-to-end through `strip_missing_file_hrefs`.
- **The sweep crash guard** (cli.py): an unexpected per-book exception is
  now that book's `error` verdict (`crash (ValueError): ...; not
  applied`), counted in the existing errors tally and flowing to --json
  like every other record, instead of a run-killing traceback. The
  unified trouble exit contract is unchanged. The single-file repair
  verb keeps its traceback: there an operator is watching one book.

Suite: 838 tests.

## v0.61.0 (2026-11-02)

### Issue #25: fix-empty-body injects `<p>&#160;</p>`, not bare `&nbsp;`

Space Prison (Calibre book #11556, the Pyramid 1960 scan-conversion rip)
surfaced the defect in a phase-3 sweep: the book's 205-byte shell page
(`OEBPS/text00001.html`, `<body></body>` under an XHTML 1.0 Strict
DOCTYPE) made `--fix-empty-body` flip its own `--all` candidate from a
clean decrease (`0f/6e/0w -> 0f/5e/0w` core) into a regression the gate
had to refuse (`0f/6e/0w -> 1f/4e/0w --all`), the delta exactly
`fix_empty_body:1` and the new count a FATAL RSC-016, "The entity nbsp
was referenced, but not declared".

The root cause has two halves, both verified against epubcheck 5.3 with
a minimal-EPUB matrix across XHTML 1.0 Strict / Transitional / XHTML
1.1 / no-DOCTYPE shapes on EPUB2 packages and plain `<!DOCTYPE html>`
on EPUB3:

- epubcheck validates EPUB2 content docs against the XHTML 1.1 DTD and
  resolves named entities only from DTDs it carries locally (the XHTML
  1.1 one). `&nbsp;` is not one of XML's five predefined entities, so
  under every DOCTYPE epubcheck does not resolve locally -- XHTML 1.0
  Strict and Transitional, and no DOCTYPE at all -- the injection was
  an undeclared-entity parse fatal. EPUB3 is no refuge: XHTML content
  documents are validated as XML there too, and `&nbsp;` is fatal
  under every DOCTYPE shape tested.
- The XHTML 1.1 body content model is block elements only, so bare
  character data (named or numeric) never satisfied it anywhere: the
  error the fix was named for ("element body incomplete") never
  cleared. The old injection therefore never once applied under
  epubcheck 5.x -- every run was either a fatal-regression reject or
  an equal-noop -- which is why hardening it breaks no user: there was
  no working behavior to preserve, only a dead flag whose only live
  behavior was flipping candidates into rejects.

The injection is now the exact literal `<p>&#160;</p>`. The numeric
character reference needs no DTD in any validation path, and the
wrapping `<p>` is the block element the content model demands; the
matrix shows it clearing "body incomplete" on every EPUB2 DOCTYPE
shape with zero fatals and zero new errors, while on EPUB3 books
(where an empty body raises nothing) the gate answers equal and
nothing applies. The gate now accepts the fixture honestly:
`0f/6e/0w -> 0f/4e/0w` (body incomplete and the NCX playOrder error
both fixed; the book's four pre-existing error-nits stay), applied
under `--all`.

The flag's name, selection rule, opt-in status, and count key are
unchanged; only the injected bytes differ. `--fix-empty-body` and the
plugin's default pass never overlapped (the plugin runs the default
pass only), so the Bindery Repair zip in this release just carries the
updated transform. Tests: `TestFixEmptyBody` (test_transforms.py) pins
the literal, the no-named-entity invariant, whitespace/attribute/case
shapes, and untouched non-empty bodies; test_epub.py carries the
issue #25 regression shape (a Strict-DOCTYPE shell doc whose candidate
must show the numeric-in-block injection and never `&nbsp;`). Suite:
832 tests.

## v0.60.0 (2026-11-01)

### Issue #24: the oracle budget also scales on archive entry count

The Summa Theologica (Calibre book #7301: 10,440,245 bytes, 3,831
archive entries, 3,808 spine documents, a 16,456-finding playOrder NCX)
kept dying at the gate even after v0.55.0's size-scaled budget, and the
first miss was the units: the size term divides by binary MiB, and
10,440,245 bytes is 9.96 MiB, so the book every doc reports as 10.4 MB
computed the flat 300s base with no size chunk at all. Even with a size
chunk it would have missed: epubcheck measured 384s on the source and
445s on the `--all` candidate (both runs under sweep contention), because
the book's cost is entry-count-bound (3,831 entries, 3,808 spine
documents), not bytes-bound. Either way the retry burned the same way
and every sweep misfiled the book as `(epubcheck timeout)` -- it stayed
a candidate forever.

Two budget changes, same 1800s cap. The size term counts decimal MB
(how book sizes are actually reported), so exactly-10-MiB files earn
their chunk instead of straddling the threshold. And the budget gains an
entry term shaped like the size term at finer granularity: +60s per
started 500 archive entries above the first 1,000. The Summa computes
720s (300 base + 60 size + 360 entries) against its measured 445s worst
case; books at or under 1,000 entries and 10 MB keep their historical
budget exactly, and a path that does not open as a zip (the budget is
computed before the book is judged) falls back to the size term alone.
No gate or CLI surface changes; the sweep selectors and the OracleTimeout
contract are untouched, and no library dry-run re-validation is
triggered (the change is the oracle's patience, not an acceptance bar).

The diagnosis also settled what the repair buys: epubcheck DOES police
the playOrder contract (2 of the source's 6 RSC-005 error entries are
exactly that: identical playOrder values for different targets, and
playOrder sequence gaps), so the default-pass candidate measures
0f/6e -> 0f/4e, a strict error decrease the gate accepts; the scoped
`--all` candidate measures 0f/0e/0w. Measured pins live in
tests/test_validate.py: exactly 10 MiB earns its decimal chunk (360s),
the 3,831-entry shape at <= 10 MB computes 660s, the full Summa shape
(10.44 decimal MB + 3,831 entries) computes 720s, exactly 1,000 entries
stays at the size budget, 1,001 entries adds the first chunk, and 2,500
entries compute 540s.

## v0.59.0 (2026-10-28)

### Issue #23: the dangling NCX navPoint, pruned and re-sequenced in one gate

`--prune-dangling-ncx-targets` is the twenty-sixth structural repair. The
class: an NCX navPoint (or pageTarget) whose `<content src>` names a document
the archive never contained. epubcheck answers RSC-007 from toc.ncx, and
nothing reached it: `--prune-missing-resources` prunes manifest items whose
FILE is absent, and a producer that drops the document without declaring it
leaves no item to prune, so the navPoint survived `--all` with "no applicable
fixes" (the Splintered Harmony fixture, 0f/1e/0w). Hand removal works but
cascades: every surviving playOrder then reads as starting at 2 (391 RSC-005s
on the live book), naive renumbering splits the navPoint/pageTarget
same-target contract (79 more), and the working rescue was a second `--all`
run to let the contract-gated playOrder pass heal the survivors. The new flag
folds that whole recipe into one gate.

The rule is node-exact, over a balanced stack scanner that tracks navPoint,
the legacy navTarget spelling, and pageTarget as one family: a navPoint dies
when its OWN target document is absent from the archive. A dead node whose
whole subtree dies with it is removed as one element; a dead node above
surviving descendants is spliced (its tags, its navLabel, and its dead
`<content>` go; the children are re-homed one level up), because dropping
live navigation to repair a dead label is no repair. Scheme URLs, bare
fragments, contentless nodes, comment-hidden elements, and escaped-ampersand
srcs that resolve (the issue #20 decoder) are never this class. The token
walk tracks the navMap/pageList containers too: an unbalanced walk (a stray
close, a wrapper crossing a node's span) aborts the pass unchanged, and so
does a prune that would EMPTY a container, because the NCX requires
navPoint+/pageTarget+ and an empty navMap is itself one RSC-005 (verified
against epubcheck 5.3): without the rule, the gate would happily apply a
TOC-less NCX, and a wholly dead TOC is the manual list's finding, not a
repair. When the prune fires, the
contract-gated playOrder pass re-runs in the same branch, the fragment
strip's v0.58.0 pattern. On the fixture the one run went 0f/1e/0w to
0f/0e/0w: one navPoint pruned, 389 playOrder values re-sequenced across
navMap and pageList, epubcheck clean, and a second probe reports no
applicable fixes.

Wiring follows the house pattern: the `RepairFlags.prune_ncx_targets` field,
the `_REPAIR_FLAG_TABLE` row (compact `--help` and `--help-repairs`), the
`_flags_from_args` mapping, `--all` enabled like every structural flag, and
the wiring test's dest-to-field pin. Tests: `TestPruneDanglingNcxTargets`
pins the node-exact rule end to end (dead leaf, splice, dead subtree,
refusals, the unbalanced abort, the container-emptying refusal, the
escaped-ampersand resolve, pageTarget and navTarget, and the resequence
through `repair_epub`), and the real-core
suite drives the flag through argv. Suite: 820 tests.

## v0.58.0 (2026-10-26)

### Issues #18-#21: the structural dry run's four rejects, read to the root

The 2026-10-25 whole-library structural run filed four issues and applied
nothing; every fix here was bisected on the specimens first, and the
forensics each turned up a mechanism the issue text had only half of.

**Issue #18: one root cause under all 57 "unreadable" books.** The copy
loop handed the source's own `ZipInfo` objects to `zout.writestr`, and
`writestr` stamps the info it is given with the DESTINATION offsets
(`header_offset` and the sizes land on it for the central directory).
After an entry was copied, `zin`'s own name lookup for it pointed into
the output file; the media-type peek's by-name open (v0.56.0) then read
whatever bytes sat at the drifted offset. Fifty-six books died with "Bad
magic number for file header" and one (Development as Freedom) tripped
the read-side zip-bomb guard instead ("Overlapped entries ... possible
zip bomb"): same mutation, different landing spot, which is why the
issue's proposed disposition (a dedicated rebuild path for the bomb
book) is unnecessary. The write now always gets a private `ZipInfo` (a
shallow copy, so output bytes stay identical; a fresh one on renames, as
before), the stale-container replacement too, and the peek additionally
catches `zipfile.BadZipFile` per the issue's hardening ask (it subclasses
`Exception` directly, not `OSError`): one entry with a genuinely corrupt
local header is now a skipped probe, never an unreadable book. Both new
tests fail on the pre-fix code.

**Issue #19: the renames were only half of what the references needed.**
Five of the six rejects (Magic Bites, King Beyond the Gate, Lavondyss,
Sun Sword, Infinite Jest) share one mechanism: the renamed spellings
still carry `[` and `]`, epubcheck answers RSC-020 "Illegal character in
path segment" for a raw bracket in a URL path, and every rewritten
reference re-flagged -- Magic Bites went 25 -> 37 errors with the space
fix measured as PKG-010 18 -> 0. Renamed-reference spellings now
percent-encode the brackets (`%5B`/`%5D`); epubcheck decodes before
lookup, so the encoded form resolves to the raw-spelled entry, and the
same books now go 25 -> 6, 41 -> 7, 28 -> 3, 48 -> 2 and 108 -> 22
(RSC-020 85 -> 0 on Infinite Jest). The sixth reject (Hacking: The Next
Generation) was pure corruption: the book TEACHES HTML, its display text
carries `href="..."`, and the bare attribute regex paired the phantom
quote with the next real markup quote, encoding a space into the
following start tag's element name -- two RSC-016 parse fatals, and its
seven counted "fixes" were all phantom. Both the space encoder and the
rename rewrite now anchor on real start tags and processing instructions
(comments and CDATA excluded; the PI branch is what keeps
xml-stylesheet hrefs getting fixed), and the fatals are gone with zero
phantom edits. Both new tests fail pre-fix.

**Issue #20: hrefs are XML, entry names are not.** The prune+declare
clash on the four Designers & Dragons volumes: their file names carry
raw `&` while the manifest correctly spells `&amp;`, and the href
resolver never decoded the entity, so the prune judged live declarations
absent (30 new RSC-008s alone), the census then re-declared the same
files from the raw-ampersand content references (30 OPF-074 duplicates
alone), and the two flags literally swapped the items inside one run
(net zero, by accident). `_resolve_href` now decodes the five predefined
entities and numeric character references before the fragment split
(attribute text arrives escaped; entry names are raw bytes; decoding
first is also what keeps the `#` inside `&#38;` from cutting the
target), and the OPF item/itemref/reference matchers accept
an optional namespace prefix -- the second shape, where Sony-style
`<opf:item>` packages (Roadside Picnic, Twenty Love Poems, Zhuangzi)
made the census see an empty manifest and duplicate every declaration.
All seven books now probe as clean no-ops for both flags, and the
prefix-tolerant matching fixes a latent `--fix-manifest-ids` gap on the
same packages (a prefixed item's id used to be invisible to the rename
while its spine idref was not).

**Issue #21: three small deltas, three different mechanisms.** Troubled
Man and Fools Crow both died in the NCX after the anchor pass: the
always-on playOrder pass validates the contract BEFORE the fragment
strip runs, and stripped fragments collapse distinct navTargets onto
their documents, violating the same-target-shares-one-value rule the
pass had just verified. The pass now re-runs on the final navMap (it is
contract-gated, so a still-valid NCX re-runs as a no-op). Fools Crow's
second new error was the OPF guide: its `type="toc"` reference pointed
at a filepos fragment that never existed anywhere in the book, invisible
while the target carried its own broken links and surfaced once they
were fixed; `--strip-broken-anchors` now gives guide references the same
document-precision fallback the NCX half has (`guide_fragments_stripped`).
Fools Crow repairs 1e -> 0e, Troubled Man 2e -> 1e. Seven Principles was
the duplicate-id rename counting a commented-out copy of an id as a
second definition: epubcheck sees one definition, so renaming the REAL
one (the only one a reader resolves) dangled the index's cross-document
fragment. The shared rename now skips comment/CDATA-hidden tags
entirely; the book's phantom rename is gone, its 11 errors hold, and the
38 CSS-007 font normalizations still fire.

Suite: 809 tests.

## v0.57.1 (2026-10-25)

### The prefixed dtb:uid sync: the issue #22 specimen's last finding

Same night as v0.57.0, on the follow-up call: the Hackers specimen
repaired to `0f/1e` because its residual error was NCX-001, not embed
damage. That book's 2010-era NCX spells every element with the `ncx:`
prefix (`<ncx:meta name="dtb:uid" .../>`), and the always-on sync's
matchers anchored on a literal `<meta`, so a prefixed dtb:uid carrier
was invisible: the sync skipped, and the drift survived an otherwise
clean repair. Both matchers (`_DTB_UID_RE` and the reversed
content-before-name form) now accept an optional namespace prefix on the
meta element; the group layout is unchanged (the prefix lives inside the
reconstruct group), so the quote-agnostic replacement logic is
untouched, and a prefixed element whose local name merely starts with
"meta" (the `<p:metadata>` shape) still matches nothing. The `--only
ncx` sweep selector reads the same matchers, so prefixed-NCX books with
drifted uids are now candidates too. Live gate on the specimen chain:
the scarred Hackers book now goes `1f/1e/0w -> 0f/0e/0w` in one run
(`unbound_prefixes_bound:2, ncx_uid_synced`), the exact end state the
hand repair had reached.

Suite: 793 tests.


## v0.57.0 (2026-10-25)

### Issue #22: the embed scar's element half, and the end of the silent equal

The reconcile-embed fallout's last scar shape, plus the reporting gap its
investigation exposed.

**`--fix-unbound-prefix` binds element prefixes (shape 1).** Calibre
9.7.0's `embed_metadata` self-declares `xmlns:dc` on every dc: element it
writes but one, leaving that element's own ELEMENT prefix unbound:
`FATAL(RSC-016): The prefix "dc" for element "dc:date" is not bound`. The
v0.51.0 repair covered attribute prefixes only (`ns0:scheme`); the element
name is a different use site and nothing in the inventory touched it, so
the specimen chain sat one fatal apart from clean with no repair left to
run. The same scope-tracking walk now checks each start tag's own name:
an unbound element prefix is bound inline on the element, the exact shape
the file's healthy siblings already use. The evidence rules carry over
with one addition: rule 1 is unchanged (the prefix declared elsewhere in
the document, every declaration agreeing), and rule 2 for a literal `dc:`
element under an OPF-namespaced package resolves to the DC namespace
itself (the attribute half's rule 2 names the OPF namespace because
`opf:scheme` rides on DC elements; a `dc:` element IS the Dublin Core
element). Ambiguous or unevidenced prefixes still refuse the whole
document, clean documents stay byte-identical, and the each-use-site
counting contract holds (nested unbound elements each get their own
declaration, mirroring the attribute half). One start tag never carries
two declarations for one prefix (XML forbids the duplicate attribute;
the code-review pass caught the collision between an unbound element
prefix and an unbound same-prefix attribute on one tag, and fixed the
attribute-vs-attribute variant the attribute half had always carried).
Live gate on the specimen
(Hackers, the issue's own chain): the scarred original went
`1f/1e -> 0f/1e` with `unbound_prefixes_bound:2` (attribute + element in
one run), and the half-repaired intermediate that v0.56.0 refused as
`equal` now repairs (`1f/0e -> 0f/1e`, the element bind alone). The
residual error on the specimen is NCX-001, not embed damage: its 2010-era
NCX spells every element with the `ncx:` prefix, which the always-on
dtb:uid sync's `<meta\b` matcher does not read; that sync gap is recorded
on the issue and left unrepaired here.

**Still-fatal noops reclassify as partial (shape 2).** The same
investigation caught the gate answering `equal (no measurable gain)` on a
book whose fix had cleared one fatal and unmasked a latent second:
`unbound_prefixes_bound:1` fired, `1f/1e -> 1f/0e`, fatals read 1 -> 1,
and the silent skip buried a book that still will not open. The v0.51.0
masked-ncx-gain rule already reclassified exactly this shape for the uid
sync; it is now general (the gate's noop on any book that started and
stayed fatal means the fix's real axis lives below epubcheck's per-file
halt, whatever the fix was): the verdict is `partial`, the book lands on
the manual list (`still_fatal`), and the still-fatal rule is untouched
(partial candidates were never auto-applied). Clean books are unaffected:
the rule cannot fire without fatals on both sides, and the gate's own
partial and reject answers never enter it.

Twenty-five structural repairs. Suite: 789 tests.


## v0.56.0 (2026-10-25)

### The two boxed recipes, built: the OPF-030 wiring and the CSS-007 font half

The v0.55.0 census lanes left two deterministic-but-marginal candidates
recorded as recipes; both shipped the same day on the follow-up call.

**`--fix-unique-identifier` (the OPF-030 recipe).** The dominant family:
the package names an id (`bookid`, `uuid_id`, ISBN shapes) but no
`dc:identifier` carries any id attribute at all. The repair writes the id
the package itself names onto the first `dc:identifier` start tag; the
dc: values are never touched. It refuses to guess every ambiguous shape:
an absent or empty `unique-identifier` attribute, a non-NCName id, an
already-wired OPF, no `dc:identifier` element, or a first identifier that
already carries an id. The live gate on the census specimen (The Eagle Has
Landed) surfaced a masking twist: the broken wiring was hiding a real
NCX-001 (epubcheck cannot compare `dtb:uid` to an unresolvable
identifier), and the default pass's uid sync skipped because the source
had no resolvable uid. The repair now predicts the post-wiring uid (the
same pure transformation the OPF branch applies; never a snapshot of a
different layout, the issue #10 lesson) so one run wires the OPF AND
aligns the NCX: the specimen went from 2 errors (OPF-030 + a masked
latent) to 1 (a pre-existing out-of-scope OPF-032), accept, with
`unique_identifier_wired:1` and the NCX sync fired. The multi-OPF merge
leftovers whose failing OPF is a stale non-rootfile are unreachable by
construction (only the located rootfile is repaired).

**The CSS-007 font half of `--fix-media-types`.** The census found the
INFO-severity family: `@font-face` srcs whose OPF declaration sits
outside epubcheck's version-specific blessed font set (`text/plain`
fonts, `application/xfont+otf`, `octet-stream` woff2). The map gains
`ttf`/`otf`/`woff`/`woff2` with their magic bytes; the `font/*`
spellings are blessed on BOTH package versions (EPUB2 blesses the prefix,
EPUB3's exact list carries them), so no version gate is needed, and the
existing magic-byte confirmation rule is unchanged (a font is rewritten
only when its bytes name the format the extension does; `.eot` is never
touched -- epubcheck rejects EOT as a font src however it is declared, so
correcting it can only churn). Because CSS-007 is INFO, the error counts
do not see the gain, so the flag is now accepted under the `no_worse` bar
(the cover-wiring ruling's shape): the OPF-029 error slice still measures
its real decrease through the normal gate, and a font-only repair no
longer reads as gainless. Live gate on Brave New World (8 `text/plain`
fonts): `media_types_normalized:8`, accept, CSS-007 fully cleared.

Twenty-five structural repairs. Suite: 768 tests.


## v0.55.0 (2026-10-25)

### The issue batch: the 2026-10-24 surgery's follow-ups, #11 through #16

The error-code surgery left six open issues; this release works all of
them, each on its own evidence (the census lanes and live gate runs are
recorded in `docs/OBSERVE-RESEARCH.md`, specimens in the gitignored testing
facility).

**`--strip-epub3-attrs` covers `role` and `aria-hidden` (issue #11).** The
resample had found EPUB3 semantics on legacy packages the dominant RSC-005
family (`role` 6,645 sampled occurrences, `aria-hidden` 239) while the
flag's fixed set carried only three attributes. The population census
settled both design questions with data: every role/aria-hidden carrier in
the sample is an EPUB2-declared package (the values are DPUB-ARIA
`doc-*` roles and `aria-hidden="true"`, no visual default either way), and
the DOCTYPE-gate concern is falsified (seven EPUB3 packages carrying
XHTML 1.1 doctypes show zero attribute findings; epubcheck keys on the
package profile, so the existing package-version gate is correct as
built). The set grew; the gate stayed. `hidden` deliberately stays out:
stripping it would reveal content the author hid.

**`--fix-duplicate-ids` (issue #14).** The 20-book sample caught duplicate
ids in HTML content documents (the Calcutta Chromosome `heading_id_2`)
that no flag addressed. The SVG fix's first-keeps-name rule extends
cleanly: the first occurrence keeps its name, later duplicates gain
`_2`/`_3`, and no reference is rewritten because `#fragment` anchors, CSS
`#id` selectors, and NCX fragment references all resolve to the first
definition exactly as readers resolved them before. Live gate on the
specimen: accept, net error decrease alongside the default pass.

**`--declare-missing-items` (issue #16).** The coverage study answered the
question both ways. RSC-001 is already covered where it can be: 95.3% of
its mass is spine documents whose files exist under a different spelling
(the Wandering Inn pair alone is 1,474 of 1,546 entries), which the spine
guard refuses by design and `--encode-url-spaces` owns; the long tail is
cleared by the existing prune; the boundary is documented, not widened.
RSC-008 had zero coverage, structurally: the prune's predicate is
target-absent and an undeclared resource is by definition present. The new
flag is the inverse move: it adds the manifest `<item>` declarations the
OPF never wrote for files the book references and the archive carries
(content `img`/`link`, CSS `url()` resources, OPF guide references), with
sorted deterministic `bindery-dN` ids, blessed extension-map media types
only, and no `<itemref>` ever written (the spine is untouched; an itemref
with no manifest item stays unrepaired, since which file it meant is
underdetermined). Live gate on the facility specimen: 3 items declared
(the three Calibre split-CSS files), RSC-008 fully cleared, accept, and a
second run declares nothing.

**The epubcheck timeout stops lying (issue #15).** The Summa Theologica
timed out at the fixed 300s in one whole-library run and passed the
identical gate in another. The default oracle budget is now size-scaled
(300s at or under 10 MB, plus a minute per started 10 MB above, capped at
30 minutes), one subprocess retry follows a timed-out attempt, and only a
double timeout raises the new `OracleTimeout`, which the gate reports as
`(epubcheck timeout)` instead of filing the flake under
`(epubcheck failed)` with crashes and unparsable output. Sweep selection
catches it and keeps the book a candidate; a timed-out book is still never
applied.

**Observe schema v2 (issue #13).** The census counted aggregated epubcheck
JSON message entries and labeled them `occurrences`; the Feynman specimen
measured the gap at 20,307 text sites vs 7,030 entries (up to ~600x on
other books). `codes.occurrences` is renamed `codes.messages` (the gate's
scale), a true `codes.occurrences` now sums each message's `locations`
(the per-site scale), a `counting` block in the artifact states both
scales, the census harness reads the JSON with Jackson (already on
epubcheck's classpath; the legacy code scan stays as the fallback), and
`--against` accepts v1 artifacts: the trend keys exist in both.

**The content-model ruling (issue #12).** The span-in-body, incomplete
blockquote, and bare-body-text families (well-formed but schema-invalid
under XHTML 1.1) are ruled measured-not-repaired in `spec.md`: they render
everywhere, the only mechanizable repair (wrapping the loose content in
the implied element) changes layout, and a repair that cannot be made
deterministically rendering-preserving does not belong in the inventory.
`--reserialize` stays deliberately inert here (its trigger is XML
ParseError; these documents parse). The spec's out-of-scope list carries
the ruling with the Dark Star falsification cited.

**The census lanes (issue #17).** RSC-012 is `--strip-broken-anchors`'
class (96.5% of 1,210 live locations across 188 books; the 42 OPF-guide
locations are furniture no repair touches). OPF-029 is `--fix-media-types`
for 216 of 280 locations (the Tress probe went 75 errors to zero, fully
clean); the 64 survivors are honest-or-refused declarations the flag
correctly leaves. OPF-030 (27 books), CSS-007 (114 books, INFO), and
RSC-004 (84 books, all font obfuscation, zero DRM, the audit's benign
OBFUSCATED verdict) are recorded leave-measured with their mechanisms and,
where one exists, the recipe for a future pass. The full census, wordings,
and per-book tables live in `docs/OBSERVE-RESEARCH.md`.


## v0.54.0 (2026-10-24)

### The error-code surgery fixes: the core pass stopped breaking valid books

The 2026-10-24 whole-library surgery (the record lives in
`docs/OBSERVE-RESEARCH.md`, specimens in the gitignored testing facility)
proved that the tool's two worst whole-library behaviors, 313 gate
rejections and a wall of no-change rewrites, were both self-inflicted.
Two always-on core transforms carried bugs; the epubcheck gate correctly
refused every damaged output, which is why no library book was ever hurt.

**fix_ncx_playorder rewrote valid TOCs into violations.** The old form
renumbered every `<navPoint>` playOrder to document-order 1..N
unconditionally. epubcheck's actual contract is subtler: navPoints whose
`<content src>` point at the same target must SHARE one playOrder value,
distinct targets need distinct values, and pageTarget/navTarget elements
participate in the same contiguous sequence. Real TOCs satisfy this with
duplicate-target sharing and interleaved pageTargets, so the renumbering
manufactured RSC-005 playOrder findings on books whose NCX had zero
findings before. Whole-library tally: 579 firings, 17 real fixes, 211
gate-rejected regressions, 347 no-op rewrites. The transform now parses
the contract (element kind, playOrder value, content target in document
order), returns unchanged when the NCX already satisfies it, and on a
violation re-sequences by first-appearance target order, rewriting only
the attributes whose value changes. Verified against a minimal synthetic
EPUB: a shared-target NCX that validates clean goes in and comes out
untouched; the genuinely broken shapes (all-1 NCX, split shared values,
sequence gaps) still repair.

**strip_prolog_junk amputated the trailing `*/` of Calibre's CDATA style
wrappers.** The protection map's CDATA alternative ends at the first
`]]>`, which inside Calibre's `/*<![CDATA[*/ ... /*]]>*/` idiom sits
before the wrapper's own closing `*/`. That orphan landed in the outside
segment, the prolog strip ate it as "stray bytes before the first `<"`
(the whitespace guard cannot catch `*`), and every wrapped stylesheet
came back with a truncated comment: one CSS-008 "Premature end of file"
per file, a phantom fix whose fired count exactly equaled the wrapper
count (18/18, 22/22, 6/6 in the samples). The protection map now carries
the Calibre wrapper as its own first alternative, so the idiom is one
protected unit; a genuinely truncated closer (no trailing `*/`) stays
outside the span, where `--fix-cdata-terminator` can still reach it.

**fix_named_entities is exonerated** by the same surgery: it fired solo
in 93 whole-library records with zero rejections (14 real fixes, 78
count-neutral). No change.

Verification: 9-agent research pass with an independent claim-verification
lane (4/4 claims confirmed, minimal synthetic reproducers for both bugs);
730 tests green (the playorder suite now pins the contract semantics,
including the shared-target regression test); a whole-library dry run
after the fix confirms the rejection collapse.

## v0.53.1 (2026-10-24)

### The .observe artifact now carries its per-book census rows

v0.53.0's spec, README, and patchnotes promised per-book census rows in the
artifact ("any later question can be answered without re-validating"), and
the first real run proved the promise hollow: the writer composed every
aggregate but never the `books` array. The rows are written now, one record
per book, clean ones included: path relative to the root, counts, the
error-code list, and the unreadable flag. The schema is unchanged
(`bindery-observe-v1`: the field set grew; no existing consumer reads the
array), and the test pins the rows.

## v0.53.0 (2026-10-24)

### `bindery observe`: the whole-library census, one artifact per run

The 2026-10-24 whole-library autopsy answered "where are we at" the hard way:
a dry-run sweep plus hand tabulation in the main thread. That session is now
a verb. `bindery observe PATH` validates every EPUB under a tree in one
warm-JVM pass, paying JVM startup once and running the parallel stream across
all cores, and writes one self-describing `.observe` artifact: the library
totals, a severity histogram (fatal books, error-count buckets, warnings-only,
unreadable, error mass), the error-code profile as occurrences and distinct
books, the worst offenders, and the per-book census rows so any later question
can be answered from the artifact without re-validating.

The harness embeds its Java like the FastDaemon does (JEP 330 single-file
launcher, no javac, in-memory compile), so the verb ships in the wheel and
the scripts/ benchmarking facility stays unshipped and untouched. Counting
matches the subprocess oracle by construction: the harness scans the JSON
document `generate()` serializes, the same document epubcheck --json emits
and the gate is calibrated on. The census answers for every input path: a
book the JVM cannot read arrives as the `-1,-1,-1` sentinel record instead of
being dropped (the scripts/ audit mode's silence is exactly why a missing-
rows warning was needed there), and a run that comes back short of the input
count refuses to write a partial census (exit 2).

The optional repair preview (default on; `--no-preview` skips) composes the
shipped library runner in-process, the `run phase1` pattern: a dry-run sweep
over the default flag set recording per-candidate status, before/after
counts, and the fix breakdown. It measures what `--apply` would write and
never writes. Artifacts are versioned (`bindery-observe-v1`); `--against
FILE` composes a trend block against a previous artifact of the same schema
(library deltas, error-mass delta, per-code book-count changes with
`new_codes`/`resolved_codes`), and a schema mismatch is a usage error rather
than a silently incomparable trend. The verb is strictly read-only: the only
file written is the artifact, and the writer refuses to land it inside the
scanned root (default output `observe-<timestamp>.observe` in the current
directory). Exit contract: 0 artifact written, 1 invocation problem, 2 census
harness failure.

### `.caltrash` is not library content

The same session's census found two trashed books walking the tree as repair
candidates. `iter_epubs` (the library sweep's walk) and the audit directory
walk now skip anything under `.caltrash`: a deletion pending Calibre's own
cleanup is never a repair candidate, and an `--apply` could in principle have
written into the trash.

## v0.52.0 (2026-10-21)

### The repairer's own prune could destroy the book it was repairing (issue #10)

The 2026-10-21 re-source wave caught it live: six fan conversions (the Rihannsu
rips: My Enemy My Ally, three Ascendance rips, two The Final Reflection rips)
whose content filenames carry raw spaces (`DUANE, Diane - [Star Trek - TOS -
Rihannsu 1] - My Enemy, My Ally_split_000.htm`) and whose manifest ids carry
commas and brackets, which are invalid XML name characters. The gated sweep
accepted `0f/17e/8w -> 0f/10e/0w` and applied `manifest_items_pruned:8`: the
repair deleted every spine document's manifest item while the archive entry sat
right there under its new underscore spelling, and left a book whose spine
resolved to the title page. The gate measured fewer messages because the
destroyed documents' errors had left the measurement entirely.

Two stacked defects, both fixed:

- **The prune's existence check read the wrong layout.** With
  `--encode-url-spaces` active, `prune_missing_manifest_items` ran ahead of the
  reference rewrite on hrefs still carrying raw spaces, but checked them
  against the archive's post-rename spellings; every raw-space href read as
  missing. The check now uses the layout the OPF text is actually written in
  (`present_src`, exactly what the content-document prune already did), so an
  href is judged against the archive as the text sees it and the rename half
  handles both sides together.
- **The spine guard described an earlier spelling of the ids.** The guard that
  keeps spine documents out of the prune was snapshotted from the OPF before
  `--fix-manifest-ids` renamed the item ids and spine idrefs, so by the time
  the prune ran it recognized nothing. The prune now derives its spine set
  from the very text it reads; the snapshot parameter is gone, and the guard
  can never drift from the text again.

And the class is guarded, not just this instance: `process_book` now probes
source and candidate with `epub.spine_dangles` (itemref to manifest item to
archive entry, resolved through the same helper the repair's own existence
checks use) and vetoes any candidate whose spine dangles more than the
source's: `reject` with `(spine collapse)` in the summary, riding above the
message counts and above every fix-class promotion. A probe that cannot read a
package vetoes nothing (the veto needs evidence on both sides), and
`--no-validate` skips it with the rest of the gate.

On the issue's fixtures: The Final Reflection now repairs clean and gates
accept (`0f/30e/22w -> 0f/3e/0w`, twenty-two entries renamed, zero prunes,
spine fully resolved). My Enemy My Ally still refuses, now for an honest
reason: the fan conversion's brackets and commas are illegal URL characters
too, and once the spaces clear, epubcheck re-reports each affected link as its
own RSC-020 (`17 -> 32` aggregated), so the candidate measures as a regression
and nothing is applied. That book waits for a manual pass, or a future repair
class that percent-encodes the remaining illegal characters; refusing is the
correct outcome for a repair that cannot be made deterministically safe.

Eleven tests joined the suite (702 total): the `spine_dangles` probe unit
tests (healthy spine, the orphaned-itemref shape, the absent-file shape, and
probe-failure-is-None), the prune guard's renamed-id regression and its
non-spine prune, the end-to-end raw-space book (renames land, nothing is
pruned, every itemref walks to a file), the veto wiring in `process_book`
(collapse rejects improving counts, intact spine keeps the normal verdict,
unreadable candidate vetoes nothing), and a fixture-backed regression on the
real My Enemy My Ally pre-repair bytes (skipped where the local fixture is
absent). The stack-free module joined CI's 3.12/3.13 leg, and the full-corpus
dry run over the library (6,774 books, repaired candidates measured against
their sources) confirmed zero veto fires.

## v0.51.0 (2026-10-17)

### The unbound-prefix repair: the Calibre embed scar comes off the OPF (issue #9)

Century Rain (library book #11104) carried an OPF that repeated
`calibredb embed_metadata` rounds had scarred: one `dc:identifier`, the package
unique-identifier itself, carried an `ns0:scheme` attribute whose `xmlns:ns0`
declaration sat on a sibling element, out of XML scope. epubcheck answered with
two RSC-016 fatals (unbound prefix) plus OPF-030 (unique-identifier not found),
and because a fatal package halts the metadata checks, the stale NCX `dtb:uid`
was invisible to the oracle on both sides of the gate. The old probe report said
it all: `1f/1e/0w -> 1f/1e/0w, ncx_uid_synced (no measurable gain)`, the ncx
fix refused with the OPF half.

- **`--fix-unbound-prefix`** (new structural repair, twenty-second) binds an
  attribute prefix the OPF never declares inline on the element that uses it,
  the exact shape the file's own healthy siblings already use. The URI is
  evidence-based, never guessed: the same prefix declared elsewhere in the
  document (every declaration must agree, or the document is refused), or the
  OPF namespace for a Dublin Core element under an OPF-namespaced package (the
  canonical EPUB 2 `opf:scheme` shape); anything else refuses the whole
  document untouched. Scope tracking walks the document with a
  comment/CDATA-aware tokenizer over a lenient element stack, so declarations
  that genuinely cover a use satisfy it without an edit and clean documents
  are byte-identical. OPF only: content documents already have the
  invalid-attribute drop (`--strip-bad-attrs`) for this defect class. Normal
  `gate` (clearing the fatal is the measurable gain). On the fixture:
  `1f/1e/0w -> 0f/0e/0w`, epubcheck fully clean.
- **The masked ncx gain** (the issue's second half) stops lying in reports:
  when the gate answers noop but the NCX uid sync actually fired on a book
  that started with fatals, `process_book` reclassifies the verdict to
  `partial` instead of `equal`/`no measurable gain`. The sync is real,
  deterministic work the oracle could not see; the still-fatal rule is intact,
  so the library sweep still refuses to apply such a book and the single-file
  verb still writes it under the honest PARTIAL label when given an explicit
  destination.

Twenty-seven tests joined the suite (691 total): the transform unit tests
(scope, evidence, refusal, idempotence), the archive-level e2e, the masked-gain
verdict rules, tokenizer spin guards beside the other matchers, and the argv
wiring rows.

## v0.50.0 (2026-10-14)

### The contamination analyzer: fan-bundle cosmetics get reported (issue #8)

Three fixtures from the 2026-10-14 phase-1 wave slipped past the content
analyzer's ad-notice detection (the importknig class): two Grandmaster of
Demonic Cultivation volumes packaged by a sloppy fan bundle, carrying
"Full Metal Panic! Volume 5" in every content document's head `<title>` (the
bundle template's original book) plus a whole Jnovels/Zerobooks ad page whose
own head title names a third series; and Hothouse, whose front matter is
pasted Amazon review text ("3 of 4 people found the following review
helpful"). All three were approved for import regardless, so the new
detection is advisory by contract, like completeness/cover/tocdrift: it
never flags a book and never moves an exit code. The disposition for this
class is judge-and-import.

- **`bindery audit contamination`** (new analyzer, ninth; rides in `all`)
  runs three sweeps over the archive's content documents:
  - *foreign titles*: a title or series named where the book's own identity
    belongs, judged against the package's own metadata (dc:title, creator,
    publisher, series). Two triggers, both tuned on the fixtures: a
    volume/book marker with named words in front of it ("Full Metal Panic!
    Volume 5"; a part label whose marker leads, "BOOK ONE: THE RING SETS
    OUT", never flags), or a head `<title>` repeated across the book. The
    head-`<title>` channel matters because the MDZS stamps are invisible to
    rendered text; a marker-stripped own-name comparison keeps a book's own
    running headers clean when the metadata spells the volume differently.
  - *ad signatures*: jnovels, kokoro connect, zerobooks, and a generic
    light-novel download plug, in visible body text.
  - *review paste*: review-site fingerprints (helpful counts, "was this
    review helpful", "out of 5 stars", verified purchase) in the first five
    content docs; a strong fingerprint flags a doc alone, weak ones
    (reviewer bylines, star rows) need corroboration.
- **The corpus is the archive's content documents, not just the spine.**
  Hothouse's manifest is broken: 52 of its 53 content docs sit in no
  manifest item, the spine resolves to one document, and a spine-only sweep
  would have read the book clean. The loader now retains the archive's
  non-spine html on `Book.extra_docs` (archive order, 64 MiB retention cap;
  a pathological archive stops feeding the corpus there and stays the
  corruption/completeness verdicts' business), and the contamination sweeps
  run over spine plus extras.
- **Directory and single-book mode actually run cover and tocdrift now.**
  `run_directory`/`run_single` dispatched analyzers through an if/elif chain
  whose terminal `else` ran the ocr analyzer, so since v0.44.0 an
  `audit all` over a directory (or `audit all --id`) reported ocr verdicts
  under the cover and tocdrift keys and never analyzed cover wiring or ToC
  drift. Library mode was unaffected. Both modes now share a dispatch map
  keyed on the analyzer names (`_dir_dispatch`), a missing key is a loud
  KeyError instead of a mislabeled verdict, and `tests/test_contamination.py`
  pins the map's key set to the analyzer list. Advisory analyzers never
  answer problem, so `audit all` and multi-analyzer runs cannot change their
  verdicts; the one behavioral corner is a single-key `audit cover DIR` (or
  `--id`) run, which at HEAD actually executed the ocr analyzer and could
  exit 1 on an ocr-damaged book under the cover key, and now runs cover
  wiring and exits on cover's own (always-advisory) verdict.
- CalibreQuarry-style `--json` consumers see the new analyzer's verdicts as
  an additive `contamination` key (problem always false); nothing else in
  the audit record shape moved.

## v0.49.0 (2026-10-13)

### The single-file repair probe writes nothing (issue #7)

Found live in a phase-1 vetting run: `bindery repair <file> --all --json
report.json`, the acquisition pipeline's documented single-candidate
probe, wrote its full repaired output as an 11MB `...(repaired).epub`
sibling inside the vetted tree, where anything beside the files gets
inventoried: import litter by the pipeline's own rule, carrying a name
only the `(repaired)` suffix apart from the original, so a later driver
pointed at the pre-probe filename list either missed it or
double-handled it.

- **No output path is now a probe**: the epubcheck gate runs, the
  console lines and the `--json` record carry the full projection
  (status, before/after counts, the structured fix breakdown), and
  nothing is written anywhere; the repaired bytes stay in the scratch
  workdir and vanish. On a probe the record's `output` is null and
  `applied` stays false.
- **Writing needs an explicit destination** (`bindery repair book.epub
  out.epub`), and that rescue form is byte-for-byte what it was: same
  gate, same copy-the-accepted-bytes rule, same `--force` and
  refuse-to-overwrite-the-input guards.
- The probe's console verdict is the record's own status vocabulary
  (`accept:`/`equal:`/`unvalidated:`; partial keeps its established
  PARTIAL phrasing), followed by an explicit "probe: nothing written"
  line; a probe that would be partial still exits 0 with the record's
  status carrying the verdict.
- The repair `--help` text (new probe example, the output positional's
  no-write meaning) and `--help-json`'s exit contract tell the new
  truth; README and spec.md document both forms. The exit contract
  itself is unchanged: 0 clean/probed/written including partial, 1
  trouble, never 2.
- Three pins added (643 total): the probe writes nothing on the accept
  and partial paths, and the `equal` noop verdict is carried honestly
  rather than dressed up as repairable.

## v0.48.2 (2026-10-06)

### The 12-agent docs audit: README/spec/CLAUDE tell the v0.48 truth

v0.48.0/v0.48.1 truthed the help and `--help-json` but touched only
cli.py; the four-lens documentation audit converged on that lag. This
propagates it (docs and two docstrings only, no behavior changes):

- **README's exit-contract bullet taught repair's dead contract**
  (trouble=2, usage=1) and omitted partial-writes-at-0, audit's exit 3,
  and the lock-class refusals: it is per-verb now, mirroring
  `--help-json`'s exit_contract block.
- **The enforced closed-Calibre gate is stated where trust is earned**:
  README's tagging section (advice became enforcement) and the
  install-to-calibre story name the three doors and exit 1; spec's
  Library replacement, Native installation, and audit sections name
  their refusals; CLAUDE.md carries the v0.48 pair
  (`_require_closed_calibre`, `--help-json`) plus the per-verb exit
  truth.
- spec's audit exit vocabulary gains the exit-3 class and the repair
  carve-out is named where the inverse shape is attributed; the
  partial-repair rule gets repair's writes-the-output exception;
  spec's plugin config list gains `max_log_mb`.
- README: Repairing a book / Sweeping a library section headers (the
  usage docs were buried headerless inside the tagging subsection),
  cover/tocdrift audit examples, `--help-json` in the help paragraph.
- Two stale code docstrings the audit flagged: `__init__` (four lossy
  strips, eight analyzers) and validate.py's `no_worse` (stub strips
  and the rename half included).
- One pin added (640 total): the newest patchnotes heading must carry
VERSION.

## v0.48.1 (2026-10-06)

### The 12-agent audit: the exit contracts tell the truth

Three waves of four lenses audited this help surface. The flag
inventory verified perfect (30/30 repair flags, zero misses, zero
fabrications); the defects were the exit contracts and the safety
silences:

- **repair --help stated an exit contract the verb has never honored**
  (trouble returns 1, not 2; a PARTIAL repair writes its output and
  returns 0). The page and --help-json now tell the code's truth, per
  verb: repair 0/written + 1, audit's deliberate inverse contract
  (0 clean; 1 findings; 2 usage/environment; 3 findings plus a failed
  report write), library and the run slices on the unified 0/2/1.
  calibre_gates names the third metadata.db door (run phase3, guarded
  transitively), and the contract admits the missing-stack exit-2 and
  the exit-3 class.
- **The library page states the no-backup default**: --apply without
  --backup/--backup-inplace replaces in place and keeps no copy of the
  original. --no-validate says the write still happens (status
  unvalidated). --backup names the outside-the-library refusal.
  --only fatals names its --audit/--sweep precondition.
- audit and doctor got real descriptions (the eight analyzers, the CWD
  library resolution, the one-id --json rule; doctor's always-exit-0
  contract); the --help-repairs preamble names the five always-on
  fixes, defines the gate metric, enumerates the status vocabulary,
  and states the no-worse classes; phase1's exit list gains
  audit-flagged books; repair's positionals, default output name, and
  never-modifies-the-input are stated; the --json envelopes name all
  keys including books; the root help points at doctor/README/spec.
- One code fix: the no-backup lossy warning now covers
  --strip-stub-docs (it warned for its three siblings only).

3 help pins updated to the new truths (639 total, unchanged).

## v0.48.0 (2026-10-06)

### The closed-Calibre guard, stated contracts, and --help-json

The AI-grokability probe (a fresh agent learning the CLI from help
alone, the same method CalibreQuarry ran) confirmed the repair-semantics
help is complete and found the cross-cutting contracts missing. Three
fixes:

- **The closed-Calibre gate is enforced, not just stated.** audit
  --tag and library --apply --install-to-calibre both write
  metadata.db, and nothing stopped that write under a live Calibre
  (WritableCalibreDB waits on the sqlite lock and proceeds; a running
  Calibre holds no persistent exclusive lock). Both doors now share a
  fail-closed pgrep refusal (exit 1: an environment condition, not a
  usage error), and --install-to-calibre's help says so.
- **The help states the contracts** the probe could not find: exit
  codes on the repair, library, and run-slice pages (0 clean, 2
  trouble, 1 invocation problem); neither mode ever prompts (--apply is
  the only confirmation); an existing output without --force is exit 1;
  NCX-001 defined (toc.ncx dtb:uid != the OPF unique-identifier); --id
  works without --sweep; the repair and library --json envelopes name
  their keys.
- **--help-json**: the complete surface (subcommands with every flag,
  the run slices, the full repair reference, the exit contract, the
  Calibre gates) as deterministic JSON, generated from the live parser
  and _REPAIR_FLAG_TABLE, never colored.

15 new tests (639 total).

## v0.47.2 (2026-10-06)

### The --help-repairs reference keeps argparse's color

The lattice-music lesson, landed here the same day: Python 3.14's argparse
colors `-h` on terminals by itself, so the argparse-rendered surfaces (the
top-level help and `-h` for every verb) kept their theme through the
v0.47.1 restructure untouched. The one gap was the page v0.47.1 added: the
custom-rendered `--help-repairs` reference printed plain, silently losing
the colorization every other surface has (the exact regression
lattice-music repaired in its 6b88a52).

* The reference now paints with the exact CPython 3.14 default theme
  (bold blue headings, magenta prog, bold cyan long options; read off real
  3.14 output, so the page reads like the argparse-rendered `-h` beside
  it) through a single layout path whose disabled style emits empty codes.
* The color gate IS argparse's own detection (`_colorize.can_colorize` on
  3.14+; plain False below 3.14, where argparse has no colorization to
  match), so the two help levels can never disagree: verified under a pty
  that `--help-repairs` carries the same code vocabulary as `-h` and that
  `TERM=dumb` and `NO_COLOR` silence both, and that piped output stays
  plain for README embedding and tests.
* Four new tests: the theme codes, the strip invariant (colored, codes
  stripped == plain, byte for byte), pipe safety, and gate tracking.
  TestHelpLayout is now nine; suite: 624.

## v0.47.1 (2026-10-06)

### The two-level help: compact grouped --help, full --help-repairs reference

The per-verb help had grown into a wall: a 16-line usage line listing all 27
repair flags, then roughly 30 paragraph-length descriptions in one flat
options list with the safe, structural, and lossy classes visually
undifferentiated, and the shared set printed a third time in the top-level
help. Flag names, semantics, and the argparse surface are untouched
(CalibreQuarry's consent mirror drives the shipped parser); this release
reorganizes how they are presented.

* One inventory, two renderings: the repair flags now live in a single
  table (dest, one-line short help, long reference text) that registers
  the compact `--help` into titled argparse groups and renders
  `--help-repairs` as the full reference with every flag's long
  description. Structural repairs are grouped by defect class (markup and
  nesting; references and resources; package wiring), and adding a flag
  now means adding a table row.
* Short usage lines replace the flag wall (`bindery repair [options] path
  [output]`), repair and library carry examples epilogs, and the
  top-level help becomes a verb list plus a pointer to the two levels.
* The four lossy strips are consistently `LOSSY:`-prefixed (two of four
  carried it before) and live in their own warning-titled section ("these
  delete converter-injected content; accepted on a no-worse bar").
* library's own 13 flags are grouped (run control, candidate selection,
  backups, output and library integration) instead of one flat list.
* `--help-repairs` is a custom argparse action, deliberately not
  store_true, so the wiring test's repair-selection count ignores it;
  TestHelpLayout (five tests) pins the usage lines, group titles, LOSSY
  prefixes, reference content, and that guarantee.

Tests: 620 (up from 615).

## v0.47.0 (2026-10-06)

### The intake-wave batch: five repair surfaces from five open issues

The 2026-10-05/06 acquisition wave filed five issues against real books; all
five land here. Two are classifier and validity corrections to existing
surfaces, three are new opt-in structural repairs, and each was verified
epubcheck-gated against its own fixture before shipping.

* The stub classifier pools BODY text and exempts image carriers (issue #1).
  The four Kobo part-divider pages of the Great Change carry only a
  full-bleed `<img>` each, and their identical head `<title>` welded them,
  with the title page, into a fake five-doc stub class: emptytext answered
  PARTIAL and `--strip-stub-docs` offered a strip that deleted real
  illustrations (the apply-time gate caught the deletion, but the offer was
  wrong). Both the analyzer and the repair twin now pool the `<body>` span,
  and a doc with no body text that carries an image is furniture, never a
  candidate; identical titles alone are never a stub class.
* `--fix-ids` sees every invalid character, not just colons and digit leads
  (issue #3). The Lisey's Story OPF carries ids like
  `Stephen_King_-_Lisey's_story22` (apostrophes copied from filenames),
  which passed the original empty/colon/leading-char NCName check
  wholesale, so a full `--all` sweep left the RSC-005 id errors standing
  (epubcheck's message says "without colons"; the defect was never colons).
  The check now enforces the XML NameChar set at every position, and the
  rename sanitizes every invalid character to `_`, references in sync as
  before. Fixture: 22 ids renamed, the OPF id error class cleared; the
  errors that remain on that book are unrelated classes (deprecated body
  attributes, stray GeoXML elements).
* `--fix-svg-dup-ids` (issue #2): old calibre 0.8.x SVG page renders repeat
  glyph ids within one document. The first occurrence keeps its name, later
  ones gain `_2`/`_3`, and references are deliberately untouched: they
  resolve to the first definition under every reader's first-match lookup,
  so first-keeps-id preserves exactly what rendered. Standalone `.svg`
  entries only; content-document ids are styled and anchor-targeted and
  stay out of scope. Fixture: 346 ids rewritten, 80 aggregated errors to
  zero.
* `--fix-cdata-terminator` (issue #4): completes the truncated `/*]]>`
  CDATA-terminator comment inside inline `<style>` blocks (the 2002-era
  conversion lineage whose 19 content docs each died with CSS-008
  "Premature end of file"; the aggregated gate saw one message). Only the
  malformed-terminator token class: invalid CSS stays unfixed, stylesheet
  files are not touched, and an intact closer (even space-separated) is
  left alone.
* The markup-fatal trio (issue #5): `--fix-misnested-inline` normalizes the
  Mobipocket drop-cap mis-nest `<i><b>X</i></b>` (em/strong variants and
  either order; punctuation between the reversed closers survives outside
  both spans; a letter run is refused as ambiguous),
  `--fix-stray-close` removes an end tag whose element has no open start
  frame (a merely mis-nested pair is never touched; script/style text is
  skipped to its end tag and an unclosed comment stops the walk), and
  `--fix-unterminated-attr` closes an
  attribute value open to the tag's own `>` (`<p class="footnote>`;
  bare-word values only, and only when no quote closes before the next
  `<`). Life (Keith Richards): 3 fatals to zero, gate-accepted with the
  unterminated-attr repair running before the tag-shape readers an open
  value would otherwise lie to.

Tests: 615 (up from 575), including a real-core row per new flag, the
wiring-table pins for the five new dests, classifier regressions for both
sides of the stub fix, and a version-sync pin for uv.lock's root entry
(the pre-release audit found v0.46.1 shipped with the lock one patch
stale, a class the pyproject pin cannot see). The plugin ships the default pass only; it
vendors the changed modules byte-identically and CI byte-compiles it under
3.11 through 3.14.

## v0.46.1 (2026-10-02)

### The closing sweep: documentation truth after the 0.46 line

The 2026-10-02 verification of the four-lane run left four documentation
findings against the v0.46.0 tree; all four land here as text plus one
plugin string. No surface change beyond the plugin's help text.

* The safety contract's lossy enumeration names all four modes: the
  paragraph listed three and omitted `--strip-stub-docs` (shipped
  v0.41.0), while the mode list twenty lines up, spec.md, and CLAUDE.md
  all carry four. Its rationale sentence now says converter-injected
  content rather than visible markup, true of the document-dropping stub
  mode too.
* CLAUDE.md's tests bullet loses its em-dash: the one straggler in the
  v0.45.0..HEAD markdown delta, recast with a semicolon.
* ci.yml's core-compat comment describes every module its list runs: the
  v0.46.0 follow-ups added comment-hyphens, flags-wiring, and
  flags-real-core to the module list without touching the enumeration
  above it, so a reader reconciling comment against list found three
  orphans.
* The plugin's `customization_help` names `max_log_mb`: the rotation cap
  is documented in the README and honored by the log writer, but the
  in-Calibre customization dialog never mentioned the key. Rides the
  release-attached plugin zip.
* Suite: 544 -> 575 tests since v0.46.0 (the two follow-up wiring-test
  commits, unpinned in that entry's count), all green on this text-only
  sweep.
## v0.46.0 (2026-10-02)

### The last open repair class closes: RSC-016, plus the RepairFlags refactor

* **`--fix-comment-double-hyphen` (new structural repair, in the `--all` set)**: a `--` inside an XML comment is illegal XML (epubcheck fatal RSC-016, "The string \"--\" is not permitted within comments"), so such a book parses in lenient readers and never passes epubcheck. The fix replaces each `--` with an en-dash inside comment bodies only: text nodes are never touched (a `--` in character data is legal XML), CDATA sections stay protected, and every comment's `-->` terminator stays intact (the span ends there, so the replacement cannot reach it). It applies to content documents, the NCX, and the OPF alike, and each replaced sequence is counted under the `fixes` key `fix_comment_double_hyphen` (an additive key; CalibreQuarry's lossy-consent mirror reads the dict with `.get()` over its fixed lossy-marker tuple, so the new key is tolerated as structural, verified in `cquarry_cli/run.py`). It is the sixteenth structural repair, built exactly to the 2026-09-16 classics-wave box's recorded design: the Theaetetus hand-rescue's en-dash half, now native. The normal `gate` accepts it (clearing the fatal IS the measurable gain; verified against epubcheck 5.x on a synthetic book: 1f/1e -> 0f/1e), and the never-rewrite-comments invariant gains its one documented exception in spec.md.
* **`RepairFlags` (internal)**: the opt-in selection that used to be a ~25-kwarg signature triplicated across `repair_epub`, `process_book`, and the CLI's per-verb call sites is now one dataclass (`epub.RepairFlags`, one field per flag, all off by default; the all-off instance IS the default pass). `cli._flags_from_args` is the single argparse-to-fields mapping, shared by `library` and `repair`; the EPUB2-targeted fixes' package-version gate swaps in a `dataclasses.replace` copy, so a caller's instance is never mutated. No surface change: the CLI flags, the gate, and the JSON records are untouched (end-to-end and byte-determinism verified against real epubcheck). One API note for in-repo consumers: `bindery.epub.repair_epub` and `bindery.cli.process_book` now take `flags=RepairFlags(...)` instead of keyword flags; the plugin's bare `repair_epub(src, dst)` call constructs exactly the default pass.
* Suite: 524 -> 544 tests (`tests/test_comment_hyphens.py`: transform units, end-to-end over content/NCX/OPF, and the gate on both sides; the flag-wiring tuples pin the new flag).
## v0.45.0 (2026-09-21)

### The structured fix breakdown in the JSON records

* **Every per-book record now carries the fix breakdown as data, not only the rendered `summary` string** (the roadmap box recorded 2026-09-18 from the CalibreQuarry side): `library --json` and `repair --json` records, and the `run phase1`/`phase3` payloads built on them, expose the RepairReport's `fixes` dict plus `ncx_uid_synced` and `watermark_refusals`. Consumers that need to know whether a repair was lossy (CalibreQuarry's lossy-consent mirror) can read fix classes as data instead of substring-matching the flattened `"k:v, k:v"` summary; the summary itself stays rendered for human eyes, byte-identical to before. Purely additive: no existing key changed meaning.
* **`run phase1`'s own decisions read the data now**: `_phase1_decisions` narrows the `apply_lossy` and `manual_watermark_repair` questions through the structured fields instead of matching summary substrings, and a book whose apply failed mid-run (the ENOSPC-class path) still reports the candidate's real fixes instead of an empty breakdown.
* CalibreQuarry adoption is a deliberate floor bump: `bindery>=0.45.0`.
* Suite: 521 -> 524 tests (`TestStructuredFixRecord`, plus the apply-failure and watermark-refusal records updated to the structured shape).
## v0.44.1 (2026-09-18)

### Doctor names its interpreter

* **`bindery doctor` prints `sys.executable` on its python line**, in the epubcheck line's `version  [path]` shape. The version-only line hid which environment was probed, so an html5lib "not installed" read as wrong when the module sat in the system interpreter: a uv tool venv (`include-system-site-packages = false`) genuinely cannot see system site-packages, and `find_spec` only ever consults the running interpreter. The path makes the install shape self-diagnosing.
* Repo housekeeping with no runtime effect: `FUNDING.yml` (GitHub Sponsors + Liberapay).
## v0.44.0 (2026-09-17)

### The wave-2 batch: PKG-010 entry renames, the cover and ToC-drift audit slices, and the roman grammar unified

* **`--encode-url-spaces` gained its rename half**, the biggest real-prevalence repair class left (PKG-010: 8,237 occurrences in 284 books at the 2026-09-17 refresh). Archive entries whose names carry raw spaces are renamed to their underscore spellings and every reference is rewritten (OPF, NCX, content `src`/`href`, stylesheet `url()`). The design was decided by experiment, not by the roadmap box's plan: epubcheck 5.3 DECODES references before entry lookup, so percent-encoded entries are unfindable by the encoded references pointing at them (all four raw/percent/underscore combinations built and checked); underscore on both sides resolves and clears PKG-010. Ambiguous renames are refused per entry (a target that already exists, two names converging, a duplicated archive name), a book with any non-UTF-8 document refuses all of its renames, a renamed OPF regenerates a stale container, and the acceptance rides `no_worse` because the gain sits on the warning axis the improvement gate does not measure (same bar as `--fix-cover`).
* **The matcher fix that explains Theaetetus** (the 2026-09-16 hand-rescue): the encode pass's value class `[^"']` stopped at apostrophes inside double-quoted hrefs, so the 270 raw-space OPF hrefs never matched and the fatal survived. The matcher now takes the tempered-quote idiom (possessive, house style), and an apostrophe in a double-quoted filename is ordinary.
* **`bindery audit cover`** (advisory, the EPUB3 half of the ruled hybrid): dangling EPUB2 `<meta name="cover">` (the `--fix-cover` class), the EPUB3 `properties~="cover-image"` declaration, and whether the named cover file exists. **`bindery audit tocdrift`**: the structural diff between the NCX navMap and the EPUB3 nav toc, keyed on the full target including fragments: entries each side is missing plus label mismatches. Both never flag a book and never move the exit code; ToC synthesis stays out of the repair charter permanently. The loader exposes the parsed OPF, the NCX text, and the nav HTML on `Book`.
* **The audit-refresh deep-dive ran** (read-only FastSweep extract over the full 5,228-book library; raw report in the facility): RSC-005 164,302 -> 13,782 occurrences, RSC-007 3,219 -> 14,162 in 604 books (the classics-wave imports), RSC-020 9,953 in 337 books, PKG-010 8,237 in 284 books (population flat: the rename class was still live, hence this ship).
* **The roman grammar is one copy again**: pagination.py is the canonical home (it vendors into the plugin; audit does not), audit.py imports `ROMAN_RE`/`ROMAN_MAX`/`roman_value`, and the two byte-identical copies cannot drift. The RepairFlags dataclass refactor stays boxed with its reason (pure churn on the signatures this release touched).
* Suite: 497 -> 521 tests (tests/test_space_renames.py, tests/test_cover_tocdrift.py, and the updated `--encode-url-spaces` end-to-end pins).

## v0.43.0 (2026-09-16)

### The stdlib XML hardening: untrusted metadata is bounded and entity-refused, no dependency

* **`--audit` and every `load_book` caller no longer decompress blind.** Two protections, both stdlib-only (the defusedxml dependency stays declined): single entries whose declared size exceeds `_MAX_ENTRY_BYTES` (32 MB) are refused before decompression (a bomb entry in a tiny zip cannot be downloaded into memory), and the untrusted metadata files (container.xml, OPF, encryption.xml) parse through `_safe_xml_parse`, which refuses DOCTYPE/ENTITY declarations before xml.etree sees them. A refused or unparseable metadata file returns the shell book (the archive verdict is the book's whole story), never a hang or a traceback.
* Pinned by `tests/test_xml_hardening.py` (entity-bomb container returns the shell book; clean XML parses; the entry cap is sane). The defusedxml dependency ask is closed as declined with the stdlib shape delivered.

## v0.42.0 (2026-09-16)

### The matcher audit executed: every quote-aware tag matcher hardened
The follow-up box the 0.41.1 hotfix opened is closed with a full per-matcher census, and the audit found the box's own enumeration incomplete. Six GREEDY patterns of the exponential overlap class were unhardened: `_START_TAG_RE` (the quote-aware start-tag matcher anchoring `--strip-epub3-attrs` and `--strip-bad-attrs`, running under `repair --all` on every content doc; not even named in the box), `_COVER_META_RE`, `_GUIDE_REF_RE`, `prune_dangling_edges`' spine|item|itemref matcher, `_ITEM_TAG_RE`, and `_SPINE_ITEM_RE`. All six are possessive-bounded now: byte-identical on every successful match (the loop is always followed by a literal `>` that the `[^>]` branch cannot consume, so backtracking only ever happened on failure) and linear on failure. Five LAZY patterns of the quadratic class (`_VOID_RE`, the transforms `<img>` matcher, and epub's link/anchor/img matchers) took the disjoint catch-all `[^>"']` instead of a blind possessive swap: mutually exclusive branches cannot re-partition, so any quantifier is linear, and an unterminated quote inside a tag now fails to match instead of pairing with a distant quote and matching across markup. Every well-formed shape is byte-identical. The epub `_IMG_TAG_RE` is renamed `_PRUNE_IMG_TAG_RE` (it collided with the transforms matcher of the same name). Everything else in the package audited safe by construction: tempered-quote value matchers, two-branch quote alternations, `[^>]*` single-class prefixes (linear, not quote-aware; accepted, documented), lazy paired-delimiter spans, and the analyzer tokenizers.

Pinned by `tests/test_matcher_hardening.py` (15 tests): alarm-guarded spin shapes per greedy site (OPF flavor, the truncated-OPF prune shape), unterminated-quote skips, and well-formed byte-identity. `CLAUDE.md`'s hazard note now carries the census and the rule for new matchers. The full suite is 491 tests.

## v0.41.1 (2026-09-15)

### The 0.41.0 CPU-spin regression: possessive bounds on the quote-aware tag matchers

- **The regression.** `repair --all` spun CPU indefinitely on real
  books (found on a Hackett Aristotle *Physics* whose 843k-character
  back-matter document is full of apostrophes and span candidates
  whose closer never comes). 0.40.0 repaired the same book in seconds.
  Brandon bisected it to 0.41.0 and root-caused it to the wheel diff:
  the 0.41.0 quote-aware rewrite of `unwrap_block_in_inline`'s start
  tag replaced the linear prefix with an overlapping alternation
  (double-quoted | single-quoted | any-non-bracket), and because the
  non-bracket branch also matches quote characters, every failing
  candidate let the engine re-partition the prefix across the branches
  exponentially. The flag-bisect had looked interaction-shaped because
  earlier transforms move where the failing candidates sit; the regex
  was input-sensitive, not the flags broken.
- **The fix: possessive quantifiers.** The repeated group is now
  possessive (`*+`, Python 3.11's `re`, the same floor as the plugin's
  minimum Calibre): the engine commits to its first-alternative
  consumption, which is the nearest-paired-quote path ending at the
  first unquoted `>` (the correct tag end), and never re-partitions.
  Failure becomes linear; successful matches are unchanged. Applied to
  all three patterns the 0.41.0 commit rewrote:
  `unwrap_block_in_inline` (the spinner), `unwrap_illegal_tags`, and
  `downgrade_epub3_tags`. The pre-existing quote-aware matchers
  (`_VOID_RE`, the OPF tag matchers) were tested against the same
  shape and do not spin; their audit is a recorded follow-up box.
- **Verified on the fixture.** The transform went from still-spinning
  at 15 seconds to 0.01 seconds; the recorded reproduction
  (`repair --all --force`) completes in 7.7 seconds (epubcheck's own
  time) with output identical to the 0.40.0 shape
  (cover_meta_repointed:1, pagelist_class_added:1, ncx_uid_synced).
  Two regression tests pin it: the spin shape itself (a span followed
  by a 40k-character apostrophe run with no `>`: the old pattern
  provably cannot finish it) and the quote-aware function the rewrite
  was for (a `>` inside an attribute value).

## v0.41.0 (2026-09-15)

### The final-audit blitz: robust analyzers, the stub-docs strip, and a privacy untrack

- **Analyzer robustness: one malformed book costs its own verdict,
  never the run.** A spineless EPUB (empty spine) no longer dies with
  an IndexError inside spine integrity: an unjudgeable span is the
  honest "unknown" verdict, and every post-load analysis call now sits
  inside the per-book try, so an unexpected crash becomes that book's
  error record while the sweep continues. A corrupt or absent
  container.xml is the CORRUPT archive verdict naming the entry instead
  of a NameError from the `_read` closure (which consulted
  `encrypted_names` before its declaration) and a TypeError that read
  as a generic scan error. And DRM books no longer get a false EMPTY
  verdict beside their own ENCRYPTED skip: the emptytext/completeness
  skip gate is now the shared `_archive_owns_body` helper, extended
  from corrupt entries to DRM-encrypted docs at all three sites.
- **`run phase3`'s aggregate summary tells the truth.** A rejected
  candidate's projected after-state was summed into the printed
  before/after totals, so the 2026-09-13 OMW batch (one clean applied
  repair, one REGRESSION reject left untouched) printed 0f/53e to
  1f/29e and cost a mid-run stop to verify no damage. The after total
  now sums real post-run states only: applied repairs at their after
  measurement, unapplied books at their before counts. The refused
  candidates' projection is its own labeled line
  (`rejected_projection` in the JSON), and a regression test pins the
  Ghost Brigades shape (a reject must never move the aggregate past
  0f).
- **`--strip-stub-docs`: the lossy lane's live fixture.** Drops spine
  documents whose entire visible text is one identical short
  placeholder repeated across the spine: the Bookmate/DRM-sample
  export whose chapters are all the same "content unavailable" notice,
  valid XHTML that passes epubcheck while the book reads as garbage.
  The identity rule mirrors the emptytext analyzer's placeholder
  signals and is deliberately conservative (12-600 chars, identical
  text across at least 3 spine docs and at least 30% of the spine,
  only the single most common class). The drop cascades: archive
  entries, manifest items, spine itemrefs (with package edges
  rewritten), NCX navPoints (the always-on playOrder resequencing
  heals the sequence), and nav toc entries. It refuses to fire on a
  book whose every spine doc is the same stub: that book is EMPTY and
  needs a re-source, never a repair. Rides the `no_worse` bar with the
  partial rule intact, like the other lossy strips.
- **`bindery doctor`: the stranded stranger's first command.** An
  environment self-check that reports the Python floor and stack tier
  (the full vir_tui+cquarry stack on 3.14, the stack-free repair core
  on 3.12/3.13), the epubcheck oracle and its version, Java (the
  daemon's viability), the optional html5lib, and whether a Calibre
  library is discoverable here. It imports none of the VirInvictus
  stack (their absence is the finding, not a crash), never raises, and
  always exits 0: a diagnosis is not a failure.
- **`repair --json FILE`: the one machine-readable gap closed.** The
  repair verb writes its record in the `library --json` per-book
  vocabulary (status, applied, before/after counts, fix summary) on
  every processing outcome, including nochange and reject; exit codes
  unchanged.
- **`--backup-keep N`: the backup rotation is boundable.** The
  .bak/.bak2/.bak3... rotation grew unbounded across a 5,228-book
  library. Opt-in ring: at most N backup files per book, the author
  original .bak never deleted, the newest content at the highest name.
  Usage error below 2 or without a backup mode. The backup write
  itself is now atomic (a .part scratch copy then os.replace), so a
  disk-full mid-copy can never leave a truncated file at the final .bak
  name.
- **The plugin's log rotates.** bindery_repair.log grew without bound
  in Calibre's config directory; it now rotates at `max_log_mb`
  (default 2MB, one .old generation kept, 0 disables) inside the
  never-break-an-import contract.
- **fast_sweep's audit CSV measures the gate's scale.** The harness's
  audit branch read the live report getters, which count message
  occurrences, while bindery's gate is calibrated on the aggregated
  messages epubcheck's JSON carries (the mismatch measured 243 vs 4 on
  one book). The CSV now reads the aggregated checker totals out of
  the JSON document `generate()` serializes, the same shape the
  embedded daemon uses, so candidate selection and gating always
  agree.
- **PRIVACY: the census report is untracked (forward-only).**
  testing_facility/top500candidates/REPORT.md was tracked on this
  public repo and listed real book titles at absolute library paths
  with internal Calibre ids; it is untracked and gitignored (the file
  stays on disk as the fast_sweep --summary target), per the same
  ruling class as the v0.33.0 test_facility untrack. The reachable
  history copy was weighed and kept: the strip would rewrite every
  release tag, and the leak no longer sits on the front door.
- **The GitHub batch.** publish.yml now extracts the tag's verbatim
  patchnotes entry into the release body (the three newest release
  pages rendered blank; all three are backfilled from their tag
  objects); the repo description leads with what the tool is instead
  of the daemon; [project.urls] gives the PyPI page its
  Homepage/Repository/Changelog; 7 wasted topics are swapped for
  epub3/calibre-plugin/python-cli/ebook-audit; the empty wiki is
  disabled; the redundant per-job suite run is gone from the publish
  workflow; concurrency blocks serialize publishes and cancel
  superseded CI runs; the publish workflow is top-level read-only with
  the third-party release action SHA-pinned. Two repo protections
  landed on a recorded go: a v*.*.* tag ruleset (deletion and
  non-fast-forward blocked, admin bypass preserved for the two
  deliberate tag repairs) and the pypi environment restricted to tag
  pushes. And the releases policy is recorded: forward-only from
  v0.37.0.
- **The docs truth batches.** spec.md's repair inventory no longer
  self-contradicts (one canonical list: 15 structural + 3 lossy + 4
  safe opt-ins + --reserialize; --fix-ids moved to the safe group;
  --strip-bad-attrs gained its section; the gate sentence carves out
  --fix-cover's no_worse acceptance); the audit verb's own exit-code
  contract (0 clean, 1 flagged, 2 usage: the deliberate inverse of the
  repair verbs) is documented where the tool-wide shape is stated; the
  epubcheck install paragraph is written; the audit-only thresholds no
  longer masquerade as library flags; the mimetype fix is counted in
  the always-on core everywhere; validate.py's "degrades safely"
  fiction is replaced with the real refuse-without-the-oracle
  contract; a dozen header/docstring inaccuracies are corrected (the
  six-vs-four analyzer split, repair_epub's three undocumented flags,
  the blanket "OPF left untouched", the dead CalibreQuarry pointer,
  oceanstrip's tense, and more). The em-dash layer is swept from the
  living docs.
- **Dead code removed** (on a recorded go): validate.py's unused
  `_daemon` pool alias, cli.py's incremented-never-read `done_count`,
  and audit.py's inert `sys.path.insert`.
- **Dependencies:** floors unchanged (cquarry stays >=1.19.0: nothing
  newer is required; vir-tui stays >=2.5.0). The lock re-resolves with
  this release per the lag rule.

## v0.40.0 (2026-09-13)

### The plugin loads on Calibre again: the Python floor drops to 3.12

- **The plugin compatibility fix.** v0.39.0 shipped PEP 758
  unparenthesized except tuples, which are a SyntaxError on every Python
  before 3.14, and the Bindery Repair plugin failed to load on every
  released Calibre with a bare SyntaxError, silently. All six sites are
  parenthesized now (plugin/__init__.py, the vendored epub.py copies,
  validate.py), which is valid on every Python 3 and what the plugin
  needed all along.
- **The compatibility matrix CI actually verifies.** Released Calibre
  embeds Python 3.11 through the whole 8.x series (7.0.0 = 3.11.5,
  8.16.2 = 3.11.14) and 3.14 from 9.0 (9.0.0 = 3.14.2), per calibre's own
  build manifests. CI gained a `plugin-compat` job that builds the plugin
  zip the way the release does, extracts it, and byte-compiles the zip
  contents plus the CLI sources under 3.11, 3.12, 3.13 and 3.14, so the
  class of failure that shipped in v0.39.0 is now a red build instead of
  a silent plugin. `ruff`'s `target-version = "py312"` pin keeps the
  formatter from re-stripping the parens, and a new grammar-floor guard
  in the version tests parses the whole tree under the 3.12 grammar.
- **Honest plugin metadata.** `minimum_calibre_version` is (7, 0, 0), the
  oldest series whose embedded interpreter CI actually verifies,
  replacing the hollow (2, 0, 0). The README plugin section now
  documents platform support (developed and tested on Linux) and the
  exact verification level behind the floor.
- **requires-python drops to >=3.12, with one honest refinement.** Every
  cquarry (1.9.0-1.21.0) and vir-tui (2.2.0/2.3.0) release on PyPI
  declares requires-python >=3.14, so a bare floor drop would have made
  `pip install` fail on 3.12/3.13 in dependency resolution for exactly
  the strangers the floor is meant to invite. The VirInvictus pins
  instead carry `; python_version >= '3.14'` markers: Python 3.14
  installs are byte-identical to v0.39.0, and 3.12/3.13 installs get the
  stack-free repair core, where `bindery repair` (the one broken EPUB, no
  Calibre) works in full. `bindery audit`, `bindery library` and
  `bindery run` print a one-line note that the command needs the Python
  3.14 stack instead of a traceback (a lazy renderer proxy in the audit
  module and a dispatch guard in the CLI). CI runs the stack-free test
  modules on real 3.12 and 3.13 interpreters (258 tests per leg).
- **Repair-edge riders from the six-lens audit.** `--fix-container`
  XML-escapes the book-controlled OPF path when it writes
  container.xml and unescapes at both readers, so a book with an OPF
  named like `Tom & Jerry.opf` does not gain a fresh fatal while being
  repaired, and the escaped form round-trips (regression-tested,
  including second-repair idempotence). The last two FRAGMENT em-dash
  verdict lines match the colon style. `fix_cover_meta` loses its dead
  `present` parameter.

## v0.39.0 (2026-09-12)

### The cover-wiring repair (`--fix-cover`) and the executed rulings

- **`--fix-cover` repairs dangling EPUB2 cover wiring.** A
  `<meta name="cover">` whose content names no manifest item is
  re-pointed when the OPF guide's own cover reference resolves to
  exactly one manifest item (the producer's statement, so nothing is
  guessed), and removed when nothing identifies the item. A meta whose
  item exists is never touched: an absent cover file belongs to
  `--prune-missing-resources` and its edge completion.
- **Gate treatment:** cover wiring is invisible to epubcheck, so a
  cover-only repair always answered 'equal' from the improvement gate.
  Cover repairs now ride the same no_worse acceptance the lossy strips
  use, with the partial rule intact: a regression rejects, a
  still-fatal book stays partial and is never auto-applied. Verified
  on a real dangling-meta book from the library: re-pointed 1,
  accepted.
- **Scope by ruling (the hybrid):** the EPUB3
  `properties="cover-image"` slice stays audit-only. Choosing which
  image is the cover from filenames is exactly the non-determinism the
  charter forbids, and no library book is fully unwired (measured:
  21 dangling EPUB2 metas, 3 absent cover files, 103 EPUB3 books
  without the property, 0 with no wiring at all).
- **The metadata-validity carve-out is ruled: routed to
  cquarry/CalibreQuarry.** bindery's side is closed: human-facing dc:
  metadata stays a non-goal. The cross-repo handoff (a routed box in
  CalibreQuarry's backlog naming the 51 OPF-085 invalid-UUID warnings
  and the thin date/language tail) is filed for the next CQ lane.
- **The tag-policy force-push repairs are executed** on a researched
  go: the v0.28.0 tag retargeted to the first green commit with its
  title line restored (the historic `git tag -F` defect had stripped
  it), the v0.33.0 tag message replaced with the corrected verbatim
  entry, and the 10 test_facility EPUBs stripped from all history
  (git filter-repo; main and all 14 tags force-pushed in one
  publish.yml-disabled session; verbatim tag messages survived; PyPI
  untouched). The roadmap's Tag policy section records the execution.

## v0.38.0 (2026-09-12)

### Phase 16: package-structure repairs

- **`--fix-container`, the gateway repair.** A book whose
  META-INF/container.xml is missing, unparseable, or names a file the
  archive does not contain is locked out of every repair: epubcheck
  stays fatal while the OPF is unfindable. The new flag generates the
  standard container at the OPF the locator already finds by fallback
  (a byte-deterministic template with the constant epoch timestamp).
  Oracle-verified on a real-shaped fixture: fatal before, gate-accepted
  after. The Phase 16 prevalence study found 0 such books in-library
  (5,228/5,228 have valid containers); the repair ships for the
  acquisition phase, where the class actually lives.
- **`--prune-missing-resources` rewrites what it drops.** Removing a
  manifest item whose file is absent used to leave every package edge
  pointing at it dangling, manufacturing the regression the gate then
  rejects. The prune now carries the pruned ids into a rewrite of the
  four edge classes: `spine@toc`, `item@media-overlay`, `item@fallback`,
  and the EPUB2 cover meta. Optional edges of dead targets are removed;
  edges to live ids are untouched.
- **`--fix-media-types`.** Wrong manifest media-type declarations
  (OPF-029; 275 occurrences in 15 library books, the class being a jpg
  stamped `image/png` by an aggregator) are normalized attribute-only,
  preserving quote style, and only when the file's magic bytes confirm
  the extension: a PNG renamed .jpg keeps its wrong-but-honest
  declaration instead of a worse one. On the real Arthur sample the run
  goes from nochange to gate-accepted with 9 declarations fixed.
- **The audit distinguishes font obfuscation from DRM.** encryption.xml
  entries under the obfuscation algorithms (the IDPF URI and both Adobe
  forms, including the ns.adobe.com URI real-world files actually
  carry, which the prevalence study caught) that read fine are the new
  OBFUSCATED advisory: publisher font embedding, benign, problem-False,
  exit-neutral. An unreadable obfuscation entry is CORRUPT (a broken
  font, re-source), and only non-obfuscation algorithms give the
  ENCRYPTED skip. 86 of the library's 5,228 books carry
  obfuscation-only encryption.xml; the library holds no real DRM at all.
- **Boxed, not built, with real counts.** The obfuscation-aware
  encryption repair (the magic-byte precondition validated on 424 real
  fonts: all genuinely scrambled, zero stale entries in-library), href
  case/backslash resolution (1 href in 1 book; 0 backslashes), and
  duplicate zip-entry dedupe (0 books) are recorded in the roadmap with
  their prevalence numbers and reopen conditions. The decision-gated
  Phase 16 C boxes (cover wiring, the metadata carve-out, the NCX<->nav
  drift detector, CSS url() pruning) carry recorded options and wait
  for rulings.

### The prevalence study (Phase 16 A)

- 5,228 library books through the FastSweep epubcheck harness plus a
  direct zip-level pass: container.xml valid on every book; RSC-007 at
  14,156 occurrences in 600 books and PKG-010 in 280 (the prune
  surface, 1,538 truly-absent manifest hrefs); OPF-029 at 275 in 15;
  case-mismatch hrefs exactly 1; encryption.xml in 86 books, all of it
  font obfuscation. Every Phase 16 repair box now carries its real
  count.

## v0.37.0 (2026-09-12)

### The Bindery Repair Calibre plugin (Phase 3)

- **Books are repaired as they are imported.** Each release now attaches
  BinderyRepair-v<VERSION>.zip to the GitHub release: a Calibre
  FileTypePlugin (on_import) that runs the CLI's always-on core pass, the
  five well-formedness fixes plus the NCX pipeline, on *.epub files as they
  are added. run() never raises and never touches the original file or
  metadata.db: a repaired copy is built in a persistent temp file,
  testzip()-verified, and handed back for import; any trouble returns the
  original path and logs one line. The plugin is byte-idempotent, so
  re-adding a format re-runs it harmlessly.
- **The vendor slice is byte-identical to the repo.** The zip carries
  transforms.py, epub.py, pagination.py, watermark.py, and reserialize.py
  unchanged (the zip root is a package, so their relative imports resolve);
  a suite drift test pins the equality, and publish.yml regenerates the zip
  from the tag and attaches it to the release.
- **Nothing runs ungated, ever.** The structural repairs and the lossy
  strips stay CLI-only because their acceptance is the epubcheck gate,
  which cannot run inside Calibre. Identity: Bindery Repair /
  bindery_repair. Config via the plugin's customization string as JSON:
  log, log_path (default <config dir>/bindery_repair.log), max_size_mb
  (recorded default 150MB), and epubcheck_path, the experimental on-PATH
  validation mode, default OFF (the three open questions, answered
  2026-09-11).

### Fixed: fix_ncx_playorder counted phantom fixes (found by the plugin)

- The already-correct comparison read the attribute value with its
  quotes, so every sequential navPoint counted as a fix on every pass
  while the rewritten bytes stayed identical. The Long Patrol reported
  fix_ncx_playorder=59 on every run of a repaired book; a book whose
  only fix was phantom was rewritten instead of reported as nochange;
  and a single-quoted sequential attribute was rewritten to double
  quotes, touching already-correct markup. Quotes are now stripped
  before the comparison and an already-correct attribute is returned
  untouched: honest counts, single quotes survive, and the plugin's
  zero-fixes contract holds end to end.

### Repo records

- Phase 16's FastSweep prevalence study (5,228 books) and the obfuscation
  magic-byte validation are recorded in the roadmap with real counts for
  every Phase 16 repair box.

## v0.36.0 (2026-09-12)

### The completeness spot-check: `audit completeness` (Phase 15)

- **The phase-1 judgment step finally has a tool owner.** The import
  skill's completeness step asks a human question with no tool behind
  it: "sample early, middle, and late pages ... read the LAST content
  page to confirm it reaches real back matter rather than cutting off
  mid-chapter". Two consecutive phase-1 runs answered it with a
  hand-rolled zipfile sampler in /tmp. The new analyzer rides the
  audit's existing single decompression pass (no second decode of any
  book) and reports, per book: spine doc count, prose-doc count (spine
  docs with at least 400 visible characters), the opening and closing
  120 characters of the first/middle/last prose doc, a trailing-ToC
  classification of the final spine doc, and the fraction of unreadable
  docs (corrupt entries plus unresolved itemrefs).
- **A trailing ToC never impersonates the ending.** The final spine doc
  is classified as a chapter list when short link lines dominate it and
  no block runs to paragraph length; such a doc is book furniture and
  is excluded from the prose sampling, so the closing excerpt comes
  from the real back matter. Verified against the real 2026-09-10
  Redwall fixtures: Lord Brocktree's trailing ToC is caught and the
  Epilogue is sampled as the last prose doc; The Long Patrol reads
  exactly 55/57 prose docs through the percent-encoded hrefs that
  defeated the hand-rolled sampler; Mattimeo's split doc (chapter
  headings with real prose after every one) stays prose.
- **Advisory by contract.** The analyzer never flags a book and never
  moves the exit code: the archive, spine, and emptytext verdicts keep
  owning the flags. The verdict status is ADVISORY (not OK) when a
  trailing ToC is present or the unreadable fraction reaches 10%.
  `audit all` and `run phase1` include it through the battery, the CLI
  grows the `completeness` mode, and `--json` records carry its
  verdicts in the same shape as the other analyzers.

### Dependencies

- Adopted cquarry 1.18.0 (floor + lock): the set_format repair lane now keeps
  Calibre's FTS index and page counts honest automatically (the sidecar's
  dirty queue and the pages rescan flag ride the write), and the search and
  runtime fixes come along in the shared layer.
- Adopted cquarry 1.19.0 (floor + lock): the repair lane gains its undo
  primitive -- save_original_format/restore_original_format -- so a format
  repair can put the original bytes back if it goes wrong.

### Repo records

- The release-tag backlog is settled forward-only from v0.35.0: the
  nine untagged 0.18.0-0.26.0 entries are exempted by decision of
  record (2026-09-11), and the v0.28.0 retag and the v0.33.0 em-dash
  tag repair stay recorded-only force-pushes (roadmap.md, "Tag
  policy").

## v0.35.0 (2026-09-10)

### The epubcheck daemon, reconciled: oracle-identical counts at ~15x the speed

- **FastDaemon v2 measures exactly what the subprocess oracle measures.**
  The daemon's old Java side counted message occurrences from
  `CheckingReport`'s counters, while the gate has always measured the
  counts in epubcheck's own `--json` output, which aggregates identical
  messages (one book: 243 occurrences, 4 aggregated messages). On the
  staged-fixture corpus the two methods diverged on 11 of 14 books, so
  the daemon could never be enabled without changing what the gate
  measures. The new daemon calls `CheckingReport.generate()` and reads
  `nFatal`/`nError`/`nWarning` out of the JSON epubcheck itself
  serializes: identical numbers by construction. Verified against the
  subprocess oracle on all 14 staged books and on a 100-book
  real-library sample: 114/114 identical.
- **No more javac, no more version skew.** The daemon now launches
  through Java's single-file source launcher (JEP 330): the running JVM
  compiles the daemon in memory with its own compiler, so the
  javac-newer-than-java skew that kept the daemon dead on this machine
  (javac 27-ea, java 25) cannot recur on any toolchain.
- **Measured, working daemon throughput: ~0.27s/book warm against
  ~4.2s/book for the subprocess oracle** (15.6x). With `--workers N`
  each worker gets its own warm daemon from the bounded pool, and every
  roundtrip stays bounded by the caller's timeout with the fail-safe
  fallback to the subprocess oracle.
- **The dedup semantics are pinned by a suite test:** a book engineered
  with one defect repeated three times plus one different defect must
  answer 2 errors (the aggregated count), not 4 occurrences (the old
  daemon's answer). Skipped where no epubcheck/JDK exists, like the
  other oracle tests. README and spec's gate sections describe the new
  design.

## v0.34.0 (2026-09-10)

### Brandon's three calls: partial books are trouble, the contract reconciled, the daemon decision informed

- **Partial books now fail every layer (exit-code decision, option A).**
  A `partial` book (repaired, improved, but still unable to open) used to
  exit 0 from `library` and `run phase3` while `run phase1` counted it
  as trouble. All three layers now exit 2 on it: the run succeeded, but
  a book still needs a human. README and spec updated to match, and a
  regression test pins a 3f-to-1f book exiting 2 with `applied: 0`.
- **spec.md reconciled with the shipped opt-ins** (applied on Brandon's
  go, from the draft filed in v0.33.0's roadmap box). The non-goals no
  longer prohibit what ships: "fixing RSC-005 in bulk" now names the
  scoped, version-gated repairs as the shipped exception, and "repairing
  genuinely mangled structure" now describes `--reserialize`'s actual
  bounds (html root required, non-HTML XML sidecars refused). The
  missing `--fix-ids` OPF section is written (manifest item ids, spine
  idref/toc, fallback, media-overlay, EPUB 2 cover meta, both quote
  styles), the garbled NCX sentence is rewritten, and "the OPF is left
  untouched" now reads "by the default pass", naming the five opt-ins
  that edit it on request.
- **The daemon decision, informed:** Brandon asked whether upgrading
  java to 27 fixes the epubcheck daemon. Investigated and answered: his
  javac is Fedora's `java-latest-openjdk-devel` 27-ea while `java` is
  `java-25-openjdk` (both official Fedora packages, no COPR involved),
  but the version skew is not the real blocker. epubcheck's own JSON
  output is deduplicated (it reports 4 errors for a book whose CLI
  summary says 243), the daemon counts everything, and bindery's gate
  has always measured with JSON-style counts, so a working daemon would
  change what the gate measures. The skew itself is fixable in code
  (Java's single-file source launcher needs no javac at all), but the
  daemon should stay off until its counting matches the JSON oracle; it
  already self-disables safely, and `--workers` parallelism works via
  subprocesses. Retire-or-reconcile remains the open decision; recorded
  in the roadmap's `:958` box.

## v0.33.0 (2026-09-10)

### Phase 14 hardening: the apply path, the audit, and the safety contract's tests

The rest of the 2026-09-08 audit sweep's backlog, in the same shape as
v0.32.0: every fix confirmed against current code first, each with its
regression test.

**Apply-path and oracle safety**

- **A failed write can no longer abort a sweep raw.** The backup,
  replace, and install calls sat bare in the loop, so an ENOSPC or
  EACCES partway through a multi-hour run died with a traceback and no
  record. Failures are now error Outcomes; the summary and JSON always
  land, and exit 2 says scripts should look.
- **Backups rotate and stay out of the candidate set.** A second
  `--apply` used to clobber the first backup (the only copy of the
  author original); backups now rotate (`book.epub.bak2`, `.bak3`, ...).
  A `--backup` directory inside the library root is refused (its copies
  would be swept as candidates on the next run).
- **`--workers N` parallelism is real.** With epubcheck present, every
  worker serialized behind the daemon's one pipe. The daemon is now a
  bounded pool sized by `--workers` (default 1: the old behavior), a
  busy pool falls back to subprocesses instead of blocking, every
  roundtrip is bounded by the caller's timeout, and a daemon that dies
  or wedges is torn down and never retried; one failed attempt exhausts
  the pool, so the sweep degrades to pure subprocess checks instead of
  respawning a JVM per book. Measured: 8 books, 4 workers, two ~10s
  waves. The evidence for the recorded daemon-classpath decision grew:
  this machine's javac (27-ea) and java (25) cannot load each other's
  classes, so the daemon has never served a count here, and when forced
  to run its counts diverge from the CLI JSON oracle (243 vs 4 on one
  book): enabling it would change gate outcomes.
- **Smaller apply papercuts:** `--limit < 1` and a missing `--audit`
  file are usage errors, not tracebacks; the fresh-format install
  registers the catalogued file's own name instead of `repaired`; and
  phase1 notes the dry-run `--backup` no-op instead of ignoring it.

**audit.py correctness**

- **ToC accounting reads inside the open zip,** a declared-but-absent
  nav/NCX no longer poisons `Book.corrupt` (a healthy book with a
  leftover `toc.ncx` entry is not a damaged archive), NCX `content src`
  resolves against the NCX's own directory (a nested NCX counted every
  target absent), and ToC hrefs are entity-decoded before comparison.
- **Archive and spine verdicts are first-class in library mode.** Their
  sections were dead code in the library report loop: a CRC-corrupt book
  printed `emptytext CLEAN` and exited 0 there while directory mode said
  CORRUPT and exited 1. Both modes now agree.
- **The record pipeline's edges hold:** a failed `--json` write becomes a
  trouble exit instead of a post-scan traceback; `--tag` skips
  expected-foreign content findings; an unresolvable spine itemref is
  counted into the emptytext detail instead of silently reading EMPTY;
  DRM-encrypted entries get their own ENCRYPTED verdict
  ("not repairable, skip") instead of CORRUPT re-source; and
  part1a/part1b/part2-style spines no longer read as a broken span.
- **Dead surfaces removed** (a duplicate argparse CLI, an unreachable
  analyzer, duplicated imports) and directory mode catches uppercase
  `.EPUB` like the library walk always did.
- **Seven audit papercuts** closed: the block-stack pop now matches the
  closing tag, the nav property matches whole tokens (`data-nav` is not
  the nav), exit 3 is documented, the JSON analyzers list includes the
  always-on verdicts, the console problem counter counts books like
  `summary.problems`, `--min-chars` above `--thin-chars` is a usage
  error, and duplicate archive entries are counted instead of resolving
  last-wins in silence.

**Tests, hygiene, and docs**

- **Direct tests for the safety contract:** gate()/no_worse() including
  the error-unmasking branch, the watermark gated-apply path,
  atomic_replace failure injection (temp cleaned, target untouched,
  re-raise), `--install-to-calibre` wiring, and library-mode `--tag` end
  to end through cquarry's write path. Suite grew 342 → 381.
- **The weak two percent cleaned:** mid-file `__main__` blocks,
  constant-assertion tests, and module aliases gone; the
  non-interactive wiring is asserted through the real runner's JSON.
- **run_tests.sh runs CI's exact ruff pins** before the suite, so the
  local loop fails where CI fails.
- **Repo hygiene:** the ten subsumed `scripts/find_*.py` wedges plus
  `sweep.sh` and `FastSweepExtract.java` are retired (git keeps them);
  the ten commercial EPUBs in `test_facility/` are untracked
  (forward-only, files stay on disk) and the dead never-run suite there
  is deleted.
- **Docs:** the daemon is admitted to exist (README gate section, spec
  gate section) with its bounding and fail-safe fallback; README's
  `--sweep` bullet stopped describing the fixed classpath bug as current;
  the exit-code contract documents argparse's own exit 2 and the partial
  book divergence; CLAUDE.md's exception taxonomy names the safe
  opt-ins group.

**Recorded for Brandon (unchanged, evidence sharpened):** the daemon
classpath decision, the exit-code-from-partial-books decision (both
options written into its roadmap box; unifying on "trouble" is the
recommendation), and the spec.md reconciliation draft (the non-goals
vs. the shipped opt-ins, ready to apply on a go).

## v0.32.0 (2026-09-10)

### The four Bug Reports fixes (2026-09-08 sweep) and the anchored-attribute cluster

- **`--strip-watermarks` refuses anchored matches larger than the stamp**
  (the sweep demonstrated two paragraphs of real prose vanishing with
  count 1). The anchored stamp regex is DOTALL with no tag budget, so an
  unclosed stamp `<a>` matched through real prose to the next unrelated
  `</a>`, and the whole-match fallback deleted everything in between;
  epubcheck cannot see deleted text, so the no-regression bar accepted the
  loss. The fallback now fires only when the match demonstrably holds
  nothing but the stamp (a tag-free body within stamp length, or visible
  text exactly the watermark), a second `<a>` opening inside the match
  refuses it outright, and anything larger stays in place, counted in the
  new `RepairReport.watermark_refusals` and surfaced by `run phase1` as a
  `manual_watermark_repair` decision on both the read-only and apply paths.
  Safe shapes (pure wrappers, inline stamp-only links) are byte-identical
  to before.
- **Roman page-number detection reads well-formed numerals only**, in both
  `--strip-pagination` and the audit pagenumbers analyzer. The old
  `[ivxlcdm]{2,7}` character set read ordinary English words as page
  numbers (`mid` = 1499), and a standalone `<p>mid</p>` before a
  lowercase-starting paragraph is exactly the confident interrupt shape,
  so real words were deleted and merged away. A roman counts only when
  well-formed (explicit subtractive pairs) and valued under 100, where
  front-matter page numbers live and words do not (`mix` = M+IX = 1009).
  Lowercase front-matter romans keep working; the audit copy's deliberately
  different year handling is untouched.
- **`install_format` verifies directory-guessed ids against metadata.db.**
  In directory mode, an uncatalogued stray `.epub` inside a book directory
  made the `(id)` directory guess fire, and the row update re-registered
  the catalogued format name with the stray file's size: the catalogued
  999-byte file untouched on disk while `data` recorded 8123 bytes. A
  stale `(N)` directory for a deleted book crashed the sweep instead. A
  guessed id now drives a row update only when metadata.db corroborates it
  (the books row exists, the file sits in that book's own directory, and
  when an EPUB row exists it carries the row's stored name); anything else
  saves the repair in place with a warning and leaves the catalog
  untouched. The resolver path needs no verification: its id comes from
  the catalog's own path map.
- **The EPUB2-targeted fixes are gated on the package version.** Neither
  `--strip-epub3-attrs` nor `--downgrade-epub3-tags` checked what the
  package declared, so under `--all` every EPUB3 book in a sweep took the
  EPUB2 cure: a repairable EPUB3 book gained a net-new error from a
  stripped nav `epub:type` (whole repair rejected), and a legal
  `epub:type="chapter"` was silently removed because the gate only sees
  epubcheck counts. Both fixes now fire only on EPUB 2 packages (major
  version 1 or 2) and are inert on EPUB 3 packages and when no version can
  be read, where their target defects do not exist.
- **The anchored-attribute regex cluster closes with the gate** (the same
  sweep's sharpest repair-pipeline finding): the attribute scrub runs
  anchored on real start tags through the new
  `transforms.strip_attrs_in_start_tags`, with CDATA sections and comments
  protected, so prose mentioning `epub:type="chapter"` is no longer
  deleted down to `Use here`; `strip_invalid_value` matches its attribute
  name behind a `(?<![\w:.-])value` lookbehind, so `data-value="42"`
  survives instead of becoming a malformed `<span  data->`.

### Repair-pipeline correctness (Phase 14, the 2026-09-08 sweep's backlog)

- **`--fix-id-colons` is consistent and honest.** Only the bare `id`
  attribute is in scope (a lookbehind keeps `data-id` and `xml:id` values
  untouched), the fragment of an external URL survives verbatim (it names a
  position in another document), the NCX's `content src` fragments follow
  the rename through the new `fix_ncx_src_fragments` so a ToC never dangles
  against the ids it references, and only actual colons replaced are
  counted (byte-identical reruns report 0 and no longer trigger the
  re-encode the untouched-file guard exists to prevent).
- **The anchor pass runs last.** `strip_broken_anchors`' id snapshot used
  to predate the unwrap fixes, so an id they deleted still counted as
  present and fragments pointing at it survived dangling. The anchor pass
  now runs after every content fix, against a snapshot that replicates
  each id-moving fix ahead of it.
- **CDATA sections and comments are protected everywhere.**
  `strip_broken_tags` and `unwrap_illegal_tags` joined the module's
  protected-span machinery (the wrapper now forwards arguments, so the
  protected_tags-carrying unwrap could be decorated); a leaked-looking tag
  inside either is literal rendered text, not markup.
- **Non-UTF-8 documents are skipped verbatim.** A fix firing on a
  windows-1252 or UTF-16 document used to decode with U+FFFD substitutes
  and re-encode UTF-8 under a declaration still naming the old encoding:
  usually well-formed, so the gate could not see the corruption. The write
  loop strict-decodes first; failures are copied byte-for-byte, counted in
  the new `non_utf8_docs_skipped` entry, and left for manual repair.
- **`--reserialize` requires an html root.** A broken non-HTML `.xml`
  sidecar used to come back html/body-wrapped with `ns0:` prefixes,
  structurally rewritten while staying well-formed; it is now returned
  untouched.
- **Seven papercuts.** `fix_ncx_playorder` is anchored to `<navPoint>`
  start tags (nav-label text is untouchable); mimetype fixes increment
  `files_changed`; `fix_manifest_ids` and its reference rewrites are
  quote-agnostic (a single-quoting OPF used to be a silent count-0 no-op;
  the two shadowed `_IDREF_ATTR_RE` definitions collapsed into one);
  the css selector boundary recognizes `svg|st`, `:is(st, w)`, and
  `:where(...)` forms and the stylesheet scan collects `.xpgt` page
  templates, so styled tags keep their unwrap protection; watermark
  normalization decodes entities (`OceanofPDF.com&nbsp;` stamps now
  match); the prolog and duplicate-xmlns fixes run under the
  protected-span wrapper; and the archive comment field rides the rewrite.

Dry-run validation for this release: the 14 staged top500candidates plus
the 3 books_to_fix fixtures swept clean (9 accepted, 2 gate-refused
regressions, 0 errors), and a 200-candidate sample of the real library
(5,228 EPUBs) under `--all --workers 4` matched the documented verdict
mix (94 accepted, 84 equal, 16 gate-refused, 0 partial, 0 epubcheck
errors, 0 unreadable) with zero crashes. Read-only throughout; the
gate-refused books are the safety contract declining marginal repairs,
left untouched for manual work.

## v0.31.0 (2026-09-09)

### Cascade: install through cquarry 1.17's set_format

- **`--install-to-calibre` replaces the format row through
  `WritableCalibreDB.set_format`** (cquarry 1.17's sanctioned remove+add
  in one transaction) instead of composing `remove_format` + `add_format`
  in a `batch()` by hand. Same contract as before: same `data.name`,
  truthful size, OPF-resync queue, and a database failure still degrades
  to the in-place save with a warning. The cquarry floor moves from
  >=1.9.0 to **>=1.17.0** (`uv.lock` re-resolved), and the failure-mode
  test now injects through `set_format`.

## v0.30.0 (2026-09-06)

### Phase 8 stretch: concurrent sweep workers

- **`library --workers N`**: the `--sweep` candidate pass runs through N
  concurrent epubcheck workers (default 1: serial, byte-for-byte unchanged).
  epubcheck runs in a subprocess that releases the GIL, so threads parallelize
  the oracle honestly; this is the pass that measured ~4.4 s/book on the
  2026-08-27 full-library walk (5,070 EPUBs ≈ 6 hours serial). Books are
  checked in windows of N consumed in input order, so the candidate set, the
  before-measurements, and every emitted line match the serial sweep, and
  `--limit` stays lazy within one window of overshoot. The repair phase stays
  serial on purpose: that is where the shared workdir and the
  atomic-replacement contract live. Without `--sweep`, `--workers` is a
  no-op (with a note); counts below 1 are a usage error.

## v0.29.0 (2026-09-06)

### Phase 13: machine-readable audit and the acquisition run slices

The acquisition pathway's EPUB steps are now first-class CLI surface. Nothing
here adds a repair class or changes an existing mode; the new verbs compose
what already ships, in the phase-1 and phase-3 skills' documented order.

- **`audit --json FILE`**: the audit subcommand writes machine-readable
  per-file verdicts in the `library --json` shape (mode/root/summary plus one
  record per book), from all three modes: directory, library, and single-book.
  Records carry a status (clean/problem/error) and per-analyzer verdicts
  (problem/status/details); the always-on archive/spine verdicts appear OK
  when they were silent, emptytext is omitted from a record when the archive
  verdict owns the body-text story, and a scan error becomes its own record
  shape. `--json` with `--id` accepts exactly one book id, because each
  single-book run writes the file wholesale. This is the contract downstream
  consumers of the phase-1 EPUB slice read.
- **`run phase1 DIR [--json OUT] [--apply-lossy] [--backup DIR]`**: the
  pre-import vetting slice over a directory of loose files, in the phase-1
  skill's documented order: the audit battery (corruption sweep, content
  battery, monolithic), then one fused repair sweep (epubcheck, watermark
  detection, repairability; the skill's two sweeps collapse into one
  epubcheck pass, with watermark hits read out of the per-book fix summary).
  Read-only until `--apply-lossy`, which IS the recorded lossy-strip consent;
  `--backup DIR` passes through (keep backups outside the vetted directory).
  Exit codes 0/1/2 per the library contract; a consent question alone is not
  trouble.
- **`run phase3 --ids CSV [--json OUT]`**: the post-import scoped repair step,
  run from the library directory: exactly `library --id --sweep --only all
  --apply --all --install-to-calibre` plus a pre/post epubcheck summary over
  the swept books. The phase-3 skill's step-10 scope warning is mechanized: an
  unscoped library-wide call is refused with exit 2, never run by accident.
  The verb drives the shipped library runner through the real parser, so its
  flags cannot drift from the subcommand it wraps.
- **Non-interactive contract**: both run verbs take `--non-interactive` and
  never prompt (nothing in bindery prompts); open questions surface in the
  JSON as `decisions_needed` entries: the `apply_lossy` consent question in a
  read-only phase1, `manual_repair`/`investigate` for books left partial or
  unreadable in phase3.
- **Skill sync**: the phase-1 and phase-3 skills name the run verbs and the
  machine-readable contracts (the skill files live in the library directory,
  outside this repo).
- **Dependencies**: vir-tui 2.3.0 folded into the lock; the pyproject floor
  stays `vir-tui>=2.2.0` (additive bump at this release).
- **Docs and hygiene**: CLAUDE.md's last surviving `calibredb add_format`
  line retired (it contradicted the v0.24.0 subprocess removal and carried a
  `-apply` typo); README's `--sweep` bullet and the pyproject description no
  longer advertise the validation daemon's speedup, which never engages
  because the daemon's classpath omits epubcheck's `lib/` dependencies (the
  fix is a recorded gate-behavior decision, not a drive-by); `venv/` and
  `.venv_ci/` are gitignored. Test count: 277 → 294.

## v0.28.0 (2026-09-05)

### Phase 12: repairs for the top epubcheck error codes

The 2026-09-05 full-library sweep (`testing_facility/top500candidates/REPORT.md`)
catalogued the top recurring codes: RSC-005 (164,302), RSC-020 (8,431), PKG-010
(4,112), RSC-007 (3,219), RSC-012 (1,940), HTM-025 (800). Bulk RSC-005 repair stays
rejected (the spec non-goal stands); everything else gained a deterministic,
epubcheck-gated, opt-in repair. The structural-repair set is now twelve; `--all`
includes all three.

- **`--prune-missing-resources`** (PKG-010/RSC-007) removes references to files the
  archive does not contain: dead `<link>` elements (`dead_links_pruned`), anchors'
  href to absent files with the text kept (`missing_file_hrefs_stripped`), absent
  `<img>` sources replaced by their escaped alt text when they carry one
  (`missing_imgs_unwrapped`) or dropped when they do not (`missing_imgs_pruned`), and
  orphaned non-spine OPF manifest items (`manifest_items_pruned`). Spine documents are
  never pruned: a missing spine document is a damaged fragment for the spine-integrity
  report, not a pruning candidate.
- **`--strip-broken-anchors`** (RSC-020/RSC-012, plus the HTM-025 scheme half) strips
  href attributes that cannot resolve while keeping the anchor text byte-for-byte: a
  `#fragment` the target document does not define (`broken_fragment_hrefs_stripped`;
  the anchor keeps its text, NCX navTargets fall back to the document target so
  chapter navigation survives, and the fragment is never re-pointed at a guessed
  sibling document), and non-resolvable URI schemes (`nonfile_scheme_hrefs_stripped`;
  fixed resolvable set: http, https, mailto). NCX counter: `ncx_fragments_stripped`.
  The id set for fragment checks is built from the documents as they will look when
  the pass runs (core transforms, `--reserialize`, `--fix-id-colons` applied), so an
  id rename can never make a valid reference look broken.
- **`--encode-url-spaces`** (the Death Masks shape: 67 RSC-020 "not a valid URL")
  percent-encodes raw spaces in src/href attribute values across the package — OPF
  manifest href, NCX content src, content documents (counter `url_spaces_encoded`).
  Scope is fixed to the space character; archive entry names are untouched.
- **HTM-025 ampersand half closed by test:** `escape_bare_amp` always covered
  attribute values (transforms run on raw text); the URL-attribute case is now pinned
  by an explicit test instead of an assumption.

Fixture validation (all /tmp copies, gate-accepted, zero regressions):

| Book | Before | After | Fixes |
|---|---|---|---|
| Swann's Way | 0f/31e/1w | 0f/2e/0w | dead_links_pruned:29, nonfile_scheme_hrefs_stripped:1 |
| Sodom and Gomorrah | 0f/53e/0w | 0f/42e/0w | ncx_fragments_stripped:9, broken_fragment_hrefs_stripped:2 |
| Death Masks | 0f/68e/34w | 0f/1e/34w | url_spaces_encoded:67 |

Every surviving finding is RSC-005 (the non-goal) or the Death Masks entry-name
warnings (see below). The full label-vs-reality findings postscript lives in
roadmap.md Phase 12; headline: the staged "PKG-010" book has no missing resources at
all — its 34 PKG-010s are "file name contains spaces" warnings about the zip entry
names, which no shipped flag touches. Renaming entries and rewriting every reference
is a possible future flag.

### FastSweep: parallel JVM sweep harness (scripts/)

- `scripts/FastSweep.java` now merges the audit (CSV `fatals,errors,warnings,path`,
  the format `bindery library --audit` reads) and extract (`path ||| CODE,...`)
  prototypes behind `--mode=audit` / `--mode=extract`, keeping the stdin +
  `parallelStream()` shape.
- **The prototype's extract mode never worked:** `CheckingReport` buffers every
  message and writes nothing to its writer until `generate()` — and `generate()`
  NPEs without a preceding `initialize()`. Every code list in the prototype's
  `raw_errors*.txt` runs came back empty. The merged harness follows the CLI's own
  lifecycle (`initialize` → validate → `generate`) and extracts codes from the JSON.
  The committed REPORT.md's per-book code attributions should be treated as
  unverified until regenerated with the fixed harness.
- `scripts/fast_sweep.py` (stdlib-only) is the wrapper: locates the epubcheck jar
  (`--jar` / `EPUBCHECK_JAR` / parsed from the launcher), compiles the harness once
  with `--release 25` (cached on mtime), scans a directory or a path list, and
  `--summary` aggregates extract output into the per-code REPORT-style table.
  Measured on the 14 staged fixtures: ~4.5 s across all cores vs ~42 s sequential.
- The audit CSV feeds `bindery library --audit` cleanly (smoke-tested for candidate
  selection both ways).

### Notes

- epubcheck 5.3.0 surfaces disagree on counts: the human listing prints raw message
  totals while the `--json` checker block prints deduplicated ones (Swann's Way: 31
  vs 2 errors). bindery's gate reads the JSON surface consistently for both
  measurements, so gate decisions are unaffected. FastSweep's audit mode carries the
  raw CheckingReport counts; that CSV is used for candidate selection only.
- Related, unchanged on purpose: validate.py's persistent daemon launches
  `java -cp ".:epubcheck.jar"` without epubcheck's `lib/` dependencies, so it always
  fails its first check and silently falls back to the subprocess JSON path on this
  machine. Fixing the classpath would flip gate measurements from deduplicated to
  raw counts — a gate-behavior change that gets its own decision.
- Tests 260 → 277: transform units (encoding, protection, idempotency, HTM-025),
  repair-level opt-in/counter/output tests for all three flags, the structural
  default-off case list, and the CLI wiring tuples.

## v0.27.0 (2026-09-02)

### RSC-005 verdict, part two: --downgrade-epub3-tags

- **The element downgrade.** The second half of the option-B verdict:
  `--downgrade-epub3-tags` rewrites EPUB3/HTML5 semantic elements to their
  EPUB2 equivalents — `figure` and `section` become `div`, `figcaption`
  becomes `p` (counter `epub3_tags_downgraded`). Existing classes are kept
  and the semantic name is appended (`<figure class="photo">` becomes
  `<div class="photo figure">`), so class-selector stylesheets keep working.
- **CSS protection, generalized.** `css_protected_tags`/`style_block_tags`
  take the tag set as a parameter now; a book whose stylesheet styles
  `figure { ... }` (element selector) has that name protected book-wide and
  the tags left untouched — preservation wins over compliance, and the book
  keeps its RSC-005 findings. The illegal-tags flow is behaviorally
  unchanged (same helpers, same defaults).
- The structural-repair set is nine; `--all` includes the flag; the
  epubcheck gate applies as with every fix.
- Tests 254 → 260: the three mappings, class preservation (both quote
  styles), the self-closing form, the protected-name path, and the
  end-to-end run with and without a styling stylesheet.

## v0.26.0 (2026-09-02)

### RSC-005 verdict, part one: --strip-epub3-attrs

- **The attribute scrub.** Brandon picked option B on the NEW-AUDIT brief:
  the low-risk attribute half ships first, the element downgrade separately
  with its CSS-protection work. `--strip-epub3-attrs` removes the three
  EPUB3-only attributes epubcheck rejects on an EPUB2 package —
  `page-progression-direction`, `epub:type`, `aria-label` (counter
  `epub3_attrs_stripped`), in content documents and the OPF alike.
- **Fixed set, documented.** The transform matches exactly those three names
  and nothing else: `type="text"` and the wider aria family survive, so a
  reader-legitimate attribute can never be swept up by accident. Extending
  the set requires a named epubcheck finding, per the roadmap note.
- The structural-repair set is eight now; `--all` includes the flag; the
  epubcheck gate applies as with every fix.
- Tests 250 → 254: the three attributes in both quote styles, the
  lookalike-survival guarantee, and the off-by-default / on / end-to-end run
  over an OPF and a content document.

## v0.25.0 (2026-09-02)

### Phase 10: OPF/NCX edge cases (--fix-page-map)

- **`--fix-page-map`** normalizes the two page-map defects epubcheck rejects
  on older HarperCollins / Anna's Archive conversions: the non-standard
  `page-map="page-map"` attribute on the OPF `<spine>` (counter
  `page_map_stripped`), and the classless NCX `<pageList>` that trips
  RSC-005 'missing required attribute "class"' (`class="pages"` injected,
  counter `pagelist_class_added`; a pageList that already carries a class is
  untouched).
- Gated as a structural repair: opt-in, never part of the well-formedness
  core, included by `--all`, and epubcheck-gated like every other fix. The
  structural-repair set is seven now.
- Tests 244 → 250: both quote styles for the spine attribute, a spine
  without the attribute, injected/self-closing/already-classed pageList
  forms, and the off-by-default / on / end-to-end zip render through
  `repair_epub`.

## v0.24.0 (2026-09-02)

### Phase 11: native format installation (the calibredb subprocess is gone)

- **`bindery library --install-to-calibre` writes through cquarry now.** The
  `calibredb_replace` shell-out (a `calibredb add_format` subprocess) is
  replaced by `install_format()`: the repaired EPUB is placed atomically at
  the catalogued path — same directory, same `data.name`, so Calibre's layout
  never changes — and the `data` row is re-registered through
  `cquarry.write.WritableCalibreDB` (`remove_format` + `add_format` in one
  `batch()` transaction, because `add_format` refuses case-insensitive
  duplicates). Two things improve beyond the crash fix: the stored
  `uncompressed_size` becomes the repaired file's true size (the CLI path
  updated it, but the row's truthfulness now holds for the fresh-format case
  too), and the book lands in `metadata_dirtied`, so Calibre regenerates the
  sidecar `.opf` and re-pushes metadata to wireless readers — the raw
  subprocess never queued anything.
- **Fresh-format case.** A book with no catalogued EPUB row gets the repaired
  file placed under the repaired file's stem and a row registered fresh (the
  resolver cannot see such books — its id map IS the format rows — so the
  legacy `(id)` guess plus `CALIBRE_DBPATH`, the old calibredb library
  contract, carries the id).
- **Failure posture.** A database failure (locked, missing book) degrades to
  the atomic in-place save with a warning instead of losing the repair or
  crashing a multi-hour sweep; when the file was already placed, the warning
  says the row may be stale.
- **Dependency.** `uv.lock` moves to cquarry 1.9.0 (`f22bbe7`) in the same
  release, closing the lock-refresh note recorded at the 1.9 sync.
- Tests 240 → 244: the routing battery was rewritten against the real write
  module (id-wins-over-directory, row follow-through + queueing, guess via
  `CALIBRE_DBPATH`, degrade paths for a wrong guess / missing library /
  database failure, the fresh-format placement).


## v0.23.1 (2026-09-02)

- **Fixed: `bindery library --install-to-calibre` crashed swapping repaired
  files back into the library.** The `calibredb_replace` call passed
  `--replace` to `calibredb add_format`, but that flag does not exist —
  replacement is add_format's default behavior (`--dont-replace` opts out) —
  so every install died with `calibredb: error: no such option: --replace`
  and a `CalledProcessError` (hit on a real repair pass, 2026-08-31). The
  subprocess call is now the plain four-argument form. The routing test that
  pinned the bad flag flips to reject it, and a dedicated regression test
  pins the exact command shape. spec.md and README no longer advertise the
  nonexistent flag. Phase 11 (roadmap) later retires the calibredb subprocess
  entirely in favor of `cquarry.write.WritableCalibreDB.add_format`.

## v0.23.0 (2026-08-30)

### Phase 8: batch-scoped sweeps + spine-integrity reporting

- **`library --id <ids>`**: Added comma-separated book-id scoping for the sweep, mirroring `audit --id`. Resolves EPUBs through cquarry's `get_format_path()` via `CalibreIdResolver`.
- **`audit --id` comma lists**: The `--id` flag now supports a comma-separated list of IDs.
- **Spine-integrity reporting**: Both audit and repair reports gain a field counting manifest/NCX references whose target files are absent from the archive, with a classification: `convention` (consecutive chapter span despite absent files, e.g. bloated ToCs) or `fragment` (broken span).

## v0.22.0 (2026-08-30)

### Phase 9: archive-integrity reporting in audit

- **`bindery audit` names the corruption.** The audit's single decompression
  pass now fully reads EVERY archive entry (CRC + real decompression, not
  just the central directory's word) before the text analysis runs, and a
  corrupt entry is reported as its own CORRUPT verdict — `corrupt:N (first:
  <entry>)` — in every mode, tagged like any other finding. A CRC-broken
  entry decompresses to nothing, and emptytext calling that EMPTY was the
  right alarm for the wrong disease: the re-source advice that follows from
  EMPTY ("content-less stub") mislabels a file whose problem is a damaged
  archive, not missing content. Emptytext now steps aside for corrupt books
  (classify returns CORRUPT; its buckets exclude them).
- **`library --sweep`'s `unreadable` bucket splits by disease**:
  `not_a_zip` / `truncated` / `encrypted` / `corrupt_entry`, so a CRC-damaged
  download is distinguishable from a DRM'd or truncated one without leaving
  the sweep (zipfile's message already names the broken entry; the summary
  prints per-reason counts).
- **The phase-1 skill's hand-rolled `zipfile` corruption sweep is retired** —
  §2 now names the built-in verdict. `test_bad_crc_entry_reads_empty` flipped
  to assert the corruption verdict instead of pinning the old empty-text
  reading.

## v0.21.0 (2026-08-30)

### Phase 7: the monolithic analyzer

- **`bindery audit monolithic`** joins the analyzer set (and `all`). One spine
  document at or above 300,000 characters flags — a book epubcheck and every
  other analyzer pass that still will not render on real readers (the
  motivating case: a ~30M-char dictionary EPUB, invisible to emptytext because
  it measures whole-book volume and to epubcheck because it never sees renderer
  memory limits). `--max-doc-chars N` moves the floor; the report carries
  `max_doc_chars` plus the offending document's href. Under-threshold books
  stay silent, like THIN. Reuses the shared visible-texts cache — no second
  decompression pass.
- **Wiring**: `--id`, `--tag`, directory and library modes all compose
  unchanged; flagged books tag like every other analyzer's. Phase 7's
  version-pin half shipped in v0.19.2.
- **Docs**: spec's audit section, README, and the phase-1 skill's
  "Chars per content document" step (no tool; run inline → `bindery audit
  monolithic`).

## v0.20.0 (2026-08-30)

### cquarry 1.8 adoption (Phase 9 sync)

- **`CalibreIdResolver._load` over `format_path_index()`.** The path→id map is
  now cquarry's canonical index (one `data ⋈ books` query built exactly like
  `get_format_path()`) instead of a per-book `get_format_path()` loop — same
  construction, N queries collapsed to one. Keys are re-normalized the
  resolver's historical way (`Path.resolve().lower()`) so symlinked library
  directories and case-insensitive matching behave exactly as before. The
  `(123)` directory-name regex remains the documented no-catalog fallback.
  The `audit.py` raw-join swap was waived at the Phase 9 design session (its
  three targeted joins are cheaper than whole-library hydration and bindery-cli
  wants per-book maps, not row dicts); do not "improve" it into a regression.
- **Dependency**: requires cquarry ≥ 1.8 (`format_path_index`). The `uv.lock`
  still pins the pre-1.8 `@main` commit until cquarry's 1.8.0 commits are
  pushed; after that, one `uv lock --upgrade-package cquarry` lands the lock
  on current main. CI installs `@main` fresh and self-corrects the same way.

## v0.19.2 (2026-08-30)

- **Fixed: `bindery audit --id` was unreachable from the CLI.** v0.19.0 documented
  `--id` and shipped `run_single`, but only the module's own argparse main
  (`python -m bindery.audit`) registered the flag; the `bindery` console script's
  audit subparser never did, so the documented invocation died with
  "unrecognized arguments". The subparser now carries `--id BOOK_ID` and
  `run_audit_cmd` routes it to `run_single` (rejecting a directory argument with
  the module main's error text). Regression tests mirror the v0.18.1 `--tag`
  wiring battery, which this bug duplicated: the earlier one shipped the write
  path unwired, this one the read path.
- **Removed a dead branch in audit's module main.** `main()` tested
  `args.dry_run`, which no parser defines, so the "[DRY RUN]" header variant
  could never fire.
- **Version pin.** New `tests/test_version.py` fails the suite when
  `pyproject.toml` and `src/bindery/__init__.py` disagree (the v0.19.1 drift
  class); Phase 7's version-sync box.
- **Docs.** pyproject's dependency comment and CLAUDE.md's hard constraint said
  both git deps were hash-pinned; only `vir-tui` is (cquarry deliberately tracks
  `@main` since v0.19.0), and both texts now say so. The README's empty
  `## Usage` heading now introduces the three verbs.

## v0.19.1 (2026-08-28)

- **Dependency bump (deliberate pin move).** The `vir-tui` pin moved from `d13ad0e` to `e53f17e`
  (vir-tui 2.2.0), per the repo policy of pinning exact commits and bumping deliberately. 2.2.0 is
  additive — `progress_box()`, `interactive_session()`, `prompt_float`/`prompt_path`/`confirm`,
  `out_note`, `text_mode()`, and results-pager search — and every API bindery-cli uses (`ui.tqdm`,
  `ui.info`, `ui.print_header`) is unchanged, so no behavior change is expected; `uv.lock`
  regenerated to match the new pin.
- **Version sync fix.** `src/bindery/__init__.py` still said `0.18.0` while `pyproject.toml` said
  `0.19.0`; both now carry the release version (0.19.1) per the "pyproject must match VERSION
  below" rule.

## v0.19.0 (2026-08-28)

### Phase 4 complete: full cquarry integration

- **Accurate Calibre id resolution (no more guessing).** `--install-to-calibre` previously
  extracted the book id from the `(123)` directory-name fragment — a heuristic that replaces
  the wrong book whenever a directory was hand-renamed or its number no longer matches the
  catalog. New `library.CalibreIdResolver` builds a lazy, one-shot EPUB-path → id map through
  cquarry's own layout logic (`CalibreDB.get_format_path()`), so the id comes from
  `metadata.db` and renamed directories cannot misroute a replacement. The `(id)` regex
  survives only as the no-catalog fallback; with neither source the repaired file is saved
  atomically in place (previous behaviour).
- **Single-entity audits: `bindery audit all --id 1234`.** New `--id` mode fetches exactly one
  row through cquarry's `CalibreDB.get_book()` (no library-wide cache), resolves the EPUB via
  `get_format_path()`, and reports the same verdicts as directory mode. Composes with
  `--tag`: the book is tagged only if the audit flags it. Mutually exclusive with the
  directory argument.
- **Dependency unpinned.** `cquarry` moved from a frozen pre-1.1 commit to `@main`, matching
  Hermitage and CalibreQuarry — CI now always exercises current cquarry (1.6.x) instead of a
  year-old snapshot that lacked `get_book`/`add_tag`.
- **Roadmap:** Phase 4 (Format Path Resolution, Safe Tag Application, Single-Entity Fetching)
  and the Phase 6 "cquarry Integration" checkbox are closed.
- **Tests:** 204 → 216 (12 new) — the resolver (catalogued hit, DB-truth-over-directory-name,
  unknown file, missing catalog), the regex fallback, and the replace routing (resolver id
  wins, regex fallback, atomic in-place fallback with `subprocess` mocked); `run_single`
  (clean pass, unknown id, book without an EPUB) against a real minimal `metadata.db` +
  synthetic EPUB.

## v0.18.1 (2026-08-26)

**cquarry 1.2 adoption: audit tagging now actually reaches the write path, and tagged books regenerate their OPFs.**

- **Fixed: `audit --tag` was unreachable from the CLI.** v0.18.0 documented `--tag TAG` and shipped
  `_apply_audit_tag()`, but the `audit` subparser never registered the flag and `run_audit_cmd`
  never passed it — the write path existed only for Python callers. The flag now parses, defaults
  off (read-only audits stay read-only), and reaches `run_audit_library(tag=...)`; regression tests
  cover all three properties.
- **Tagged books are queued for OPF regeneration.** The pinned cquarry bump (1.1 → 1.2) means every
  `WritableCalibreDB.add_tag()` now records the book id in Calibre's `metadata_dirtied` queue —
  the table upstream consumes to decide which sidecar `.opf`s to regenerate (and re-push to wireless
  readers) at next startup. Previously a bindery-cli-applied tag would appear in the GUI but never reach
  OPF/wireless sync. Verified end-to-end against a synthetic library: flagged book tagged,
  `metadata_dirtied` gains exactly that id, clean books untouched.
- **Requires `cquarry` @ e19c24c** (v1.2.0); pin bumped accordingly.

## v0.18.0 (2026-08-25)

**cquarry 1.1 adoption: canonical format-path resolution and an opt-in tagging pass.**

- **Canonical EPUB resolution:** library-mode audits (`bindery audit ...` with no directory
  argument) now resolve each book's EPUB through `cquarry.db.CalibreDB.get_format_path()` instead of
  hand-building `<root>/<books.path>/<name>.epub`. The storage-layout logic lives in exactly one
  place across the ecosystem, and a missing file surfaces as a normal scan error naming the expected
  path.
- **`--tag TAG` (opt-in):** after a library-mode audit, apply `TAG` to every flagged book via
  cquarry's separate `WritableCalibreDB` write module (trigger-safe: registers Calibre's
  `title_sort`/`uuid4` SQL functions, bumps `last_modified`, cleans link tables before tags). The
  audit itself remains strictly read-only; nothing is written unless `--tag` is passed, and THIN
  emptytext advisories stay untagged. Books already carrying the tag are skipped (idempotent).
  Calibre must be closed so the write does not fight its lock.
- **Requires `cquarry>=1.1`.**
- **Tests:** suite still green (201 tests) plus an end-to-end smoke run against a synthetic library:
  foreign-language body text flagged, tagged `[Flagged]`, `last_modified` bumped, second run reports
  the book already tagged.

## v0.17.0 (2026-08-25)

**The default repair pass is well-formedness only again.** v0.14.0 had promoted six structural
repairs into the always-on `HTML_TRANSFORMS`, so a plain `bindery repair` could delete
attributes, unwrap elements, and fabricate content on a book whose only defect was a stray
ampersand — exactly what spec.md forbids. Each now requires its own flag (on both `repair` and
`library`); `--all` still enables everything: `--fix-empty-body`, `--fix-missing-title`,
`--fix-id-colons`, `--unwrap-block-in-inline`, `--strip-invalid-value`,
`--unwrap-illegal-tags`.

**The CSS precondition is real.** `--unwrap-illegal-tags` no longer trusts callers to scan
stylesheets first. Every `.css` entry in the book plus each document's inline `<style>` blocks
are scanned for illegal-tag names used as *element selectors* (`w { }`, `p st, x > w { }`,
`pagebreak.new:after {}`; class/id selectors like `.st` and `#w` do not protect), and those
names are protected for the whole book — styled formatting can never be silently destroyed.
Nested at-rules work (`@media print { o > sentence {} }`). This ports
`scripts/find_css_illegal_tags.py` into the library as `transforms.css_protected_tags`.

**Housekeeping:** git dependencies pinned to exact commits (vir-tui `d13ad0ed` = 2.0.0,
cquarry `4b771aa` = 1.0.2) instead of floating branches, so builds are reproducible;
`__init__.py VERSION` resynced with pyproject.toml (drifted three releases behind at 0.15.0 vs
0.16.3); first tags cut (`v0.16.3` backfilled on its release commit, `v0.17.0` now);
spec.md / CLAUDE.md / README.md brought back in line with the code (audit subcommand, the pins,
the restored opt-in contract); roadmap Phase 6 boxes closed; `run_epubcheck`'s docstring moved
above the daemon call where it is an actual docstring. Suite: 183 -> 201 tests.

## v0.16.3 (2026-08-24)
- **Fix**: Resolved `test_audit.py` import path failure.
- **Fix**: Fixed `unwrap_block_in_inline` data loss regex logic by capturing full text blocks.
- **Fix**: Added `--replace` flag to `calibredb_replace` to prevent DB crash when file exists.
- **Fix**: Corrected `analyze_brokentags` loop to properly analyze spines and docs instead of nonexistent iter method.
- **Fix**: Removed hardcoded JVM release target in `EpubcheckDaemon`.
- **Fix**: Added regex word boundaries in `fix_id_colons` to prevent URL corruption.
- **Fix**: Corrected `strip_invalid_value` regex to safely strip whitespace.
- **Fix**: Fixed empty tag replacement regex in `fix_missing_title`.

## v0.16.2 (2026-08-24)
- Replaced local `ui.py` module with standardized `vir-tui` package.

## v0.16.1 (2026-08-24)

- **Build:** Cleaned up orphaned scratch files to resolve strict ruff linting failures.
## v0.16.0 (2026-08-23)

---

### Core Upgrades

**Centralized Calibre DB Access:** bindery-cli has transitioned to the unified `cquarry` library for all read-only `metadata.db` accesses. The internal `bindery.audit` DB connection logic has been completely replaced with `cquarry.db.CalibreDB`. This inherits robust Calibre lock handling, database snapshotting, and ensures query logic stays perfectly synchronized with `CalibreQuarry` and `Hermitage`.


## v0.15.0 (2026-08-23)

### Features
- **Integrated EPUB Auditing (`bindery audit`):** Successfully absorbed the external `audit_epub` codebase directly into bindery-cli as a native subcommand. This transforms bindery-cli from a pure repair tool into a complete EPUB lifecycle toolkit (Audit -> Repair -> Validate). 
  - **`content`:** Identifies non-English text by sniffing the text blocks, reporting the predominant script block (e.g., Cyrillic, CJK) to catch untranslated or mis-encoded EPUBs.
  - **`pagenumbers`:** Detects books polluted with hardcoded print page numbers (using sliding window regex to find high-density sequential digits interrupting prose), seamlessly bridging into `bindery repair --strip-pagination` for the fix.
  - **`emptytext`:** Audits EPUBs to find effectively empty books or spine stubs (below configurable `--min-chars` and `--thin-chars` thresholds).
  - **`ocr`:** Scans for systemic OCR damage by detecting disproportionately high densities of hyphenation, disjointed characters, or garbage sequences.
  - **Library Integration:** Directly operates on a Calibre library tree or loose directories, producing actionable console reports designed to be piped into `bindery library --audit`.

## v0.14.0 (2026-08-22)

### Features
- **Supplementary Phase Structural Repairs:** Integrated six highly targeted regex-based transforms to resolve the most common markup-level EPUB errors across the library, all safely guarded by the EPUBCheck gate:
  - **Duplicate NCX `playOrder`:** Safely rewrites duplicated playOrder attributes sequentially.
  - **XML `id` Colon Violations:** Translates illegal colons in `id="X:Y"` and their matching `#X:Y` fragment references to valid underscores.
  - **Empty `<body>`:** Appends a non-breaking space `&nbsp;` to strictly empty body tags to satisfy parser requirements.
  - **Missing `<title>`:** Injects a `<title>Unknown</title>` fallback in the `<head>` if missing, handling both empty `<title/>` self-closing tags and entirely absent tags.
  - **Block-in-Inline Nesting:** Safely unwraps `<span>` tags that illegally contain a block-level element (e.g. `<div>` or `<p>`), leaving the block element intact.
  - **Invalid `value` Attributes:** Systematically strips invalid `value="..."` attributes from elements like `<div>`, `<span>`, `<p>`, etc.
- **Illegal Tags Unwrapper:** Added a sweeping transform that targets completely invalid or deprecated HTML tags that break EPUB3 validation (like `<st>`, `<font>`, `<sentence>`, `<o>`, `<w>`, and `<pagebreak>`). Unwraps the tags without deleting their inner text. Automatically excludes tags when referenced by an EPUB CSS stylesheet to guarantee 100% format preservation.


## v0.13.0 (2026-08-22)

### Structural Changes
- **Epubcheck Daemon:** Radically accelerated the `bindery library` validation gate by implementing a transparent, persistent Java daemon. bindery-cli now automatically compiles `FastDaemon.java` in the background and pipes EPUB paths to it, eliminating the JVM startup penalty.
- Validation time dropped from ~5 seconds per book down to under ~0.05 seconds per book, cutting library sweeps from 6 hours to 10 minutes.

## v0.12.3 (2026-08-22)

### Improvements
- **UI Upgrade:** Integrated `tqdm` progress bars directly into the core `bindery library` command, providing a real-time visual progress bar and ETA during the long-running sweep and candidate-processing phases.
- Standardized documentation to reflect that `tqdm` is a core required dependency, formally moving away from the "strictly stdlib-only" constraint.

## v0.12.2 (2026-08-22)

### Improvements
- **CLI Help Upgrade:** Explicitly surfaced the `--install-to-calibre` option on the root `bindery --help` menu by creating a dedicated `library-specific integration` argparse group.
- **Documentation:** Added a prominent code example for `--install-to-calibre` to the Usage section of the `README.md`.

## v0.12.1 (2026-08-22)

### Improvements
- **CLI Help Formatting:** Restructured the root `bindery --help` menu to natively render the shared fix flags as a properly aligned `argparse` table, matching the clean visual style of the subcommands and other portfolio tools.

## v0.12.0 (2026-08-22)

### Features
- **Oceanstrip Merged:** Fully incorporated the `oceanstrip` standalone tool directly into bindery-cli's primary pipeline.
- Added `--strip-watermarks` flag to systematically detect and remove producer/distributor watermarks (e.g. OceanofPDF stamps and zero-byte marker files, ABC Amber LIT Converter injections) from EPUBs.
- This lossy transform is correctly governed by the `validate.no_worse` EPUBCheck oracle, ensuring clean structural extraction without regressing file validity.
- The `--strip-watermarks` argument is automatically engaged when running bindery-cli with `--all`.

## v0.11.0 (2026-08-21)

### Features
- **`--strip-broken-tags`**: A new lossy transform to find and safely remove leaked HTML closing tags missing their open brackets (e.g., `</p>`) that render as raw text in older uncorrected EPUBs. Guarded by the `validate.no_worse` gate.
- **`--install-to-calibre`**: A safer alternative to atomic replacement for Calibre users. Uses `calibredb add_format --replace` to swap the corrected EPUB natively into the database, preserving all metadata, custom IDs, and read progress. Falls back to atomic replacement if the Calibre ID cannot be parsed from the filepath.
- **`--all`**: Added a meta-flag to automatically enable all opt-in non-fatal fixes and lossy strips (pagination, watermarks, tags, attributes, entities, image alt tags, etc.) simultaneously for a comprehensive repair.

## v0.10.3 (2026-08-21)

### Improvements
- **UI Upgrade:** CLI scripts now feature rich terminal output with ANSI formatting, `tqdm` progress bars, and clear summary blocks. The project now relies on `tqdm` for output formatting.

## v0.10.2 (2026-08-09)

**Repairing the same book twice now produces identical bytes.** It did not before,
and had not for as long as the archive rewrite has existed. The mimetype entry was
written as `zout.writestr("mimetype", ...)` with a bare string arcname, and a string
arcname makes `zipfile` mint a fresh entry stamped with the current clock. Every other
entry in the archive is written from its source `ZipInfo` and keeps its own timestamp,
so this was the single entry that moved: two repairs seconds apart differed in exactly
those two bytes, with every entry's content identical.

Nothing malfunctioned because of it. No reader and no epubcheck run cares about that
field. What it cost was the ability to checksum or diff two repairs to confirm they
agree, which is exactly the check the v0.10.1 sweep leaned on, and it quietly made
"deterministic repair" false at the byte level. spec.md now says determinism is meant
at the byte level, so the claim is testable rather than aspirational.

The entry now carries the source entry's timestamp, or 1980-01-01 (the earliest a zip
can represent) when the entry is being added and there is nothing to inherit. It is
still built as a fresh `ZipInfo` rather than reusing the source one, because OCF
requires the mimetype entry to carry no extra field and reusing a broken book's entry
wholesale would propagate that violation; `external_attr` is set to what `writestr`
used to apply, so the timestamp is the only change to the output.

Measured, not assumed: three separate processes spaced over five seconds now produce
one identical hash where they produced three. Over 99 real books, content, per-entry
metadata, and fix reports are unchanged from v0.10.1, while timestamp preservation
goes from 0/99 to 99/99. Three tests cover it, one of which documents that the naive
"repair twice and compare" check passed by luck before the fix whenever both runs
landed in the same clock second. Suite 122 to 125 tests.

## v0.10.1 (2026-08-09)

A maintenance sweep, plus the roadmap decision recorded below.

**Three bugs.** Each fix was measured against the real library rather than argued
from a fixture: the old and new code were run side by side over all 4,926 books
(268,190 documents, content plus NCX). One of the three was actively firing; the
other two are traps that were waiting for the right input.

- **`--strip-bad-attrs` could destroy a tag's self-closing slash.** The
  unquoted-attribute-value pattern `[^\s>]+` swallowed the `/` in `<img 31=x/>`,
  so dropping the offending attribute left `<img>`: the one fix whose whole promise
  is "only the offending attribute is dropped" turned a well-formed self-closed tag
  into an unclosed one, introducing the very fatal it exists to remove. The gate
  would then reject the book, costing it every other repair it had earned. The
  pattern now stops before a `/` that ends the tag, while a `/` inside a value (a
  URL) is still consumed. No book in the library carries the pattern today, so this
  one was latent.
- **`strip_prolog_junk` counted a phantom fix for legal whitespace.** Whitespace in
  the prolog is legal XML unless an XML declaration follows it, but any leading
  whitespace was stripped and counted. That marked the document changed, which
  forces `repair_epub`'s `decode("utf-8", "replace")` round-trip on a file that had
  nothing wrong with it, and turned books that should report `nochange` into books
  that spend two multi-second epubcheck runs to conclude `equal`. Whitespace before
  a declaration (where it really is fatal), a BOM, and any non-whitespace junk are
  still stripped. This is the one that was live: across the library the transform
  fired 119 times before and 106 after, so 13 phantom fixes in 7 books are gone, and
  every genuine case (a BOM ahead of an XML declaration, the real form in this
  library) still fires. Running the whole pipeline over those 7 books before and
  after confirms the change is surgical: every other fix count is untouched
  (`fix_ncx_ids` 10 stays 10, `fix_named_entities` 30 stays 30, `stripped_pagination`
  1 stays 1), only the phantom rewrites disappear.
- **Invalid-id renaming was not deterministic.** `--fix-ids` iterated the id *set*,
  so when two invalid ids wanted the same replacement (`1:2` and `1_2` both yield
  `id_1_2`) which one received the extra `_` prefix depended on the hash seed: the
  same book repaired to different bytes from run to run, against a project that
  sells itself on deterministic repair. Both the OPF and NCX paths now plan renames
  through one sorted helper, `_plan_renames`.

**The lint result no longer depends on which ruff is installed.** There was no
`[tool.ruff]` section, so the rule set came from ruff's defaults: CI's pinned
0.15.20 passed clean while 0.16.2 reported eight findings on the same tree. The
selection is now pinned in `pyproject.toml` (ruff's default set plus import
sorting, pyupgrade, and bugbear), with a note on the two families deliberately left
out because they fight intentional code. CI moves to `actions/checkout@v5`, pins
ruff 0.16.2, and lints `.` rather than three named directories so a new top-level
script cannot escape.

Smaller: `repair_epub` opens the source archive once instead of twice; the dead
`skip_empty` parameter is gone from `pagination._nearest`; `library --limit 20` on
a tree with 3 candidates counts `[1/3]` instead of `[1/20]`; and `pyproject.toml`
catches up to the `VERSION` bump in `__init__.py`. Suite 114 to 122 tests.

**The Calibre hook question is settled, and it is `FileTypePlugin` with
`on_import = True`.** Researched against the Calibre source rather than guessed:
`run(path_to_ebook)` is handed the file being imported and returns the path to a
modified copy, and Calibre imports that instead. So a repaired EPUB is what enters
the library, the user's original on disk is never touched, and nothing writes to
`metadata.db`.

**That kills a roadmap item.** The "optional metadata.db nudge so Calibre notices
the new file size" existed only because in-place replacement changes a file behind
Calibre's back. Under `on_import` the repair happens before Calibre reads the
file, so the size it records is already right. The nudge was solving a problem
that the correct hook does not create.

Two constraints recorded with the decision, because they shape what the plugin can
be: it runs inside Calibre's bundled Python, so it must vendor its own code and
cannot assume bindery-cli is installed (the minimal-dependency rule is what makes this
practical, and the optional `html5lib` path cannot come along); and epubcheck
cannot gate an import, being an external Java process of seconds per book, so the
plugin does the deterministic transforms and leaves gated work to the CLI where a
human is watching.


## v0.10.0 (2026-08-08)

Locale hardening for the epubcheck wrapper (roadmap 5.2, the last open Phase 5
item). The wrapper parsed counts from epubcheck's human-readable summary line,
which the JVM localizes: on a non-English locale every book parsed as None and
was reported as `error`. Counts now come from epubcheck's locale-independent
`--json -` output first (the `checker` totals, verified against epubcheck
5.3.0), with the English summary-line regex kept as the fallback for
epubchecks too old for `--json`, and the JVM pinned to English via
`JAVA_TOOL_OPTIONS` (appended, so existing JVM flags survive) so that fallback
stays meaningful. New `tests/test_validate.py` (9 tests) mocks
`subprocess.run` itself to pin the JSON path, both fallbacks, the env pin, and
the failure modes; suite grows 105 to 114.

## v0.9.0 (2026-07-09)

Two new fixes, born from a Dan Brown import batch whose books opened fine but
carried 89 and 225 epubcheck errors.

- **`--fix-ids` now covers the NCX.** Old conversions stamp navPoint ids from
  UUIDs (digit-led) or colon-bearing strings; epubcheck rejects every one as
  RSC-005. Invalid NCX ids are renamed with the same `id_` scheme as manifest
  ids. NCX ids are internal to the NCX (nothing in the OPF or content documents
  references them), so the rename needs no cross-file bookkeeping. Counted as
  `fix_ncx_ids` in reports.
- **New: `--add-img-alt` (opt-in).** Adds `alt=""` to `<img>` elements missing
  the required attribute. Rendering is unchanged (an empty alt draws nothing),
  but this is the one transform that adds markup the author never wrote, and
  `alt=""` asserts "decorative" to a screen reader where a missing alt did not;
  hence opt-in, never a core transform. Quote-aware, idempotent, CDATA and
  comments never rewritten; counted as `img_alt_added`.

Real-world validation: the two motivating books went 89 errors to 0 and 225 to
190 (the remainder are dead NCX fragment identifiers, a fix candidate we
deliberately passed on), both accepted by the normal gate.


## v0.8.0 (2026-07-02)

**New: `--escape-unknown-entities` (opt-in).** The last fix candidate from the
v0.5.0 audit. An entity name that is neither XML-predefined nor in the HTML5 table
stays a fatal "entity not declared" (the core `fix_named_entities` deliberately
leaves it); with this flag such references are escaped (`&foo;` -> `&amp;foo;`),
which renders exactly as browsers already render an unknown entity: the literal
text.

- Conditionally semantics-preserving, hence opt-in: rendering is identical except
  against a document whose DOCTYPE internal subset *declares* the entity, so any
  document carrying an internal subset (`<!DOCTYPE ... [`) is skipped wholesale.
- CDATA sections and comments are never rewritten (the standing transform
  invariant), the normal epubcheck gate applies, and the fix is idempotent (the
  `&amp;` it emits is predefined and stays put on a re-run).
- Available on both `repair` and `library`; counted as `escape_unknown_entities`
  in reports.

## v0.7.0 (2026-07-02)

Phase 2 closes out: the audit workflow is now self-contained, and the mimetype fix
joins the core repair set.

- **`--sweep`: re-audit integration.** `library --only fatals --sweep` runs a live
  epubcheck sweep for candidate selection, replacing the separate CSV step (and with
  it the whole audit-path-mismatch bug class). Each sweep result is reused as that
  book's before-measurement, so no book is epubchecked twice. Mutually exclusive with
  `--audit` and `--no-validate`; `--limit` keeps the sweep lazy.
- **`--json FILE`: machine-readable run report.** Per-book path, status, before/after
  counts, fix summary, and applied flag, plus the summary totals, for scripting and
  cross-run comparison.
- **`--manual-list FILE`: the manual follow-up export.** One path per line for every
  book the run did not (or could not) auto-repair: nochange, equal, partial, reject,
  error, unreadable.
- **A missing `mimetype` entry is added, and wrong or whitespace-padded content is
  normalized** to the OCF constant `application/epub+zip`. The content is
  spec-constant, so this is deterministic and semantics-preserving; it is counted
  (`mimetype_added` / `mimetype_normalized`) and gate-checked like any other fix.
- **spec.md documents void end-tag swallowing** (the 5.6 gap): `self_close_void` also
  removes orphaned end tags for void elements (`</br>`, `</col>`), which are always
  invalid and cannot change what renders. Behavior unchanged since v0.4.2; the spec
  now says so.

## v0.6.0 (2026-07-02)

The Phase 5 audit sweep: three confirmed safety bugs fixed, packaging honesty, and a
round of CLI hardening and UX. Every fix ships with a unittest regression test.

**Safety and correctness:**

- **`--strip-pagination` can no longer auto-apply a still-fatal book.** The `no_worse`
  acceptance bar for the lossy strip used to overwrite the gate's verdict outright, so
  a book going 3 fatals -> 1 fatal was classified `accept` and `library --apply`
  atomically replaced a book that still does not open. `no_worse` now relaxes only the
  improvement demand: a result with remaining fatals is demoted to `partial` and never
  applied. This closes a hole in the hard rule that still-fatal books are manual work.
- **One corrupt `.epub` no longer aborts an entire `library` run.** A non-zip,
  truncated, or encrypted book raised out of the sweep and killed a multi-hour run with
  a traceback. Each book is now guarded individually; unreadable books are reported,
  counted in a new `unreadable:` summary line, and skipped. `repair` prints a clean
  error for the same case instead of a traceback.
- **The pagination strip no longer deletes `<p id=...>` navigation targets.** An id on
  the removed paragraph itself (the common `<p id="page7">7</p>` page-anchor shape)
  vanished with the block, breaking NCX page-lists and internal links; only inner
  `<a id=...>` anchors were rescued. Both removal paths now preserve it: delete-only
  keeps an emptied `<p id=...></p>` shell, and a merge hoists the id as an empty
  anchor. Single-quoted ids are recognized too.

**Packaging:**

- **`html5lib` is now the optional extra the docs always promised.** It moved from
  `dependencies` to `[project.optional-dependencies]`, so a plain install is genuinely
  minimal; `bindery[reserialize]` pulls it in for `--reserialize`.

**CLI hardening:**

- **`repair` labels partial output honestly.** A book whose fatals were reduced but not
  cleared was written with a `repaired:` line that read as fixed; it now prints
  `PARTIAL (still has fatals; needs manual work):`.
- **`repair` refuses to overwrite an existing output file** unless `--force` is given.
- **Single-quoted attributes are visible to the OPF/NCX regexes.** The NCX-001 sync,
  OPF location, and unique-identifier lookup all required double quotes, so a
  single-quoting toolchain made them silently no-op. All accept either quote now.
- **`Book.EPUB` is found.** The library scan matches the `.epub` suffix
  case-insensitively (Calibre emits lowercase, but a hand-added file should not be
  invisible).

**UX:**

- **Progress output for long runs.** A `[123/4051] Author/Title.epub` line per book
  goes to stderr, so a mostly-clean library no longer shows hours of silence; stdout
  stays a clean report. `--quiet` suppresses it.
- **A warning fires when the audit CSV matches zero scanned books** (the silent
  path-mismatch trap that read as "library is clean"). Paths are resolved on both
  sides first, so relative-vs-absolute mismatches no longer occur at all.
- **Backup flags warn when inert.** `--backup`/`--backup-inplace` without `--apply`
  print a note; `--apply --strip-pagination` without any backup flag prints a loud
  recommendation (the one lossy mode deserves a backup).
- **`library` exits 2 when any book was rejected, unreadable, or failed epubcheck**,
  so scripts and cron can detect trouble; 0 is a clean sweep, 1 a usage error.
- **`--limit` limits the scan, not just the work.** Candidates are consumed lazily, so
  `--only ncx --limit 20` stops opening archives after the 20th candidate instead of
  probing every book in the tree.

## v0.5.0 (2026-06-14)

**New: `--strip-pagination` (opt-in, lossy).** Removes print page numbers and running headers that a PDF/OCR conversion baked into the body text as literal paragraphs, which reflow into the middle of sentences ("where the hay cart 16 was taking him"). This is the first mode that removes visible content, so it is a deliberate, fenced-off exception to bindery-cli's semantics-preserving rule: off by default, and accepted by a new `no_worse` bar (no net-new fatals or errors) instead of the improvement-demanding `gate`, because a baked page number is valid markup that epubcheck cannot see.

- Removes only injected furniture, never the author's prose. Where a number split a sentence it rejoins the two paragraphs (closing up a word split like `compli-`/`mentary`); page-list `id` anchors are hoisted into the merged paragraph so navigation still resolves.
- A book is treated as paginated only when it has both a dense run of standalone arabic numbers (>= 20) and several confident mid-sentence interrupts (>= 3), so a merely chapter-numbered book is never touched. Roman chapter/front-matter numerals and year-range values are preserved.
- Three independent safety nets guard every edit, any failure leaving the document unchanged: character conservation (no prose character lost or fabricated), `<p>`/`<a>` tag balance, and the epubcheck no-regression check.
- Validated on /tmp copies of the real library: Fingersmith 372 numbers removed (zero left), Animal Farm 54 removed with all ten roman chapter numbers intact, zero prose characters changed in either, epubcheck no worse.

## v0.4.2 (2026-06-11)

- **EPUB 3 namespace prefixes are preserved.** `--strip-bad-attrs` no longer drops perfectly valid EPUB 3 prefixed attributes. It now correctly parses `epub:prefix` and `prefix` declarations (e.g. `epub:prefix="math: ..."`) instead of strictly requiring an `xmlns:` declaration to bind a prefix.
- **Nested orphaned void end tags are swallowed globally.** `self_close_void` now completely strips *all* explicit end tags for void elements globally (like `</br>` and `</img>`) after self-closing the start tag, preventing fatal XML parse errors when tools generate deeply nested orphaned void end tags (e.g., `<br><br></br></br>`).

## v0.4.1 (2026-06-11)

Bugfix and cleanup sweep. No new fixes or flags; several of these close real holes in
the safety contract.

- **CDATA sections and comments are never rewritten.** The transforms used to escape
  `&`, convert entities, and self-close `<br>` inside `<![CDATA[...]]>` and
  `<!-- -->`, where that content is literal and already legal XML; escaping a `&`
  in CDATA-wrapped CSS/JS changes what renders. All body-text transforms (including
  `--strip-bad-attrs`) now skip these spans. This is now a spec invariant.
- **Hyphenated custom elements are no longer mangled.** `-`, `:`, and `.` are valid
  XML name characters but not word characters, so the v0.2.0 `` boundary still let
  `<col` match inside `<col-group>` and self-close it. The matcher now requires
  whitespace, `/`, or `>` after the element name.
- **The OPF is located via `META-INF/container.xml`** instead of "first `.opf` in
  archive order", so a stray duplicate OPF can no longer win and sync the wrong uid
  into the NCX. Falls back to the old behavior when container.xml is absent.
- **`--fix-ids` updates all references, not just the spine.** `fallback=`,
  `media-overlay=`, and the EPUB 2 `<meta name="cover" content="...">` also point at
  manifest ids; leaving them stale orphaned fallback chains and broke Calibre's cover
  detection when the cover item's id was renamed.
- **Duplicate entry names survive the rewrite.** `ZipFile.read(name)` returns the
  first entry's bytes for every same-named duplicate (seen in broken EPUBs); entries
  are now read individually.
- **Multi-codepoint entities are converted** (`&NotEqualTilde;` and friends become
  one numeric reference per codepoint) instead of being skipped.
- **`atomic_replace` cleans up after itself and syncs the directory.** A failure
  mid-replace no longer leaves a `.bindery.tmp` in the library, and the rename is
  fsynced so a crash right after a replace cannot lose it.
- `--limit 0` now means "process nothing" instead of being ignored; Ctrl-C during a
  long run exits cleanly (130) instead of dumping a traceback.

- **`repair` now writes the exact bytes the gate accepted.** It used to produce the
  final output with a second repair pass that dropped `--fix-ids`, `--reserialize`,
  and `--strip-bad-attrs`, so the written file could be missing the very repairs
  epubcheck had just validated. The gated temp file is now copied to the output.
- **An epubcheck failure no longer bypasses the gate.** When epubcheck crashed, timed
  out, or produced unparsable output mid-run, the book was classified `unvalidated`
  and `library --apply` replaced it as if it had passed. Such books are now a distinct
  `error` outcome: reported, counted, and never applied or written. Only an explicit
  `--no-validate` skips the gate.
- **Unchanged archive entries are copied byte-for-byte.** Eligible entries were
  decoded with `utf-8/replace` and re-encoded even when no transform fired, which
  would silently swap non-UTF-8 bytes for U+FFFD in otherwise untouched files.
- **`library --only fatals` without `--audit` is an error.** It used to silently
  treat every book in the library as a candidate; the README always said `fatals`
  needs the audit CSV, and now the CLI enforces it.
- Audit CSVs without a header row no longer lose their first book; blank rows are
  skipped instead of crashing the load.
- NCX `dtb:uid` replacement inserts the uid literally (a uid containing `\1` was
  previously parsed as a regex replacement template), and per-file change accounting
  no longer leaks across multiple `.ncx` entries in one archive.
- Cleanup: shared CLI flags are defined once for both subcommands, the transform
  pipeline is properly typed, and the spec/README document the new `error` outcome
  and the byte-preservation guarantee.

## v0.4.0 (2026-06-09)

- **New `--strip-bad-attrs`.** Drops attributes that are invalid XML and so make a
  document unparseable: a name starting with a digit (e.g. a mangled `31=""`) or a
  namespaced name whose prefix is never declared (e.g. Office VML `v:shapes` with no
  `xmlns:v`). It is surgical (only the offending attribute is removed) and a no-op on
  well-formed files, since those cannot contain such attributes. Off by default.
- This cleared the last 2 markup-fatal library books that survived `--reserialize`:
  The Selfish Gene (`v:shapes`) and The Rustonomicon (broken SVG `31=""`). Both now
  validate with zero fatals, open in Calibre, and preserve their full text. With this,
  the entire 38-book fatal set from the original audit is resolved.

## v0.3.0 (2026-06-09)

- **New `--reserialize` (structural repair).** Rebuilds content documents that are still
  not well-formed by re-parsing them with html5lib (lenient HTML5 recovery, like a
  browser) and re-emitting XHTML. This closes unclosed non-void elements (`<p>`, `<div>`,
  `<span>`, `<blockquote>`, `<body>`) that the regex transforms cannot, and even recovers
  some corrupted tag names. It runs only on documents that are not already well-formed,
  so good files are left byte-for-byte unchanged, and only when opted in.
- **New dependency: html5lib** (for `--reserialize` only). Imported lazily; every other
  mode runs with no third-party dependency. This is the one approved exception to the
  minimal-dependency design.
- Verified on the 12 markup-fatal library books: `--reserialize --fix-ids` clears 10 of
  12 to zero fatals (content preserved; the 2 holdouts are Office-VML and broken-SVG
  foreign content). All gate-accepted.

## v0.2.0 (2026-06-09)

- **Hardened `self_close_void`.** The matcher now requires a word boundary after the
  element name and is quote-aware, fixing a bug where `<col` matched inside `<colgroup>`
  (self-closing it and orphaning the end-tag) and where a `>` inside an attribute value
  ended the tag early. This introduced fatals on 19 books during the library run; the
  gate rejected them, and they are now repaired cleanly. Already-self-closed tags are
  left untouched and not counted.
- **New `--fix-ids` (RSC-005).** Optionally rewrite manifest item ids that are not valid
  XML names (start with a digit, contain a colon) and update their spine references.
  Off by default, since it touches the OPF; the dc: metadata is never altered. On a
  real book this cleared 36 bad ids (794 to 723 errors), gate-accepted.

## v0.1.0 (2026-06-09)

First release. A focused EPUB repair tool, sibling to oceanstrip, born from auditing a
3713-book Calibre library where 38 books carried fatal parse errors.

- Deterministic, semantics-preserving transforms: self-close void elements, named
  entity to numeric reference, escape bare `&`, strip pre-prolog junk, collapse a
  duplicated root `xmlns`.
- NCX-001 fix: sync `toc.ncx` `dtb:uid` to the OPF unique identifier.
- mimetype ordering/compression repair on rewrite.
- Two-mode epubcheck gate that understands fatal unmasking: when a book had fatals,
  success is fewer fatals, and the error count rising as hidden errors surface is not
  treated as a regression.
- `repair` (single file) and `library` (batch) CLI modes. Library mode is a dry run by
  default; `--apply` replaces accepted books in place, atomically, with optional backups.
  Only the `.epub` is touched, so Calibre's Quality Check sync can reconcile the database.
- `unittest` suite; minimal dependencies.

Validated on the real library: 24 of ~40 fatal books fully de-fataled (they now open),
6 partially improved and flagged for manual finish, the rest left untouched, and zero
epubcheck regressions.
