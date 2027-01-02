# Reviewing and restructuring one book

These commands work on a single EPUB. They answer questions about its
structure, prove what an edit did to it, and carry out edits that a person has
approved. None of them changes the source file, and none installs anything into
a Calibre library. All of them run on Python 3.12 and later without the Calibre
stack.

| Command | What it does |
|---|---|
| [`recover`](#recover-a-damaged-file) | Saves what can still be read from a damaged file |
| [`inspect`](#inspect-a-book) | Shows the package structure, contents, and references |
| [`search`](#search-the-text) | Finds a passage and says where it is |
| [`listings`](#list-code-samples) | Lists code samples, sample files, and links to code |
| [`render`](#compare-how-the-pages-look) | Compares how the same text looks before and after an edit |
| [`review`](#review-in-the-terminal) | Goes through repairs or plan changes one by one, then builds and installs the result |
| [`verify`](#prove-an-edit-kept-the-content) | Compares an original with an edited copy |
| [`plan`, `split`](#split-a-long-document) | Cuts one long document into chapters at approved headings |
| [`plan structure`, `restructure`](#fix-the-reading-order) | Puts back unlisted documents, moves or joins documents, and rebuilds the table of contents |
| [`repair-plan`, `repair --plan`](#repair-under-a-reviewed-plan) | Records which repairs a person approved, then holds the repair to that list |
| [`deltas`](#compare-two-validator-reports) | Shows which validator codes went away, stayed, or appeared |
| [`capabilities`](#ask-what-bindery-can-safely-do) | Lists what Bindery can do, and what a given book makes risky |

`bindery audit quality` grades a book. It is described in the
[auditing reference](audits.md#quality-grade-quality).

## Recover a damaged file

```sh
bindery recover damaged.epub                          # only report
bindery recover damaged.epub --output recovered.epub
```

Use this when an EPUB does not open or reports damaged files. An EPUB is a ZIP archive
with a list of its files at the end, so a download that stopped early loses that list
and every reader refuses the book. `recover` searches the archive for the files
themselves. It keeps a file only if its contents match the checksum stored with it.

Everything else is left out and reported:

| Status | Meaning |
|---|---|
| `unreadable` | Found, but its contents are damaged or cut short |
| `lost` | In the archive's list, but not found |
| `ambiguous` | Found in different versions, so none was chosen |
| `unlisted` | Found, but the archive's own list does not have it |
| `unsafe` | Has a name that could write outside the book, or is a link |
| `rebuilt` | The `mimetype` or `container.xml` file, whose contents are fixed |

`missing` names each file that the book expects and the result does not have, and says
whether it is part of the reading order. Lost text can only come from another copy.

Without its package document (`.opf`) a book has no reading order, so nothing is written.
The report still shows which files are intact. Protected books are refused. The damaged
file is never changed, and an undamaged one gets no copy.

The result can still have errors, such as links to a missing chapter. Use `inspect`,
`repair`, or `review` on it next.

## Inspect a book

```sh
bindery inspect book.epub                           # summary
bindery inspect book.epub --doc OPS/chapter1.xhtml  # one document's headings and links
bindery inspect book.epub --json > structure.json   # everything
```

The report covers the package files, the manifest, the reading order, both
kinds of table of contents, the headings in each document, and every reference
with whether it resolves. It also lists orphaned documents, undeclared files,
and duplicate ids. A damaged book is reported, not refused: exit 1 means the
file could not be opened at all.

`--json` prints to standard output. Long lists are capped, and each one says
whether it was cut and how many records there really are.

## Search the text

```sh
bindery search "the hay cart" book.epub
bindery search 'chapter \d+' book.epub --regex --json hits.json
```

Each hit names the document, its position in the reading order, the character
offset, the nearest heading, and some surrounding text. Upper and lower case
match unless you pass `--case-sensitive`. `--max-hits` accepts 1 to 500
(default 100), and `--context` accepts 1 to 400 characters (default 120).

The search reads the visible text of documents in the reading order. No match
still exits 0, so read the coverage lines: they name documents that could not
be read and count those skipped because the hit limit was reached.

`--regex` accepts any Python regular expression. Some patterns, such as `(a+)+b`,
can take hours on ordinary text, so a regex search stops after 5 seconds. It
keeps what it found and lists the documents it did not search. Search those again
with a simpler pattern.

## List code samples

```sh
bindery listings book.epub                    # every listing, without its code
bindery listings book.epub --json list.json
bindery listings book.epub --show L3          # print one listing
```

`listings` shows what a technical book presents as code: where each listing is, how
many lines it has, and the caption, language, and file name if the book states them.
It never guesses a language. Each listing has a kind:

| Kind | Meaning |
|---|---|
| `code`, `pseudocode` | The markup or caption says so |
| `transcript` | A terminal session: prompts, or a terminal class |
| `input`, `output` | `kbd` and `samp` elements |
| `verse`, `math` | Preformatted text that the markup says is not code |
| `preformatted` | A plain `pre`. It could be code, a table, or a drawing |
| `monospace` | Paragraphs that only look like code |
| `image` | A picture with a listing caption |

The last three are marked uncertain. Notes point out what can break copied code:
no-break spaces, curly quotes, tabs mixed with spaces, line numbers inside the text,
and marks for wrapped lines. Each listing has a digest of its exact text, so you can
tell whether an edit changed one.

The report also lists files in the book that look like samples, links to code sites and
downloads, and links that are broken or unsafe, such as one to a file on your computer.
Nothing is run, and no link is opened.

## Prove an edit kept the content

```sh
bindery verify original.epub edited.epub                       # report the differences
bindery verify original.epub edited.epub --strict              # exit 1 if content was lost
bindery verify original.epub edited.epub --strict --json proof.json
```

A validator says whether a book is well formed. It cannot say whether a
paragraph disappeared. `verify` compares the two books and gives one verdict:

- `identical`: no difference was found.
- `changed`: something differs, but nothing counted as a loss. Text that moved
  between files or was split into more paragraphs lands here, as do metadata
  and cover changes.
- `loss`: the edited copy is missing text, an image other than the cover, a
  link target, an entry of the table of contents or page list, or markup that
  carries meaning (emphasis, code, verse, heading level, alternative text).

The navigation document and the NCX are compared one by one, so an entry lost
from either counts. An entry you renamed or removed on purpose also shows as a
loss, because its old form is gone.

`--strict` turns `loss` into exit 1. When you have reviewed a loss and want it,
as after removing watermarks, pass the edited file's digest with
`--approve-candidate SHA256`. Any other file still fails.

`verify` does not compare link fragments, stylesheets, or how the pages look. For the
last, use [`render`](#compare-how-the-pages-look).

`--locations FILE` also writes where each block of text went, as JSON. Use it to
carry bookmarks or notes to the edited copy. Every block is `same`, `relocated`,
`ambiguous` (the same words occur more than once, so its place is not guessed) or
`unmapped` (the words are not in the edited copy). Offsets count UTF-16 units, as
EPUB location strings do. Bindery does not edit your reader's bookmarks.

## Compare how the pages look

```sh
bindery render original.epub edited.epub
bindery render original.epub edited.epub --expect font-size --strict
bindery render original.epub edited.epub --screenshots pictures/ --json look.json
```

An edit can keep every word and still change the page. Cutting a chapter in two can
restart list numbers or move a drop cap. `render` lays out the documents that changed,
before and after, and compares the same passages: fonts, indents, margins, alignment,
text direction, generated numbers, and picture sizes. In a fixed-layout book it also
compares positions and page order.

This needs Chrome or Chromium, which Bindery does not install. Without one, the
command says it was skipped and exits 3. `--browser PATH` picks a browser. It does not run
on Windows yet.

| Verdict | Meaning |
|---|---|
| `same` | Every passage was compared, and none looks different |
| `expected` | The only differences are kinds you named with `--expect` |
| `changed` | Something else looks different |
| `unproven` | No unexpected difference, but part of the book was not compared |

`--strict` exits 1 for `changed` and `unproven`. `--screenshots` saves before and after
pictures of up to 20 changed passages in a new or empty folder.

The browser runs offline with a throwaway profile. Scripts are off, and a book cannot
open a web address or read your files. The result is evidence from one browser at one
page size. Other reading apps can differ.

## Split a long document

Bindery cuts a document only where a person approved the cut. There is no
approve-all option.

1. **Draft a plan.** `--doc` takes the document's path inside the EPUB, as
   `inspect` shows it. Headings from `h1` to `h3` are offered unless `--levels`
   says otherwise.

   ```sh
   bindery plan draft book.epub --doc OPS/a.xhtml --reviewer "Sam" --json plan.json
   ```

2. **Edit the plan.** Delete the boundaries you do not want. For each one you
   keep, check the `title`, set `approved` to `true`, and put your name in
   `approver`. To split several documents at once, add more rows to `splits`,
   in reading order.

3. **Check it, split, and verify the result.**

   ```sh
   bindery plan check plan.json book.epub
   bindery split book.epub --plan plan.json --output split.epub --json receipt.json
   bindery verify book.epub split.epub --strict
   epubcheck split.epub
   ```

`split` writes a new EPUB and stops. Links, both tables of contents, and the
guide follow the content to its new file, and everything else is copied
unchanged. `verify` checks that no content was lost, and `epubcheck` checks that the
new file is valid.

The plan is tied to the exact source file, so any change to the book means
drafting again. A split is refused when:

- a boundary has no approval, or no approver;
- the heading or block sits inside another element, such as a `section`, because
  the cut would break the markup. `plan draft` leaves these headings out and says
  how many it skipped. A plain `div` around the whole document is fine, and every
  new file repeats it;
- the cut would separate an element from one it depends on by id, such as an image
  map, a label, or a description. Links are fine, because they can reach another file;
- the cut would leave an empty first chapter, or the document is the book's own
  navigation page;
- the book is signed or encrypted (obfuscated fonts are fine);
- the book has scripts, synchronized audio, or more than one package file, because
  those depend on files and positions that a cut would change;
- the output file already exists.

### Documents without usable headings

Some conversions put a whole book in one file and mark chapters only by their look.
Add `--blocks` to list every place the document can be cut:

```sh
bindery plan draft book.epub --doc OPS/all.xhtml --blocks --json plan.json
```

The plan then has an `evidence` part with the size of the document, how often each
kind of element occurs, and one row for each block: where it starts, its first words,
its length, and whether a contents entry or a link points to it. A rare element such as
`p.big` is often a chapter title. Bindery does not say which block is a chapter,
because it cannot know.

To cut at a block, copy its `offset` and `context` into `boundaries`, and add:

- `title`, when a chapter starts there; or
- `"kind": "continuation"` and no title, when a long chapter only goes on in a new
  file. A continuation gets no contents entry and no invented name.

`plan check` shows the document before and after: each new file with its first words,
its length, and the contents entries and links that will lead to it.

Leaving a document alone is also a result. Long poems and short novels are often one
file on purpose. Say so in the plan:

```json
{"doc": "OPS/all.xhtml", "output_stem": "all", "boundaries": [],
 "decision": "keep", "note": "one long poem", "approved": true, "approver": "Sam"}
```

Use `"decision": "re-source"` when the text is too damaged and the book needs another
copy. `split` leaves such documents as they are. Compare `bindery audit quality`
before and after to see whether a split helped.

`split` does not write new table of contents entries. Draft a structure plan for
the new book to [add them](#rebuild-the-table-of-contents).

## Fix the reading order

Some books contain a chapter that the reading order leaves out, list chapters in
the wrong place, or break one chapter into several files. A structure plan fixes
that. Bindery never suggests a position: it shows what the book says, and you
decide.

1. **Draft a plan.** It holds the reading order as it is, and lists each document
   the reading order leaves out. For each of those it gives the heading, the
   length, which documents link to it, where the table of contents places it, and
   whether a listed document has the same text or the same heading.

   ```sh
   bindery plan structure book.epub --reviewer "Sam" --json plan.json
   ```

2. **Edit the `spine` rows.** Put the rows in the order you want. On each row you
   changed, say how in `change`, set `approved` to `true`, and put your name in
   `approver`.

   | `change` | Meaning |
   |---|---|
   | `"restore"` | A new row for a document the reading order left out |
   | `"move"` | This row is no longer in its original place |
   | `"linear"` | Only its `linear` value changed (`false` keeps notes and other extras outside the main reading order) |

   To join fragments, list them in the `merge` of the document they continue, and
   delete their own rows.

3. **Check it, write the new book, and verify it.**

   ```sh
   bindery plan check plan.json book.epub      # shows the new reading order
   bindery restructure book.epub --plan plan.json --output new.epub --json receipt.json
   bindery verify book.epub new.epub --strict
   epubcheck new.epub
   ```

The receipt says where every document went. A bookmark or highlight can stop
working when its document changes position, and the command says how many did.

A plan is refused when:

- a row changed and nobody marked or approved it;
- a contents entry is left out, or points to a place that does not exist;
- a listed document is left out. Nothing can be removed from the reading order;
- a document to restore is not in the file, is the navigation page, or repeats the
  text of a document that is already listed. Missing text needs another copy of the
  book;
- files to join cannot be shown to be one unit. They must be neighbours with the
  same head, and the later one must have no heading, no shared id, and no link or
  contents entry that points to it as a whole;
- the book has scripts, synchronized audio, more than one package file, an unclear
  EPUB version, a signature, or encryption.

### Rebuild the table of contents

The same plan holds the table of contents, in `contents`. One list writes both the
navigation document and the older NCX. A book that lacks the one its EPUB version
needs gets a new file. Leave `contents` as it is and neither file changes, so a
restored document may be missing from it.

The draft also shows what you may want to fix:

- `headings_not_listed`: headings that no entry points to, with the target to use;
- `only_in_ncx`: entries that only the NCX has;
- `problem`, on an entry whose file or place does not exist;
- `mappings`: broken references in the guide, landmarks, page list, or NCX.

Each row of `contents.entries` has a `level` (1 is the top), a `label`, and a
`target` such as `OEBPS/c2.xhtml#ch2`. Keep every source row, put them in the order
you want, and say what changed:

| `change` | Meaning |
|---|---|
| `"add"` | A new row, with `"source": null` |
| `"edit"` | A new label, level, target, or place in the list |
| `"remove"` | The entry goes. Keep its row, so nothing disappears unnoticed |

```json
{"source": null, "level": 1, "label": "Part One", "target": "OEBPS/part1.xhtml",
 "change": "add", "approved": true, "approver": "Sam"}
```

To repair a broken reference, put the right target in the `to` of its row in
`mappings`, and approve it. Rows with an empty `to` are left alone.

A target must be in the new reading order, and its id must exist. A heading without
an id can only be reached as the start of its file. An entry with no target of its
own is allowed when it has entries under it. Rows nobody touched keep their own
markup, and the NCX keeps its own wording for them. `plan check` prints the new
table of contents, and says when it does not follow the reading order.

## Repair under a reviewed plan

A repair plan records which repairs a person approved for one exact file, and
under which validator. It suits scripts and agents that must not widen a
repair by themselves.

```sh
bindery repair-plan book.epub --flags fix_ids,add_img_alt \
  --consent "fix_ids=Sam,add_img_alt=Sam" \
  --expected fix_ids=RSC-005 \
  --oracle epubcheck --oracle-version 5.4.0 --json repair-plan.json
bindery repair book.epub fixed.epub --plan repair-plan.json --fix-ids --add-img-alt
```

Flags in the plan are written with underscores and without the leading dashes.
Every flag needs a named person in `--consent`, and a name Bindery does not know is
refused.

`repair --plan` needs the same flags on its own command line. It refuses to
start when the file has changed, the validator or its version differs, or the
flags are not exactly the ones in the plan. `--all` counts as every flag. The
usual validator gate still decides whether the result is kept: a plan only
narrows what may run. `--iterative` and `--bisect-on-reject` cannot be combined
with `--plan`, because both try other sets of repairs.

### Draft a plan from a validator report

```sh
epubcheck book.epub --json report.json
bindery repair-plan book.epub --from-validator report.json --json draft.json
```

The draft lists every code in the report and the repairs that can clear it. It
selects a repair only when no other repair clears that code. Codes such as
`RSC-005` match dozens of repairs, so those are listed as candidates for you to
choose from. Repairs that are risky for this book, such as markup changes in a
scripted one, are listed as held back.

Nothing in a draft is approved, so `repair --plan` refuses it. Once you have
decided, run `repair-plan` again with the `--flags` you accept and a name for each
in `--consent`. Bindery's default fixes run in every repair, so a report made after
a plain `bindery repair` gives a shorter draft.

An epubveri report works too: `epubveri -i book.epub --format json > report.json`.

## Review in the terminal

```sh
bindery review book.epub --work review/ --reviewer "Your Name"
bindery review book.epub --work review/ --reviewer "Your Name" --plan plan.json
bindery review ~/Library --id 42 --work review/ --reviewer "Your Name"
```

`review` needs a terminal and Python 3.14. It shows the book's contents and what the
validator found, then a list to decide on:

- **Without `--plan`:** the repairs that fit a finding and change something in this book.
  Each has its explanation, the files it changes, and a diff.
- **With `--plan`:** the cuts in a split plan, or the changes in a structure plan.

Use `a` to accept, `r` to reject, `d` to defer, `v` for details, `Tab` for the diff, `c` to
finish, and `q` to cancel. Only accepted rows are applied. A structure plan describes one
new order, so it needs every row accepted.

The edited copy goes into the `--work` folder with the plan, the validator reports before
and after, and the content check. The original is not touched. The copy is **on hold** if
it still has fatal errors, has more errors than before, or lost content. A repair that
removes content on purpose, and that you accepted, does not count as a loss.

Installing is a separate step:

```sh
bindery review book.epub --work review/ --install --backup backups/
```

Bindery builds the copy again and repeats every check. It goes on only if the result is
byte for byte the copy you reviewed and the book has not changed since. Then it asks you to
type `INSTALL`, saves the original in the backup folder, and replaces the book.

The saved `plan.json` is an ordinary plan, so `repair --plan`, `split`, and `restructure`
give the same result.

## Compare two validator reports

```sh
epubcheck book.epub --json before.json
epubcheck fixed.epub --json after.json
bindery deltas before.json after.json
```

Each code is marked `RESOLVED`, `PERSISTING`, or `NEW`. A code marked
`NEW-UNMASKED` was probably there all along: a fatal error in the same family
hid it, and that fatal is now gone.

The comparison reads the `messages` list in EPUBCheck's JSON. A file that holds
only totals has no codes to compare, so it reports 0 codes.

## Ask what Bindery can safely do

```sh
bindery capabilities                 # every operation and how far it is trusted
bindery capabilities book.epub       # the same, adjusted for this book
bindery capabilities --json          # the full document, for programs
```

Each operation is rated:

- `supported-proven`: the validator gate checks the outcome.
- `supported-after-review`: it removes content or restructures the book, so a
  person should approve it.
- `inspect-only`: Bindery reports on it but does not do it yet.
- `unsupported-or-unsafe`: Bindery refuses it.

With a book, scripts, media overlays, more than one package file, or an unclear
EPUB version lower the ratings they affect. A signed or encrypted book lowers every
rating, because `repair` and `split` refuse it. The ratings are advice and do not
change what `repair` accepts. `split` and `restructure` do refuse books with scripts,
media overlays, or several package files. A script counts even if the book does not
declare it.

## Reports

`inspect --json` and `capabilities --json` print to standard output. The other
commands take `--json FILE`, and refuse a path that would overwrite a book, a
plan, a validator report, or Calibre's `metadata.db`.

Exit codes are in the [README](../README.md#exit-codes). The full contract for
each command is in [spec.md](../spec.md).
