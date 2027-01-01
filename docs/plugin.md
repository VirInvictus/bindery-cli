# The Calibre plugin (Bindery Repair)

Each release also ships **BinderyRepair-v<VERSION>.zip**, a Calibre plugin that
repairs EPUBs as they are imported. The plugin zip is the release's only
attached asset; the Python distribution ships separately through PyPI. Install
the zip through Calibre's Preferences, Plugins, "Load plugin from file".

The plugin applies the CLI's default repairs on import, including the five
well-formedness fixes, NCX cleanup, and the mimetype fix. Use the CLI for the
structural repairs and lossy strips.

Rebuild contract: the zip is a pure function of its source. Every member
carries a fixed ZIP timestamp (1980-01-01) and 0644 permissions in a fixed
order, so rebuilding from the tagged source with the same Python
runtime and zlib matches the release asset byte-for-byte; a zlib version
difference produces different but equally valid bytes, so reviewers compare
member payloads, not just archive digests, across toolchains.

Compatibility: the plugin declares a minimum Calibre of **7.0**, and
`supported_platforms` is Linux. Both floors state what is verified. Released
Calibre embeds Python 3.11 through the 8.x series and 3.14 from 9.0 on. CI
byte-compiles the shipped plugin zip under Python 3.11, 3.12, 3.13, and 3.14,
so CI verifies the plugin parses on every current Calibre series (7.x
upward); it does not run Calibre itself. Behavior is exercised against test
stubs only, and nothing verifies 2.x through 6.x, whose embedded
interpreters no test runs on. The Calibre API the plugin uses is the
long-stable `FileTypePlugin` shape. The plugin is developed and tested on
Linux.

Behavior and guarantees:

- `run()` never raises and never touches the original file or `metadata.db`: a
  repaired copy is built in a persistent temp file and handed back for import;
  any trouble removes the temporary copy, returns the original path, and logs
  one line.
- Byte-idempotent: an already-clean book yields zero fixes and the original
  path, so re-adding a format re-runs the plugin harmlessly.
- The rewritten archive is `testzip()`-verified before it is handed back.
- One log line per book (fixed / no fixes / refused / errored), appended to
  `bindery_repair.log` in Calibre's config directory by default.
- Files over the size cap are refused (default 150MB) rather than stalling an
  import. So is a book that would unpack to more than 1 GiB, or that holds a single
  file over Bindery's size limits.

Configuration is the plugin's customization string, parsed as JSON:

```json
{"log": true, "log_path": "/path/bindery_repair.log", "max_size_mb": 150,
 "max_log_mb": 2, "epubcheck_path": null}
```

The log rotates at `max_log_mb` (default 2MB, one `.old` generation kept;
`0` disables rotation), so years of imports cannot grow it without bound.

Set `epubcheck_path` to an explicit executable path or a command name on
`PATH` to enable experimental validation. The plugin runs epubcheck on the
original and repaired copies and refuses a measured regression. Validation
defaults to off and adds two epubcheck runs per repaired import. An invalid
checker setting leaves validation off. Invalid size and log caps use the
defaults.
