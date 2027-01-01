# Auditing reference

`bindery audit` inspects EPUB body text for non-schema flaws that epubcheck
cannot catch. It extracts and analyzes the visible text to detect content
issues, producing reports that feed a repair sweep or a manual re-source. This
page carries the analyzer detail; the command examples live in the
[README's Auditing section](../README.md#auditing).

## Language and script (`content`)

The language check samples the spine, including the last document. It reports
REVIEW for at least 150 detected non-Latin letters over 2% of the sample, a
foreign Latin-script stop-word signal, or a known injection signature. The
stop-word test needs at least 400 words, a score over 6%, and a score more
than 1.3 times the English score. Check the intended edition before replacing
a wrong-language file. Inspect a matching injection signature in context.

## Printed page numbers (`pagenumbers`)

The scan looks for standalone numbers next to prose and skips nav documents
and list-heavy contents pages. Five hits spanning at least 10% of the text
yield REVIEW. The report includes examples and the longest ascending run.
Check the examples before using `repair --strip-pagination` or replacing the
conversion.

## Empty, partial, and thin text (`emptytext`)

The scan counts visible spine text. Books at or below `--min-chars` (2,000 by
default) are EMPTY. Above that floor, a known placeholder signature or the
same 12–600-character body in at least three documents and 30% of the spine
yields PARTIAL. Otherwise, below `--thin-chars` (20,000 by default), the book
is THIN. EMPTY and PARTIAL flag the book. THIN is advisory and can be normal
for short or image-led books. Check an EMPTY or PARTIAL export for missing
chapters before seeking a complete copy.

## OCR damage (`ocr`)

The scan looks for mid-sentence paragraph breaks inside an individual spine
document. REVIEW requires at least 50 paragraphs, at least ten splits, a
split rate of at least 1%, and at least a quarter of the splits on function
words. In-word punctuation, doubled opening quotes, and glued proper nouns
appear as supporting evidence. Use the quoted examples to decide whether the
book needs OCR cleanup or a better source.

## Oversized documents (`monolithic`)

A single spine document at or above `--max-doc-chars` (300,000 by default)
yields FLAG. The report names the largest document. Check it on the intended
reader, then split the document or find an edition with smaller chapters.

The analyzers above can contribute flagged books to `--tag`. So can `imagescan`
and the archive and spine checks that run with every audit. Consult the tagging section
for the supported audit modes.

## Quality grade (`quality`)

```sh
bindery audit quality book.epub
bindery audit quality ~/Downloads/epubs
bindery audit quality book.epub --validator-report epubcheck.json --json grade.json
```

`quality` grades each book from A to F. It reuses the evidence from the other
analyzers and runs no validator. `audit all` does not include it. A grade is a
summary of technical condition, not an EPUBCheck result and not an opinion of the
writing.

| Dimension | Weight | Looks at |
|---|---|---|
| `archive` | 2.0 | container, reading order, unreadable entries |
| `structure` | 2.0 | chapter shape and document sizes |
| `content` | 2.0 | amount of text, OCR damage, contamination |
| `navigation` | 1.0 | table of contents wiring and drift |
| `presentation` | 1.0 | images, cover, accessibility |
| `conformance` | 1.5 | findings from a validator report you supply |

The score is out of 100: A from 90, B from 75, C from 60, D from 40, and F below
that. Some damage forces an F whatever the score: at least 20% of the reading order
unreadable, placeholder text in at least three documents and a quarter of the book, or corrupt entries that
held most of the text.

Without `--validator-report`, `conformance` is unknown. It is left out of the score
and lowers `confidence`, which says how much of the grade was measured. Supply
EPUBCheck JSON (`epubcheck book.epub --json epubcheck.json`), epubveri findings
or a single-input summary, or a Bindery repair record. For a repair, Bindery
uses the counts after repair if available and the counts before it otherwise.
Check that the report belongs to the book; directory grading refuses a
single validator report. Nonempty finding excerpts are accepted, but an
empty list alone does not establish a clean result. Full reports must have
consistent counts and findings. Unrecognized, contradictory or malformed
records exit 2.

A profile keeps unusual but valid books from losing marks. `epub2-legacy` and
`fixed-layout` are detected. Fixed layouts can have little text or page images
without losing points. Other findings, such as ads or real placeholder
signatures, still count.
`--profile prose-monolith` suits poetry, reference, and technical books with
long documents by design. The advisory alone does not recommend a repair.
Compare grades only between runs with the same profile.

A directory prints one entry per book, including uppercase `.EPUB` files and
excluding `.caltrash`. `--json` takes a single EPUB. Exit 0 means graded,
whatever the grade. Quality mode refuses `--tag` and `--id`.

## Chapter structure (`chapters`)

The chapter census is advisory: it never flags a book. It reads the
book's two tables of contents (EPUB 3 nav and the EPUB 2 NCX) through the
same inspection graph `bindery inspect` uses, dedupes them into one
logical-chapter census, and reports the mappings the evidence shows:
documents that carry multiple nav targets (several chapters in one XHTML),
sections whose subtree spans several documents, the ToC depth, and the
largest document with the count of nav targets landing in it. The size
verdict stays `monolithic`'s; the census adds the structure around it.

The boundary evidence is the derived part: an h1/h2 heading whose text
matches the chapter-name grammar (`Chapter 12`, `XII`, `Prologue`,
`12. Title`) that no nav or NCX target addresses. A no-fragment target
names the top of its document by convention, so it lists that document's
first heading; every later chapter-grammar heading there is boundary
evidence for a split plan. Candidates carry the document, spine position,
level, snippet, and anchor id; the section is capped at 200 records with
a truthful count past it. An id-less grammar heading in a document whose
navigation addresses fragments is not reported: it cannot prove itself
unaddressed, and manufacturing candidates is worse than missing an
ambiguous one. Review them by hand or in the split-plan workflow; nothing ever
splits automatically, and ToC synthesis stays out of repair scope
permanently. In `audit --json` the `chapters` verdict carries the full
census under `result`.

## Completeness spot-check

The `completeness` audit answers the pre-import question "does this book reach its end?" It reports, per book: the prose-document count against the spine (docs with 400+ visible characters), the opening and closing text of the first/middle/last prose doc, a trailing-ToC classification of the final spine doc (a link-dense chapter list after the real back matter), and the fraction of unreadable docs. A trailing ToC is reported as an advisory, never a failure: the closing excerpt always comes from the real back matter, so a human can confirm the book ends where the author ended it.

## Contamination scan

The `contamination` audit is advisory too: cosmetics left by a fan bundle are for
a person to judge at import, so every finding is a report to read. Three sweeps
run over the archive's content documents (the spine plus the non-spine html a
broken manifest can strand):

- Another series' name where the book's own identity belongs, judged against the
  package's own metadata. It catches a head `<title>` template stamped on every
  doc, a volume marker with named words in front of it, and a repeated foreign
  running header. Publisher head titles such as `Notes, Short Title` count
  as the book's own when the suffix matches the book title before its subtitle.
- Known fan-bundle ad signatures (jnovels, kokoro connect, zerobooks,
  light-novel download plugs).
- Pasted review-site text in the first few content docs (helpful counts, "was
  this review helpful", "out of 5 stars", verified purchase).

## Shell detection

The `shell` audit names books whose manifest lists far more than the archive
carries: the converter wrote a series-wide manifest and shipped a sliver of the
files. It reports what fraction of the manifest's content references name files
missing from the archive. At half or more, the book reads SHELL: the content is
gone and no repair can put it back, so it needs a re-source. (The repair side's
`--prune-dead-spine` can trim such a manifest so the book opens straight into the
chapters it does have.)

A reference defeated only by a raw `#` or `?` in the file name is not counted as
missing: its file is present, and the fix is `--encode-ref-delims`. A book whose
missing references are all of that kind reads ADVISORY instead.

```sh
bindery audit shell ~/MyLibrary
```

Like completeness and contamination, `shell` is advisory by contract: SHELL books
are listed as "reported, not flagged" and never move the exit code.

## Cover wiring and table of contents drift

`cover` reports EPUB 2 cover metadata, the EPUB 3 `cover-image` declaration,
and whether their paths resolve relative to the package document.
`tocdrift` compares the NCX and EPUB 3 table of contents at matching targets,
reporting missing targets and different labels. The comparison includes nested
NCX chapters and reads only the EPUB 3 navigation marked as the table of contents.
Both checks are advisory.

## Accessibility (`a11y`)

Run `bindery audit a11y` for accessibility checks alone. `bindery audit all`
includes the same report in directory, library, and single-book modes. The
advisory report lists images
missing alternative text, documents missing a root language, and empty or
root-absolute link targets. Decorative and hidden images are excluded from the
alternative-text count.

It also names each accessibility property the package leaves out or declares
without a value: `accessMode`, `accessibilityFeature`, `accessibilityHazard`, and
`accessibilitySummary`. EPUB 2 and EPUB 3 spellings both count.

## Machine-readable reports

`--json FILE` writes the run's verdicts in the same shape `library --json` uses: one record per book with a `status` (`clean`/`problem`/`error`) and per-analyzer verdicts (`problem`, `status`, `details`), plus the always-on archive/spine verdicts (OK when they were silent). This is the record shape that consumers of `bindery run phase1` read.

```sh
bindery audit all ~/Downloads/epubs --json vetting-report.json
```

With `--id`, `--json` accepts exactly one book id (each single-book run writes the file wholesale).
A `--json FILE` that resolves onto one of the audited EPUBs, or onto the library's `metadata.db`, is refused with a usage
error before any book is read, so a report can never replace a book.

## Thresholds

`--min-chars N` and `--thin-chars N` are the EMPTY and THIN body-text thresholds (defaults 2000 and 20000); `--min-chars` above `--thin-chars` is a usage error. `--max-doc-chars N` is the monolithic-document flag threshold (default 300,000). All three belong to the audit parser only (`bindery library --min-chars …` is an unknown-flag error).

## Spine-integrity reporting

Both `audit` and `library` reports classify manifest/NCX references that point to absent files. A `convention` verdict means the ToC is bloated but the present documents form a consecutive chapter span (e.g., the Wandering Inn official-build pattern, safe). A `fragment` verdict means the span itself is broken.

## Archive integrity

Every audit fully reads each archive entry (CRC + decompression), so a damaged download is reported CORRUPT, with the first broken entry named, instead of being mislabeled EMPTY by `emptytext`. A file over the size limit (128 MiB for an image, font, audio or video file, 32 MiB for anything else) is reported by the same archive verdict: the refusal is damage-class advice (re-source), never a silent skip. The verdict drives the archive section, the exit code, and `--tag` in every mode, so a DRM-encrypted book or a book with broken obfuscated fonts fails a library audit exactly as a CRC-damaged one does; only readable font obfuscation stays the benign OBFUSCATED advisory. CONFLICT means a file that is not a font is declared as an obfuscated font, and it fails the audit too. A signed book, or one with a readable entry declared encrypted, is an ADVISORY that says repair will refuse it. `library --sweep` splits its `unreadable` bucket into `not_a_zip` / `truncated` / `encrypted` / `corrupt_entry` / `too_large`, so the right disease is visible without leaving the sweep.

## Tagging flagged books (opt-in; the write is refused while Calibre runs)

By default an audit writes nothing. With `--tag TAG` (whole-library and `--id` modes), every book the audit
flags is tagged in `metadata.db` through cquarry's trigger-safe write module, useful for piping
flagged books back into Calibre views:

```sh
cd ~/MyLibrary && bindery audit content --tag "Audit Flagged"
```

The audit itself stays read-only; only the final tagging pass writes, it skips books that already
carry the tag, and THIN emptytext advisories are never tagged. The write is REFUSED with exit 1
while Calibre is running (a fail-closed pgrep guard: close Calibre and re-run). Tagged books are recorded in Calibre's `metadata_dirtied` queue, so the
desktop app regenerates their sidecar `.opf`s (and re-pushes metadata to wireless readers) on its
next startup: no manual resync needed.

## Page-scan and fixed-layout detection (`imagescan`)

The analyzer counts the spine documents that are full-page image carriers (an
`<img>`/`<svg:image>` carrying under 200 visible characters) and reads the
package's fixed-layout signals (`rendition:layout` pre-paginated, or a
viewport meta). A spine that is at least 60% carriers over at least 8
documents is flagged `IMAGE-PAGE BOOK`: a book of page scans (the AZW3
conversion shape) passes the text battery on thin OCR, and the text analyzers
cannot deep-verify it, so the verdict is re-source from a text edition. A
declared fixed layout stays advisory (`FIXED-LAYOUT`), with the median
page-image width parsed from image headers (PNG IHDR, GIF screen descriptor,
JPEG SOF, WebP VP8X/VP8/VP8L; header-only, bounded reads, no full decodes)
as the quality line; a median width under 800px flags as a low-resolution
FIXED-LAYOUT book. The library report lists this class separately and asks
for a scan-quality check.
Only `IMAGE-PAGE BOOK` books take the audit tag: the low-resolution
fixed-layout class is a quality signal, the same shape as a THIN emptytext
advisory. Thresholds live beside the analyzer
(`_IMAGE_CARRIER_*`, `_LOW_RES_WIDTH` in `_audit_shape.py`).
