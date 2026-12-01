# Auditing reference

`bindery audit` inspects EPUB body text for non-schema flaws that epubcheck
cannot catch. It extracts and analyzes the visible text to detect content
issues, producing reports that feed a repair sweep or a manual re-source. This
page carries the analyzer detail; the command examples live in the
[README's Auditing section](../README.md#auditing).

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
  running header.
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

## Machine-readable reports

`--json FILE` writes the run's verdicts in the same shape `library --json` uses: one record per book with a `status` (`clean`/`problem`/`error`) and per-analyzer verdicts (`problem`, `status`, `details`), plus the always-on archive/spine verdicts (OK when they were silent). This is the record shape that consumers of `bindery run phase1` read.

```sh
bindery audit all ~/Downloads/epubs --json vetting-report.json
```

With `--id`, `--json` accepts exactly one book id (each single-book run writes the file wholesale).

## Thresholds

`--min-chars N` and `--thin-chars N` are the EMPTY and THIN body-text thresholds (defaults 2000 and 20000); `--min-chars` above `--thin-chars` is a usage error. `--max-doc-chars N` is the monolithic-document flag threshold (default 300,000). All three belong to the audit parser only (`bindery library --min-chars …` is an unknown-flag error).

## Spine-integrity reporting

Both `audit` and `library` reports classify manifest/NCX references that point to absent files. A `convention` verdict means the ToC is bloated but the present documents form a consecutive chapter span (e.g., the Wandering Inn official-build pattern, safe). A `fragment` verdict means the span itself is broken.

## Archive integrity

Every audit fully reads each archive entry (CRC + decompression), so a damaged download is reported CORRUPT, with the first broken entry named, instead of being mislabeled EMPTY by `emptytext`. An entry refused at the 32 MiB cap is reported by the same archive verdict: the refusal is damage-class advice (re-source), never a silent skip. The verdict drives the archive section, the exit code, and `--tag` in every mode, so a DRM-encrypted book or a book with broken obfuscated fonts fails a library audit exactly as a CRC-damaged one does; only readable font obfuscation stays the benign OBFUSCATED advisory. `library --sweep` splits its `unreadable` bucket into `not_a_zip` / `truncated` / `encrypted` / `corrupt_entry`, so the right disease is visible without leaving the sweep.

## Tagging flagged books (opt-in; the write is refused while Calibre runs)

By default an audit writes nothing. With `--tag TAG` (library mode only), every book the audit
flags is tagged in `metadata.db` through cquarry's trigger-safe write module, useful for piping
flagged books back into Calibre views:

```sh
cd ~/docs/Calibre\ Library && bindery audit content --tag "Audit Flagged"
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
FIXED-LAYOUT book -- its own class in the library report's imagescan
section, with a check-the-scan-quality remedy, never the page-scan banner.
Only `IMAGE-PAGE BOOK` books take the audit tag: the low-resolution
fixed-layout class is a quality signal, the same shape as a THIN emptytext
advisory. Thresholds live beside the analyzer
(`_IMAGE_CARRIER_*`, `_LOW_RES_WIDTH` in `audit.py`).
