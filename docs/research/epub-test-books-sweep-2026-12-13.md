# EPUB test-books sweep (2026-12-13)

Bindery 1.16.0 was checked against all 948 EPUBs in
[epub-test-books v0.13.1](https://github.com/veripublica/epub-test-books/releases/tag/v0.13.1),
pinned to commit 137d068c9190d4b23bed6f85be31e8ec49d90829. The
[fixture index](https://github.com/veripublica/epub-test-books/blob/v0.13.1/books/index.json)
specifies 365 valid and 583 intentionally invalid specimens. Each input matched
its indexed SHA-256. The corpus is © veripublica contributors and licensed
under [CC BY 4.0](https://github.com/veripublica/epub-test-books/blob/v0.13.1/LICENSE).

## Results

Each clean count requires zero fatal, error, or warning findings. Each cell
lists EPUBCheck 5.4.0, epubveri 0.58.0+b1bf131, and both validators in that order.
The applied column gives the number of modified EPUBs for the EPUBCheck and
epubveri gates respectively. Both validators examined each gate's output.

| Bindery | EPUBCheck-gated clean | epubveri-gated clean | Applied |
| --- | ---: | ---: | ---: |
| Original fixtures | 378 / 345 / 274 | 378 / 345 / 274 | 0 / 0 |
| 1.9.8 | 462 / 428 / 358 | 460 / 431 / 359 | 85 / 87 |
| 1.9.9 | 462 / 428 / 358 | 460 / 431 / 359 | 85 / 87 |
| 1.9.10 | 462 / 428 / 358 | 460 / 431 / 359 | 85 / 87 |
| 1.9.11 | 462 / 428 / 358 | 460 / 431 / 359 | 85 / 87 |
| 1.9.12 | 462 / 428 / 358 | 460 / 431 / 359 | 85 / 87 |
| 1.10.0 | 462 / 428 / 358 | 460 / 431 / 359 | 85 / 87 |
| 1.11.0 | 467 / 433 / 363 | 465 / 437 / 365 | 90 / 93 |
| 1.12.0 | 476 / 442 / 372 | 474 / 447 / 375 | 99 / 103 |
| 1.13.0 | 482 / 448 / 378 | 480 / 453 / 381 | 105 / 109 |
| 1.14.0 | 486 / 452 / 382 | 484 / 457 / 385 | 110 / 114 |
| 1.15.0 | 489 / 455 / 385 | 487 / 460 / 388 | 113 / 117 |
| 1.16.0 | 493 / 459 / 389 | 491 / 464 / 392 | 117 / 121 |

The [per-specimen ledger](epub-test-books-v0.13.1-bindery-v1.16.0.csv) records the expected corpus verdict,
source hash, baseline and final findings, repair decisions, and dispositions.
A verdict of valid in the index expresses the specimen author's expectation.
A clean outcome in the ledger expresses what an installed validator found.

| Final disposition | EPUBCheck gate | epubveri gate |
| --- | ---: | ---: |
| Clean in both | 389 | 392 |
| Validator disagreement | 174 | 171 |
| Remaining findings in both | 382 | 382 |
| Unreadable by at least one validator | 3 | 3 |

Rows with remaining findings require review against the fixture's intent.
An unreadable row may lack enough recoverable content for a deterministic
repair. Keep the original fixture and its recorded finding IDs for diagnosis.

- The XLink namespace specimen loses RSC-016 and exposes the original missing
  SVG fragment as RSC-012 in both validators. That is the only increase in
  error count against the sweep baseline.
  [Issue #134](https://github.com/VirInvictus/bindery-cli/issues/134)
- EPUBCheck accepts the classless NCX page list after Bindery adds the class.
  epubveri already accepts the source as EPUB 2. The class insertion is an
  EPUBCheck compatibility repair.
  [Issue #135](https://github.com/VirInvictus/bindery-cli/issues/135)
- The missing-fragment hyperlink specimens and the TOC specimen gain one
  auxiliary itemref each. The undeclared-ID specimen loses only its one
  extra itemref. Both validators accepted all four results.

## Reproduce

Verify each original EPUB against the pinned index. Run
`bindery observe ORIGINAL --no-preview --output BASELINE --oracle ORACLE`
with both oracles. Use separate disposable EPUB copies and backup directories
for the two gates. For the epubveri gate run
`bindery library COPY --sweep --only all --all --apply --backup BACKUPS --json REPORT --oracle epubveri`.
For the EPUBCheck gate, replace `--sweep` with `--audit COUNTS.csv` and set
`--oracle epubcheck`. Prepare the CSV with baseline fatal, error, and warning
counts followed by each EPUB's absolute path in that gate's copy. Observe each
result tree again with each oracle and compare by fixture asset name.

[Issue #138](https://github.com/VirInvictus/bindery-cli/issues/138) tracks
the corpus and the repair batches.
