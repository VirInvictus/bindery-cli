# bindery-cli specification

The contract. Read this before changing semantics.

This document states present-tense behavior only. How a rule came to be, and the
specimens and measurements behind it, live in `patchnotes.md` under the release that
shipped it. The user-facing reference for each opt-in flag is `docs/repairs.md`,
generated from the CLI's own flag table; this document remains the contract a change is
checked against.

## Scope

bindery-cli repairs well-formedness and a few specific validity defects in EPUBs. It is
deliberately narrow: every transform is deterministic and semantics-preserving, and the
result is kept when it passes the selected validator's gate. Deterministic is meant at the
byte level: repairing the same book twice, in separate processes, produces identical
archives. The default pass preserves layout, content structure, and ZIP compression, and
it does not attempt to fix arbitrary schema (RSC-005) violations, which are usually
harmless to readers and not safely mechanizable.

The deliberate exceptions to "semantics-preserving" come in opt-in groups. The
eighty-five **structural repairs** (`--fix-opf-scheme`, `--fix-empty-body`, `--fix-missing-title`,
`--fix-id-colons`, `--fix-page-map`, `--strip-epub3-attrs`, `--downgrade-epub3-tags`, `--wrap-blockquote-inline`,
`--relocate-table-filepos`,
`--unwrap-block-in-inline`, `--strip-invalid-value`, `--unwrap-illegal-tags`,
`--prune-missing-resources`, `--declare-missing-items`, `--strip-broken-anchors`,
`--prune-dangling-ncx-targets`, `--encode-url-spaces`, `--fix-container`,
`--fix-media-types`, `--fix-cover`, `--fix-comment-double-hyphen`, `--fix-svg-dup-ids`,
`--fix-duplicate-ids`, `--fix-cdata-terminator`, `--fix-misnested-inline`,
`--fix-stray-close`, `--fix-unterminated-attr`, `--fix-unclosed-inline`, `--wrap-bare-xhtml`,
`--wrap-body-inline`, `--strip-empty-body-anchors`, `--fix-nested-anchors`, `--convert-legacy-markup`, `--dedupe-landmarks`, `--prune-empty-nav`, `--fix-body-role`, `--fix-nav-aria-name`, `--fix-opf-dates`,
`--fix-unbound-prefix`,
`--fix-unique-identifier`, `--fix-package-version`, `--fix-doctype`,
`--fix-ncx-ref`, `--fix-ncx-structure`, `--recover-uid-from-ncx`, `--fix-opf-metadata`, `--normalize-media-types`, `--fix-ocf-hygiene`, `--fix-version-grammar`, `--dedupe-opf-entries`, `--strip-empty-identifiers`,
`--fix-spine-mimes`,
`--prune-invalid-guide-refs`, `--fix-item-properties`, `--fix-container-version`, `--dedupe-guides`,
`--rewire-package-uid`, `--prune-package-self-refs`,
`--normalize-zip-compression`, `--transcode-xml-utf8`, `--fix-svg-xlink`, `--prune-stale-scripted`,
`--strip-presentational-attrs`, `--encode-ref-brackets`, `--encode-ref-delims`,
`--prune-missing-css-imports`, `--fix-css-syntax`, `--fix-legacy-css`, `--fix-css-images`, `--fix-svg-casing`, `--fix-lang-dir`, `--fix-nested-lists`, `--fix-legacy-attrs`, `--fix-missing-scripts`, `--fix-charset-encoding`, `--fix-unterminated-entities`, `--normalize-epub2-nfc`, `--fix-uri-refs`, `--rename-case-collisions`,
`--repoint-missing-paths`, `--repoint-moved-fragments`,
`--strip-dead-font-faces`, `--prune-dead-spine`, `--recover-auxiliary-spine`,
`--prune-orphaned-spine`) alter markup structure or fabricate
minimal content; the four **lossy modes** (`--strip-pagination`,
`--strip-broken-tags`, `--strip-watermarks`, `--strip-stub-docs`) remove content a
converter injected rather than content the author wrote. A third group, the **safe
opt-ins** (`--fix-ids`, `--add-img-alt`, `--strip-bad-attrs`,
`--escape-unknown-entities`, `--fix-double-colon-tags`, `--reserialize`), repairs
without altering visible content; the last re-parses still-malformed documents whole. The
default pass runs ONLY the five well-formedness transforms below, the NCX pipeline, and
the mimetype fix: nothing else. The `--all` flag enables every opt-in transform (safe,
structural, and lossy) for a comprehensive repair pass. Internally the selection
travels as one `RepairFlags` object (`epub.RepairFlags`) built once per verb from the
parsed flags; that is structure, not surface: the CLI flags above and the JSON records
below are the contract, and both are unchanged.

## Transforms

Applied to content documents: every `.xhtml`, `.html`, and `.htm` outside `META-INF/`, and a `.xml` entry only when the manifest declares it XHTML or HTML or its own first 2 KiB carry an `<html` root (a non-HTML `.xml` sidecar is never transformed, and a non-UTF-8 non-content entry is copied byte-for-byte without the `non_utf8_docs_skipped` count, which covers content entries only), in order:

1. **strip_prolog_junk**: remove a BOM or stray characters before the first `<`.
   The scan is document-scoped: prolog is only ever the bytes before the document's
   first markup token, where a leading comment or CDATA section counts as a token
   and is never junk; text after a mid-document comment or CDATA section is body
   content and is never touched (issue #58). Leading *whitespace* counts as junk only
   when an XML declaration follows it, since a declaration must be the very first
   thing in the document; before a DOCTYPE or the root element it is legal prolog
   whitespace and is left in place (stripping it would count a fix on an undamaged
   document and force the archive rewrite's lossy `decode("utf-8", "replace")`
   round-trip for no gain). Calibre's inline-CSS wrapper `/*<![CDATA[*/ ... /*]]>*/`
   is protected as one unit: a bare CDATA span ends inside the closing `/*]]>`,
   which leaves the trailing `*/` outside the protection map for the segment-applied
   transforms to amputate, truncating the CSS comment (one CSS-008 "Premature end of
   file" per wrapped file).
2. **drop_duplicate_xmlns**: keep only the first default namespace declaration on
   the root `<html>`. Either quote style is accepted. Text inside attribute
   values cannot supply a declaration.
3. **escape_bare_amp**: replace a `&` that does not start a valid entity or character
   reference with `&amp;`. Documents with a DOCTYPE internal subset are skipped
   wholesale: the subset can declare entities whose names read as bare to the
   matcher, and escaping one would rewrite DTD-supplied text (issue #221).
4. **fix_named_entities**: replace any HTML named entity that XML does not predefine
   (everything but `amp`, `lt`, `gt`, `quot`, `apos`) with its numeric character
   reference; the few entities that expand to several codepoints become one
   reference per codepoint. Unknown names are left alone. Documents with a DOCTYPE
   internal subset are skipped wholesale for the same reason: the subset can declare
   or redefine any name, so a table-driven rewrite would replace DTD-supplied text
   with the table's meaning (issue #221). Both entity transforms check the whole
   document before splitting around comments and CDATA (issue #239).
5. **self_close_void**: self-close void elements (`area base br col embed hr img input
   link meta param source track wbr`) that were left open. Whitespace after a
   terminal self-closing slash is repaired (issue #241). Valid self-closing
   tags and quoted attribute values stay intact. Orphaned **end tags** for
   void elements (`</br>`, `</col>`, ...) are removed outright: a void element can
   never legally carry an end tag, so the tag is always invalid and its removal cannot
   change what renders. Removed end tags are counted in the fix total.

Applied to the NCX sidecar (`.ncx`): strip_prolog_junk, escape_bare_amp,
fix_named_entities, plus **dtb:uid sync** (rewriting the NCX's `dtb:uid` meta to match
the OPF's unique identifier when they drift, NCX-001; the matcher reads the meta under
a namespace prefix too, since some producers spell every element `<ncx:meta>`; the
comparison decodes both sides' entity spellings, so escaped-but-equal values never
fire the sync, and the OPF's serialized spelling is decoded before the decoded value
is encoded once for the destination quote, so an identifier carrying a raw quote,
a bare ampersand, or an escaped spelling lands as valid attribute text whose value
equals the OPF identifier's, and a second pass compares equal and writes nothing
(issue #222); and the
`--only ncx` selector reads the same matchers) and **fix_ncx_playorder** (resequencing
`playOrder` values so the NCX satisfies epubcheck's playOrder contract: elements whose
`<content src>` point at the same target share one value, distinct targets carry
distinct values, and the value set is contiguous across navPoint, navTarget, and
pageTarget elements, including their namespace-prefixed forms. Comments and CDATA
are skipped in one scan of the whole NCX. The pass resequences invalid runs from 1.
An NCX that already satisfies
the contract is returned untouched, because an unconditional 1..N renumbering rewrites
valid TOCs into violations, splitting duplicate-target sharing and colliding with
pageTarget sequences. nav-label text is never touched; a navPoint with no playOrder
attribute is not part of the sequence).
With `--fix-ids`, ids in the NCX that are not valid XML names (digit-led, as when a
converter stamps navPoint ids from UUIDs; colon-bearing) are renamed with the same
`id_` scheme as OPF manifest ids. NCX ids are internal to the NCX (nothing in the
OPF or content documents references them), so the rename needs no cross-file
bookkeeping.

The OPF is located via `META-INF/container.xml`, preferring an existing
`application/oebps-package+xml` rootfile over an untyped `.opf` entry.
When neither resolves, it falls back to the first `.opf` in the archive. The
default pass leaves it untouched. These flags can write the package document
when their repair conditions are met:

- Package and metadata wiring: `--fix-package-version`, `--fix-unbound-prefix`,
  `--fix-unique-identifier`, `--rewire-package-uid`, `--recover-uid-from-ncx`,
  `--fix-opf-scheme`, `--fix-opf-dates`, `--fix-opf-metadata`,
  `--normalize-epub2-nfc`, `--strip-empty-identifiers`, `--fix-version-grammar`,
  `--transcode-xml-utf8`, `--fix-cover`, and `--fix-comment-double-hyphen`.
- Manifest and spine: `--fix-ids`, `--fix-page-map`, `--fix-ncx-ref`,
  `--fix-ncx-structure`, `--dedupe-opf-entries`, `--fix-spine-mimes`,
  `--fix-media-types`, `--normalize-media-types`, `--fix-item-properties`,
  `--prune-stale-scripted`, `--fix-missing-scripts`, `--declare-missing-items`,
  `--recover-auxiliary-spine`, `--prune-orphaned-spine`,
  `--prune-package-self-refs`, `--fix-ocf-hygiene`, `--rename-case-collisions`,
  `--prune-missing-resources`, `--prune-dead-spine`, and `--strip-stub-docs`.
- Package attributes and cross-references: `--strip-epub3-attrs`,
  `--prune-invalid-guide-refs`, `--prune-empty-nav`, `--dedupe-guides`,
  `--strip-broken-anchors`, `--encode-url-spaces`, `--encode-ref-brackets`,
  `--encode-ref-delims`, and `--fix-uri-refs`.

These repairs preserve the human-readable Dublin Core values, apart from the three
approved exceptions: `--fix-opf-dates`, `--fix-opf-metadata`, and
`--normalize-epub2-nfc`.

### Opt-in: escape unknown entities (`--escape-unknown-entities`)

An entity name that is neither XML-predefined nor in the HTML5 table stays a fatal
"entity not declared" (fix_named_entities deliberately leaves it). With this flag,
such references are escaped (`&foo;` -> `&amp;foo;`), which renders exactly as
browsers already render an unknown entity: the literal text `&foo;`. This is
**conditionally** semantics-preserving: rendering is identical except against a
document whose DOCTYPE internal subset *declares* the entity, so any document
carrying an internal subset (`<!DOCTYPE ... [`) is skipped wholesale. Off by
default, never a core transform; the normal gate applies, and CDATA sections and
comments are never rewritten.

### Opt-in: add missing img alt (`--add-img-alt`)

An `<img>` without the required `alt` attribute is an RSC-005 error on every
occurrence. With this flag, `alt=""` is added to such elements. Rendering is
unchanged (an empty alt draws nothing), but this is the one transform that ADDS
markup the author never wrote, and `alt=""` asserts "decorative" to a screen reader
where a missing alt did not; hence off by default, never a core transform. Existing
alt attributes (either quote style) are untouched and the fix is idempotent; the
normal gate applies.

### Opt-in: id rewrite (`--fix-ids`)

A safe opt-in: it renames manifest `item` ids that are not valid XML names
(digit-led, as when a converter stamps ids from UUIDs; colon-bearing; or carrying any
character outside the XML NameChar set) with the deterministic `id_` scheme, and
updates every reference to them: spine `idref` and `toc`, item `fallback` and
`media-overlay`, and the EPUB 2 cover meta, in both quote styles. The reference
matchers carry the same `data-*` lookbehind guard the id matchers do: `data-fallback`,
`data-media-overlay`, `data-toc`, and `data-content` values are arbitrary data and are
never rewritten, whatever the rename plan contains. NCX ids are renamed by the same pass (`fix_ncx_ids`);
NCName-invalid fragments follow the rename via `--fix-id-colons`' NCX half (the
same predicate and `id_` rename as the content ids). Href paths and filenames are
untouched, and the human-facing `dc:` metadata is never altered. Rendering is
unchanged (ids are invisible), but the OPF is edited, so it is off by default; the
normal gate applies.

### Opt-in: strip bad attributes (`--strip-bad-attrs`)

Another safe opt-in: it removes attributes that make the XML unparseable, a
name starting with a digit (a mangled `31=""`) or a namespaced name whose
prefix is never declared in the document (Office VML `v:shapes` with no
`xmlns:v`). A well-formed document has no such attributes by definition, so
this is a no-op on good files and only touches already-malformed ones. The
edit is anchored to real start tags; CDATA sections and comments are never
rewritten, and everything but the offending attribute is preserved
byte-for-byte. The normal gate applies.

### Opt-in: escape double-colon pseudo-tags (`--fix-double-colon-tags`)

An XML name can carry at most one colon (the QName production is
`(NCName ':')? NCName`), so a pseudo-tag whose name contains `::` is never
markup: every occurrence is unescaped author text, and the parser dies on
it with a fatal RSC-016 (C++ code samples like `std::vector<std::shared_ptr>`
whose converter escaped the trailing bracket but not the tag itself). With
this flag both ends of the construct are escaped, restoring exactly the text
the author wrote; the result renders identically to that intent. Real markup
is unreachable by construction, since the double colon lives in the name
grammar, and prose comparisons (`a < b`) never form the shape. A nested
template is escaped over successive passes until stable (capped at sixteen
passes), and a fully escaped nesting's trailing `>`s stay raw, which is legal
text. CDATA sections and comments are never rewritten. The normal gate
applies.

The tail runs from the name to the construct's OWN closing bracket, at
most 120 characters away: a raw `>` terminates it, and an entity-escaped
bracket (`&gt;`) terminates it too, so a following real tag is never
escaped with the pseudo-tag (issue #39's runaway).

### Opt-in: reserialize (`--reserialize`)

The last-resort structural repair, and the only one that is not a byte-level
edit: it re-parses a content document that still fails XML parsing, carrying an
`<html>` root, with html5lib and re-emits XHTML, closing unclosed non-void
elements (`<p>`, `<div>`, `<span>`, `<blockquote>`, ...) that the regex
transforms cannot reach. Because it reformats, it runs only on documents that
are not already well-formed, and only on request. A document without an
`<html>` root (a page template, an XML sidecar) is some other kind of XML and is
refused. Inline foreign content (SVG, MathML) reserializes with its real
namespace declarations: the recorded xmlns attributes in the reserved
namespace are dropped, the standard prefixes are kept readable, and the
result must parse before Bindery reports it as a repair. A rebuild that
fails its own parse is refused, never written. It is deliberately inert on documents that parse but carry
content-model errors: the only mechanizable repair there changes layout (see
Out of scope). This is the lone html5lib dependency, imported lazily, so
everything else runs without it; corrupted tag names are covered by
`--strip-bad-attrs` and `--unwrap-illegal-tags` instead. The normal gate
applies.

### Opt-in: structural repairs

The repairs below go past well-formedness and therefore require their own flag; none is ever
part of the default pipeline:

- **`--fix-empty-body`**: `<p>&#160;</p>` inside a strictly empty `<body></body>` ("body
  incomplete"). The numeric character reference needs no DTD (a named `&nbsp;` is an
  undeclared-entity parse fatal under every DOCTYPE epubcheck does not resolve
  locally), and the wrapping `p` is the block element XHTML 1.1's body content model
  demands; bare character data never satisfies it. Adds visible content, hence
  opt-in like `--add-img-alt`.
- **`--fix-missing-title`** fills an absent or empty title with the first
  available source in this order. Use the document's TOC label (EPUB 3
  navigation takes precedence over NCX), its first nonempty heading, the
  first nonempty package `dc:title`, then `Unknown`. Whitespace is collapsed
  and the text is XML-escaped. A comment inside the head leaves a real title intact. A self-closing
  `<head/>` is expanded to contain the title. When the document has a `<head>`,
  the fill is scoped to it; a document
  with no `<head>` keeps the document-wide fill but skips every closed SVG span,
  so an SVG `<title>` (visible text: the image's accessibility name) is never
  filled under either shape. An SVG title does not count as the document title.
- **`--fix-id-colons`**: any `id` value that cannot be an XML NCName and its
  matching internal fragment reference are renamed with the deterministic
  same invalid-name check and `id_`+sanitized scheme as the manifest half (`id_`
  is prefixed only when the name cannot start with its own first character),
  whatever makes the name invalid (a colon; a leading
  digit, as in `<body id="0-25c121ec...">`; an apostrophe). The rename also
  syncs the same document's IDREF attributes (`aria-labelledby`,
  `aria-describedby`, the table `headers` list, and label/output `for`):
  comments and CDATA do not divide the document's IDREF lookup. Tokens naming
  a renamed id follow it, tokens naming anything else survive
  verbatim, and a `data-aria-*` spelling is not one of them. Only the bare
  `id` attribute is in scope (`data-id` values are arbitrary data and are never
  touched), the fragment of an external URL names a position in that other
  document and survives verbatim, and the NCX's `content src` fragments follow
  the rename (`fix_ncx_src_fragments`) under the same NCName predicate and
  `id_` scheme, so a ToC never dangles against the ids it references: a
  digit-led or colon-bearing id translates to the same spelling on both sides,
  and the quote-tempered fragment matchers translate an apostrophe-bearing
  value like `href="c1.xhtml#Lisey's_story"` whole instead of truncating at
  the apostrophe. A fragment carrying an escape (a percent-escape
  (`#caf%C3%A9`) or an entity reference (`#caf&eacute;`, `#&#x44E;`)) is
  refused outright: it names its target under decoding, not NCName spelling,
  and renaming the encoded form would manufacture a target that exists
  nowhere. Both passes walk real start tags and processing instructions with
  the sequential attribute walker, so prose and code samples quoting
  `id="X:Y"` are display text and an `id=` spelled inside another attribute's
  quoted value is never an attribute; only the bare `id` is in scope and the
  optional namespace prefix stays (`xlink:href` covered,
  `data-href`/`data-src` out of scope).
- **`--unwrap-block-in-inline`**: drop a `<span>` whose content starts and ends with
  the same kind of block (`<div>`, `<p>`, `<blockquote>`), keeping the block elements and
  all text. Start and end tags are paired by a stack walk, so nested spans unwrap in one
  pass and each loses its own end tag. The span's `id` moves to its first block. A span
  is left alone when that block already has an id, when its tags cross or are missing,
  or when it holds text beside the blocks.
- **`--strip-invalid-value`**: remove misplaced `value="..."` attributes from non-form
  elements. The attribute is found by the sequential walker inside real start
  tags, so a `data-value` is arbitrary data that survives and a `value=`
  spelled inside another attribute's quoted value is display text (#47's
  phantom-deletion class).
- **`--fix-page-map`**: drop the nonstandard `page-map` attribute from the
  OPF spine. Separately, add `class="pages"` to classless NCX `pageList`
  elements as an opt-in EPUBCheck compatibility workaround. The
  [NCX 2005-1 DTD](https://www.daisy.org/z3986/2005/ncx-2005-1.dtd) declares
  both `class` and `id` optional. When adding the class, Bindery also adds
  `id="bindery-pagelist"` if a plain id is absent, with a suffix on collision,
  to satisfy EPUBCheck. Existing classes stay untouched; `data-class` and
  `data-id` do not count as the plain attributes.
  On the pinned [pagelist-id-no-class fixture](https://github.com/veripublica/epub-test-books/tree/137d068c9190d4b23bed6f85be31e8ec49d90829/books/epub-2.0.1/package/Section2.4.1.2/pagelist-id-no-class),
  EPUBCheck 5.4.0 improved from one error to none and Bindery wrote the
  repair. epubveri 0.58.0 found no issues before or after, so Bindery did
  not write an output. The existing acceptance gate is unchanged.
- **`--fix-opf-scheme`**: drop the EPUB 2 `opf:scheme`
  attribute from every `<dc:identifier>` on an EPUB 3 package (RSC-005,
  attribute not allowed here; typically `calibredb embed_metadata`'s
  rewrite). The identifier keeps its `id`; the scheme value is converter
  metadata, not content. On an EPUB 2 package the attribute is legal and
  the flag removes nothing; an unknown package version licenses nothing.
- **`--strip-epub3-attrs`**: scrub the EPUB3-only attributes epubcheck rejects on an
  EPUB 2 package. The fixed set is `page-progression-direction`, `epub:type`,
  `aria-label`, `role`, `aria-hidden`, `aria-labelledby`, and `aria-describedby`.
  Extend it only with a named epubcheck finding. After the scrub, an `epub:prefix` is
  removed when no attribute still uses a vocabulary it declares; it stays when a
  stylesheet tests it or the document has a script. Keep `type`, other ARIA
  attributes, and `hidden`, which preserves the author's hidden content. The
  edit is anchored to real start tags and never touches CDATA sections or
  comments, so prose that merely mentions `epub:type="chapter"` is preserved.
- **`--downgrade-epub3-tags`**: downgrade EPUB3/HTML5 semantic elements to their EPUB2
  equivalents (`figure`, `figcaption`, `section`, `nav`, and `header` to `div`).
  The repair preserves caption paragraphs and other children, keeps existing
  classes, and adds the semantic name (`class="figure"`) as the styling hook. Names a stylesheet styles as an element selector are protected
  book-wide (`css_protected_tags`/`style_block_tags` are parameterized over the tag
  set), so styled formatting can never be silently destroyed; a protected book keeps
  its RSC-005 findings, which is the correct outcome. Comments and CDATA are never
  rewritten and the class merge cannot fire inside a `data-class` attribute. `nav`
  is in the set on its named RSC-005 element finding (the EPUB3-on-EPUB2
  toc/landmarks/page-list class) and `header` because a repair pass must converge:
  epubcheck reports `header` only once the enclosing illegal `<section>` is fixed,
  so leaving it out would trade one named class for another.

Two additional opt-in repairs handle XHTML 1.1 content-model violations in
well-formed documents of a declared EPUB 2 package.

- `--wrap-blockquote-inline` wraps contiguous direct text and recognized inline
  children of a blockquote in a `div`. Existing blocks stay in place. Text,
  attributes, and the order of the original children are preserved.
- `--relocate-table-filepos` moves a bare, empty Calibre anchor with a unique
  `filepos` ID from a table or row group to the end of its preceding row's
  final cell. The ID and the links that name it stay intact. Anchors with
  content, extra attributes, duplicate IDs, or no eligible cell stay in place.

- **`--wrap-body-inline`** (EPUB 2) wraps each run of text and inline elements placed
  directly in `body` in a `div`. Only XML whitespace is ignorable, so a nonbreaking space
  or an entity reference is text. The run keeps its comments, CDATA, and spacing. A `body`
  child that is neither a known inline nor a known block element refuses the document.
- **`--strip-empty-body-anchors`** (EPUB 2) removes an `a` with no attributes and nothing
  inside, not even a comment, that sits directly in `body` with no text on either side.
- **`--fix-nested-anchors`** (any version) turns an anchor that is only a target into a
  `span` with the same id when it is nested with a link: an empty target inside a link,
  or a target whose only content is a link. The target must have a unique `id` and no other
  attribute, except a `name` equal to it. Two links are never merged.

These three need well-formed XHTML and refuse a document with a `script`. They also read
every stylesheet in the book and the document's `<style>` blocks, and refuse where the
change could show: a selector that depends on sibling order or on children of `body`; a
rule for the bare `div` or `span` they would add; or a rule giving a bare `a` more than
text styling. A target around a link is refused by any rule for a bare `a`. Zero and
default values do not count.

- **`--convert-legacy-markup`** (EPUB 2) replaces HTML 4 markup XHTML 1.1 dropped:
  `strike`, `s`, and `u` become a `span` with the matching `text-decoration`; `hidden`
  becomes `display: none`; `<br clear>` becomes the CSS `clear`; an `a` element's unique
  `name` becomes its `id`, or is removed when the same `id` is already there; `type` is
  removed from elements that have no such attribute; and `start="1"` is removed from an
  `ol`. A new declaration goes ahead of the element's own inline style. Any other `start`
  stays, with its finding: CSS list counters are not reliable in EPUB 2 readers, and a
  wrong number is worse than an invalid attribute. Inline style outranks a stylesheet
  where the old markup did not, so a conversion is skipped when a rule names the element
  or attribute, or sets the same property on the element's class, id, or name. It needs
  well-formed XHTML without a `script`.
- **`--dedupe-landmarks`** (EPUB 3) removes a landmarks entry when an earlier entry in the
  same list has the same resolved target, `epub:type`, label, and other attributes. An
  entry that differs in any of them stays, with its finding. An entry with a nested list,
  a document with a `script`, and every other navigation list are left alone.
- **`--prune-empty-nav`** removes strictly empty optional EPUB 3 navigation blocks
  (`landmarks`, `page-list`, `loa`, `loi`, `lot`, `lov`) in the navigation document and
  strictly empty OPF `<guide>` containers. The mandatory `toc` nav, any nav carrying a
  visible heading or text, any `id` or `xml:id`, comments/CDATA, or live entries, and
  documents containing `<script>` are left intact.
- **`--fix-body-role`** (EPUB 3) replaces DPUB-ARIA section roles on `body` with the
  `epub:type` of the same name, extending an existing `epub:type`. A role without an
  equivalent stays, as does one that a stylesheet selects on or a script could read.
- **`--fix-nav-aria-name`** (EPUB 3) carries the name a `nav` in the navigation
  document holds in `aria-label` or `aria-labelledby` into the same nav's `title`.
  EPUBCheck 5.4.0 rejects both ARIA attributes on a `nav` there and allows only
  `aria-expanded`, while `title` is allowed and supplies an author-level fallback name,
  so the name moves rather than being dropped and the RSC-005 clears (issue #409).
  One nav at a time, and only an unambiguous name: the nav carries exactly one of the
  two attributes and no `title` yet, every `aria-labelledby` token resolves to exactly
  one element with a plain text label and only unadorned inline formatting, and the
  name is short enough to be a name. Explicitly named or hidden targets, rich
  markup and CSS that may hide or generate label text are left alone. A
  missing or duplicated target, a reference to the nav itself or to one of its
  ancestors, an existing `title`, both attributes at once, and a document with a
  `script` or a stylesheet that selects on these attributes are left for a person.
  Every other attribute in the document, ARIA included, is untouched.
- **`--fix-opf-dates`** replaces the spaces between the date and the time of a `dc:date`
  with `T` when the value is otherwise a complete W3CDTF timestamp. The date, time, and
  offset never change. A value without an offset is left alone.
- **`--fix-opf-metadata`** removes truly empty optional `<dc:*>` elements (never
  `dc:title`, `dc:language`, or `dc:identifier`, never Unicode whitespace such as NBSP,
  and never elements carrying an `id`, semantic `opf:*` attributes, children, or
  comments), normalizes equivalent UTC suffixes (`+00:00`, `-00:00`, `+0000`, `-0000`,
  `z`) to `Z` on EPUB 3 `dcterms:modified` without altering non-zero offsets, and
  normalizes `_` to `-` in `dc:language` when the result matches strict BCP 47 syntax.
  Together with `--fix-opf-dates` and `--normalize-epub2-nfc`, these are the approved
  narrow exceptions to the rule that bindery does not edit Dublin Core metadata.

The attribute scrub and tag downgrade are gated on the package version carried in the OPF: they
fire on EPUB 2 packages (major version 2 or 1) and are inert on EPUB 3 packages and
when no version can be read, where their target defects do not exist and firing them
would strip legal attributes and downgrade legal elements. The version read
accepts a namespace-prefixed package element (`<opf:package version="2.0">` is an
EPUB 2 declaration).

- **`--unwrap-illegal-tags`**: delete `<st> <sentence> <o> <w> <pagebreak>` tags outright,
  inner text preserved. Its CSS precondition is enforced by the library itself:
  `transforms.css_protected_tags` scans every stylesheet entry in the book (nested at-rules
  included) and `style_block_tags` each document's inline `<style>` blocks for these names
  used as *element selectors* (`w { }`, `pagebreak.new:after {}`; `.st`/`#w` class/id
  selectors do not protect), and protected names are skipped for the whole book: styled
  formatting can never be silently destroyed.
- **`--prune-missing-resources`**: remove references to files the archive does not
  contain (RSC-007/PKG-010): dead `<link>` elements, anchors' `href` to absent files
  (the anchor and its text stay), absent `<img>` sources (replaced by their escaped
  alt text when they carry one, dropped otherwise), the media elements' missing
  references (`audio`/`video`/`source` `src`, video `poster`, `object` `data`, SVG
  `image` `href`/`xlink:href`: the attribute is removed and the element stays, because
  those elements' fallback content is text the author wrote), and orphaned non-spine
  OPF manifest `<item>` declarations. Spine documents are never pruned: a missing spine document is
  a damaged fragment for the audit's spine-integrity check, never a silent drop. The
  shared href resolver decodes the five predefined XML entities and numeric character
  references before the fragment split (an attribute value arrives escaped:
  `href="K&amp;C.png"` names the entry `K&C.png`), and the OPF matchers accept a
  namespace prefix (`<opf:item>` declares exactly what `<item>` does). The manifest
  existence check resolves the href the way the resolver does (unquoted, normalized)
  and compares it against the layout the OPF text is written in: when
  `--encode-url-spaces` is renaming entries, the prune runs ahead of the reference
  rewrite and reads pre-rename hrefs, so it checks against the pre-rename archive
  (a raw-space href judged against renamed spellings would prune live spine
  documents). The spine protection is derived from the very text the prune reads,
  never snapshotted earlier: `--fix-ids` may have renamed item ids and spine
  idrefs ahead of it in the OPF pipeline, and a guard describing the old spelling
  protects nothing. The prune also drops OPF guide `<reference>` elements naming the
  files it confirmed absent (`prune_guide_refs_to`), the same href-edge sweep the stub
  cascade and the shell prune run beside their id-edge rewrites: a left-behind
  reference would read OPF-031 + RSC-007, errors the prune itself manufactured. In a
  run that also drops stub documents, the existence set (`anchor_present`) excludes
  the dropped files, so a surviving document's link into a dropped stub is stripped
  here with its anchor text kept instead of dangling.
- **`--strip-dead-font-faces`**: drop every `@font-face` block in a stylesheet whose
  `url()` references ALL miss the archive (RSC-007 raised from CSS url():
  ebook-convert azw3->epub carries the source's font declarations without the font
  payloads, filling `page_styles.css` with `url(styles/XXXXXXXXXXXXXXXX)` placeholders
  the manifest prune cannot answer, because the OPF never declared the fonts). The
  font never loaded, so the fallback rendering is what the file already does and
  dropping the block is rendering-neutral. One live url() keeps the whole block; a
  scheme, query, fragment, raw-space, or url()-less (`local()`-only) reference also
  keeps it (never guessed at: the first `#`/`?` starts fragment/query, so a
  query-carrying url whose path portion exists is a live reference), as does any
  block the flat-brace matcher cannot read exactly (nested braces). Resolution walks
  the shared href resolver; XML comments/CDATA and plain CSS comments are never
  rewritten (a commented-out block is invisible to the oracle, and dropping it would
  be a byte change another flag's gain could carry into an applied candidate; the
  span check is an intersection over the whole match, because a `}` inside a comment
  truncates the flat-brace match and a start-keyed drop would leave comment garbage
  in the stylesheet). Runs on `.css` entries only.
- **`--declare-missing-items`**: the RSC-008 inverse of the prune: add the manifest
  `<item>` declarations the OPF never wrote for files the archive carries and the
  book references: content `<img src>` and `<link href>` targets, the media
  references (`audio`/`video`/`source` `src`, video `poster`, `object` `data`, SVG
  `image` `href`/`xlink:href`, in markup and in `.svg` files), bare-string CSS
  `@import "..."` targets beside the `url()` resources (inline `<style>` blocks and
  stylesheet entries), and OPF guide `<reference href>`s. NCX `<content src>` targets are not part of this census. The
  referencing elements are untouched; only the OPF grows. Deterministic: targets in
  sorted order, ids `bindery-dN` (`_`-prefixed until free), media types from a
  blessed extension map only (anything else is skipped rather than guessed, because a
  wrong media type would trade RSC-008 for a fresh OPF-029), and no `<itemref>` is
  ever written, so the spine is untouched. An itemref with no matching manifest item
  is deliberately NOT repaired here (which file that idref meant is underdetermined,
  and guessing could weld a foreign document into the spine), nor is a referenced
  file that is itself absent from the archive (that is the prune's class, or a
  re-source). The insertion point is the manifest close tag however it is spelled:
  prefixed (`</opf:manifest>`) or whitespace-carrying (`</manifest >`) declare too; a
  package whose manifest never closes is not repaired.
- **`--strip-broken-anchors`**: strip `href` attributes that cannot resolve, keeping
  the anchor text byte-for-byte. A `#fragment` the target document does not define
  (RSC-020 "fragment identifier not defined", RSC-012 "points to the wrong element")
  is removed from the anchor; NCX `<content src="doc#frag"/>` and OPF guide
  `<reference href="doc#frag">` fall back to the document target, keeping navigation
  at document precision: the fragment is never re-pointed at a guessed sibling
  document, because a drifted id (Mobipocket `filepos` anchors after a converter
  re-split) may exist nowhere. The guide has its own fragment pass because it is not
  a content document: its broken fragment stays hidden while the target carries its
  own broken links and surfaces only once the pass fixes them. When the NCX
  fragments strip, the always-on playOrder pass re-runs on the final navMap:
  distinct fragments that collapsed onto one document would otherwise violate the
  same-target-shares-one-value contract the pass had just validated. A target wholly
  absent from the archive is left for the spine-integrity report. href values
  carrying a scheme no reader resolves (`kindle:embed:`, `file:`, ...) are stripped
  under the same flag; the resolvable set is fixed (`http`, `https`, `mailto`) and
  extends only with a named finding. Fragments are compared after the decode chain
  the href resolver applies to paths (XML entities, then RFC 3986 percent-decoding),
  so a valid link to a non-ASCII id (`href="#caf%C3%A9"` naming
  `<h2 id="café">`) is kept, not stripped. A link whose target is an
  `<a name="x">` anchor does not strip: before the census, such anchors gain
  a matching `id` when the value is a valid XML name that no existing id or
  already-converted name claims, so the link keeps resolving (issue #179:
  Word's HTML export names every note anchor this way). On EPUB 3 the
  obsolete `name` attribute drops in the same edit; EPUB 2 keeps both
  spellings. A name that cannot convert keeps the plain behavior: its
  inbound hrefs strip as unresolvable.
- **`--prune-dangling-ncx-targets`**: remove NCX `navPoint`/`navTarget`/`pageTarget`
  elements whose `<content src>` names a document the archive does not contain
  (RSC-007 raised from toc.ncx). This is the class the prune flag cannot reach
  (`--prune-missing-resources` prunes manifest items whose FILE is absent; a producer
  that drops the document without declaring it leaves no item) and the class hand
  removal breaks (every surviving playOrder then reads as starting at 2, and naive
  renumbering splits the navPoint/pageTarget same-target contract). The rule is
  node-exact: a navPoint dies when its OWN target document is absent; a dead node
  whose whole subtree dies with it is removed as one element, and a dead node above
  surviving descendants is spliced (its tags, label, and dead `<content>` go; the
  children are re-homed one level up), because dropping live navigation to repair a
  dead label is no repair. Scheme URLs, bare fragments, comment-hidden elements, and
  contentless nodes are never touched, and the token walk tracks the navMap/pageList
  containers: an unbalanced walk (a stray close, a wrapper crossing a node's span)
  aborts the pass unchanged, and so does a prune that would EMPTY a container. The
  NCX requires navPoint+/pageTarget+, an empty navMap is itself one RSC-005, and
  trading a wholly dead TOC for no TOC is the manual list's call. When the prune
  fires, the always-on playOrder pass re-runs on the final navMap (the same
  contract-gated re-sequencing the fragment strip uses), so the rescue is one gate
  pass.
- **`--encode-url-spaces`**: repairs raw-space URLs two ways. The reference half
  percent-encodes raw spaces in reference attribute values (`src`, `href`,
  `poster`, `data`) across the package (OPF manifest, NCX `content src`, content
  documents): a URL with a literal space
  is not a valid URL (RSC-020 "not a valid URL") and unresolvable on strict readers;
  the encoded form denotes the same file and renders identically. The rename half
  renames archive entries whose names carry raw spaces to their underscore spellings
  and rewrites every reference to them (OPF, NCX, content `src`/`href`, SVG files,
  stylesheet `url()` and bare-string `@import`, and existing rootfile paths),
  clearing PKG-010: underscore, never percent-encoding, because epubcheck
  decodes references before entry lookup (a both-sides-%20 spelling breaks
  lookups). Ambiguous renames (a target that already exists, two names converging, a
  duplicated entry name) are refused per entry. An archive with non-UTF-8
  content or a non-UTF-8 reference document keeps its entry names. Unrelated
  XML sidecars do not block renames. Renaming updates matching paths in an
  existing container and preserves all renditions in order. Creating a container
  still requires `--fix-container`. `[` and `]` in a renamed spelling are
  percent-encoded in the rewritten reference: a raw bracket is not a legal URL
  character (RSC-020 "Illegal character in path segment"), and epubcheck decodes
  before lookup, so the encoded form resolves to the raw-spelled entry. Both halves
  rewrite only attributes inside real start tags and processing instructions, never
  comments, CDATA, or text: a book that teaches HTML carries `href="a b.htm"` in
  its display text, and a bare attribute regex pairs the phantom quote with the
  next real markup quote, corrupting that tag. Scope stays fixed to the space
  character: extend only with a named epubcheck finding. The delimiter and bracket encodes run after the rename rewrite and resolve against the output layout, so an entry carrying both a space and a raw `#` composes cleanly: the reference is rewritten to the renamed spelling, then the `#` is percent-encoded (`Ch #01.xhtml` -> entry `Ch_#01.xhtml`, reference `Ch_%2301.xhtml`).  The rename rewrite tries the whole reference as a path when the
    fragment split misses, and the undeclared-resource census reads the
    pre-rename layout, so a percent-encoded reference to a raw-space file
    resolves and declares (the raw-space reference itself stays skipped:
    that is the encode family's repair target, never a guess; membership
    compares percent-decoded spellings on both sides, never twice).
- **`--fix-container`**: generate `META-INF/container.xml` at the located OPF when the
  container is missing, unparseable, or names a file the archive does not contain. This is the
  gateway defect: epubcheck stays fatal while the OPF is unfindable, so no other repair can be
  gate-accepted on such a book. The generated file is byte-deterministic (a fixed template plus
  the OPF path; the entry's timestamp is the constant epoch), and a healthy container is never
  touched unless a declared rendition is renamed. In that case only the affected
  `full-path` attributes are updated, preserving the selected package and any alternate
  renditions.
- **`--fix-media-types`**: normalize wrong manifest `media-type` declarations (OPF-029: a
  file's bytes do not match the declared type). The expected type comes from the extension,
  and the rewrite fires only when the file's magic bytes at offset 0 confirm the extension
  (jpg, jpeg, png, gif; and the CSS-007 font slice: `ttf`/`otf`/`woff`/`woff2` whose
  declared type is not the exact `font/*` spelling are rewritten to it when the
  magic bytes confirm the extension; `font/*` is blessed on both package versions, so no
  version gate is needed; `.eot` is never touched, epubcheck rejects EOT as a font src
  however it is declared): a PNG renamed `.jpg` keeps its wrong-but-consistent
  declaration rather than gaining a worse one. The ordinary edit changes only the media-type
  value and preserves its quote style. For RSC-032, a manifest item declared
  `application/octet-stream` with no extension or an `.unknown` extension is renamed when
  its signature identifies JPEG, PNG, or GIF. The manifest declaration and references
  follow the new entry name, including stylesheet URLs, inline CSS, and SVG references.
  Inline style attributes and style blocks, including CDATA wrappers, follow
  confirmed renames. CSS comments and XML comments keep their original text.
  Duplicate source entries or manifest declarations, destination collisions, and non-UTF-8
  reference documents refuse the image rename. Files absent from the archive belong to
  `--prune-missing-resources`. The font half's gain sits
  on the INFO axis the counts do not measure, so the flag rides `no_worse`.
- **`--fix-cover`**: repair dangling EPUB2 cover wiring (the cover-wiring ruling's
  deterministic half). A `<meta name="cover" content="X">` whose `X` names no manifest id is
  re-pointed at the one image item that the producer's own statements name: `X` read as an
  href, then the OPF guide's `<reference type="cover">`. When one of them names a page, the
  single image that page shows is used, and the page itself never is. A statement that names a
  declared file without settling on one image leaves the meta unchanged. The meta is removed
  only when no statement names a declared file. A meta whose id names a page in the manifest
  moves to the single image that page shows, and stays when there is not exactly one. Any
  other meta whose id exists in the manifest is never touched here, even when the item's
  file is absent: that class belongs to `--prune-missing-resources` and its edge completion.
  The EPUB3 `properties="cover-image"` slice is audit-only by ruling. A cover meta whose
  `content` attribute is spelled before its `name` has the two moved to the attrs region's
  end in name-then-content order (some readers, the Nook notably, only recognize the cover
  when `name` comes first). The swap accepts either quote style, preserves unrelated
  attributes, and counts only tags that survive. Cover wiring is invisible
  to epubcheck, so the flag rides `no_worse`, with the `partial` rule intact.
- **`--fix-ncx-ref`**: wire a spine that carries no `toc` attribute onto the manifest's
  single `application/x-dtbncx+xml` item: the `<spine toc="id">` reference tells readers
  which NCX renders as the table of contents. Exactly one NCX item with an id is required;
  two make the wiring ambiguous and zero make it impossible, and either leaves the spine
  untouched. A missing spine is skipped, and a self-closing spine stays self-closing.
  Commented-out markup and attributes such as `data-id` do not count as declarations.
  A spine already carrying `toc` is never touched, even when it points nowhere
  (that class belongs to the dangling-edge machinery). The wiring is invisible to epubcheck:
  the flag rides `no_worse`.
- **`--dedupe-opf-entries`**: remove the OPF's duplicate declarations, all but the first in
  document order: a manifest `<item>` whose `href` appears twice, or a spine `<itemref>`
  whose `idref` repeats in the same spine. Different spines are processed independently;
  the flag does not remove any spine container. Only self-closing `<item .../>` elements
  are removed (the spec's only
  legal shape), ids and fallbacks and cover metas naming the first copy keep resolving, and
  the gate plus the spine veto guard the edges (a removed duplicate that was some
  reference's only declaration reads as a regression, not a repair). The change is invisible
  to epubcheck: the flag rides `no_worse`.
- **`--strip-empty-identifiers`**: remove `<dc:identifier>` elements with no text, in both
  the close-tag and the self-closing shape. The element named by the package's
  `unique-identifier` is never removed (stripping it would break the wiring), and identifier
  VALUES are never edited: the dc: metadata carve-out stands, this removes only the empty
  shells. The removal is invisible to epubcheck: the flag rides `no_worse`.
- **`--fix-spine-mimes`**: normalize the media-type of spine-carried HTML documents to
  `application/xhtml+xml`: an item the spine carries whose href names an
  `.xhtml`/`.html`/`.htm` file but declares another media-type reads as non-HTML to most
  readers, which refuse to render it. The rule is narrowed to the safe slice (only
  HTML-shaped by suffix are re-typed; a genuinely non-HTML spine item is never
  mislabeled), the spine order and ids and files are untouched, and the change is invisible
  to epubcheck: the flag rides `no_worse`.
- **`--fix-unique-identifier`**: wire the OPF-030 dangling unique-identifier: when
  `<package unique-identifier="X">` names an id no element carries, the id X is
  written onto the first `dc:identifier` start tag. The dc: values are never touched,
  and the repair predicts the post-wiring uid for the always-on NCX sync (the broken
  wiring was masking the dtb:uid comparison; one run wires the OPF and aligns the NCX
  instead of surfacing NCX-001 for a second run). Refuses to guess: an absent or
  empty attribute, a non-NCName id, an already-wired OPF, no `dc:identifier` element,
  or a first identifier that already carries an id. The multi-OPF leftovers whose
  failing OPF is a stale non-rootfile are unreachable by construction (only the
  located rootfile is repaired).
- **`--fix-comment-double-hyphen`**: replace `--` inside XML comments with an en-dash
  (RSC-016: "The string `--` is not permitted within comments", a fatal: the book parses in
  lenient readers and never passes epubcheck). The edit is confined to comment bodies:
  text nodes are never touched (a `--` in character data is legal XML), CDATA sections are
  never touched, and each comment's `-->` terminator stays intact. An unclosed comment is a
  different fatal class and is left alone. It applies to content documents, the NCX, and
  the OPF alike, and every replaced sequence is counted.
- **`--fix-svg-dup-ids`**: rename duplicate `id` values inside standalone `.svg`
  entries (old calibre 0.8.x SVG page renders repeat glyph ids within one document).
  The first occurrence keeps its name; every later one gains `_2`, `_3`, ... in
  document order (prefixed with `_` until the name is free). Internal
  `xlink:href="#x"` / `url(#x)` references are deliberately never rewritten: they
  already resolve to the first definition under every reader's first-match lookup, so
  first-keeps-id preserves exactly what rendered. The id attribute is read by the
  sequential walker, so an `id=` inside another attribute's quoted value is never a
  duplicate seed. Scope is standalone `.svg` entries
  only; duplicate ids in the content documents themselves are the separate
  `--fix-duplicate-ids` flag.
- **`--fix-duplicate-ids`**: the same first-keeps-name rename for duplicate `id`
  values in the content documents (RSC-005 "Duplicate id" on `.xhtml`/`.html`
  carriers). The first occurrence keeps its name, so every reference to the name
  (internal `href="#x"` anchors, CSS `#x` selectors, cross-document and NCX fragment
  references) still resolves exactly as before, to the first definition: under a
  duplicate id the target was ambiguous anyway, and first-match is what readers
  actually did. The later duplicates gain `_2`, `_3`, ... and lose whatever invalid
  double-styling the second definition carried; the book keeps the styling it could
  render deterministically. Commented-out and CDATA-hidden tags do not count: they
  are invisible to epubcheck's parser and to every reader, and counting them would
  rename the real definition away from its name, dangling every fragment that
  referenced it.
- **`--fix-cdata-terminator`**: complete a truncated CDATA-terminator comment in an
  inline `<style>` block: `/*]]>` becomes `/*]]>*/` (a comment-wrapped CDATA block
  whose closing `*/` the converter dropped; epubcheck's CSS parser reads the dangling
  `/*` as an unterminated comment and answers CSS-008 'Premature end of file' once per
  affected document). Deliberately narrow: only the malformed-terminator token class,
  inside `<style>` blocks only; invalid CSS properties and selectors stay unfixed
  (renderers degrade gracefully), stylesheet FILE entries are not touched, and a
  closer that already sits intact (possibly after whitespace) is left alone.
- **`--fix-misnested-inline`**: rewrite the Mobipocket drop-cap mis-nest
  `<i><b>X</i></b>` to `<i><b>X</b></i>` (em/strong variants and either tag order
  included). Only the both-open-then-reversed-close shape is rewritten: any match is
  XML fatal, and swapping the closers is the unique well-formed form carrying the same
  two spans over the same text. The shape is bounded: bare start tags, a
  shared text of 1 to 64 characters, and at most 8 punctuation characters
  between the reversed closers. The variant where a short punctuation run sits
  between the reversed closers (`<i><b>xile</i>,</b>`) is covered: the punctuation
  survives outside both spans, byte-preserved. A letter run between the closers
  (`<i><b>S</i>ome</b>`, where `<b>` spans `Some` and `<i>` only `S`) is refused: which
  span keeps the letters has no deterministic answer. Same-tag pairs, attribute-bearing
  starts, and markup crossing the run are untouched.
- **`--fix-stray-close`**: remove an end tag whose element has no open start tag
  anywhere above it (the stray extra `</div>` on a shell page, which cascades into
  'body must be terminated by the matching end-tag'). The rule is deliberately narrower
  than a nesting repair: a close is removed only when NOTHING by that name is open, so
  a merely mis-nested pair (`<div><span></div></span>`) is left exactly as written
  (its `</span>` still has an open frame and is never misread as stray). The
  self-closing check runs before the raw-text skip, so a self-closed
  `<script src="a.js"/>` opens no frame and never sends the walk leaping to a
  later `</script>` (issue #48: the leap deleted the closers of every start tag
  between, `</body>` included); raw-text elements (`script`, `style`) are skipped to
  their end tag so JS/CSS text is never read as markup; the walk stops at an unclosed
  comment or CDATA opener, where the parser stops reading markup too.
- **`--fix-unclosed-inline`**: two shapes that always stop the parser. A formatting
  element (`b`, `i`, `em`, `strong`, `u`, `s`, `span` and the like, never `a`) still open
  when its block ends gets its end tag there: `<p><b>Text</p>` becomes
  `<p><b>Text</b></p>`. One that crosses its only block (`<i><p>Text</i></p>`) has its
  start tag moved inside that block, so the same text keeps the same formatting; it must
  carry no id and hold nothing but the block. The whole document is left untouched when
  a matching end tag appears later (the span may have been meant to run on), when the
  open element holds a block, or when any other element is crossed or left open. It
  runs before `--fix-stray-close`, which would remove that later end tag.
- **`--wrap-bare-xhtml`**: put an XML declaration, DOCTYPE, `<head>` and `<body>` around
  a manifest `application/xhtml+xml` file that opens directly with body markup. The
  DOCTYPE is XHTML 1.1 below EPUB 3 and `<!DOCTYPE html>` from EPUB 3. The title is the
  document's table-of-contents label, then the package title, then `Unknown`. A file that
  opens with text, or carries any `html`, `head`, `body` or `frameset` tag, DOCTYPE or XML
  declaration, is left alone. The test reads the source text before the core pass, whose
  prolog fix would drop leading text.
- **`--fix-unterminated-attr`**: close an attribute value left open to the tag's own
  `>` (`<p class="footnote>` -> `<p class="footnote">`; the parser swallows prose into
  the value until the next quote, meets a `<`, and dies with the RSC-016 fatal "the
  value of attribute ... must not contain the '<' character"). Three guards keep it off
  legal `>`-bearing values: the value is one bare word, the `>` must be followed by no
  quote before the next `<` (a real multi-line value closes quote-first), and only
  double-quoted values are judged. It runs before the other tag-shape readers, which an
  open value otherwise lies to.
- **`--fix-unbound-prefix`**: bind a prefix the OPF never declares in scope inline on
  the element that uses it (the Calibre embed scar, in two shapes: one dc:
  element carrying `ns0:scheme` while the `xmlns:ns0` declaration sits on a sibling, out
  of XML scope; and a writer build that self-declares
  `xmlns:dc` on every dc: element but one, so that element's own name dies with the
  RSC-016 "prefix is not bound" fatal). Either scar makes the whole package
  unparseable, which also costs OPF-030 on the unique-identifier and masks the NCX-001
  comparison. The declaration is inserted on the user (element name or attribute
  alike), the shape the file's own healthy siblings already use. The URI is
  evidence-based, never guessed: the same prefix declared elsewhere in the document
  with every declaration agreeing, or the use site's own namespace under an
  OPF-namespaced package (the OPF namespace for a Dublin Core element's attributes,
  the canonical EPUB 2 `opf:scheme` shape; the DC namespace for a literal `dc:` element
  name); anything else refuses the document untouched. Scope is tracked
  with a lenient element stack over a comment/CDATA-aware tokenizer, so declarations
  that genuinely cover a use satisfy it without an edit and clean documents are
  byte-identical. Runs on the OPF only: content documents have the
  invalid-attribute drop (`--strip-bad-attrs`) for the same defect class.
- **`--fix-package-version`** fixes OPF-001 for known version spellings.
  The real package attribute changes from `1.0` or `2.0.1` to `2.0`, or
  from `3.1` to `3.0`. A missing, ambiguous, or unknown version is left alone.
- **`--fix-container-version`** sets the existing container's root version to
  `1.0` if it is missing or reads `2.0` and the declared package exists.
  All rootfile paths, types, and ordering are preserved.
- **`--dedupe-guides`** keeps the first direct EPUB 2 guide block when every
  such block is byte-for-byte identical. Conflicting guides are left alone.
- **`--rewire-package-uid`** points a missing or dangling package UID at its sole
  nonempty Dublin Core identifier when the identifier already has a valid ID.
  Duplicate IDs, ambiguous identifiers, and encryption metadata block the edit.
  The NCX UID sync reads the same repaired identifier.
- **`--recover-uid-from-ncx`** restores a missing or empty package `<dc:identifier>`
  from the sole associated NCX document's `dtb:uid` meta value verbatim. Existing
  nonempty identifiers are never replaced. Archives with encryption or signature
  descriptors, multiple container rootfiles, multiple NCX candidates, conflicting
  spine `toc` references, duplicate IDs, or blank/control-character UID values are
  left untouched.
- **`--fix-ncx-structure`** completes deterministic NCX navigation wiring: adds
  `version="2005-1"` when missing on `<ncx>`, assigns deterministic unique IDs to
  `navPoint`, `pageTarget`, and `navTarget` elements missing one, renames unreferenced
  duplicate NCX IDs (first occurrence keeps its name), inserts a missing `dtb:uid` meta
  into `<head>` when a unique OPF identifier is known (refusing conflicting multiple
  `dtb:uid` metas), and repairs a missing, dangling, or non-NCX `<spine toc>` attribute
  when the manifest declares exactly one NCX item. Chapters are never reordered and
  ToC labels are never synthesized.
- **`--normalize-media-types`** verifies manifest member bytes and updates mismatched
  `media-type` declarations for content-proven well-formed XHTML (including
  extensionless and non-spine items declared as `text/html` or generic XML/text/binary),
  conclusive PNG/JPEG/GIF raster bytes even when the file extension is stale (without
  renaming files), and nonpreferred legacy font MIME types on unobfuscated fonts.
  Fallback-chained items, external URLs, obfuscated/encrypted fonts, and malformed HTML
  stay untouched. Runs under the `no_worse` bar.
- **`--fix-ocf-hygiene`** removes unreferenced manifest items targeting reserved OCF
  paths (`mimetype`, `META-INF/*`) while keeping archive entries intact, omits genuinely
  empty optional ZIP directory entries (`PKG-014`), and strips an erroneous leading `/`
  from `META-INF/container.xml` `rootfile full-path` attributes when the relative path
  uniquely names an existing archive entry. Runs under the `no_worse` bar.
- **`--fix-version-grammar`** removes redundant EPUB 3 OPF attributes on EPUB 2
  packages (`properties="cover-image"` when `<meta name="cover">` already names that
  item, and `page-progression-direction="default"` on `<spine>` while preserving
  non-default `rtl`/`ltr`), and recovers a missing or unrecognized `<package version>`
  (never OEB 1.x) only when package structure unanimously proves `2.0` or `3.0`.
- **`--prune-package-self-refs`** removes manifest items whose empty, fragment-only,
  or explicit href leads back to the OPF. The item must carry no references or
  role attributes. The actual package entry and container rootfile remain intact.
- **`--prune-missing-css-imports`** removes active local `@import` statements
  in standalone CSS when their relative target is absent. Quoted and `url()`
  targets resolve with CSS and URL escapes decoded. Working imports, external
  URLs, comments, imports that may establish layers, and following bytes stay.
- **`--fix-css-syntax`** closes provably unterminated CSS blocks at EOF (in
  standalone `.css` files and inline `<style>` blocks) when tokenization is
  otherwise clean and the trailing declaration is complete, and normalizes
  malformed initial UTF-8 `@charset` declarations in standalone stylesheets to
  `@charset "utf-8";`. Unterminated strings, comments, or `url()` tokens, stray
  closing braces, non-UTF-8 charsets, and truncated declarations stay untouched.
- **`--fix-legacy-css`** (EPUB 2 only, `no_worse` bar) normalizes provably
  equivalent legacy EPUB 2 CSS constructs in standalone stylesheets, inline
  `<style>` blocks, and inline `style` attributes:
  `::before`/`::after`/`::first-line`/`::first-letter` to
  single-colon, CSS3 named colors outside CSS 2.1's 17-color table to exact hex
  in color properties, redundant `currentColor` in `border`/`outline`
  shorthands, unreferenced prefixed `@namespace` rules, and obsolete CSS Fonts
  Level 4 descriptors inside `@font-face`. The contents of `url(...)` are never
  read as color names, and `currentColor` stays when `!important` would be the
  only thing left.
- **`--fix-css-images`** recovers missing local image URLs in `background`,
  `background-image`, `list-style`, and `list-style-image` (standalone CSS,
  inline `<style>`, and `style` attributes) when a unique archive image shares
  the basename, or replaces only the absent `url(...)` with `none` so
  multi-layer alignment and fallback values survive. Also strips provably dead
  `@font-face` blocks inside inline `<style>` blocks. Live undeclared assets,
  remote URLs (protocol-relative `//host/...` included), `mask`, `filter`, `cursor`, `content`, and unsupported image
  functions stay untouched.
- **`--fix-svg-casing`** (`no_worse` bar) restores recognized camelCase SVG
  element and attribute names in SVG namespaces (both standalone `.svg` files
  and inline `<svg>` subtrees) and normalizes a single non-lowercase
  `<meta name="VIEWPORT">` tag on EPUB 3 fixed-layout XHTML documents when
  explicit `width` and `height` dimensions are already present. Lookalikes in
  non-SVG namespaces, canonical attribute collisions, scripted documents,
  CSS-selected names, and ambiguous multiple viewport records stay untouched.
- **`--fix-lang-dir`** (`no_worse` bar) repairs version-aware XHTML/SVG
  language-attribute and `dir`-value inconsistencies: lowercases case-only
  invalid `dir` values (`ltr`/`rtl` on EPUB 2; `ltr`/`rtl`/`auto` on EPUB 3),
  removes empty disallowed `xml:lang=""`/`lang=""` on EPUB 2 when no ancestor
  sets a language to reset, promotes valid bare `lang` to `xml:lang` on
  EPUB 2, and synchronizes paired `lang`/`xml:lang` on EPUB 3 when one value
  is valid BCP 47 and the other is empty. Intentional language resets,
  conflicting populated pairs, scripted documents, and CSS-selected attributes
  stay untouched.
- **`--fix-nested-lists`** attaches malformed direct-child `<ol>`/`<ul>`
  sub-lists inside another list to their immediately preceding `<li>` sibling
  by moving `</li>` past the consecutive sub-list run, preserving attributes,
  comments, IDs, and numbering. Orphan sub-lists, self-closing `<li/>`,
  scripted documents, and stylesheets with structural list selectors or CSS
  list counters are refused.
- **`--fix-legacy-attrs`** (`no_worse` bar) repairs narrowly invalid legacy
  attributes and safe EPUB 2 `<wbr/>` elements: removes `target` on non-link
  `<a>` elements or EPUB 2 `<a>`, removes invalid `is` attributes on EPUB 2
  and non-hyphenated `is` on static EPUB 3, removes `xsi:*` schema hints on
  XHTML nodes, normalizes `<meta name="Adept.resource" value="...">` to
  `content="..."` (refusing conflicting values), drops EPUB 2 `<wbr/>` only at
  whitespace, punctuation, or element boundaries, and removes
  `<body link/vlink/alink>` only when the document contains no links. Scripted
  documents, foreign namespaces, code elements, word-break-sensitive tokens,
  and any attribute or `<wbr/>` a stylesheet selects (external or inline) stay
  untouched.
- **`--fix-missing-scripts`** recovers a local `<script src>` pointing to an
  absent archive member by repointing when a unique `.js`/`.mjs` member shares
  the basename elsewhere in the archive, or removes the element only when it is
  strictly empty, executable JS/module, carries no `id`/`xml:id`/`role`/
  `integrity`/`nonce`, no fallback content, no comments, and no remote or
  ambiguous URL. On EPUB 3, re-evaluates `properties="scripted"` through
  `prune_stale_scripted`, reading each document as the whole run leaves it and
  considering only documents this flag removed a script from.
- **`--fix-charset-encoding`** (`no_worse` bar) transcodes standalone `.css`
  files with verified UTF-16 BOMs or declared legacy single-byte `@charset`
  encodings (`iso-8859-1`, `windows-1252`, `latin1`, `us-ascii`) to UTF-8 with
  round-trip verification (refusing ambiguous non-ASCII UTF-8 bytes under
  legacy labels and never emitting U+FFFD), and reconciles stale legacy
  `<meta charset>` / `<meta http-equiv="Content-Type">` labels in verified
  UTF-8 XHTML documents to `utf-8`.
- **`--fix-unterminated-entities`** runs before bare-ampersand escaping to
  recover unambiguous legacy HTML named entities missing a trailing `;` at safe
  boundaries in text and non-URL attributes, converting them to XML-valid
  numeric references or XML predefined entities. Refuses DTD internal subsets,
  protected spans, `<script>` and `<style>` contents, word prefixes
  (`&nbspworld`), `=`-followed references in text or attributes, and URL query
  strings.
- **`--normalize-epub2-nfc`** (EPUB 2 only, `no_worse` bar) applies Unicode NFC
  canonical normalization strictly to verified XHTML prose text nodes, safe SVG
  `<text>`/`<tspan>`/`<title>`/`<desc>` elements, and human-readable OPF Dublin
  Core metadata (`dc:title`, `dc:creator`, `dc:subject`, `dc:description`,
  `dc:publisher`, `dc:contributor`), preserving identifiers, hrefs, code/pre,
  scripts, styles, comments, CDATA, entity syntax, and leading combining marks.
  The rewritten metadata is canonically equivalent to the original, which is why it
  is an approved exception to the Dublin Core rule.
- **`--fix-uri-refs`** (`no_worse` bar) percent-encodes disallowed literal RFC
  3986 path characters (`{`, `}`, `|`, `^`, `` ` ``, `\`, `<`, `>`, `"`) in
  local OPF, NCX, XHTML, SVG, and CSS references when the archive member
  uniquely exists and decoding preserves the exact path, and recovers clearly
  malformed external `<a href>` destinations when the visible label
  independently corroborates the exact address (email-as-HTTP to `mailto:`, or
  swept-up trailing sentence punctuation omitted by the visible URL label).
- **`--rename-case-collisions`** separates case-colliding archive paths when each
  member and its exact-case reference routes are unambiguous. The new paths
  avoid existing names case-insensitively. Each payload, manifest ID and
  spine position stays. Unsupported reference carriers, conflicting paths,
  and ambiguous spellings are left for manual review.
- **`--normalize-zip-compression`** repacks readable non-OCF members into Deflate
  and adjusts the required ZIP extraction version. Member names, order, and
  uncompressed bytes are preserved. Stored and Deflated members keep their method.
- **`--transcode-xml-utf8`** converts the selected OPF or XHTML content from an
  explicit ISO-8859-1 or Windows-1252 declaration to UTF-8 when decoding round-trips.
  It preserves the decoded characters and updates the declaration. Conflicting
  BOMs and non-ASCII data that also decodes as UTF-8 are left for review.
- **`--fix-doctype`**: replace a content document's DOCTYPE when it differs
  from the form its package profile expects. EPUB 3 expects `<!DOCTYPE html>`
  (an XHTML 1.x public doctype is a spec violation); EPUB 2's OPS content
  docs are XHTML 1.1, so an XHTML 1.0 doctype, or a bare `<!DOCTYPE html>`,
  is replaced with the XHTML 1.1 declaration. An unknown package version
  licenses nothing. A whitespace-variant of the expected form is a no-op. An ABSENT
  DOCTYPE is legal in both profiles and is left alone. Markup in comments and
  CDATA is ignored. A DOCTYPE is never
  inserted: readers tolerate its absence, so insertion would not converge. A
  DOCTYPE carrying an internal subset is never touched (the subset declares
  entities; swapping it changes what the parser resolves). An unterminated
  declaration refuses: a `<` at bracket depth 0 before any `>` means the true
  end is unknowable and the span must not swallow the next tag.
- **`--prune-invalid-guide-refs`**: remove guide `<reference>` elements whose
  target is declared in the manifest but is not an OPS content document
  (OPF-032; a guide block pointing cover/thumbimage references at JPEGs is
  the dominant fingerprint). The guide is furniture, so removal is
  content-neutral. A reference to a file that neither the manifest nor the
  archive holds (OPF-031 with RSC-007) is removed as well, unless a file of the
  same name sits elsewhere in the book. A file that is present but undeclared is
  declare-missing's lane and is left alone, as are external schemes and
  references with no href at all. Both element shapes are removed: self-closed
  and the paired `<reference>...</reference>`. Every guide prune also removes a
  guide that lost its last reference, because an empty one is invalid.
- **`--fix-item-properties`**: the OPF-014 inverse of the attribute scrub:
  declare what the document contains instead of stripping it. A whole-book
  census reads actual markup in each content document (`scripted` from a
  classic or module script, a script processing directive such as an import
  map, a `<form>`, or a standardized event attribute; `svg` from an embedded
  `<svg>`; `mathml` from a `<math>`;
  `switch` from an `epub:switch` element, any namespace prefix;
  `remote-resources` from HTTP(S) in a `src` or `<link href>` attribute or
  a CSS `url()` in a style attribute or element)
  and merges the tokens into the owning manifest item's `properties`
  attribute, sorted and deduplicated. Data blocks, comments, and displayed
  examples do not trigger a declaration. The insertion branch appends the
  attribute before a self-closed item's solidus, never after it. EPUB 3
  packages only: on EPUB 2 the `properties` attribute is itself illegal
  (the oracle demands it and forbids it at once), so those carriers refuse
  and stay measured. A declared standalone SVG item can gain `scripted`
  from its own markup. The `svg` token still marks embedded SVG.
- **`--prune-stale-scripted`** removes only the `scripted` property of an
  EPUB 3 manifest item whose XHTML or SVG is readable and provably inert.
  JSON data blocks are inert. Scripts, forms, event handlers, embedded
  documents, and ambiguous content keep the property. Other tokens remain.
- **`--fix-svg-xlink`** adds the standard XLink namespace declaration to a
  standalone SVG root when actual markup has an unbound `xlink` prefix.
  It leaves existing bindings and target references intact and skips
  conflicting bindings or other XML errors.
- **`--strip-presentational-attrs`**: strip the deprecated presentational
  hints the XHTML 1.1 DTD rejects wherever they appear: `align`,
  `valign`, `border`, `bgcolor`, `vspace`, `hspace`, `compact`
  (element-agnostic presentation), body's `link`/`vlink`/`alink`/`text`/
  `background` color family (body-scoped: `link` on anything but `<body>`
  is a different attribute class and survives), `type` on the list
  elements (legal, and load-bearing, on `style`/`link`/`script`, which
  are never touched), and the Amazon `data-AmznRemoved` scraper junk.
  Ruled caveat (the maintainer's decision, 2026-11-04): these are
  presentational hints, and readers that honor them render differently
  after the strip (`bgcolor` stops coloring, `align` stops centering). The
  edit is anchored to real start tags, attribute-counted, and never touches
  CDATA or comments.
- **`--repoint-missing-paths`** recovers unresolved local document, image,
  stylesheet, and direct audio or video references in content, and document
  references in NCX. It requires one exact archive basename or, when there
  are no exact matches, one case-insensitive basename. It checks the target
  type and verifies a fragment in the recovered document before preserving
  it. Working links, external links, ambiguous matches, and documents with
  a base override are left alone. Recovery runs before resource and NCX
  target pruning.
- **`--repoint-moved-fragments`** changes a content hyperlink whose
  document exists but lacks its fragment. The exact ID must occur once and
  belong to readable XHTML. A current resolvable ID, an ambiguous ID, or a
  base override keeps the original link. Recovery runs before broken-anchor
  stripping and preserves the referenced ID.
- **`--encode-ref-brackets`**: percent-encode raw `[`/`]` in the PATH
  portion of internal `src`/`href`/`poster`/`data` references whose archive
  target exists with the raw brackets (RSC-020 'Illegal character in path
  segment').
  epubcheck decodes references before entry lookup, so the encoded spelling
  resolves to the raw-spelled entry; `encode-url-spaces` performs this
  encoding only while renaming space-bearing entries, and brackets WITHOUT
  spaces are this flag's class. The fragment and query portions are left
  untouched (brackets there are not path-segment findings), entry names are
  never renamed, unresolvable and external references stay as written, and
  the walk covers content documents, standalone SVG, the OPF, the NCX,
  stylesheet `url()` tokens, and bare-string CSS `import` references.
  The reference encoders operate on real quoted markup attributes and
  stylesheet URL or import tokens. They preserve XML comments, CDATA, CSS
  comments, and attribute-like text inside another attribute's value.
- **`--encode-ref-delims`**: percent-encode a literal `#` or `?` inside a
  filename reference whose raw delimiter defeats the reference's own
  resolution (in `href="Book_#01.htm"` the reference parses as file
  `Book_` plus fragment `01.htm`: the manifest item goes missing with
  RSC-001 'File ... could not be found', and epubcheck never parses the
  document at all). Two gates, both required: the reference must NOT
  resolve as written (its path portion, read the way the oracle and every
  reader parse it, with the first `#`/`?` starting fragment/query, must
  miss the archive; a working `doc.xhtml#intro` is never touched, and where
  both `a` and `a#b` exist the RFC spelling wins). And the delimiter-
  encoded spelling MUST match an archive entry (epubcheck decodes
  references before entry lookup, so the encoded form resolves to the
  raw-spelled entry). Wholesale refusals: a value whose attribute text
  carries a numeric character reference anywhere (`&#`; the entity's own
  spelling contains a raw `#`, and the verbatim rewrite would corrupt it,
  e.g. `&#38;` into a malformed `&%2338;`), and a value whose path portion
  is empty (`#intro` is an in-document anchor, never filename damage).
  Entry names stay raw-spelled; a genuinely missing file stays as written.
  The walk covers content documents, standalone SVG, the OPF, the NCX,
  stylesheet `url()` tokens, and bare-string CSS `import` references.
  Markup uses the same start-tag/PI matcher outside comments and CDATA.
  The stylesheet decode carries the same non-UTF-8
  guard as the markup branches (a non-UTF-8 stylesheet is copied
  byte-for-byte and reported `non_utf8_docs_skipped`; the reference encodes
  alone select that branch too). The flag rides the delimiter bar (see The
  epubcheck gate).
- **`--recover-auxiliary-spine`** appends a non-linear spine item when an
  authored link from a linear XHTML chapter resolves to one existing XHTML
  document and a unique fragment. It declares a missing manifest item when
  needed. An EPUB 3 TOC link can recover a declared XHTML document without a
  fragment. A readable linear XHTML spine entry must already exist. The
  repair preserves existing links and linear reading order.
  `--declare-missing-items` keeps its manifest-only scope.
- **`--prune-orphaned-spine`** drops an extra unresolved itemref when its ID
  has no declaration, no plausible undeclared document could be its target,
  and a readable linear XHTML spine entry survives. Remaining rows keep their
  positions relative to each other. The normal validator gate and spine veto
  apply.
- **`--prune-dead-spine`**: the shell repair. It fires ONLY when half or
  more of the manifest's content hrefs name files the archive does not
  carry (the audit battery's `shell` analyzer names the same shape). Drops
  the dead manifest items and the spine itemrefs that name them, prunes
  the dead NCX navPoints (the existing dangling-target prune, coordinated
  on), and re-sequences the surviving playOrders to 1..K UNCONDITIONALLY:
  epubcheck flags "the first playOrder value is not 1" on a post-prune
  run even where the base-free contract reads it satisfied. Nothing real
  is lost: the dropped positions never resolved, and the book that remains
  is the complete, coherent chapter range the archive actually carries. A
  lone missing chapter never crosses the signature: the spine non-goal
  stays in force for ordinary damage. The dead census refuses two classes
  of item that look dead and are not: an item whose file EXISTS under a
  delimiter-encoded spelling (those hrefs are the `--encode-ref-delims`
  repair class, and pruning them would amputate live documents while the
  counts read it as an error win), and, when `--encode-url-spaces`
  co-fires, a raw-space href whose file exists in the source layout (the
  rename pass's repair class, never prune material; the census therefore
  reads the layout its hrefs are written in for the plain href). The
  audit's shell analyzer subtracts the same recoverable slice before its
  verdict: a book whose manifest "missing" is all recoverable reads
  ADVISORY naming the encode, never SHELL/re-source.

The acceptance bar each flag rides is stated once, in [The epubcheck
gate](#the-epubcheck-gate). CDATA sections are never rewritten anywhere; comment
bodies only by the double-hyphen fix above, and nothing else inside them.

### Transform invariants

- **Semantics preserved.** A self-closed void element, a numeric character reference,
  and an escaped ampersand render identically to the author's intent. No visible text,
  attribute, or element is added or removed beyond making the markup parseable.
- **CDATA sections and comments are never rewritten.** Their content is literal and
  already legal XML; escaping a `&` or self-closing a `<br>` inside them would change
  the content (e.g. corrupt CDATA-wrapped CSS/JS). The one deliberate exception is
  `--fix-comment-double-hyphen` (above): a `--` inside a comment is precisely the case
  where comment content is NOT already legal XML, and the fix is opt-in like every
  other content edit.
- **Idempotent.** Re-running changes nothing once a document is well-formed.
- **Already-correct markup is untouched.** Self-closed void elements, predefined and
  numeric entities, and single `xmlns` declarations are left exactly as they are.

### Opt-in, lossy: broken tags strip (`--strip-broken-tags`)
Strips leaked HTML closing tags missing their opening bracket (for example
`/p>` rendered as raw text at a whitespace or text-node boundary). Complete
escaped tags, attributes, comments, CDATA, script and style data, title and
textarea content, and text in code-example elements are preserved. The strip
removes visible text, so it is off by default and uses the `no_worse` gate.

### Opt-in, lossy: watermark strip (`--strip-watermarks`)
Strips known producer and redistributor watermarks out of EPUBs (e.g. OceanofPDF.com, ABC Amber LIT Converter). The removal is a balanced-element surgery rather than regex slicing: it locates the stamp and deletes the outermost wrapper whose *entire visible text* is the watermark, ensuring prose that merely mentions the URL is preserved. Also drops known zero-byte marker files. When the stamp link sits inline (no clean wrapper), the bare `<a>` element may be
deleted only when the match demonstrably holds nothing but the stamp: a tag-free
body no longer than a stamp that carries the stamp's own text (issue #40: a short
sentence that merely sat inside a stamp href is display text and is refused), or a
body whose visible text is exactly the watermark. Embedded media disqualifies
both wrappers and inline links. Comments and CDATA supply no matching text or
markup, and deletion spans preserve them byte for byte (issue #240). When an
anchored match contains other content, the link stays intact and the refusal
is counted (`watermark_refusals`) and reported for manual repair. The plain-text
pass skips stamps inside links the anchored pass kept; a broken anchor that
never closes does not block stamps after it.
`run phase1` surfaces a refusal as a `manual_watermark_repair` decision. Like other lossy operations, this is verified via `no_worse`.

### Opt-in, lossy: stub-document strip (`--strip-stub-docs`)
Drops spine documents whose entire visible BODY text is one identical short placeholder repeated across the spine: the Bookmate/DRM-sample export whose chapters are all the same "content unavailable" notice, valid XHTML that epubcheck passes. The identity rule mirrors the emptytext analyzer's placeholder signals and is deliberately conservative: a candidate doc's visible body text is 12–600 characters (short, not blank) and IDENTICAL to the text of at least two other spine docs, and the class covers at least 30% of the spine; only the single most common repeated class qualifies. The pool is the `<body>` span, not the whole document (whole document when a doc has none: a converter stamps the same head `<title>` on every shell page, which would weld unrelated docs into a fake stub class), and an image-carrier page (an `<img>`/`<image>` present, whatever short text it carries) is exempt outright, from the license count AND from the drop: placeholder text stamped onto an image page never licenses anything, and a cover or an illustrated part-divider is furniture the strip must never delete.

The drop cascades to the placeholder archive entries, manifest items, spine
itemrefs, and OPF guide references. It prunes NCX navPoints that target
dropped stubs, then resequences playOrder as needed. For EPUB 3 it prunes list
items only in a manifest-declared navigation document's `epub:type="toc"`
section. Both nav passes prune nested stub entries and promote surviving
children of a dead parent. They refuse edits that would empty a required TOC.
Chapter lists and other navigation sections keep their prose and markup.

The reference existence sets also subtract dropped stubs. With
`--prune-missing-resources`, a link to a dropped stub loses its destination
and keeps its anchor text. The strip on its own leaves that link in place.
The rename and encode passes use the full source sets. With no repeated
class, a class below the fraction threshold, or a class covering the entire
spine, the strip is a no-op. A book whose whole spine is placeholder text
needs a replacement source. The `no_worse` bar and partial rule apply.

The fourth lossy mode, the page-number strip, has its own section below.

### Help surfaces

`bindery repair --help` and `bindery library --help` list the repair flags in groups.
`--help-repairs` on either verb prints the full reference for every flag, the same text
as `docs/repairs.md`. `bindery --help-json` prints the whole command surface as one JSON
document on stdout, never colored: every verb and flag, the exit contract per verb, and
the gate annotations. A verb with its own subcommands (`run`, `plan`) lists them under
`subcommands`, each with every argument; `run` repeats the list as `slices`. Each repair flag also lists its `codes`, the EPUBCheck codes it can
clear, and `docs/repairs.md` ends with the same map ordered by code. A repair whose target
the validator does not report has an empty list. The map helps choose a flag from a
report; it never selects one and has no part in the gate. Each prints and exits 0 without running anything.

## Archive rewrite

Entries are copied one at a time; `mimetype` is written first and `ZIP_STORED`. Its
content is the OCF constant `application/epub+zip` (exact bytes, no trailing newline):
a missing entry is added (`mimetype_added`) and wrong or whitespace-padded content is
normalized (`mimetype_normalized`), both counted in the report and gate-checked like
any other fix. A layout violation is recorded too (`mimetype_layout`, issue #220):
a deflated instead of stored entry, an entry that is not first in the archive, or an
entry carrying an extra field is rebuilt to the conforming layout and counted, so the
gate can evaluate the write instead of the callers reading "no fixes"; the epubcheck
combinations that report nothing for the repaired layout stay gate-refused on the
measured counts. The entry carries the source entry's timestamp, or 1980-01-01 when it
is being added, never the wall clock: repairing one book twice must produce identical
bytes, and this is the only entry not written from a source `ZipInfo`. It is built as
a fresh `ZipInfo` rather than the source one because OCF requires the mimetype entry to
carry no extra field. Content documents and the NCX get the transforms above; every other
entry is copied verbatim with its original compression. An eligible entry that no
transform changed is also copied byte-for-byte, never decoded and re-encoded, so a
clean non-UTF-8 file cannot be silently mangled. A document that is not valid UTF-8
at all (windows-1252, UTF-16) is never decoded-with-replacement and re-encoded: it is
copied byte-for-byte, counted in the report (`non_utf8_docs_skipped`), and left for
manual repair. The anchor pass (`--strip-broken-anchors`) runs after every other
content fix. Its pipeline stage converts name-only anchors to carry matching
ids (EPUB 3 drops the obsolete `name` spelling) before the census, so those
targets count. It indexes IDs from prepared content and uses that same text in the
archive writer. The content census and the writer share one member classification,
which excludes non-HTML `.xml` sidecars. The census reads actual `id` and `xml:id`
attributes outside comments and CDATA and decodes XML character references
before matching them against normalized link fragments. The census reads the IDs of non-UTF-8 content
from its original bytes using a replacement decode. The writer copies those bytes
exactly as stored.
A `RepairReport` records per-transform counts and whether the NCX uid was synced.

Every `zout.writestr` in the copy loop is handed a private `ZipInfo` (`copy.copy` of
the source's, a fresh one on a rename). `writestr` stamps the info it is given with
the destination's offsets; sharing the source's info repoints the open source
archive's own name lookups into the output file mid-loop, and one drifted probe
reads whole books as unreadable.

### Unpacked size limits

One book may unpack to at most 1 GiB in total, 128 MiB for one image, font, audio or
video file, and 32 MiB for any other file. The kind is read from the file name, so a
name without a known suffix gets the lower limit. The sizes checked are the ones the
archive declares, before anything is unpacked, and every read stops at the declared
size, so an entry that understates it fails its checksum instead of filling memory.

`repair`, `library`, `split`, and the plugin refuse a book over any limit and write no
candidate. `repair` and `split` exit 1 with one stderr line that names the limit, a
sweep counts the book as `unreadable (too_large)` and goes on, and the plugin logs the
refusal and hands back the original. Audits, `inspect`, `search`, and `verify` refuse a
book over the total. For one file over its limit they still read the rest of the book:
the archive verdict names the file, and `verify` refuses when it is an image it would
have to compare.

### Signed and encrypted books

`repair_epub` reads the book's own descriptors before it creates a candidate and
refuses to rewrite the book when any of these hold:

- `META-INF/signatures.xml` carries a `Signature`, or cannot be parsed.
- `META-INF/encryption.xml` cannot be parsed, declares a DTD, declares an
  `EncryptedData` with no target, or carries anything else.
- It declares an entry under any algorithm that is not font obfuscation, whether or
  not that entry is in the archive.
- It declares font obfuscation on a stored entry that is not a font. The algorithm
  is not proof: a content, style, image, or package suffix or media type contradicts it,
  and an entry with neither a font suffix nor a font media type is not a font.
- A ZIP member carries the encryption flag.

The refusal applies to every entry point and every flag, `--no-validate`, `--force`, and
`--reserialize` included. `repair`, `library`, and the run verbs record `reject` with a
`protected:` summary, no `after` counts, and a null `candidate_sha256`; there is
nothing to bisect. A ZIP-encrypted member keeps the `unreadable` status and its
`encrypted` reason. The plugin logs `refused` and imports the original.

A book whose only declarations are obfuscated fonts is repaired. An obfuscation
declaration for a file the archive does not carry is stale and harmless. Descriptors
are copied through and never edited, so an obfuscated font keeps its archive name
under every rename, and `--rewire-package-uid`, `--recover-uid-from-ncx`, and `--fix-unique-identifier` stand
down whenever `encryption.xml` is present: the package identifier is the font key.

## The epubcheck gate

### The three acceptance bars

- **`gate(before, after)`**, the default for every transform whose benefit is visible
  to epubcheck:
  - `reject` if `after.fatals > before.fatals` (a net-new fatal).
  - If `before.fatals > 0`: `accept` when `after.fatals == 0`; `partial` when fatals
    were reduced but not eliminated; `noop` when unchanged. Error-count changes are
    ignored here, because fixing a fatal unmasks previously-hidden errors in the same
    file.
  - If `before.fatals == 0`: `reject` if errors rose, `accept` if they strictly fell,
    else `noop`.
- **`no_worse(before, after)`**, for the flags whose gain sits on an axis epubcheck's
  counts do not measure: the four lossy modes (`--strip-pagination`,
  `--strip-broken-tags`, `--strip-watermarks`, `--strip-stub-docs`, whose gain is
  invisible to epubcheck), `--fix-cover` (cover wiring is not a schema finding),
  the OPF-hygiene four (`--fix-ncx-ref`, `--dedupe-opf-entries`,
  `--strip-empty-identifiers`, `--fix-spine-mimes`: none is a schema finding),
  `--encode-url-spaces` (the rename half's PKG-010 gain sits on the warning axis),
  `--fix-media-types` (the font half's CSS-007 gain sits on the INFO axis), and
  `--normalize-media-types`, `--fix-ocf-hygiene`, `--fix-legacy-css`,
  `--fix-svg-casing`, `--fix-lang-dir`, `--fix-legacy-attrs`,
  `--normalize-epub2-nfc`, `--fix-uri-refs`, and `--fix-charset-encoding`, whose
  gains can also fall outside the two counts. It
  accepts when the result is no worse: no net-new fatals, and no new errors unless
  fatals were already masking them. A net-new fatal or error is a `reject`.
- **the delimiter bar**, for `--encode-ref-delims` only, keyed on its fix having
  fired: the missing-file mask. A manifest item whose file the archive lacks is
  never parsed by epubcheck, so that document's own schema errors stay invisible
  (the fatal branch's masking, one class over: a fatal halts its file's remaining
  checks, a missing file skips the file entirely); the strict error decrease the
  error-cleanup branch demands would read the mask lifting as a regression, and a
  spine-amputating prune would win the gate fight. The bar is the fatal branch's,
  one class over: net-new fatals reject, a still-fatal candidate stays `partial`
  (never auto-applied), and a fatal-free candidate accepts whatever the unmasking did
  to the error count. Its override reaches exactly the gate's own error-rise
  rejection: when another fired fix's `no_worse` bar has already rejected the
  candidate (a strip's measured regression), that rejection stands and the
  delimiter bar never promotes over it (issue #68).

`no_worse` and the delimiter bar relax only the improvement demand, never the
`partial` rule: a result that still has fatals is classified `partial` even when it
is no worse, so a still-broken book can never be auto-applied.

### Verdicts and application

Only `accept` repairs are applied in place. `partial` repairs are reported for manual
follow-up and never auto-applied (the book still does not open). If the validator cannot
be run or its output cannot be parsed during a validated run, the book is an `error`:
the gate has not accepted anything, so nothing is applied or written. With
`--no-validate`, the gate is skipped and repairs are trusted on the RepairReport alone.

One reporting rule rides on the noop verdict: the masked-axis reclassification. A
`noop` on a book that started fatal means the fix fired and the count did not move,
and with fatals still standing epubcheck's per-file halt hides whatever the fix
actually cleared below the halt: the dtb:uid comparison, a cleared error axis, or a
second latent fatal unmasked by the fix that cleared the first
(`unbound_prefixes_bound` fired while fatals read 1 -> 1). Real, unmeasurable
work on a book that still will not open is `partial`, never a silent
`equal`: partial lands the book on the manual list. Application behavior is
unchanged (still-fatal candidates are never auto-applied).

Single-file `repair --bisect-on-reject` requires validation. After a
`reject` with at least two enabled opt-in repairs identified in the fix
report, it replays the original source with one of those flags disabled at
a time, in repair flag table order, for at most six attempts. The original
measurement is reused with the same validator and the same gate and spine
veto. The first `accept` supplies the bytes, counts, and fix breakdown
reported by `repair`. The summary and optional JSON `reverted_flags` field
identify the omitted flag. An oracle error stops the retries. If no
alternative is accepted, the original rejection stands. The core repairs
remain enabled in every attempt.

`--iterative`, on `repair` and `library`, requires validation and excludes
`--bisect-on-reject`. It runs when the combined candidate is a `reject`, a `partial`,
or an `equal` with errors or fatals left; any other book costs no extra validator
call. It starts from the source, or from the combined candidate when that was
`partial`. The core fixes go first by themselves and become the starting point unless
they make the book worse, which ends the run. Each enabled flag is then tried alone, in
repair flag table order, on the last accepted state. Dependent edits stay together
because one flag performs all of its own.

An attempt is kept when it passes the usual gate and spine veto against the last accepted
state, passes both again against the original book with every kept fix counted, and
does not return to earlier bytes. A flag is retried only after the accepted state has
changed. The run stops with a `stop_reason`: `converged`, `attempt_budget` (24 validated
candidates), `time_budget` (15 minutes, checked between attempts), `validator_error`,
or `default_fixes_rejected`. What was kept before a stop still stands. A flag the user
did not enable is never tried, lossy or not.

The outcome then carries the cumulative counts, fixes, and bytes, with `accept` or
`partial` judged against the original, and is written or installed like any other. If
nothing was kept, the first outcome stands unchanged. The record's `iterative` field
holds the `attempts` (`flag`, null for the core fixes; `result`; counts before and after;
`fixes`; the `reason` for a refusal; and the candidate's first `finding`), the number of
`no_op` trials that changed nothing and were not validated, and the `passes`. The phase
commands do not use this mode.

### The structural veto

One veto rides above the count gate: the spine-resolution check. The
message count is not spine-aware, so a repair that orphans live itemrefs (manifest
items pruned whose files the archive still carries, idrefs rewritten to forms that
match nothing) removes the broken documents' errors from the measurement and a
destroyed book can read as an error reduction. `process_book` therefore probes both packages with
`spine_resolution` (total, resolved, dangles; itemref -> manifest item ->
archive entry, resolved through the same helper the repair's existence checks
use) and vetoes any candidate whose dangle count rises: `reject`, regardless of
the counts and regardless of which bar a fix class promotes under.

The second arm covers the prune class the dangle
count cannot see: pruning removes the dangling declarations along with the
rest, so an amputation LOWERS the dangle count to zero while the error count
improves on the smaller book. A
`dead_spine_items_pruned` candidate whose spine resolves to less than half of
what resolved before the repair is a REJECT with `(spine halved)` in the
summary. The comparison counts documents that RESOLVE on both sides, so the
genuine shell keeps its contract (it drops only
never-resolving positions: the same documents resolve before and after, no
veto); "less than half" is strict, and the arm fires only when the prune
counter is present. Both arms share the probe's fail-open contract: a package
the probe cannot read (unreadable archive, no locatable OPF) vetoes nothing,
and `--no-validate` skips them with the rest of the gate.

### The oracle

The repair gate defaults to epubcheck. `bindery config` prints the saved or
default oracle and its config path. `bindery config --oracle {epubcheck,epubveri}`
atomically saves `[repair] oracle` to `$XDG_CONFIG_HOME/bindery/config.ini`
when `XDG_CONFIG_HOME` is absolute, or `~/.config/bindery/config.ini` otherwise.
It exits 0 on success or 1 for a config error. If the existing configuration
has invalid syntax or encoding, the setter preserves the file and reports how
to recover. The same `--oracle` option on
`repair`, `library`, `observe`, `run phase1`, and `run phase3` overrides the saved value
for that invocation. `--no-validate` bypasses oracle selection and validation.

Each validated run uses a single engine for candidate selection and for both
sides of the gate. `library --audit` consumes epubcheck counts and refuses an
epubveri run at setup. An unavailable selected executable is a setup error
(exit 1). Validation failures never switch engines. When the gate uses
epubveri, repair and library JSON and the acquisition summaries carry an
additive `oracle: "epubveri"` field. The default epubcheck payloads keep their
existing shape.

epubveri is an external executable looked up via `EPUBVERI_BIN` or `PATH`.
The repair gate, observe, fast-sweep comparison, and doctor share a minimum
version of 0.55.0. The version probe accepts build metadata and treats
prereleases of the minimum version as below the floor. An older install is
reported by doctor and refused at setup when selected for validation.
The gate runs it with `-i PATH --format json` and takes fatal, error, and
warning counts from a completed per-input summary in the Veripublica JSON
format. The tool, convention, input path, completion status, and exit status
must agree, with all gate severities present and unsuppressed. Invalid output
is a failed check. The acceptance thresholds and structural veto apply to
both validators.

epubcheck runs two ways: the `epubcheck --json -` subprocess, or a persistent
daemon (`_EpubcheckDaemon`, a bounded pool sized by `--workers`) that writes
`FastDaemon.java` at runtime and launches it through Java's single-file source
launcher (in-memory compilation by the running JVM: no javac, no version skew),
driving the warm JVM over a pipe. The daemon answers with the counts it reads from
the JSON that epubcheck's own `CheckingReport.generate()` serializes (the same
document `--json` produces), so both paths measure identically by construction.
(Epubcheck's JSON counts aggregated messages, not occurrences: a defect repeated
three times is one error. The gate measures that scale.) The parsed counts also
carry per-site occurrence sums beside the aggregated ones (issue #188), so a
report reconciles with epubcheck's text summary by inspection; the gate never
reads them. Every daemon
roundtrip is bounded by the caller's timeout, and any daemon failure tears it down
and falls back to the subprocess for good. An interrupt while the daemon starts
removes its process and temporary directory, and an interrupted `observe` census
kills its JVM rather than waiting for it.

The budget for one book is size- and shape-scaled (`oracle_timeout_for`): 300
seconds, plus 60 seconds per started 10 MB above 10 MB (decimal MB), plus 60
seconds per started 500 archive entries above 1,000, capped at 1,800 seconds. A
path that does not open as a zip falls back to the size term alone. One
subprocess retry follows a timed-out attempt (the daemon path's subprocess
fallback is that attempt); only a double timeout raises `OracleTimeout`, which
the gate reports as `(epubcheck timeout)` or `(epubveri timeout)`. An
exhausted budget is a timing result, never a repair verdict, so the sweep
selectors keep such a book a candidate.

## Page-number strip (opt-in, lossy)

`--strip-pagination` removes print page numbers and running headers that a PDF/OCR
conversion baked into the body as literal paragraphs (so they reflow mid-sentence:
"where the hay cart 16 was taking him"). This is the one mode that removes visible
content; it is off by default and never runs unless requested.

Scope is `<p>` elements (where the defect is carried). A self-closing `<p .../>`
start tag never opens a block: it has no close tag of its own, so a match starting
there would run to the NEXT paragraph's close and weld the following markup into
the block. For each book:

- **Running headers** are short `<p>` blocks repeated >= 8 times across the whole book
  (the title, an author byline, a download watermark); they are page furniture.
- A standalone `<p>` whose entire text is a bare number is a candidate. It is removed
  when it is **baked** (interrupts prose: a lowercase continuation after it, a word
  split across it where the previous block ends in a hyphen, an unfinished previous
  sentence, or it sits between two running headers) or, when the book has a confirmed
  **page-number layer**, when it is any arabic page number in the body. Every removal
  requires **prose flow**: at least one of the candidate's immediate gaps (to
  the previous or next block) is pure whitespace. A digit enclosed by foreign markup on
  both sides (a lone recipe-quantity table cell) is layout content, never page
  furniture; one-sided furniture stays in scope (a divider
  beside the number).
- A **page-number layer** is confirmed only when BOTH hold: >= 20 standalone arabic
  numbers AND >= 3 confident interrupts. A chapter-numbered book has zero interrupts, so
  its chapter numbers are never touched. Roman numerals are removed only as a confident
  interrupt, preserving roman chapter and front-matter numbering; a roman counts as a
  number only when it is well-formed (explicit subtractive pairs) and under 100, so
  ordinary words built from roman letters (`mid`, `mix`, `civil`) are never read as
  pages. Year-range values (1500–2099) are never page numbers.
- **Internal numbering is never page furniture**: a document whose standalone-number values are substantially shared with other documents (>= 25%: verse stanzas and sections restart per unit, so their values reappear; page numbers are unique by construction) carries internal numbering, and the strip takes no numbers from it; such documents also contribute neither page-layer signal. A single-document book can never be flagged, and front matter that restarts arabic numbering at 1 gets protected at the cost of missing those page numbers.
- **Merging:** only a confident interrupt (lowercase continuation or word split) rejoins
  the two surrounding prose paragraphs (a word split closes up its hyphen), and the
  merge additionally requires a **flat corridor**: every gap between the two
  prose paragraphs and the number between them is pure whitespace, so the splice can
  never consume markup the block model does not own. A self-closing divider inside the
  corridor degrades the merge to delete-only instead of swallowing the divider. The
  running-header cascade reaches only runheads in the number's own prose run.
  Every other removal is delete-only, leaving the existing paragraph break.
- **Navigation targets survive.** Quoted `id` and `xml:id` attributes on the
  paragraph or any descendant are retained when the visible page label is
  removed. An inline anchor or span keeps its attributes in an empty tag.
  Other descendant ids become empty anchors, as does the paragraph's id
  when it is merged into another paragraph. The delete-only path keeps an
  emptied paragraph shell when it carries targets. Attributes such as
  `data-id` do not identify navigation targets.

### Safety nets

Four independent safety nets; any failure aborts the edit and returns the document
unchanged:

1. **Character conservation**: the visible text after the strip equals the text before
   minus exactly the removed numbers/headers (whitespace and hyphens normalized away),
   so not one character of prose can be lost or fabricated.
2. **Tag balance**: `<p>` and `<a>` remain balanced after splicing, and no element's
   open/close balance changes at all (the all-tag delta net). The net compares per-tag
   deltas, not absolute counts, so a pre-existing stray close is not a splice error.
3. **Prose flow**: every destructive decision operates inside a verified prose
   corridor (above).
4. **The `no_worse` gate**: the final oracle.

The strip's benefit is invisible to epubcheck (a baked page number is valid markup), so
the improvement-demanding `gate` does not apply.

## Library replacement

`bindery library` sweeps a Calibre library tree (`Author/Title (id)/Title - Author.epub`)
and is a dry run by default: nothing is written without `--apply`. A per-book progress
line goes to stderr, and `--quiet` suppresses it. `--id IDS` scopes
the run to comma-separated Calibre book ids (resolved through cquarry's
`get_format_path`; incompatible with `--audit`). An omitted `--id` is the tree walk;
an explicitly empty, whitespace-only, or comma-only value is a usage error (exit 1)
before any candidate is measured, never a fallback to the unscoped sweep, and an
id outside SQLite's signed 64-bit range follows the same skip-and-warn policy as
any other unresolvable id (issue #65: the binding's OverflowError used to abort
the sweep with a traceback). With
`--install-to-calibre`, a catalog write happens only when the repaired file IS the
book's catalogued EPUB: two spellings of one file (a symlink, or a case-variant
name on a case-insensitive volume) install normally, while a case-distinct stray
gets the ordinary in-place repair and the catalog row stands.

The write contract, on `--apply`:

- Only a gate-accepted book is replaced, and only the `.epub` is touched. `metadata.opf`,
  `cover.jpg`, and `metadata.db` are left for Calibre's own Quality Check sync to
  reconcile.
- The replacement is atomic: the repaired bytes are copied into the target's
  directory as a `<name>.bindery.tmp` temp (or a short hashed `.bindery-<digest>.tmp`
  temp when `<name>.bindery.tmp` would exceed the 255-byte filename limit, so a
  244-byte book name still gets repaired, issue #266), fsynced, then renamed over the
  target with `os.replace` (a same-filesystem rename), and the directory is fsynced
  so the rename itself survives a crash. The file's mode is preserved; on any failure
  the temp file is removed, so a half-written temp never lingers in the library.
- Only the bytes the run reviewed are replaced, and only by the bytes the gate
  accepted. Each book is copied to a private snapshot, and the repair, both
  measurements and the recorded `source_sha256` all describe that snapshot. Before
  the rename the staged copy must match `candidate_sha256` and the book on disk must
  still match `source_sha256`; the backup copy is held to the same source digest. A
  mismatch is an `error` record with `applied: false`: the book and its backups are
  left alone, and the candidate is kept in a temporary directory named in the report.
  The checks cannot lock out another writer, so a change landing between the last
  check and the rename is not detected.
- A corrupt or unreadable book is reported and skipped, never aborting the sweep. A
  per-book progress line goes to stderr; stdout stays the clean report.

Backups are opt-in and are taken before any replacement:

- `--backup DIR` mirrors originals one level deep, keyed by the source file's
  identity: `DIR/<book directory>--<digest of the resolved source path>/file.epub`.
  The key is what makes rotation safe: two books whose book directory and filename
  coincide (same-named books in different subtrees, or a backup directory reused
  between input roots) own separate rotations, and one file reached through a
  symlinked library root and by its real path shares one. Backups written by
  releases before 1.3.1 (`DIR/<book directory>/file.epub`) are left in place, never
  deleted, but new repairs no longer attach to them; an original that exists only
  under an old-layout directory must be recovered by hand.
- `--backup-inplace` writes `file.epub.bak` beside each replaced file.
- The first backup of a book is the only copy of the author original, so it is never
  overwritten; later backups rotate (`.bak2`, `.bak3`, ...). Each backup is copied to
  a scratch name and renamed into place, so an interrupted copy cannot leave a
  truncated file at the backup name.
- `--backup-keep N` (minimum 2) bounds the rotation to at most N backup files per
  book; the author original `.bak` is never deleted, and a book holding more than
  N backups from earlier runs trims down to the cap. The new backup is copied
  before any rotation move, so a failed copy leaves every existing backup in
  place. Without `--backup-keep` the rotation grows unbounded.

`library --audit CSV` matches books by resolved path. A relative or symlinked
library root reuses the same CSV counts for selection as an absolute path to the
same directory. The CSV does not say which bytes it measured, so its counts select
books and describe a no-change book, while the gate measures the source of every
candidate again. A `--sweep` measurement carries a digest and is reused unless the
book changed after it was swept. Malformed rows (a wrong field count
or non-integer counts) are rejected with one stderr warning naming the rejected
count, never silently (issue #214); the producer's header line is not a
rejection.

`--json FILE` writes a machine-readable report of the run (per-book `status`,
`applied`, before/after counts, the fix breakdown, `source_sha256` and
`candidate_sha256` where known, summary totals), and
`--manual-list FILE` writes the paths of every book that was not auto-repaired
(nochange, equal, partial, reject, error, unreadable), one per line. The
before/after counts are epubcheck's aggregated unique-message counts, and each
carries `*_occurrences` per-site sums beside them when the oracle reported
them (issue #188), so the records reconcile with epubcheck's text summary by
inspection. A no-change
book keeps its sweep measurement: the file is unchanged, so its before counts are
its after counts, and measured errors or fatals on such a book drive the trouble
exit like any other unrepaired finding (issue #62; a finding no bindery fix
targets is reported, never reported absent). The equal lane carries the same
rule (issue #191): when fixes fired but the gate measured no gain, the book's
measured errors or fatals drive the trouble exit and phase 1 reports the book
problem, because a flagged book the fixes did not measurably improve is
reported, never reported absent. Warnings-only residuals stay clean on both
lanes. The standalone `repair` probe keeps
its unmeasured null-count nochange, and `repair` never exits 2.

`library --apply --all` carries the same lossy-strip backup warning as
selecting a lossy strip explicitly. Either backup option silences the warning.
Reports are written atomically, `--manual-list` included. An existing destination
that is not a regular file is written directly. A report write failure returns exit 1
with a stderr diagnostic on `repair`, `library`, `run phase1`, and `run phase3`; on
`library`, one failed report does not stop the other from being written.
A `library`, `run phase1`, or `run phase3` report destination that is a directory, has no
parent directory, or is not writable is refused with exit 1 before any book is measured.
A `--json` or `--manual-list` destination that resolves onto a scanned EPUB,
onto the `--audit` CSV the run is consuming, onto the library catalogue
(`metadata.db`, issue #213), or onto the other report flag's destination when
both flags are passed (issue #215), is refused before the run touches any
book: exit 1 on `library` and the phase runners, exit 2 on the audit runners
(issue #193).

### Native format installation (`--install-to-calibre`)

With `--apply`, `--install-to-calibre` uses cquarry's
`WritableCalibreDB.replace_format_file()` to replace a verified catalogue EPUB
and update its format row in one transaction. Its filename and mode are
preserved, Calibre sees the new size, and the existing metadata and format
rescan queues follow the write. The swap checks the digests of both the reviewed
original and the accepted candidate, and so do the registration routes below.
A failed transaction leaves the original and its row in place. The CLI reports
the apply error and retains the candidate in a temporary directory outside
the library, with its path in the report. New-format registration refuses
before anything is placed a file stem cquarry's format-name guards would
refuse (evaluated on the stripped stem: empty, the format's own extension,
not a single safe path component on every platform, which includes any colon
spelling) and a stem whose stripped form differs from itself, since
registration strips first and the row must name the placed file; a refused
stem never leaves an unregistered copy in the book directory and receives
the ordinary in-place repair without registering a row. Registration then
runs through cquarry's transactional `add_format_file(adopt_untracked=True)`:
the repaired file stages over the untracked stray inside the write batch, so
row and file commit together and a failed batch restores the stray. cquarry
derives the registered name from the book's own catalog (the first catalogued
format's name, else constructed from the title and author); when that
derivation differs from the stray's own name, the batch aborts and
registration re-runs as a guarded `add_format()` after atomic file placement,
so the stray registers under its own name.

A catalog write refuses cleanly (a `FormatInstallError` carrying the
diagnosis, never a traceback) when cquarry's write-journal refusal wave
(3.6+) blocks it: an unresolved recovery journal naming the book is exactly
the state where replacing bytes underneath a pending deferred operation could
desync the replay, so no in-place fallback fires either. The refusal carries
cquarry's read-side plan (the interrupted transactions and their verdicts)
and names the recovery surface below. In the guarded re-registration
two-step, where file placement precedes the row write, a journal arriving
between the two batches refuses with the placed-but-unregistered state
named, so the half-installed book is never silent.

With `--receipts PATH` (requires `--install-to-calibre`), each committed
catalog install appends one preservation receipt to the JSONL ledger
(`cquarry.preservation`, issue #351): `repair` for a replaced catalogued EPUB
(the prior and repaired SHA-256 digests), `format_created` for a registered
stray (the accepted candidate's digest), each carrying the book and library
UUIDs, bindery's name and version as the tool identity, and the completion
instant. Receipts record commits only: a draft built inside a batch that
later rolls back never becomes one, and a ledger refusal or write failure
warns on stderr without failing the install it describes. The ledger path is
checked before any book runs: a directory, a missing parent, a scanned EPUB,
`metadata.db`, the `--audit` CSV, or the `--json` or `--manual-list` report is
refused with exit 1. Because the ledger is appended to in place, a hard link to
one of those files is refused as well as a symlink.

The Calibre ID is resolved through one read-only path-to-ID map per run.
Without a catalogue match, a directory name ending in `(N)` supplies a
candidate ID. Catalogue writes require a matching book directory and, for an
existing format, proof that the input and the catalogue path name the same file.
The swap writes through the catalogue path, including when the input is a
symlink alias. A loose EPUB, distinct case-variant stray, or file whose
catalogue entry cannot be verified receives the ordinary in-place repair
without updating its format row.

### The metadata.db doors

These doors write through `metadata.db` and are lock-class: REFUSED with exit 1 while Calibre is running (a fail-closed pgrep guard; close Calibre and re-run):

- `audit --tag`
- `library --apply --install-to-calibre` (`run phase3` reaches it transitively)
- `library --apply --recover` and `library --acknowledge-held TX --apply` (the catalog-write recovery below)

### Catalog-write recovery (`--recover`, `--acknowledge-held`)

`library --recover` switches the verb from the repair walk to cquarry's
write-journal recovery surface (cquarry 3.6+, issues #350/#352). The dry run
(read-only) lists every interrupted journal with its transaction id,
cquarry's verdict (`converged_before` / `converged_after` / `held`), and
first reason; `--recover --apply` replays the journals classified as
converged through the write tier. Held records (an OPF sidecar showing new
bytes without its committed marker, or a marker-absent cover journal) are
never replayed and never guessed around: they stay until
`--acknowledge-held TX --apply` releases exactly the named record after a
person has read it; an unknown id is a refused acknowledge (exit 2). An
empty or blank id is a usage error (exit 2) and never falls through to the
repair walk. Exit 0
only when no unresolved journal remains, 2 when some do (or a guard
refused), 1 when the environment blocks the door (missing `metadata.db`,
Calibre running over an apply). `--json` and every option that selects, backs
up, installs, or lists repaired books (`--id`, `--sweep`, `--audit`, `--only`,
`--limit`, `--iterative`, `--backup`, `--backup-inplace`, `--backup-keep`,
`--manual-list`, `--install-to-calibre`, `--receipts`) is refused in recovery
mode with exit 2. The
install path surfaces the same state from the other side: a refused write
carries cquarry's diagnosis and names this surface instead of a traceback.

## Terminal styling

`bindery --theme PRESET COMMAND` selects the vir-tui audit console preset.
`VIR_TUI_THEME` supplies the preset when the flag is absent. Color is disabled
by a non-empty `NO_COLOR` or a non-terminal standard output. Python 3.12–3.13
accept the `default` preset.

## Audit subcommand (read-only)

`bindery audit {content,pagenumbers,emptytext,ocr,monolithic,completeness,cover,tocdrift,contamination,chapters,shell,imagescan,a11y,all} [PATH] [--min-chars N] [--thin-chars N] [--max-doc-chars N] [--tag TAG] [--id IDs] [--json FILE]` (`audit.py`) inspects
EPUB body text for flaws epubcheck cannot see (`quality`, a separate mode, is
[below](#the-quality-mode-read-only-288)): non-English script blocks, baked-in page-number
layers (sliding-window density heuristics), empty or thin books, systemic OCR damage, and
single oversized content documents (one spine doc at or above 300k characters: readers refuse
to render them even though the book totals normally), page-scan and fixed-layout books (the `imagescan` analyzer: the fraction of spine documents that are full-page image carriers, declared fixed-layout packaging (`rendition:layout` pre-paginated, or pixel-dimensioned viewport metas on a majority of the carriers when the carriers dominate the spine; a responsive `width=device-width` meta declares no layout, and one pixel-viewport plate in a reflowable book is neither fixed layout nor page scan), and the median page-image width parsed from image headers, where JPEG markers may carry any number of legal 0xFF fill bytes before them (ITU-T T.81 B.1.1.2) and a truncated PNG header answers unknown; a spine that is at least 60% image carriers over at least 8 documents is flagged IMAGE-PAGE BOOK, a declared fixed layout stays advisory with the width as the quality line, and a width under 800px flags), damaged archives (every archive entry
is fully read for CRC + decompression, reporting CORRUPT rather than EMPTY; an entry above
its [size limit](#unpacked-size-limits) is refused before decompression and reported by the same archive verdict), and spine integrity
issues. Manifest/NCX references to absent files are classified as either `convention` (ToC is bloated but
present documents form a consecutive chapter span) or `fragment` (the span itself is broken).

The archive verdict drives the archive section, the exit code, and `--tag` in
every mode: a DRM-encrypted book or a book with broken obfuscated fonts fails a
library audit exactly as a CRC-damaged one does. So does CONFLICT, an entry that is
declared as an obfuscated font and is not a font. A readable book that repair would
refuse (see [Signed and encrypted books](#signed-and-encrypted-books)) is an ADVISORY
naming the reason.

The archive verdict distinguishes font obfuscation from DRM: entries
`encryption.xml` declares under a font-obfuscation algorithm (the IDPF `2008/embedding`
URI and both Adobe forms, including the `ns.adobe.com` URI real-world files carry) that
exist in the archive and read fine are the OBFUSCATED advisory (publisher embedding,
benign, never a failure); `CipherReference` URIs are percent-decoded and path-normalized
to match archive member names, and absent declarations are excluded from OBFUSCATED
(issue #246). An unreadable obfuscation entry is CORRUPT (a broken font, not a business
model), and only non-obfuscation algorithms give the ENCRYPTED verdict with its DRM skip
advice. Duplicate archive entry names without CRC damage surface as a non-flagging
ADVISORY naming the duplicate count (issue #246).

Untrusted metadata XML (OPF, NCX, container) is parsed through a DOCTYPE-and-ENTITY
refusing parser: a declaration is refused before the stdlib parser sees it, in ASCII
or UTF-16 spelling and anywhere in the file, and a
refused metadata file leaves the book reading as a shell.

`cover` reads the package's own cover
wiring (the EPUB3 half of the ruled hybrid): a dangling EPUB2 `<meta name="cover">`
(the `--fix-cover` repair class), an EPUB3 `properties~="cover-image"` declaration,
and whether the named cover file exists. Manifest hrefs are OPF-relative by
specification, so the analyzer resolves them against the OPF's own directory (the
spine-resolution basis), not the archive root: a subdirectory-OPF package reads its
cover correctly, and a root-level image cannot satisfy a nested package's cover
reference. `tocdrift` diffs the two tables of contents
an EPUB 3 book may carry. It compares all NCX navMap levels with the EPUB 3 nav
marked as the table of contents, resolving each side's link targets against its
own document directory (percent-decoding path segments while keeping fragments)
before reporting missing targets and differing labels (issue #246).
The comparison can read navigation documents with a DOCTYPE by removing the
declaration before parsing. Both checks produce advisories and leave the exit code alone.

`shell` is the shell-book detector: what fraction of the manifest's content hrefs
name files the archive does not contain, on the denominator of resolved plus
missing itemrefs (the manifest the book claims). A high fraction on a book that
still opens means the converter wrote a series-wide manifest and shipped a sliver
of the archive. Itemrefs whose raw `#`/`?` defeated resolution while the
delimiter-encoded spelling finds the shipped file (`spine_missing_delim`) are not
missing content, so the verdict runs on the genuine fraction (missing minus
recoverable): at 50% or more the book reads SHELL, re-source never repair; a book
whose "missing" is all recoverable reads ADVISORY naming `--encode-ref-delims`.
Advisory by contract.

Every audit mode supports the advisory `a11y` analyzer, individually and in `audit all` (the
Calibre polish check's accessibility slice, narrowed to what a text scan can
honestly answer): it counts images missing `alt` (decorative roles and
aria-hidden excluded), names documents whose root carries no `lang`/`xml:lang`,
reports which of the four EPUB Accessibility 1.1 properties (`accessMode`,
`accessibilityFeature`, `accessibilityHazard`, `accessibilitySummary`) the OPF leaves
missing or empty, and counts the link-hygiene shapes a string check can name (empty
`href=""`, root-absolute `href="/..."`; a protocol-relative `href="//..."` names another
host and is not counted). A property is read from an EPUB 3 `meta property`, an EPUB 2
`meta name` with `content`, or an element of that name, and one filled declaration makes
it present. The report names the missing and the empty ones; in the analyzer's result, `accessibility_metadata` maps `present`, `empty`, and `missing`
to property names; `has_accessibility_metadata` stays true when `accessMode` or
`accessibilityFeature` is present. It never flags a book and never moves
an exit code; the numbers are judgment material for a human, not a repair
queue.

The contamination analyzer runs three advisory scans over spine and non-spine
content documents, including extensionless entries declared as XHTML or HTML.
The loader retains non-spine content in archive order up to 64 MiB.

- **Foreign titles.** A repeated head `<title>` or a volume or book marker
  with a title in front of it can identify a different work. The matcher
  compares against the package title, creator, publisher, and series, including
  a form with the volume marker removed. A publisher's head title of the
  form `Section, Short Title` is treated as the book's own when the entire
  suffix matches its title before the subtitle colon after normalization, and
  the normalized short title is at least six characters. The placeholder `Unknown`
  and part labels beginning with a marker are skipped.
- **Ad signatures.** Recognized fan-bundle download plugs are matched against
  visible body text. A signature that agrees with the package metadata is skipped.
- **Review paste.** The first five content documents are checked for review-site
  text, such as helpful counts, star ratings, and verified-purchase notices.
  Bylines and star rows serve as corroboration.

The contamination report is for human review. It never flags a book.

The completeness analyzer is the phase-1 spot-check and is advisory by contract: it never
flags a book and never moves the exit code. Per book it reports the spine doc count, the
prose-doc count (spine docs carrying at least 400 visible characters), the opening and closing
120 characters of the first/middle/last prose doc, a trailing-ToC classification of the final
spine doc, and the fraction of spine docs that could not be read (corrupt entries plus
unresolved itemrefs). A trailing ToC (the final doc is dominated by short link lines, at
least half its lines carry links, and no block runs to paragraph length) is book furniture:
it is excluded from the prose sampling so the closing excerpt comes from the real back
matter, and the verdict becomes ADVISORY (as it does at an unreadable fraction of 10% or
more). Like emptytext it is skipped wholesale when the archive verdict owns the body-text
story.

The `chapters` analyzer is the chapter-structure census (#289), advisory by contract: it
never flags a book and never moves the exit code. Built on the shared inspection graph
(see [Inspect subcommand](#inspect-subcommand-read-only)), never on a second nav/spine
parser, it dedupes the nav and NCX tables of contents into one logical-anchor census (an
EPUB 3 book describes its chapters twice; one anchor counts once) and reports the
mappings the evidence shows: documents carrying multiple nav targets, sections whose
subtree spans multiple documents (including the top-level entry's own target and
its descendants), the maximum ToC depth, and the size evidence for the
largest document with the count of nav targets landing in it (the size verdict stays the
`monolithic` analyzer's). Its boundary evidence is the derived part, marked as such: an
h1 or h2 heading whose text matches the chapter-name grammar
(chapter/part/book/volume/section markers; prologue, epilogue, interlude,
foreword, afterword, preface, introduction, acknowledgements and
acknowledgments, appendix; and bare page-number values, arabic or roman,
under pagination's canonical grammar with its year exclusion, so
roman-shaped prose words like "mix" and year numbers like "1850" are not
chapter evidence) that no nav or NCX target addresses. A
no-fragment target names the top of its document by convention, so such a target lists
the document's first heading; every later grammar heading in that document is boundary
evidence. Candidates carry the document path, spine index, heading level, snippet, and
anchor id; the section is capped at 200 records with a truthful count past it. An
id-less grammar heading in a document whose navigation addresses fragments is not
reported: it cannot prove itself unaddressed, and manufacturing candidates is worse
than missing an ambiguous one. The derived sections (multi-chapter documents, spanning
sections, candidates) are `{records, count, truncated}` with truthful counts, and
sections spanning documents count once even when both ToC sides describe them. Splitting is never
automatic: the census is review material for a human or the split-plan workflow, and
like completeness it is skipped when the archive verdict owns the body-text story. In
the audit JSON record the `chapters` verdict carries the full census under `result`
(the one verdict with structured records; every other verdict keeps its existing
shape).

In library mode, the book census (ids, titles, tags, declared languages) comes from
`cquarry.db.CalibreDB.get_all_books()` in ascending book-id order, and EPUB files are resolved
through `cquarry.db.CalibreDB.get_format_path()`: the schema joins and the
storage-layout logic are not duplicated here. A book's display tag is its
alphabetically-first tag, so the column is deterministic across audits (a
hand-rolled database missing the tables the census joins fails with one clean
line and exit 2, like an unopenable one). The scan itself still writes nothing. The opt-in
`--tag TAG` pass applies `TAG` to flagged books via `cquarry.write.WritableCalibreDB`, the
separate trigger-safe write module (it registers Calibre's `title_sort`/`uuid4` SQL functions,
bumps `books.last_modified`, and cleans link tables before tag deletion). THIN emptytext,
low-resolution fixed layouts, and catalogued foreign-language content stay untagged.
An injection signature flags the book regardless of its declared language. The tag write is lock-class: REFUSED with exit 1 while Calibre is running.
`--tag` combined with a directory argument is a usage refusal (exit 2, before the
guard and the scan): directory mode never tags, so the combination used to run the
guard and then silently tag nothing (issue #218). Tagging scopes through the
whole-library and `--id` modes only.
`--id` scopes the run to comma-separated Calibre book ids through cquarry's single-entity
`get_book()` fetch (no library-wide cache; incompatible with the directory argument).

`--json FILE` writes the same verdicts machine-readably, in the `library --json`
shape: one record per file with a `status` (`clean`, `problem`, or `error`) and per-analyzer
verdicts (`problem`, `status`, `details`, and, for the `chapters`
analyzer only, the structured census under `result`); the always-on archive/spine verdicts appear OK when
they were silent, emptytext, completeness, and chapters are omitted when the archive verdict owns the
book's body-text story (a corrupt entry decompresses to nothing and DRM-encrypted spine
docs read as empty text, so an EMPTY verdict there would be the wrong disease),
and a scan error becomes its own record (`status: "error"`, an `error` message, no verdicts).
All three modes write it (directory, library, and single-book); `--json` with `--id` accepts
exactly one book id, since each single-book run writes the file wholesale.
A `--json FILE` destination that resolves onto an audited EPUB, or in library and `--id` modes onto
`metadata.db`, is refused as
a usage error (exit 2) before any book is read (issue #193).

Audit exits 0 on a clean run, 1 for findings or scan errors, 2 for usage or setup
errors or a failed `--json` or `--tag` write, and 3 when findings or scan errors
coexist with a failed write. Argparse-level misuse exits 2 before validation.
Usage errors are reported before the closed-Calibre check, repeated `--id` values are
audited once, and every `ERROR:` line goes to stderr.

### The quality mode (read-only, #288)

`bindery audit quality PATH [--profile NAME] [--validator-report FILE]
[--min-chars N] [--thin-chars N] [--max-doc-chars N] [--json FILE]`
grades one EPUB (or every EPUB under a directory) by a versioned rubric
(RUBRIC_VERSION 1) over the audit battery's own single-pass evidence, with
no second decompression, no validator run. Six weighted dimensions:
archive (2.0), structure (2.0), content (2.0), navigation (1.0),
presentation (1.0), conformance (1.5, optional). Each dimension reports
score/known/evidence/reasons; correlated evidence fires once per key.

Structure loses five points for `no-chapter-structure` only when the spine
has documents and none of their inspection graph outlines contains a
heading (h1 through h6). A heading counts whether or not the table of
contents lists it.

The selected profile applies before scoring. A `fixed-layout` book skips
the empty, partial, thin-text and image-carrier penalties. Contamination,
OCR damage and corruption still count. Short captions count as placeholder
stubs only when the analyzer detects a placeholder signature or repeated
text. A recognized placeholder signature outside the short-stub length
bounds still produces a major content finding. Advisory structure evidence
alone produces no repair recommendation.

`--validator-report` describes one EPUB; it is refused on directories.
It accepts EPUBCheck `messages` with matching `checker` severity counts,
epubveri findings or a single epubveri input summary, or explicit counts
(`fatal` or `fatals`, `errors`, `warnings`). A nonempty finding excerpt is
supported, but an empty `messages` or `items` array alone is not a clean
measurement. EPUBCheck's `items` lists resources, not findings. An epubveri
summary may suppress only `info` and `usage`. When present, the convention
must be `0.7` and report and input statuses and any findings must agree
with the summary; suppressed or unknown finding severities are refused.
A Bindery repair record uses `after`, falling back to `before` only when
`after` is absent or null. Repair counts may omit `warnings`, which defaults
to zero. Counts must be nonnegative integers. Unrecognized, contradictory
or malformed reports exit 2.

The honesty rules: a missing `--validator-report` leaves the
conformance dimension UNKNOWN, excluded from the weighted score and
reflected in `confidence` (the weighted share of dimensions that
answered), never a clean finding; a fatal (unreadable spine beyond
20%, placeholder/DRM stub flood beyond a quarter of the spine with at
least three stubs, corrupt entries owning the text volume) forces
grade F regardless of the average; profiles exist so valid nonstandard
books are not penalized: `reflowable` (default), `epub2-legacy`
(auto: NCX is canonical, no nav-doc penalty), `fixed-layout`
(auto from the imagescan signals: text-volume penalties suppressed),
and `prose-monolith` (poetry/reference/technical: the monolith signal
is advisory). `--profile` overrides transparently and the envelope
records `profile_source`. Recommendations name repair / manual review /
re-source; the envelope carries rubric version, profile, per-dimension
evidence, score, grade, confidence, coverage, and the standing notes
(a grade is not EPUBCheck certification and not a literary judgment).
Same-book before/after comparisons are reproducible because grading is
deterministic; comparing across validator versions or profiles is the
caller's declared act. Sweep mode prints one summary line per book;
`--json` (single file) carries the digest-bound envelope. Grading is
read-only. It refuses `--tag` and library `--id` with exit 2. Directory
grading matches the EPUB suffix case-insensitively and skips `.caltrash`.

## Inspect subcommand (read-only)

`bindery inspect PATH [--json] [--doc ARCHIVE_PATH]` (`_graph.py` over the audit loader)
reports one EPUB's authoritative structure as pure evidence: every container rootfile
(the loader still reads only the first), every manifest item with its declared href,
resolved archive path, media type, properties, and archive presence; every spine
itemref with its position, linear flag, and resolution; the EPUB 3 nav and the NCX
hierarchies as nested label/target trees resolved against their own directories; every
readable document's outline (h1-h6 with levels, text, and anchor ids) with its decoded
character count (the visible count is spine-only: the loader renders the spine's visible
text once and shares it); and every outbound reference (content-doc links, images and
SVG image/use references, stylesheet links, nav and NCX targets, OPF guide entries)
with its resolution state: external (a URL scheme or protocol-relative target), an
in-page anchor (a fragment-only target, checked against the referencing document's own
ids and never counted as an unresolved archive target), or an archive target with its
resolution and, for fragmented targets, whether the fragment id exists in the target
document (unknown when the target is not readable). Resolution ignores surrounding
whitespace while retaining the original target in the record. A fragment matches an
id either literally or after one pass of percent-decoding. The graph names orphans (readable content documents off
the spine), archive entries the manifest never declares (the mimetype, `META-INF/`,
and the package itself excluded), duplicate archive entry names, duplicate manifest
ids, and duplicate html ids, and carries a coverage block (parse failures, corrupt and
encrypted entries, unresolved itemrefs with the delim-recoverable slice).

Nothing here is a verdict: a damaged book is inspected like any other and its damage is
evidence, so exit 0 covers every book the loader can open, exit 1 is a file that
cannot be inspected at all (a non-zip), and exit 2 is usage (a missing path, or
`--doc` naming no inspected document). It is a stack-free verb: the 3.12/3.13 core
install runs it (no vir-tui, no cquarry, plain-text tree). The human tree is the
default; `--json` prints one digest-bound envelope (source path, sha256, byte size,
tool version, the graph). The spine itemrefs and the per-document rows stay
complete (one small row each); every other list section is capped and
shaped `{records, count, truncated}` with a truthful count: manifest
1000 rows, references 2000, orphans, unlisted entries, and each
duplicates and coverage entry list 1000, navigation trees 5000 nodes at
nesting depth at most 100 (the depth bound keeps the tree walkers inside
the interpreter's recursion limit, so a hostile chain truncates instead
of crashing), heading outlines 5000 per document. The graph also carries the
sidecar's declared Calibre book id (`calibre_book_id`), read through
cquarry's OPF grammar so the ecosystem shares one parse (issue #211): the
identity signal cquarry's recovery scan uses to detect copied sidecars. The
key is always present; the value is `null` when the sidecar declares no such
identifier, the OPF does not parse, or the cquarry stack is absent (the
3.12/3.13 core-compat leg), and nothing infers identity beyond what the book
itself declares. The verb never writes, never
prompts, and never infers content: judgment layers (chapter candidates, split plans,
passage search) build on the graph; this module is the one parser they share.

## Verify subcommand (read-only)

`bindery verify SOURCE CANDIDATE [--strict] [--approve-candidate SHA256] [--json FILE] [--max-rows N]`
(N is 0 or more; `_verify.py` over the audit loader) is the source/candidate preservation
proof (issue #314): what a derived copy did to
the reading content, because validator counts and resolved-spine counts
never proved anything. Each surface below is compared independently and
reported with its own coverage. **Ordered text alignment**: every spine
document's block-level text (paragraphs, headings, list items, table
cells, captions; text never crosses a block boundary and inline markup is
transparent) becomes a comparison unit in spine order, and a block that
holds nothing but images compares on their alt text (the alt text of a
cover image that goes away is counted as `cover_alt_lost`, never gated);
`<pre>` blocks
compare byte-exact (collapse-then-compare would bless exactly the damage
whitespace-sensitivity exists to catch), prose blocks compare on
collapsed inner whitespace; the two sequences align patience-style
(unique-block anchors pin the spine, difflib settles the gaps between
anchors) so content that moved between files, or re-wrapped into
more/fewer paragraphs (split/merge: deleted and inserted runs whose
collapsed joins agree), is recognized instead of counted as loss, and
matched-but-swapped content is reported as reordered rather than lost.
**Asset inventory**: every image-format archive entry on both sides is
hashed; missing, added, and changed entries are named, and entries the
package marks as the cover (the EPUB 2 `meta[name=cover]` pointer and
EPUB 3 `cover-image` properties, resolved to archive members) are
reported separately because cover resize/replacement is a normal
reviewed change: strict gates only on noncover missing images.
**Package metadata**: title, creator, language, identifier, and EPUB
version compared as strings and reported, never gated. **Markup
semantics**: every pair the text aligner trusts
(1:1 matches and split/merge runs whose collapsed joins agree) compares
its formatting fingerprint (block tag, formatted runs, code/verse
flags); a FULL semantic loss gates (emphasis stripped, where em/i and
strong/b are one emphasis class and retagging between them is a stress
change; inline code flattened, a pre turned prose, a verse type gone,
a heading demoted or level-shifted, alt text deleted), with every tag of
a nested run counted, while
re-wrapping is a reported change, never a veto; heading order is
evidence (lost/added/reordered), reported, never gated. **Linked
target equivalence**: internal links compare as resolved
target documents, normalized through the movement map the text
alignment builds. The map covers every candidate document a source
document became, so links into and out of each piece of a split count,
and a page with no text to align maps to the source page of the same
name, or to the page its neighbors were cut from when that page is gone. A link whose target document the candidate lost, or
that no longer reaches the mapped target, gates; fragments are
re-anchoring work, not compared. **Nav mapping**: the reading
TOC (EPUB 3 nav toc, falling back to the toc.ncx navMap) compares as (label,
mapped target) multisets; a lost entry gates, added entries are
reported, fragment-only differences are not compared. When both books hold a nav
document and an NCX, the NCX compares the same way under `ncx` (null otherwise),
and the page list (nav page-list, falling back to the NCX pageList) under `pages`.
`rearranged` marks the same entries in another order or at other levels, which is
never `identical`. **Image
multiplicity**: manifest reference counts per distinct image
digest, read from the package the container declares, reported, never
gated. An image that is corrupt, encrypted, or over its size limit
refuses the compare in one line. `--strict` turns a loss verdict (dropped
text units, missing noncover images, markup losses, lost link targets,
lost nav, NCX, or page-list entries) into exit 1, and `--approve-candidate` binds the
whole pass to one exact candidate SHA-256 so an approval cannot
silently stretch to a different file. Rendering is
NOT compared here (see `render`) and is reported as coverage, never as proof. Verdicts:
`identical` (nothing differs anywhere), `loss` (any gate-class loss),
`changed` (everything else, including restructures, reorders, metadata
edits, and reported-not-gated markup or nav changes). Exit codes: 0 compared with
no unapproved loss, 1 loss under `--strict` (unless the candidate digest
is approved) or a file that cannot be compared, 2 usage (a missing path,
`--json` naming a directory or a path whose parent is not a directory).
The unit budget (200000 per book) truncates with a coverage note instead
of refusing. The human summary is bounded on stdout; `--json FILE`
writes the digest-bound envelope (both sha256s, the full report,
coverage). A stack-free verb like inspect: the 3.12/3.13 core install
runs it (no vir-tui, no cquarry), it never writes, and it never prompts.
Later slices on the same engine: structural deltas and the reviewed
quality-threshold lane (issue #314's remainders); modify_epub
(cquarry-plugins #130) consumes the verb's JSON through a CLI bridge
with degrade-to-holds (decided 2026-12-28).

## Render subcommand (read-only, #321)

`bindery render SOURCE CANDIDATE` compares the layout of the same passages in two EPUBs
with an installed Chrome or Chromium. The browser is optional and never installed or
downloaded; Windows is not supported.

- **Isolation.** The browser gets a temporary profile, removed afterwards. Scripts are
  disabled, downloads denied, and host names do not resolve. Every request is answered from
  the book's bytes or refused, and the page cannot navigate away. Refused addresses are
  listed in `addresses_refused`.
- **Scope.** Spine documents whose bytes are equal on both sides are skipped when every
  other resource is equal too. At most `--max-documents` (200) are rendered for each
  book. Books that the protection preflight refuses are refused here.
- **Passages.** A passage is a laid-out block with its own text or picture. Passages are
  matched by exact text, in order first and then moved ones. For each pair the block
  styles, the text styles of each character range, the font drawn, generated text, picture
  identity and size, and the left edge and width are compared. Fixed-layout pairs add top,
  height, and page order. Differences up to one pixel are ignored.
- **Verdict.** `changed` if any difference is not a kind named by `--expect`. Otherwise
  `unproven` if a passage had no match or a document was not rendered. Otherwise `expected`
  or `same`. A skipped run is `unproven`.
- **Report.** `environment` records the browser version, page size, locale, and fonts
  drawn. `changes` has at most 1000 records, `summary` counts each distinct change over all
  of them, and `coverage` states what was not compared.
- `--screenshots DIR` writes PNG pairs for up to 20 changed passages, unexpected ones
  first, into a new or empty folder.

Exit codes: 0 compared, 1 `changed` or `unproven` under `--strict` or an unreadable book
or unwritable report, 2 usage, 3 nothing compared (no browser, or it failed). It is
evidence from one browser, and no other command depends on it.

## Code listings (#322)

`bindery listings PATH [--show ID] [--json FILE]` inventories what one EPUB presents as
code, in spine documents and then in readable documents outside the spine. Read-only:
it runs nothing, opens no link, and the report holds no code.

- A block listing is a `pre`, a `code`, `samp`, `kbd`, or `tt` with `br` line breaks, a run
  of `p`, `div`, or `td` blocks set in a monospace font by their own style or a simple
  stylesheet selector, or a picture whose caption or alternative text names a listing.
  Blocks are numbered `L1`, `L2`, and so on; inline elements are `C1`, `C2`.
- `kind` is `code`, `transcript`, `input`, `output`, `pseudocode`, `verse`, `math`,
  `preformatted`, `monospace`, or `image`. `evidence` names what decided it. A kind with no
  evidence (`preformatted`, `monospace`, `image`) is `uncertain`.
- `language` and `filename` appear only when a class, data attribute, or caption states
  them. `caption` is the figure's, or an adjacent block that reads as a numbered listing
  caption and has at most 160 characters. `heading` is the last heading before it.
- Each row gives `member`, `spine_index`, and `offset` (of the start tag, in characters).
  A block with text adds `lines`, `chars`, `indentation`, `text_sha256` over the exact
  decoded text with `br` and one-element-per-line breaks as newlines, `same_text_as`, and
  `notes` on what may differ from the author's text.
- `companions` lists archive files with a code, data, or archive suffix. `links` lists links
  to known code hosts or such files (`external`), such files that the book lacks
  (`missing`), and `file:`, `javascript:`, `data:`, absolute, drive, or escaping targets
  (`unsafe`). `external_total` counts all web links.
- `coverage` names unreadable and partly read documents and stylesheets.

Records are bounded (5000 blocks, 1000 inline, 1000 links or files), with true counts.
`--show` prints one listing of at most 200 lines and 20000 characters. Control characters
in printed text are escaped. Exit codes: 0 listed, 1 the book or report failed, 2 usage
or an unknown id.

## Search subcommand (read-only, #313)

`bindery search QUERY PATH [--regex] [--case-sensitive] [--max-hits N]
[--context N] [--json FILE]` queries one book's rendered spine text and
answers with bounded hit rows plus a coverage block. The locator surface
is the loader's visible text (the same surface the verify engine
compares): each hit names the archive member, the spine index, codepoint
offsets into that document's visible text, a bounded context window with
its own starting offset, and an ADVISORY heading (the nearest preceding
outline heading, located by a monotone text scan; when the heading text
cannot be found on the visible surface the heading is None and the
offsets stay the primary locator). Every locator is only as valid as the
searched file's sha256, which the envelope carries.

Honesty rules: "no match" and "did not look" are different answers. The
coverage block names documents scanned, skipped (undecodable: the
loader's corrupt/encrypted sets), and never reached because the hit cap
stopped the scan mid-book (`hit_cap_reached` +
`docs_not_scanned_hit_cap`). Literal substring matching is the default,
case-insensitive unless `--case-sensitive`, and always against the original
text, so `offset` and `end` slice exactly the reported match; `--regex` compiles a
length-capped Python pattern (a compile error is a strict usage error). Any
pattern that compiles is accepted. Python's matcher backtracks and cannot be
interrupted, so a regex search runs in a helper process with 5 seconds for the
whole book. When time runs out the hits found so far are reported, and the
coverage block lists every document that was not finished
(`time_limit_reached`, `docs_not_scanned_time_limit`,
`not_scanned_time_limit`); `no_match` is then false. A helper that cannot run is
exit 1, never an empty answer. Literal search needs no helper. Bounds:
max-hits 1..500 (default 100), context 1..400 chars (default 120).
Element-id and DOM-node locators, off-spine documents, and OCR
uncertainty classes are later slices on the same engine; nothing here
writes, and a no-match search exits 0 because coverage, not exit codes,
carries the answer.

## Plan and split subcommands (#290, #291)

`bindery plan draft PATH --doc DOC [--levels 1,2,3] [--reviewer NAME]
--json FILE` drafts a split plan from the document's h1-h3 anchors
(every boundary UNAPPROVED; the document's first heading is its start,
never a boundary); a human edits titles and sets `approved`/`approver`
per boundary, and there is no approve-all anywhere. `bindery plan check
PLAN PATH` validates the plan against the exact bytes: the whole plan
is bound to the source sha256, every offset carries a context
fingerprint re-verified against the decoded text, every boundary must
point at a block's start tag and name its approver; stale or
hand-edited plans refuse with the reason. A boundary must sit inside the
frame, after some content, at the start tag of a block element directly in
it: one inside a further wrapper is refused, because the cut would leave the
wrapper unclosed. The frame is `<body>`, and then each `<div>` that is the only
content of the frame around it and carries no `epub:type`, `role`, `aria-label`,
or `itemscope`, up to four deep; every output repeats it. `plan draft`
leaves those headings out, records how many as `nested_headings_skipped`,
and prints the count. Tag case does not matter. The EPUB 3 navigation
document cannot be planned. `bindery split --plan PLAN
PATH --output CANDIDATE [--json FILE]` executes a VALIDATED plan into
a NEW candidate EPUB: whole-element cuts at block boundaries sharing
the original head, the manifest item
and spine itemref fanned out at the original position with the rest of the
package's bytes kept, every entry with
nothing to rewrite byte-identical (mimetype stays stored first). Every
reference to a planned document, in other documents, the nav, the NCX,
the guide, and the outputs themselves, moves to the output that now holds
its target, spelled relative to the file that holds the reference. Ids are
tracked per document, so two planned documents may share one. A reference
with no fragment, or with one no element carries, goes to the first
output; a bare `#fragment` that was already dangling is left alone.
`references_rewritten` counts them. A signed or encrypted book is refused
before any file is created (obfuscated fonts are not a refusal), and the
candidate is written to a temporary file beside `--output` that takes its
name only when complete. The engine
stops at the candidate: no install, no tagging, no sweeps. Install
remains the separate gated conversation (spec's library replacement).
Reordering and merges are refused with stated messages. Both verbs refuse a book
with scripted content, media overlays, or several rootfiles
(`_capabilities.SPLIT_REFUSALS`); a merely unclear version is not a refusal here.

**Documents without usable headings (#292).** `plan draft --blocks` adds `evidence`:
the document's `chars`, `visible_chars`, `headings`, `contents_entries`, and the 30
most common `patterns` (tag and classes), and a row per block of the frame with
`offset`, `context`, `element`, `visible_chars`, `text` (its first 70 characters),
`can_cut`, and, when true of it, `contents_entries`, `links_here`, `images`, `tables`,
`page_break` (from its own style), and `no_words`. These are facts; no row is called a
chapter, and no block becomes a boundary by itself. The console prints the compressed
and uncompressed size and at most 40 rows.

A boundary's `kind` is `chapter` (the default, which needs a `title`) or
`continuation`, which must not have one. The receipt gives a continuation an empty
`title` and, in `continues`, the output that starts its chapter. A cut that would
separate an element from an id it names in an ARIA reference, `for`, `headers`,
`list`, `usemap`, an SVG `use`, or `url(#id)` is refused.

A split row's `decision` is `split` (the default), `keep`, or `re-source`. The last two
take no boundaries, and need an approval and a `note` that says why. `plan check`
accepts a plan of them; `split` leaves those documents untouched, and refuses a plan
that holds nothing else. `plan check` prints each planned document before and after:
its characters, contents entries, and links, then every output with its title or
`(continues)`, its characters, its first words, and the contents entries and links
that will lead to it.

A plan may name several spine documents. Every planned document validates on
its own (the sha256 binding, context fingerprints, per-boundary approval, and
named approvers above). The plan must list documents in spine order, and naming
them out of order or twice is refused, because the reading sequence is never
reordered. Each output is tied to its planned document rather than matched by
name, references remap across all outputs, and the manifest and spine fan out
per document at each original position.

## Structure plans and restructure (#316)

`bindery plan structure PATH [--reviewer NAME] --json FILE` drafts a plan of
`kind: "structure"`: one `spine` row per itemref (`path`, `linear`, `change`,
`merge`, `approved`, `approver`, `note`), all unchanged and unapproved, and an
`unlisted` row for each readable document the spine leaves out. An unlisted row
reports `declared`, `heading`, `visible_chars`, `linked_from`,
`contents_neighbours`, `same_text_as`, and `same_heading_as`. It never proposes a
position.

A plan is the whole new reading order. `change` is `restore`, `move`, or `linear`;
`merge` lists the documents joined onto the row's own. Each row with either needs
its own approval and approver. `bindery plan check PLAN PATH` and `bindery
restructure PATH --plan PLAN --output CANDIDATE [--json FILE]` run the same checks:

- The plan is bound to the source sha256. Every source document appears exactly
  once, so none can be dropped. The rows that are not restored or moved must keep
  the source order, a moved row must have moved, and a `linear` change must be
  marked. A plan that changes nothing is refused.
- A restored document must be a readable XHTML content document with a complete
  `<body>`, not the navigation document, and its text must not equal that of a
  listed document.
- Documents are joined only when the book shows they are one unit: they directly
  follow the first document in the source, share its folder, `linear` value, and
  everything before the body's content except the title, have no heading, no id in
  common, no manifest property the first lacks, and no reference from outside that
  names the whole file or its manifest item.
- A spine that names a missing document, or one document twice, is refused, and so
  is every hold that freezes an edge (`surgery_refusals`): scripted content, media
  overlays, several rootfiles, an unsettled version, protection.

The candidate keeps the package's bytes except the itemrefs, which move as written,
a manifest item for a restored document nobody declared (with the `svg` and `mathml`
properties it needs), and the removed items of joined documents. Links into a joined
document follow its ids. Every other entry is copied byte for byte. The receipt lists
the new `reading_order`, and `locations`: each source document's old and new spine
index and whether it was `kept` or `merged`; `positions_changed` counts those a
saved position may not survive. The source file is not changed, and nothing is
installed.

**Table of contents.** The plan's `contents` holds `from` (`nav`, `ncx`, or `none`),
`readable`, and one `entries` row per source entry: `source` (its number), `level`,
`label`, `target` (archive path and fragment), `change`, `approved`, `approver`, and
`problem` when the target does not exist. As evidence it lists `only_in_ncx` and
`headings_not_listed`; neither becomes an entry by itself. `mappings` holds the
references of the guide, landmarks, page list, and the NCX beside a nav document
whose target does not exist, as `where`, `from`, and an empty `to`.

- `change` is `add`, `edit`, or `remove`, each with its own approval. Every source
  entry appears once, unmarked rows equal the source and keep its order, and an
  entry only the NCX has must be added or removed by name. Levels deepen one at a
  time. An added or edited target must be in the new reading order, and its id must
  exist. A row may have no target only when it has rows under it.
- A mapping applies when its `to` is set and approved; `from` must be a target that
  the section holds, and need not be broken.
- A plan whose `contents` changes nothing, or that has none, leaves both tables
  byte for byte. Otherwise the one list writes the nav document's toc list and the
  NCX navMap. Entries pair across the two by target, then by label within a file.
  An unedited entry keeps its own markup, and the NCX its own label and target. The
  NCX takes its first child's target for an entry that has none, and its
  `dtb:depth` and `playOrder` are rewritten.
- An EPUB 3 without a nav document gets one, and an EPUB 2 without an NCX gets one,
  each declared in the package. A table that does not parse is refused.

The receipt's `contents` holds `changed`, the `entries` with their approvals, the
applied `mappings`, and the `files` written. `plan check` prints the new contents and
counts the entries that are not in reading order.

`bindery verify --locations FILE` writes the block-level map between any two books:
for each text block of the source, its document, spine index, and block number, and
the candidate blocks that hold it, with UTF-16 offsets. A block is `same`,
`relocated`, `ambiguous` (the text repeats and was not aligned), or `unmapped`.

## Finding deltas and repair plans (#315)

`bindery deltas BEFORE AFTER [--json FILE]` diffs two validator records
(epubcheck JSON; a record that holds only severity totals carries no codes and
yields no rows) code by code: each code is
RESOLVED, NEW, or PERSISTING, with occurrence deltas and locations; a
NEW finding whose family (the code's prefix, such as `RSC` or `NCX`)
carried a FATAL before and carries none after is NEW-UNMASKED: the
fatal hid it, and its reappearance is not a new defect. While a fatal of
the family persists the finding stays NEW. Every message in both records
is counted. Rows are bounded with truthful truncation. A record that is not a
JSON object, or whose messages are not in EPUBCheck's shape, is refused with exit 2.

`bindery repair-plan PATH --flags F1,F2 --consent F1=NAME --expected
F1=CODE --oracle O --oracle-version V --json FILE` exports a reviewed
repair plan: source sha256, oracle identity and version, the exact
flag selection, per-flag expected codes, and per-flag NAMED consent
(the module never consents on anyone's behalf). An empty `--flags`, or a name in
`--flags`, `--expected`, or `--consent` that is no repair, is refused with exit 2.

`bindery repair-plan PATH --from-validator REPORT --json FILE` drafts a plan from one
validator report instead (#383). REPORT is EPUBCheck's `--json` file or epubveri's
JSON for one book; the oracle and its version come from it, so `--flags`,
`--expected`, `--consent`, `--oracle`, and `--oracle-version` are refused beside it.
No validator runs. A repair is selected only when the report holds a code that no
other repair clears, and `expected` records those codes. A repair matched only by
codes that several repairs share, and any lossy one, is listed under
`draft.candidates` and left out of `flags`. A repair the book's profile downgrades to
`inspect-only` is listed under `draft.held` with the holds. `draft.findings` carries
every code in the report with its severity, count, first message, and how many repairs
can clear it. `consent` is always empty, so `repair --plan` refuses the draft until a
person approves each selected flag. A report that names another file is a warning on
stderr. A report that is unreadable, in another shape, for several books, or without
the validator's version is refused with exit 2.

`bindery repair --plan
PLAN [--oracle-version V]` gates the repair on that plan before any
transform: stale bytes, a changed oracle or version, a flag
selection that differs from the plan in either direction, or a missing or blank
consent refuse the repair with the reason. The
selection checked is the one that would run, so `--all` counts as every
flag. Plan flags set to false are not part of the selection. A validating
run is held to the installed validator's own version, compared by release
number, and an `--oracle-version` that disagrees with it is refused. With
`--no-validate` nothing is probed and `--oracle-version` must match the
plan. `--iterative` and `--bisect-on-reject` are refused with `--plan`, because
both run flag sets nobody reviewed. A missing, unreadable, or malformed plan file,
or an empty `--plan` value, is one stderr line and exit 1. The plan gate
changes no default gates: the same epubcheck bars, the structural
veto, and the verify verb all apply exactly as before; the plan only
narrows what is allowed to run.

## Command contracts and `bindery.api` (#323)

`--help-json` carries `contracts`: one row per command, and one for `audit quality`, whose
exit codes differ. A row states `effects` (from a fixed vocabulary, each with the flags that
cause it and the flags it `needs`), `read_only`, `runs` (external programs), `exits` (each
code as fixed outcome words), `json` (flag, top-level fields, version field),
`incomplete_when`, and `limits`. No command uses the network, and only `review` prompts. The prose
`exit_contract` is unchanged.

`bindery.api` is the public Python surface for programs: `inspect`, `capabilities`,
`search`, `listings`, `quality`, `audit`, `validate`, `verify`, `render`, and `deltas`.

- **Source.** A path and a SHA-256. The call copies the file into a private temporary
  folder, refuses anything but a regular file of at most 2 GiB, and works on the copy only
  if its digest matches (`stale` otherwise).
- **Result.** `status` is `done`, `stale`, `refused`, `unavailable`, `timeout`, `too-large`,
  or `failed`. `data` is present only for `done`. `clean` is true only when the call judges,
  nothing was found, and `incomplete` is empty. A found problem is `False` even when the
  check was incomplete.
- **No side effects.** There is no call that repairs, tags, installs, configures, or writes
  a report, and no option to skip validation. Calls print nothing. Results carry no
  terminal codes, and `to_json` is ASCII.
- **Same engine.** Each call uses the command's own code and default thresholds. `deltas`
  is stricter than the command: a report without `messages` is refused.

Both are additive within their `contract_version` and `api_version`.

## Recover subcommand (#318)

`bindery recover PATH [--output NEW] [--json FILE]` reads an EPUB whose archive is damaged.
Stack-free, and it only reads PATH. Without `--output` it only reports.

- **Proof.** A file is `recovered` only if its unpacked contents match a size and CRC that the
  archive records for it: in its list, in the file's header, or after its data. Two
  recorded names that differ also fail. Partial contents are counted and never written.
- **Search.** If the list can be read and every file passes, the book is `undamaged` and
  nothing is written. Otherwise the whole file is searched for headers. The contents of a
  proven file are skipped, and the list of an archive inside the book is not taken for the
  book's own. Rows of a broken list name what is `lost`.
- **Left out.** `unreadable`, `lost`, `ambiguous` (different contents under one name),
  `unlisted` (when the list is readable and does not name it), and `unsafe` (an absolute,
  parent, backslash, drive, or control-character name, or a link).
- **Rebuilt.** Only `mimetype`, and `container.xml` if exactly one `.opf` was recovered.
  Nothing else is invented.
- **Result.** `missing` lists each manifest file, and each file left out as a loss, that the
  result does not have. `recovered` means there is none and `partial` means there are some.
  Without a readable package document, or with no reading-order document left, the result is
  `unrecoverable` and no book is written.
- **Writing.** `mimetype` comes first, each file is read back and compared by SHA-256, and
  NEW never replaces a file.
- **Refusals.** Encrypted entries, the protected books that `repair` refuses, and a lost
  `encryption.xml`, `signatures.xml`, or `rights.xml`. The unpacked size limits apply, and the
  total work is bounded.

Exit codes: 0 undamaged or recovered; 1 unrecoverable, refused, or a file could not be read or
written; 2 usage; 3 partial.

## Review subcommand (#317)

`bindery review PATH --work DIR --reviewer NAME [--plan FILE] [--id N]` fills in a plan from
a person's decisions and builds an edited copy. `--install --backup DIR` replaces the book
with that copy in a later run. It needs the full stack and a terminal: without one it exits
2, so no program can consent by accident.

- **Rows.** Without `--plan`, the repairs that `repair-plan --from-validator` would select or
  offer, less those that change nothing in this book, each tried alone on a scratch copy.
  With `--plan`, each change that needs an approval.
- **Consent.** Only an accepted row enters the plan, with the reviewer's name. Pending,
  rejected, and deferred rows are recorded and not applied. A structure plan needs every
  row. Cancelling, or accepting nothing, writes nothing.
- **Building.** The real `repair --plan`, `split`, or `restructure` command builds the copy
  from the saved plan. It is `ready` only if it has no fatal errors, is no worse by
  `validate.no_worse`, and `verify` finds no loss (unless an accepted repair is lossy).
- **Files.** `plan.json`, `candidate.epub`, `build.json`, `before.json`, `after.json`,
  `deltas.json`, `verify.json`, and `review.json`, which binds their digests. DIR must be new
  or empty, and outside a Calibre library.
- **Install.** Refused unless the book, the plan, and the copy have the recorded digests and
  the review was ready. The copy is built and checked again, and must have the same digest.
  The person types `INSTALL`. The original goes to the backup folder, outside the library,
  and the book is replaced atomically. It changes only the file, as `library --apply` does.

Exit codes: 0 finished, stopped, or cancelled; 1 the copy did not pass or a step failed; 2
usage or no terminal.

## Workbench report destinations

`audit quality`, `search`, `deltas`, `repair-plan`, `plan draft`, `plan structure`,
`split`, `restructure`, and
`verify` check `--json FILE` before any work runs. A directory, an unwritable
path, any file the verb reads (EPUBs, plans, validator records), the `split`
candidate, or an existing `metadata.db` is refused with exit 2 and one stderr
line, whether it is named directly or through a symlink. `repair --json` refuses
the `--plan` file with exit 1. Reports are written atomically, so a failed write
keeps the previous file and exits 1. Every one of these verbs except `verify`
creates a missing report directory. `split --output` refuses an existing name,
including a dangling symlink, and a missing parent directory. `audit quality
--json` reports one EPUB; a directory is refused with exit 2.

An EPUB that `audit quality`, `inspect`, `capabilities`, `search`, `plan`, or
`split` cannot read or parse as a ZIP is one stderr line naming the file and the
reason, and exit 1. `audit quality` on a directory grades the other books first.

## The restoration workbench contract (#318)

The preservation-architecture issue's first deliverable, in repo and on the
CLI: `bindery capabilities [PATH] [--json]` emits one machine document with
the declared profile vocabulary, the operation x feature impact matrix, and
the conformance fixture plan; the prose contract lives in this section and
in the module (`src/bindery/_capabilities.py`). The verb is read-only and
stack-free like inspect. It classifies; it never executes an operation.

**Profiles.** Detection reads the loader's own evidence, never a second
parser: the parsed package's version attribute, the manifest's declared
properties, nav/NCX presence, and the protection flags. The vocabulary is
`epub2`, `epub3`, `mixed-legacy` (a readable version outside EPUB 2 and 3),
and `undecidable` (no version, or one that is not dotted numbers); a
three-part version such as `3.0.1` is read by its first two parts. Variants
record fixed layout (a package `rendition:layout` of `pre-paginated`, never
the property's mere presence), scripted content, media overlays, and multiple
rootfiles. Declared version and
grammar are kept separate: a package declaring 2.0 that ships a nav
document is a recorded contradiction, not an automatic re-declaration.
EPUB 3.3 is the stable baseline; a declared 3.4 (the CRD) is an advisory
hold, and draft rules never drive edits or strip legacy constructs. Every
uncertain or legacy shape lands in `holds`; unknown is a hold, never a
clean bill.

**The matrix.** One row per operation. Mechanical repairs are DERIVED from
the repair registry (the same `_REPAIRS` list `--help-repairs` renders), so
a new RepairSpec appears in the matrix with no edit to the contract module;
hand-maintained knowledge is limited to the code-family-to-edge map and the
reviewed-surgery rows. A row's edges are the families of the codes it clears
plus the parts of the book its registry entry says it edits, because one code
can be raised in any file; a test runs every flag and fails if it edits a part
its row does not name. Each row names: its flag, summary, classification
(`supported-proven`, `supported-after-review`, `inspect-only`,
`unsupported-or-unsafe`), acceptance bar, feature edges (a controlled
vocabulary: markup, stylesheet, package-opf, container, nav-toc, ncx,
metadata, references, images, fonts, spine, text-content, pagination,
scripting, overlays, encryption, zip-structure), write set, evidence
required, and the proof instrument (the three acceptance bars, the
structural veto, the verify verb, the recorded lossy consent). Codes a row
cannot map stay in `edges_unknown` rather than guessed into an edge. The
reviewed surgical families name their owning issues, their required plan
contracts, and the proof each must carry. `chapter-split` (#290/#291) ships as
`bindery plan` and `bindery split`, and `spine-restoration` (#316) as `bindery plan
structure` and `bindery restructure`. `monolith-restructure` (#292) is the block half of
`bindery plan draft` and `bindery split`, and `differential-render` (#321) is `bindery
render`, which writes no book. `archive-recovery` (#318) is `bindery recover`. All are
`supported-after-review`. A planned row would stay
`inspect-only` until its verb exists.

**Holds freeze surgery.** A profile hold freezes the feature edges it
names: a scripted or overlay book freezes markup-level edits (the
transforms rewrite the documents those features depend on); a signed book, a
book with encrypted content, and a book whose protection descriptors are
unreadable or contradictory freeze every operation, because `repair` and
`split` refuse them (obfuscated fonts are not a hold); a multiple-rootfile hold
freezes package surgery until the rendition ambiguity resolves; a missing,
unparseable, or out-of-range version, and an EPUB 2 declaration with a nav
document, freeze package, metadata, NCX, and navigation edits. An EPUB 3
package with a guide and a version above the stable baseline are recorded as
holds and freeze nothing. `effective_classification(row, profile)`
downgrades affected rows per book and never upgrades anything. For repairs this
REPORTS the contract's stance, and the repair engine's own gates are unchanged.
The reviewed paths enforce it (issue #318: "Unknown feature presence or unresolved
dependency blocks affected surgery"): `restructure` refuses every hold that
freezes an edge, and `split` refuses scripted content, media overlays, and several
rootfiles. Scripted content is the declared property or a script element that runs
in any document; a data block is not a script.

**The corpus.** The fixture plan names the minimal supported fixture set
(clean EPUB 2 and 3 controls, NCX-only, nav+NCX, fallback chains, the
monolith and chapter-spanning-chunks shapes, nonlinear notes, damaged and
duplicate cases, rich-text profiles, fixed layout, SVG/MathML, obfuscated
fonts, encryption descriptors, SMIL, scripted items, remote resources,
multiple rootfiles, version-grammar contradictions, the advisory 3.4
marker), each with a status and an owning test or lane. `tests/corpus.py`
builds every one of them, and `tests/test_corpus.py` pins its profile, its
EPUBCheck result, and that each review command reads it without an error.
Fixtures are synthetic or licensed; no private-collection book ships. The real-library
instrument stays observe: opt-in, read-only, hash-keyed census. A
validator-clean file alone is not sufficient: the matrix's proof column
names the instrument that proves each operation, and the corpus exists so
that instrument is exercised against the shapes real libraries carry.

## Observe subcommand (read-only census)

`bindery observe PATH [--output FILE] [--against FILE] [--workers N] [--limit N]
[--no-preview] [--oracle {epubcheck,epubveri}]` checks every EPUB under a tree.
The saved repair oracle is the default, and the explicit flag overrides it for
both the census and the optional dry-run preview with the default repair flags.
The preview uses the library runner and reports per-candidate counts, status,
and fixes. It writes no EPUBs. The walks skip `.caltrash`. The sample limit and
worker count must be positive. An unsuccessful preview setup prevents writing
the census artifact. The epubcheck preview needs the `epubcheck` command, so its
absence is refused before the census starts; `--no-preview` runs on Java and the jar
alone. The resolved artifact path must be outside the scanned root and writable, also
checked before the census.
Both engines report the scanned path of a symlinked EPUB.

The epubcheck census uses a parallel warm JVM (JEP 330, no javac). It measures
the aggregated messages and their locations from the same JSON as the
epubcheck gate. It keeps each reported message ID and counts its locations and
additional locations, with at least one occurrence per message. It disables the per-message serialization cap and preserves the
sentinel row for an unreadable book. The epubveri census uses each book's
completed gate report and counts one occurrence per finding item. It checks
the fatal, error, and warning items against the report's summary. `--workers N`
governs the epubveri census and the preview's candidate pass. An incomplete
census is refused.

The artifact uses `schema: bindery-observe-v2` and records the selected
`oracle`, the version under `tool`, the engine's counting scales, library
aggregates, and a row for every book. Output defaults to
`observe-<timestamp>.observe` in the current directory. The writer refuses
output inside the scanned root, and refuses an `--output` that resolves onto
the `--against` baseline before the census runs (issue #193).

`--against FILE` accepts v2 and v1 artifacts. An artifact predating the
`oracle` key is treated as epubcheck. A baseline that is undecodable as
UTF-8, or whose consumed fields are missing or the wrong shape (`library`,
`severity`, `codes`, `codes.books`, a non-object `tool`, a malformed `books`
row), is refused with one clean stderr line and exit 1 before the census
runs (issue #219). Runs from the same engine carry the
existing `trend` block with deltas for library totals, error mass, and per-code
book counts. Across engines the artifact carries a `comparison` block with each
engine's labeled library totals, error mass, counting scale, and code-to-book
counts. Its `books` block matches rows by relative path, lists IDs unique to
each engine on divergent books, and identifies unavailable and unmatched paths.
A baseline without book rows still supplies aggregate comparisons and has a
null `books` block. Cross-engine output carries no error-mass delta.

Exit codes: 0 artifact written, 1 invocation problem (no EPUBs, unavailable
validator, output inside the scanned root, output resolving onto the
`--against` baseline, or unsupported `--against` schema),
2 the census failed mid-run.

## Fast sweep subcommand

`bindery fast-sweep [ROOT] [--mode audit|extract] [--from-file PATH] [--jar PATH]
[--out PATH] [--summary] [--epubveri [--oracle-out PATH]]` runs a multi-core JVM epubcheck census over every EPUB
under ROOT, paying JVM startup once instead of per book. Paths ride
`library.iter_epubs`, so `.caltrash` (deletions pending Calibre's own cleanup) is
never swept; `--from-file` names the paths directly instead (a file, or `-` for
stdin), passing both ROOT and `--from-file` is a usage error, and so is an empty
or blank `--from-file` value, which never falls back to walking ROOT. Each resolved
path is swept once, so repeated entries and symlink aliases contribute only one
book to the census and the per-code summary.
The harness embeds its Java like the census and the FastDaemon do (JEP 330,
no javac, in-memory compile from a tempdir cleaned in a finally), needs only `java`
on PATH plus the epubcheck jar (the `epubcheck` launcher, `EPUBCHECK_JAR`, or
`--jar`). Audit counts come from the aggregated checker JSON used by the repair
gate.

`--mode audit` (the default) prints the `fatals,errors,warnings,path` CSV
`bindery library --audit CSV` consumes, header line included, so the census
round-trips into a gated repair pass (the 2026-12-01 sweep: 7,749 books in
about 26 minutes multi-core against the serial sweep's books-per-second tail).
Rows are csv-quoted (issue #194): a comma or quote in a book's path stays one
four-field row, in the JVM audit output and the comparison route alike, and the
consumer decodes the CSV as UTF-8, refusing an undecodable or unreadable census
with a usage error before any book runs (issue #195). A book the JVM cannot
read produces no row, stays a candidate on the bindery
side, and the stderr warning names the missing-row count. `--mode extract`
prints `path ||| CODE,CODE` for every book with findings; `--summary`
aggregates it per code (occurrences and distinct books). `--out PATH` writes
the raw lines as UTF-8 alongside stdout. Both `--out` and `--oracle-out` replace their
file atomically. Before the sweep starts they refuse a directory, a missing parent, or an
unwritable destination. They also
refuse destinations that resolve to a swept EPUB or the `--from-file` list,
or that name the scanned root's `metadata.db`, including symlink and hard
link aliases to the catalogue. The two output destinations must resolve
to different paths.
The root, input list, list entries, and output paths support `~` expansion.
The sweep exits 0 on completion.
Invocation problems, including an unreadable input list, failed output write,
missing toolchain, or `--summary` outside extract mode, exit 1.

`--epubveri` adds an advisory comparison with a user-installed executable
selected by `EPUBVERI_BIN` or `PATH`. Bindery probes `epubveri --version` before
starting. A missing executable produces a stderr warning and an epubcheck-only
sweep. An unsupported version or a failed version probe returns exit 1. Both validators read
the same canonical paths. The comparison reads epubcheck IDs verbatim from
`messages[].ID` and counts their reported locations, including additional locations
and one occurrence for a message with no location. epubveri contributes one ID per
occurrence from `--format ids`. The audit CSV still uses aggregated epubcheck counts.

With `--summary`, Bindery counts `both-clean`, `agree`, `epubveri-extra`,
`epubcheck-extra`, `both-extra`, and `unavailable` books. The first five classes
compare exact ID sets, and `both-clean` means both sets are empty. The report
includes the extra IDs per divergent book and the book and occurrence counts per
extra ID on each side. Missing results and epubveri invocation errors are
unavailable for that book and keep the sweep exit at 0. `--oracle-out PATH` is valid
with `--epubveri` and records `path ||| exit ||| CODE,CODE` in canonical path order.
An absent exit status is `-`. A missing executable leaves the sidecar path alone.
Output path errors return exit 1. The comparison is read-only and independent
of the configured repair oracle.

## Run verbs (acquisition slices)

`bindery run phase1 DIR [--json FILE] [--apply-lossy] [--backup DIR] [--oracle ORACLE] [--non-interactive]`
runs the read-only audit battery and then the gated repair sweep over the same
directory. `--apply-lossy` allows the sweep to write accepted repairs.
`--backup DIR` mirrors originals before replacement and belongs outside the
vetted directory. A `--json FILE` destination that resolves onto a scanned
EPUB is refused as a usage error (exit 1) before either stage runs
(issue #193).

A read-only run records `apply_lossy` in `decisions_needed` if an accepted
repair fires a lossy strip or `--strip-dead-font-faces`. Other accepted repairs
record `apply` and recommend `bindery library DIR --sweep --only all --all --apply`.
The command never prompts. `--non-interactive` declares this contract for callers.

An accepted repair with errors in its `after` measurement keeps its repair
status of `accept`. Phase 1 reports the book as `problem` even if the audit
was clean. The relevant preview decision names the book and the remaining
error count. After application, these books need `manual_repair`. When
EPUBCheck supplies a diagnostic, the Phase 1 repair record and advice
include `first_error` with a code and the first available location. The
count still measures aggregated errors, even for a message with many locations;
the per-site sums ride beside them as `*_occurrences`, and the payload states
both scales in its `counting` block (issue #188).

Exit 0 means clean. Exit 1 signals an invocation problem. Exit 2 covers flagged,
rejected, partial, errored, or unreadable books, accepted repairs with remaining
errors, and no-change or equal books with measured fatals or errors, through the
same measured-residual rule the library runner applies (a rule the two surfaces
share in `_reports.measured_residual`; warnings-only residuals stay clean).
A pending consent
decision alone allows exit 0.

`bindery run phase3 --ids IDS [--json FILE] [--oracle ORACLE] [--non-interactive]` (run from the
library directory) is exactly `library --id IDS --sweep --only all --apply
--all --install-to-calibre` plus a pre/post validation summary over the swept
books. It is the post-import apply step by design: the batch was vetted in
phase 1, the repair gate still governs every replacement, and the atomic
replacement contract is untouched. The scope refusal is mechanical: no `--ids`,
no sweep, exit 2 (a library-wide sweep is a dedicated hours-long task, never a
verb call). Books left partial or unreadable surface as `decisions_needed`.
The summary's before/after totals sum real post-run states only (applied
repairs at their after measurement; unapplied books at their before counts),
a refused candidate's projected after-state is carried as its own labeled
line (`rejected_projection`), never summed into the totals, and the payload
states both scales in its `counting` block. Occurrence totals ride beside
the aggregated ones only when every swept record reported the scale; a
partially reported scale states no total at all (issue #188). A `--json
FILE` destination that resolves onto a scoped book is refused as a usage
error before the sweep runs (issue #193).

`bindery doctor` is the environment self-check and the one verb that must
always work: it reports the Python floor and stack tier (full
vir_tui+cquarry vs the 3.12/3.13 stack-free core), the epubcheck oracle and
its version, Java (the daemon's viability), optional epubveri and html5lib,
and whether a Calibre library is discoverable from the current directory.
It probes epubveri through the same `EPUBVERI_BIN` or `PATH` lookup as
`fast-sweep` and reports its version, absence, or probe failure. When the
epubcheck executable is found on PATH, doctor also probes the batch JAR
discovery the fast verbs use (`EPUBCHECK_JAR` when set, else the launcher's
embedded path): an undiscoverable JAR, including a launcher that cannot be
read or decoded, is a batch-only problem naming the setting, and ordinary
repair is unaffected (issue #197). It also
shows the configured repair oracle and flags an unavailable selection. It
imports none of the VirInvictus stack (their absence is the finding, not a
crash), never raises, and always exits 0: a diagnosis is not a failure.

`bindery doctor --json` prints one JSON object to stdout, using the same
read-only discovery as the default text renderer. It retains exit 0 for
environment findings and is advertised by `--help-json`. It adds no install,
network or write operations. The object has:
- `schema` (`bindery.doctor.v1`), `tool`, installed `version`;
- `python` (version, executable, minimum) and `stack` (tier: full, core,
  incomplete; missing modules; python_supported);
- `tools` entries for epubcheck, epubveri, java, epubcheck_jar and html5lib.
  A validator or Java entry distinguishes a found executable from an available
  successful version probe; a failed probe has a null version and a
  diagnostic. Java also reports major and source_launcher (whether the version
  establishes Java 11+); both are null when the major is unknown. JVM preamble
  lines are not versions and are never exposed in the diagnostic. A JAR entry
  distinguishes checked/discovered from unchecked
  (available: null), and contains the discovered path and any problem.
  An explicitly configured EPUBCHECK_JAR is checked even without a launcher.
  Missing or unknown paths and versions are null.
- `repair_oracle` (name, available and version), with a null name for invalid
  configuration; `library` (found, root), with a null root when not discovered;
  `problems`, the same list of environment findings printed by text doctor;
- `capabilities`, a mapping from feature name to ready (boolean) and reasons
  (array of unmet prerequisites): repair, directory_library_sweep,
  reserialize, fast_sweep, observe, observe_no_preview, warm_epubcheck, audit,
  calibre_library_id, calibre_install, run_phase1, run_phase3, and the review verbs
  audit_quality, capabilities, deltas, inspect, plan, repair_plan, search, split and
  verify, which need only a supported Python. These are conservative
  prerequisites, not results from invoking a validator on a book, testing
  the JAR, checking catalogue contents or granting write permissions.
  Loose repair needs the selected working executable; warm EPUBCheck and
  fast_sweep require the Java 11+ source launcher and a discovered JAR;
  observe_no_preview follows the selected oracle (Java/JAR for epubcheck, supported
  binary for epubveri), and observe also needs the `epubcheck` command when epubcheck
  is selected, because the default run previews repairs. Stack module
  checks establish discoverability, not successful import or runtime compatibility.
  Catalogue-dependent readiness refers to the discovered library; explicit
  paths may supply a catalogue that is not discovered in the current directory.
  An empty problems array does not imply optional capabilities are ready.


`bindery repair SRC [DST] [--json FILE] [--diff] [--force] [--no-validate] [--bisect-on-reject \| --iterative] [--oracle ORACLE] [--evidence]` writes its record in the
`library --json` per-book vocabulary (`status`, `applied`, `before`/`after`,
the fix `summary`, and the structured fix breakdown: the `fixes` dict plus
`ncx_uid_synced` and `watermark_refusals`, and the `source_sha256` and
`candidate_sha256` digests where known) on every processing outcome,
including nochange and reject; usage refusals (missing input, existing
output, a report destination that resolves onto a book) precede any
record. The structured fields are the machine-readable
half of the same information: consumers narrow lossy consent by fix class
as data, never by substring-matching the rendered summary (the
phase1 payload inherits them through its per-book repair records).
On the reject outcome, the opt-in `--evidence` adds one bounded `evidence`
field to the record: the oracle's first FATAL or ERROR finding from the
measurement the gate rejected against, carrying its code, severity, the
member, and a positive line when available. It is null when the measurement
carried counts alone. Both validators supply it: under epubveri it comes from
the findings in the report the gate already read, with the severity in the same
capitals, so no extra validator run is made. The flag requires validation; the gate
arithmetic is untouched and the record's other fields are unchanged, and
no rejected candidate is ever retained.

DST is optional, and the two forms have different write contracts. With a
DST the verb is the rescue form: the gate-accepted bytes are written there
(the input is never overwritten; an existing DST needs `--force`). Without
a DST the verb is a probe: the gate runs and the record carries the
projection (`output` null, `applied` false), and nothing is written
anywhere, so probing a file in a vetted tree cannot litter it with a
`(repaired).epub` sibling. A probe that would be partial still exits 0,
with `status` carrying the verdict. An `equal` result (the gate measured
no gain) is written by neither form: the probe never writes, and the DST
form reports the measurement and stops. With `--diff` the verb additionally
prints unified diffs for changed, added, deleted, and renamed text entries,
including extensionless manifest content documents. It lists binary additions,
deletions, and renames by name. The preview caps each text diff at 3,000 lines
and does not affect the gate.

The report and the writes never share a destination: a `--json FILE` that
resolves onto SRC or DST is refused as a usage error before the gate runs
(issue #193). The rescue form stages the accepted bytes beside DST and
installs them with a rename (issue #200): a failed copy leaves DST
byte-identical, a fresh DST absent, and no staging file behind. A symlinked
DST keeps its referent semantics: the link survives and the referent is
replaced.

## The Calibre plugin (Bindery Repair)

Each release vendors the repair core into a Calibre plugin zip,
`BinderyRepair-v<VERSION>.zip`, generated from the tagged tree by
`scripts/build_plugin.py` and attached to the GitHub release. The zip carries
`transforms.py`, `_css_repairs.py`, `_epub2_markup.py`, `_markup_repairs.py`,
`_text_uri_repairs.py`, `_references.py`, `_package_xml.py`, `_ncx_repairs.py`,
`_opf_repairs.py`, `epub.py`, `pagination.py`, `watermark.py`, `reserialize.py`,
`_checks.py`, `_archive.py`, and `_protection.py`, byte-identical to `src/bindery/`
(the zip root is a package, so their relative imports resolve unchanged; a suite drift
test pins the equality) plus the plugin entry `plugin/__init__.py` with the version tuple
substituted from the single-source version, `VERSION` in
`src/bindery/__init__.py` (this repo deliberately has no VERSION file;
`pyproject.toml` mirrors it and the pin test enforces the pair). Builds are
reproducible (issue #199): member order, names, and payload bytes are a pure
function of the source tree, and every member carries a fixed ZIP timestamp
(1980-01-01) with 0644 permissions, so a rebuild from the tagged source
compares byte-for-byte with the release asset across clock times. The
promise is scoped to matched runtime/compression tooling: the DEFLATE
streams come from the interpreter's zlib.

Identity and shape: the plugin is `Bindery Repair` (import name
`bindery_repair`, via the `plugin-import-name-` marker), a
`FileTypePlugin` with `on_import = True`, `supported_platforms = ['linux']`
(the loader rejects an empty platform list, which also makes other OSes an
enforced non-goal), and `minimum_calibre_version = (7, 0, 0)`: the oldest
series whose embedded interpreter the compatibility job covers. The vendored
modules must stay parseable by every interpreter Calibre ships (7.x and 8.x
embed Python 3.11), so no syntax newer than that floor enters them.

The plugin uses the CLI's default repair pass. See the plugin reference for
installation and settings. [Plugin reference](docs/plugin.md)

Behavior contract:

- `run(path)` never raises. It returns the path of a repaired copy built with
  the plugin's `temporary_file()` (Calibre imports that instead; the original
  on disk is untouched, `metadata.db` is never written, there is no
  `postimport` hook), or the original path on any trouble: non-`.epub`
  suffix, over the size cap, zero fixes, a failed `testzip()` verification of
  the rewritten archive, or an exception (each logged, never raised).
- Byte-idempotence: an already-clean book yields zero fixes and the original
  path, because the format-add path (`db.add_format(..., run_hooks=True)`)
  re-enters the plugin on repaired files.
- One log line per book (fixed / no fixes / refused / errored), appended
  under a lock-free best-effort policy: logging failures never break an
  import.
- Configuration is a JSON object in `site_customization`. The plugin reference
  lists the keys and defaults.
- The optional `epubcheck_path` accepts an explicit executable path or a
  command resolved on `PATH`. The plugin refuses a measured regression
  under the `no_worse` comparison. An unavailable measurement allows the
  default pass to proceed.

## Out of scope (non-goals)

- Fixing RSC-005 schema/content-model violations *in bulk*: the scoped, opt-in
  RSC-005 repairs (`--strip-epub3-attrs`, `--downgrade-epub3-tags`, both gated on
  the package version) ship and stay, but an indiscriminate RSC-005 sweep remains
  out of scope.
- Bulk or default repair of the XHTML 1.1 content-model families (span directly
  in body, blockquote lacking a block child, bare text as a body child). They are
  well-formed but schema-invalid, and every reader renders them. Wrapping the
  loose content in a paragraph would add margins the author never had. Only
  `--wrap-body-inline` and `--wrap-blockquote-inline` repair these shapes: each
  is opt-in, runs on EPUB 2 packages alone, and uses a plain `div`.
  `--wrap-body-inline` also refuses where a stylesheet could show the change.
  Everything else in the family is measured by the observatory, and
  `--reserialize` is deliberately inert here (its html5lib path triggers only on
  an XML parse error, and these documents parse).
- Wholesale structural rewrites without a root to anchor on stay out of
  scope, and anything the opt-ins cannot make deterministically safe is detected
  as `partial`/`nochange` and reported.
- Editing human-facing dc: metadata or creating content. The approved exceptions are
  `--fix-opf-dates` and `--fix-opf-metadata` (narrow lexemes and empty optional
  elements) and `--normalize-epub2-nfc` (canonically equivalent Unicode).
- Conversion between formats (the Calibre conversion engine and ebook-polish's
  content-improving actions are other tools' territory). The planned EPUB 2 to
  EPUB 3 upgrade lane (roadmap.md, the 2.0 program) is a charter amendment that
  lands with its first flag, not a change to this line.

## The 1.0 stability contract (2026-11-05)

1.0 is a contract statement, not a feature claim: the tool does what this
document says, and this document is the promise. Concretely, from 1.0.0:

- **The flag surface is additive.** New opt-in flags may appear; existing
  flags' names and documented semantics do not change. A predicate
  refinement (a flag firing less or more than before) is a behavior
  change and ships documented in patchnotes with oracle evidence.
- **The gate is stable.** The two-mode improvement/no-worse acceptance
  bars, the spine-collapse veto (and its half-spine arm), and the shell
  signature's 50% gate are the contract; their thresholds do not move
  silently.
- **The record vocabulary is stable.** `repair --json` / `library --json`
  record shapes, the fix-breakdown keys, the exit-code contracts, and the
  observe schema (v2) preserve their existing fields in 1.x. Observe adds
  oracle metadata and a cross-validator comparison block. Consumers (CalibreQuarry's
  lossy-consent mirror) can pin `bindery>=1.0`.
- **The audit battery is additive.** Analyzers join the battery;
  existing analyzers' verdict shapes do not change,
  and advisory analyzers never move the exit code.

What 1.0 does NOT claim: that every book is repairable. The content-model
zoo, the shell books (detected, re-source), and the WARN litter stay
measured by the observatory. The charter's "render identically" line puts
them out of repair scope permanently.
