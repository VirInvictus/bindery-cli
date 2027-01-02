# Opt-in repairs reference

<!-- Generated from _REPAIR_FLAG_TABLE in src/bindery/_repair_options.py by
     scripts/render_repairs_doc.py and pinned by tests/test_repairs_doc.py.
     Edit the table, not this page. -->

Everything on this page is off until its flag is passed, or all at once via
`--all`. It is the same reference `bindery repair --help-repairs` prints,
generated from the CLI's own flag table so the two cannot drift. `bindery
--help-json` dumps the whole surface machine-readable, and
[spec.md](../spec.md) is the contract this page describes.

The always-on core pass is exactly five well-formedness fixes (strip prolog
junk, drop duplicate xmlns, escape bare ampersands, fix named entities,
self-close void tags), the NCX pipeline, and the mimetype fix. Everything below
is opt-in. The selected validator (epubcheck by default) measures the candidate
under one of three acceptance bars. The default gate demands a measured
improvement. The no-worse bar only forbids a regression. It covers the lossy
strips and the flags whose gains sit where epubcheck's counts do not look:
`--fix-legacy-css`, `--fix-svg-casing`, `--fix-lang-dir`, `--fix-legacy-attrs`,
`--normalize-epub2-nfc`, `--fix-uri-refs`, `--encode-url-spaces`,
`--fix-media-types`, `--fix-cover`, `--fix-ncx-ref`, `--dedupe-opf-entries`,
`--strip-empty-identifiers`, `--fix-spine-mimes`, `--fix-charset-encoding`,
`--normalize-media-types`, `--fix-ocf-hygiene`. `--encode-ref-delims` rides a
bar keyed on its fix having fired. `--all` enables every flag below at once,
and library mode is dry-run by default.

Statuses a record can carry: accept (gate-applied), partial (improved but still
has fatals; written only by the single-file form with an output path, never
applied to a library), reject (the gate refused), error, unreadable, nochange
(nothing to do), equal (already as good as the result), unvalidated (applied
under `--no-validate`, never gate-checked).

## How repairs are accepted

Three acceptance bars apply. The safety contract in the README explains why
each exists, and spec.md is the contract.

- **`gate` (the default)**: the candidate is applied only when it measurably
improves the book: strictly fewer fatals on a book that had fatals, or strictly
fewer errors on one that did not. A run with no measurable gain applies nothing
to a library, and no repair form writes it: the probe never writes, and a DST
run reports the measurement and stops.

- **`no_worse`**: the four lossy strips and the flags named above are accepted
when the result is not worse (no net-new fatals, and no new errors unless
fatals were already masking them), because their gains sit on axes epubcheck's
counts do not measure: cover wiring is not a schema finding, the rename half's
PKG-010 gain sits on the warning axis, the font half's CSS-007 gain on the INFO
axis, a lossy strip's gain is invisible to epubcheck, and the OPF-hygiene
repairs (ToC wiring, dedupes, an empty shell gone, a corrected media-type) are
not schema findings either.

- **the delimiter bar**: `--encode-ref-delims` is accepted by a bar keyed on
its fix having fired (the missing-file mask): net-new fatals reject, a
still-fatal candidate stays partial, and a fatal-free candidate accepts
whatever the unmasking did to the error count.

The bar is chosen per candidate, keyed on whether one of these fixes fired in
it: in a candidate where a no-worse fix fired, every fix in that candidate is
judged by the no-worse bar. One structural veto rides above all three: a
candidate whose spine resolves worse than the source's (more dangling itemrefs,
or fewer than half the documents resolved after a dead-spine prune) is rejected
whatever the counts say.

## Safe opt-ins

*Markup-neutral.*

### `--fix-ids`

rewrite invalid OPF/NCX ids (RSC-005), every reference in sync.

Rewrite ids that are not valid XML names in the OPF manifest and in the NCX. An
id qualifies when it starts with a digit, contains a colon, or carries any
character outside the XML NameChar set, such as the apostrophes calibre copies
from filenames. Old conversions stamp NCX navPoint ids from UUIDs, which is the
common NCX shape.

Every reference follows the rename: the spine's `idref` and `toc`, an item's
`fallback` and `media-overlay`, and the EPUB 2 cover meta, so a table of
contents never dangles against the ids it names. The reference matchers carry
the same `data-*` guard the id matchers do, so a `data-fallback`, `data-toc`,
or `data-content` value is never rewritten.

`dc:` metadata is never altered. The flag touches the OPF, which is why it is
opt-in.

### `--add-img-alt`

add alt="" to &lt;img&gt; elements missing the required attribute.

Add `alt=""` to `<img>` elements that are missing the required attribute. It
renders identically, but it adds markup the author never wrote, and an empty
`alt` asserts "decorative" to a screen reader where a missing one did not.
Hence opt-in.

### `--reserialize`

rebuild still-malformed documents via html5lib.

Rebuild content documents that still fail to parse by re-parsing them with
html5lib and re-emitting XHTML. It closes unclosed non-void elements (`<p>`,
`<div>`, `<span>`, `<blockquote>`, and the like) that the regex transforms
cannot reach.

It runs only on documents that raise an XML parse error, so documents that
already parse are left alone even when they carry content-model errors
(wrapping those would change layout). It needs an `<html>` root to anchor on
and refuses non-HTML XML sidecars. This is the one repair that depends on
html5lib, the optional `reserialize` extra.

### `--strip-bad-attrs`

drop invalid attributes (digit-led names, unbound prefixes).

Drop attributes that make the XML unparseable: a name starting with a digit (a
mangled `31=""`), or a namespaced name whose prefix is not declared anywhere in
the document (Office VML's `v:shapes`). Surgical, and a no-op on well-formed
files.

### `--escape-unknown-entities`

&amp;foo; -&gt; &amp;amp;foo; for names outside the HTML5 table.

Escape entity names that are not in the HTML5 table (`&foo;` becomes
`&amp;foo;`), which renders exactly as browsers already render an unknown
entity. Documents whose DOCTYPE carries an internal subset are skipped
wholesale, since a subset can declare custom entities.

### `--fix-double-colon-tags`

escape unescaped pseudo-tags whose name carries :: (a fatal QName break).

Escape the `<` and `>` around pseudo-tags whose name contains a double colon,
such as a C++ sample like `std::vector<std::shared_ptr>` whose converter
escaped the trailing bracket but not the tag. An XML name carries at most one
colon, so such a construct is never markup, and the parser dies on it with a
fatal RSC-016.

When the pseudo-tag has a raw closing `>`, escaping both ends restores exactly
the text the author wrote, and real markup is unreachable because the double
colon lives in the name grammar itself. A nested template is escaped over
successive passes until the result is stable (at most 16 passes).

The text after the name runs to the construct's own closing bracket, raw `>` or
entity-escaped `&gt;`, up to 120 characters away: a following real tag is never
escaped with the pseudo-tag.

## Structural repairs: markup and nesting

### `--strip-presentational-attrs`

strip deprecated presentational attributes (align/valign/bgcolor/border, body link/vlink, list type).

Strip the deprecated presentational hints the XHTML 1.1 DTD rejects, wherever
they appear: `align`, `valign`, `border`, `bgcolor`, `vspace`, `hspace`, and
`compact`; the body element's `link`, `vlink`, `alink`, `text`, and
`background` family; `type` on list elements; and Amazon's `data-AmznRemoved`
scraper junk. `type` is legal and load-bearing on `style`, `link`, and
`script`, which are never touched.

The edit is anchored to real start tags and never touches CDATA or comments.

Known caveat: these are presentational hints, and readers that honor them
render differently after the strip (`bgcolor` stops coloring, `align` stops
centering).

### `--fix-empty-body`

fill a strictly empty &lt;body&gt;&lt;/body&gt; with &lt;p&gt;&amp;#160;&lt;/p&gt;.

Fill a strictly empty `<body></body>` with one minimal paragraph,
`<p>&#160;</p>`, to clear the "body incomplete" error. The numeric character
reference needs no DTD (a named `&nbsp;` is an undeclared-entity parse fatal
under every DOCTYPE epubcheck does not resolve locally), and the wrapping `p`
is the block element XHTML 1.1's body content model demands, which bare text
never satisfied.

It adds visible content the author never wrote, which is why it is opt-in.

### `--fix-missing-title`

fill a missing document title from the book.

Fill an empty or missing title from the document's table of contents label, its
first nonempty heading, or the package title, in that order. Use `Unknown` when
none is available. Existing titles are kept.

The fill is scoped to the `<head>` when the document has one; a document with
no `<head>` keeps the document-wide fill but skips every closed SVG span, so an
SVG `<title>` (visible text: the image's accessibility name) is never filled
under either shape.

### `--fix-id-colons`

id="X:Y" colons and matching #X:Y fragments become underscores.

Rename any content-document `id` that cannot be an XML NCName to a valid one,
and translate internal fragment references with it. That covers a colon in
`id="X:Y"` with its matching `#X:Y` fragments (both become underscores),
digit-led scraped ids, and apostrophe-bearing calibre ids (the same
invalid-name check as the manifest half, `--fix-ids`; the content half adds the
`id_` prefix only when the name cannot start with its own first character). The
NCX's `content src` fragments follow the same predicate, so the table of
contents never dangles against the ids it references. The fragment matchers
translate an apostrophe-bearing value such as `href="c1.xhtml#Lisey's_story"`
whole.

The rename also syncs the same document's IDREF attributes: `aria-labelledby`,
`aria-describedby`, the table `headers` list, and label/output `for` follow the
id they name, so a renamed id never leaves a dangling accessibility reference
behind. A token that names no renamed id survives verbatim.

Three things are never touched: the fragment of an external URL (it names a
position in another document), `data-id` values, and an escaped fragment (a
percent-escape like `#caf%C3%A9` or an entity reference). An escaped fragment
names its target under decoding, and renaming the encoded form would
manufacture a target that exists nowhere.

### `--unwrap-block-in-inline`

unwrap a &lt;span&gt; illegally wrapping a block element.

Unwrap a `<span>` that illegally wraps a block element (`<div>`, `<p>`,
`<blockquote>`), keeping the block element and its text. Nested spans are
unwrapped together, and a span's `id` moves to the block. A span with crossed
tags, or an `id` its block cannot take, is left alone.

### `--strip-invalid-value`

strip misplaced value= attributes from non-form elements.

Strip misplaced `value="..."` attributes from elements like `<div>`, `<span>`,
and `<p>`, where they are schema violations. A `data-value` attribute is
arbitrary data and is never touched.

### `--unwrap-illegal-tags`

delete illegal tags (&lt;st&gt;, &lt;w&gt;...) keeping text; styled names safe.

Delete illegal or deprecated HTML tags that break EPUB 3 validation (`<st>`,
`<sentence>`, `<o>`, `<w>`, `<pagebreak>`) while keeping their inner text.

A name that an EPUB stylesheet styles as an element selector is protected for
the whole book, so styled formatting survives. Both `.css` entries and inline
`<style>` blocks count, and only element selectors do: a class or id selector
like `.st` or `#w` does not protect the tag.

### `--strip-epub3-attrs`

scrub EPUB3-only attributes an EPUB2 package rejects (fixed set).

Scrub the EPUB 3-only attributes epubcheck rejects on an EPUB 2 package:
`page-progression-direction`, `epub:type`, `aria-label`, `role`, `aria-hidden`,
`aria-labelledby`, and `aria-describedby`. An `epub:prefix` goes too once
nothing uses the vocabularies it declares. Keep `type`, other ARIA attributes,
and `hidden`.

The edit is anchored to real start tags, so prose that merely mentions
`epub:type="chapter"` is preserved. The flag is gated on the package version
declared in the OPF: on an EPUB 3 book, or when no version can be read, it does
nothing, because its target defects only exist below EPUB 3.

### `--wrap-blockquote-inline`

wrap direct text and inline runs inside EPUB 2 blockquotes.

Wrap each run of direct text and recognized inline elements inside an EPUB 2
blockquote in a `div`. Keep existing block children, all attributes, and the
order and spelling of the original content. Requires well-formed XHTML.

### `--relocate-table-filepos`

move empty Calibre filepos anchors into the preceding table cell.

In EPUB 2 XHTML, move a bare empty `<a id="filepos123"></a>` from a table or
row group into the final cell of its preceding row. Preserve its ID so existing
fragment links still work. Leave duplicate IDs, nonempty anchors, and anchors
without a preceding cell in place. Requires well-formed XHTML.

### `--wrap-body-inline`

wrap text and inline runs placed directly in an EPUB 2 body.

Wrap each run of text and inline elements that sits directly in an EPUB 2
`body` in a `div`. Text, spacing, attributes, and reading order do not change,
and existing blocks stay where they are.

Requires well-formed XHTML. A document with a script is left alone, and so is
one whose stylesheet would style the new `div`, selects children of `body`, or
selects elements by their position among siblings.

### `--strip-empty-body-anchors`

remove empty anchors without attributes from an EPUB 2 body.

Remove an `<a/>` or `<a></a>` that has no attributes, no content, and no text
beside it, and sits directly in an EPUB 2 `body`. Anchors with an id, a link,
or content are kept.

Requires well-formed XHTML. A document with a script is left alone, and so is
one whose stylesheet gives a bare anchor a visible box or selects elements by
their position among siblings.

### `--fix-nested-anchors`

turn a target-only anchor nested with a link into a span.

When one anchor sits inside another and one of the two is only a link target,
turn that one into a `span` with the same id. This covers an empty `<a
id="page3"/>` inside a link, and an `<a id="start">` wrapped around nothing but
a link. The link and every reference to the id keep working.

Two real links are never merged. An anchor with a duplicate id, any other
attribute, or content of its own is left alone, as is a document with a script
or a stylesheet that would render the change.

### `--dedupe-landmarks`

remove an EPUB 3 landmark that repeats an earlier one.

Remove a landmarks entry in EPUB 3 navigation that repeats an earlier entry in
the same list. The target, `epub:type`, label, and other attributes must all
match. Entries that differ in any of them stay, and the table of contents is
never touched.

### `--prune-empty-nav`

remove strictly empty optional EPUB 3 nav sections and empty OPF guides.

Remove optional EPUB 3 navigation blocks (`landmarks`, `page-list`, `loa`,
`loi`, `lot`, `lov`) that carry no list items, no visible heading or text, no
IDs, and no comments, along with strictly empty OPF `<guide>` containers that
carry no references, text, IDs, or comments.

The mandatory `toc` navigation block is never removed even when empty, and any
navigation section carrying a visible heading, an `id`, or live entries stays
intact.

### `--fix-nav-aria-name`

carry a navigation document nav's ARIA name into its title.

Move the name a `nav` in the navigation document carries in `aria-labelledby`
or `aria-label` into its `title`. EPUBCheck 5.4.0 rejects both ARIA attributes
on a `nav` there and allows only `aria-expanded`, while `title` is allowed and
supplies the same fallback name for simple labels, so the label moves instead
of being dropped and the RSC-005 clears (issue #409).

The repair takes one nav at a time and only an unambiguous name: the nav
carries exactly one of the two attributes and no `title` yet, every
`aria-labelledby` token resolves to exactly one element that has a plain text
label with only unadorned inline formatting, and the name is short enough to be
a name. Explicitly named or hidden targets, rich markup, and CSS that may hide
or generate label text are left alone. A missing or duplicated target, a
reference to the nav itself or to one of its ancestors, an existing `title`,
both attributes at once, and a document with a `script` or a stylesheet that
selects on these attributes are all left for a person. Everything else in the
document, ARIA included, is untouched.

### `--fix-body-role`

move a section role from an EPUB 3 body into its epub:type.

Replace a role such as `doc-dedication` on an EPUB 3 `body`, which allows no
section role, with the `epub:type` of the same name. An existing `epub:type` is
kept and extended if needed. Roles on other elements stay.

Any other invalid role is left for a person. The repair is skipped when a
stylesheet selects on the attributes or the document has a script.

### `--fix-css-syntax`

close provably unterminated CSS blocks at EOF and normalize UTF-8 @charset.

Close unclosed stylesheet blocks at EOF in standalone `.css` files and inline
`<style>` blocks when tokenization is otherwise clean and the trailing
declaration is complete, and normalize malformed initial UTF-8 `@charset`
declarations (leading whitespace, single quotes, casing, or missing semicolon)
to `@charset "utf-8";`.

Unterminated strings, comments, or `url()` tokens, stray closing braces,
unbalanced parentheses or brackets, non-UTF-8 charset declarations, and
truncated trailing declarations are left untouched.

### `--fix-legacy-css`

normalize provably equivalent legacy EPUB 2 CSS syntax and values.

On EPUB 2 packages, normalize CSS3 constructs that have an exact CSS 2.1
equivalent: double-colon pseudo-elements (`::before`, `::after`,
`::first-line`, `::first-letter`) to single-colon, CSS3 named colors outside
the CSS 2.1 17-color table to exact hex values in color-valued properties,
redundant `currentColor` in `border`/`outline` shorthands, unreferenced
prefixed `@namespace` rules, and obsolete CSS Fonts Level 4 descriptors inside
`@font-face`.

Gated on EPUB 2 packages. Vendor extensions, cascades, comments, strings,
meaningful RTL, and unbalanced stylesheets are untouched. Accepted under the
no-worse bar.

### `--fix-svg-casing`

restore canonical SVG camelCase names and FXL viewport meta casing.

Restore recognized camelCase SVG element and attribute names (such as
`viewBox`, `preserveAspectRatio`, `linearGradient`, `clipPath`, and filter
primitives) lowercased by HTML conversion, in both standalone `.svg` documents
and inline `<svg>` subtrees. Also normalize a single non-lowercase `<meta
name="VIEWPORT">` tag to `name="viewport"` on EPUB 3 fixed-layout XHTML
documents when explicit `width` and `height` dimensions are already present.

Namespace-aware: lookalikes outside the SVG namespace, attribute collisions
with an existing canonical attribute, scripted documents, names targeted by
case-sensitive CSS selectors, and ambiguous multiple viewport meta records are
left untouched. Accepted under the no-worse bar.

### `--fix-lang-dir`

repair XHTML/SVG language-attribute and dir-value inconsistencies.

Version-aware repair of provable language and direction attribute errors:
lowercase case-only invalid `dir` values (`LTR`/`RTL` on EPUB 2;
`LTR`/`RTL`/`AUTO` on EPUB 3), remove empty disallowed `xml:lang=""`/`lang=""`
on EPUB 2 when no ancestor establishes a language to reset, promote valid bare
`lang` to `xml:lang` on EPUB 2, and synchronize paired `lang`/`xml:lang` on
EPUB 3 when one side is populated with a valid BCP 47 tag and the other is
empty.

Intentional language resets inside foreign-language ancestors, conflicting
populated `lang`/`xml:lang` pairs, meaningful RTL, scripted documents, and
attributes matched by CSS selectors stay untouched. Accepted under the no-worse
bar.

### `--fix-nested-lists`

attach malformed direct-child ol/ul sub-lists to their preceding li.

When an `<ol>` or `<ul>` appears directly inside another `<ol>` or `<ul>`
immediately after a sibling `<li>` (with only whitespace or comments between
them), move that `<li>` closing tag past the consecutive sub-list run so the
sub-list nests inside the logical item without disturbing attributes, comments,
IDs, or numbering.

Orphan sub-lists with no preceding `<li>`, self-closing `<li/>`, scripted
documents, and documents whose stylesheets use structural list selectors or CSS
list counters are refused.

### `--fix-legacy-attrs`

repair narrowly invalid legacy attributes and safe EPUB 2 &lt;wbr/&gt;.

Version- and element-aware cleanup of narrowly invalid legacy attributes:
remove `target` on non-link `<a>` elements (no `href`) or EPUB 2 `<a>`
elements, remove invalid custom-element `is` attributes on EPUB 2 (and
non-hyphenated `is` on static EPUB 3), strip XML Schema validation hints
(`xsi:schemaLocation`, `xsi:noNamespaceSchemaLocation`, `xsi:type`, `xsi:nil`)
from XHTML nodes, normalize obsolete `<meta name="Adept.resource" value=...>`
to `content=...`, drop EPUB 2 `<wbr/>` only at whitespace, punctuation, or
element boundaries, and remove `<body link/vlink/alink>` when the document has
no links.

Refuses scripted documents, conflicting ADEPT `content`/`value` pairs,
word-break-sensitive `<wbr/>` inside unbroken tokens, code elements, foreign
XML namespaces, and any attribute or `<wbr/>` a stylesheet selects. Accepted
under the no-worse bar.

### `--fix-unterminated-entities`

recover unambiguous named entity references missing a trailing semicolon.

Before bare-ampersand escaping runs, recover recognized legacy HTML named
entity references missing their trailing `;` (such as `&nbsp `, `&mdash `,
`&copy `) at safe boundaries in text and non-URL attributes, converting them to
XML-valid numeric character references or XML predefined entities.

Refuses documents with DTD internal subsets, protected spans, prefixes of
longer words (`&nbspworld`), attribute references followed by `=`, URL query
parameters, and unknown or ambiguous entity names.

### `--normalize-epub2-nfc`

normalize non-NFC visible prose and safe OPF metadata on EPUB 2.

On EPUB 2 packages (inert on EPUB 3), apply Unicode NFC canonical normalization
strictly to verified prose text nodes in XHTML, safe SVG
`<text>`/`<tspan>`/`<title>`/`<desc>` elements, and human-readable OPF Dublin
Core metadata (`dc:title`, `dc:creator`, `dc:subject`, `dc:description`,
`dc:publisher`, `dc:contributor`).

Never normalizes whole documents blindly: tags, attributes, IDs, hrefs,
fragments, CSS selectors, `<code>`/`<pre>`/`<script>`/`<style>`, entity syntax,
comments, CDATA, and leading combining marks stay untouched. Accepted under the
no-worse bar.

### `--convert-legacy-markup`

replace HTML 4 markup an EPUB 2 book cannot carry with the same look in CSS.

Replace HTML 4 markup that EPUB 2 XHTML rejects with its equivalent. `strike`,
`s`, and `u` become a `span` with the matching text decoration. `hidden`
becomes `display: none`, and `<br clear>` becomes the CSS `clear`. An anchor's
`name` becomes its `id`. A `type` is removed from elements that have no such
attribute, and `start` from an ordered list that starts at 1.

A list that starts at any other number keeps its `start` and its validator
error, because older readers would renumber it. Each conversion is skipped
where a stylesheet could show the difference. Requires well-formed XHTML
without a script.

### `--downgrade-epub3-tags`

convert EPUB 3 elements to divs and keep their names as classes.

Downgrade EPUB 3 and HTML5 semantic elements to their EPUB 2 equivalents.
`figure`, `figcaption`, `section`, `nav`, and `header` become `div`. Caption
paragraphs and other children stay intact. Existing classes are kept and the
semantic name is appended as the styling hook (`class="figure"`).

A tag name that a stylesheet styles as an element selector is protected
book-wide, so styled formatting is never destroyed. Comments and CDATA are
never rewritten, and a `data-class` attribute is never mistaken for the class
hook.

Like `--strip-epub3-attrs`, the flag is gated on the package version: it does
nothing on an EPUB 3 book or when no version can be read, and the version read
accepts a namespace-prefixed package element (`<opf:package version="2.0">` is
an EPUB 2 declaration).

### `--fix-misnested-inline`

rewrite the drop-cap mis-nest &lt;i&gt;&lt;b&gt;X&lt;/i&gt;&lt;/b&gt; to &lt;i&gt;&lt;b&gt;X&lt;/b&gt;&lt;/i&gt;.

Rewrite the Mobipocket drop-cap mis-nest `<i><b>X</i></b>` to
`<i><b>X</b></i>`, the one well-formed form of the same two spans
(`em`/`strong` variants and either tag order are covered).

Only the both-open-then-reversed-close shape is touched, and only within
bounds: the start tags must be bare (no attributes), the shared text between
them 1 to 64 characters, and at most 8 punctuation characters may sit between
the reversed closers. A punctuation run caught there (`<i><b>xile</i>,</b>`)
survives outside both spans, and a letter run is refused, because which span
keeps the letters has no deterministic answer.

### `--fix-stray-close`

remove end tags whose element has no open start (stray &lt;/div&gt;).

Remove an end tag whose element has no open start tag anywhere above it: the
stray extra `</div>` on a shell page, which cascades into "body must be
terminated by the matching end-tag".

A merely mis-nested pair (`<div><span></div></span>`) is never touched. A close
is removed only when nothing by that name is open.

### `--fix-unterminated-attr`

close attribute values open to the tag's own '&gt;' (RSC-016).

Close an attribute value left open to the tag's own `>` (`<p class="footnote>`
becomes `<p class="footnote">`). The parser swallows prose into the value until
the next quote and dies on the first `<` it meets.

Guards keep it off legal `>`-bearing values: only double-quoted values are
judged, the value must be one bare word, and no quote may close before the next
`<`.

### `--fix-unclosed-inline`

close formatting tags left open at a block's end (&lt;p&gt;&lt;b&gt;Text&lt;/p&gt;).

Close a formatting element left open when its block ends: `<p><b>Text</p>`
becomes `<p><b>Text</b></p>`. When the element crosses its only block
(`<i><p>Text</i></p>`), its start tag moves inside the block instead.

Links are never closed this way. The document is left alone when a matching end
tag appears later, when the element holds a block of its own, or when any other
element is crossed or left open.

### `--wrap-bare-xhtml`

add the missing document around an XHTML file that is only a fragment.

Put an XML declaration, DOCTYPE, head and body around a manifest XHTML file
that starts straight at its body markup. The DOCTYPE follows the package
version. The title comes from the table of contents, then the package title.

A file that starts with text, or that carries any `<html>`, `<head>`, `<body>`,
DOCTYPE or XML declaration, is left alone.

### `--fix-cdata-terminator`

complete truncated /*]]&gt; closers in inline &lt;style&gt; blocks (CSS-008).

Complete a truncated CDATA-terminator comment in an inline `<style>` block:
`/*]]>` becomes `/*]]>*/`. A comment-wrapped CDATA block whose closing `*/` the
converter dropped leaves the CSS parser inside an unterminated comment, one
CSS-008 "Premature end of file" per affected document.

Only the malformed-terminator token class is rewritten. Invalid CSS stays
unfixed, and stylesheet files are not touched.

## Structural repairs: references and resources

### `--repoint-missing-paths`

restore broken local links to a unique matching filename.

Recover missing local document, image, stylesheet, and direct audio or video
references from content, plus document targets in an NCX. The archive must
contain one exact basename match, or one case-insensitive match when there is
no exact match. The target must fit the reference type. A document fragment
must exist in the candidate. Ambiguous matches and already-working links stay
in place.

### `--repoint-moved-fragments`

restore broken fragment links when the ID survives in one document.

If a content link names a readable document but its fragment is missing there,
point it to the one surviving XHTML document with that exact ID. Existing
targets and duplicate IDs stay in place. The recovery runs before broken
anchors are stripped.

### `--prune-missing-css-imports`

remove unresolved local stylesheet imports.

Remove active local @import statements in standalone stylesheets when their
CSS-relative target is absent. Quoted and url() targets resolve after CSS and
URL escapes are decoded. Working imports, external URLs, comments, and the
following stylesheet bytes are preserved. Imports that may establish cascade
layers are left alone.

### `--rename-case-collisions`

separate case-colliding archive paths (OPF-060).

Rename all but one file in an unambiguous case-collision group to unused paths.
Update exact-case references and keep every payload and spine position. Refuse
ambiguous routes, duplicate paths, and unsupported reference carriers.

### `--strip-dead-font-faces`

drop @font-face blocks whose url() references all miss the archive (RSC-007).

Drop every `@font-face` block in a stylesheet whose `url()` references all miss
the archive. The shape is ebook-convert's azw3 to EPUB output: it carries the
source's font declarations without the font payloads, filling `page_styles.css`
with `url(styles/XXXXXXXXXXXXXXXX)` placeholders. Each dead reference is an
RSC-007 the manifest prune cannot reach, because the OPF never declared the
fonts.

The drop is rendering-neutral: the font never loaded, so the fallback is what
the file already does. One live `url()` keeps the whole block, and so does
anything that cannot be read exactly: a scheme, query, fragment, raw-space, or
`local()`-only reference, or a block with nested braces. Comments are never
rewritten, XML and plain CSS alike. Runs on `.css` entries. A phase 1 preview
that removes dead font declarations records the `apply_lossy` consent decision.

### `--prune-dead-spine`

the shell repair: drop manifest items and spine positions whose files the archive never carried.

The shell repair. It fires only at the shell signature: half or more of the
manifest's content hrefs name files the archive does not carry, the same shape
the audit's `shell` analyzer reports. It then drops the dead manifest items,
the spine itemrefs that name them, the dead NCX navPoints, and the OPF guide
references to the dead files, and re-sequences the surviving playOrder values
to 1..K. The re-sequence is unconditional: epubcheck demands the 1 base on the
post-prune shape.

Two kinds of item look dead and are not counted as dead. When
`--encode-url-spaces` runs alongside, a raw-space href whose file exists in the
source archive is rename material, not a dead item. An item whose file exists
under a delimiter-encoded spelling is refused too: those hrefs are
`--encode-ref-delims`' repair class, and pruning them would amputate live
documents while the counts read it as an error win.

A lone missing chapter never crosses the signature. Below it nothing is
dropped: a present spine document is never pruned, and an ordinary missing
chapter is reported, not removed.

### `--encode-ref-brackets`

percent-encode raw [ ] in internal references whose target exists (RSC-020).

Percent-encode `[` and `]` in the path portion of internal
`src`/`href`/`poster`/`data` references whose archive target exists with the
raw brackets (RSC-020, "Illegal character in path segment"). epubcheck decodes
a reference before it looks the entry up, so the encoded spelling resolves to
the raw-spelled entry. `--encode-url-spaces` performs this encoding only while
renaming space-bearing entries; this flag covers brackets without spaces.

The fragment and query portions are left untouched, entry names are never
renamed, and unresolvable references stay as written. Runs on content
documents, the OPF, the NCX, SVG files, and stylesheet `url()` tokens and
bare-string `@import` targets.

### `--encode-ref-delims`

percent-encode raw # ? that defeat their own reference's resolution (RSC-001).

Percent-encode a literal `#` or `?` inside a filename reference whose raw
delimiter defeats the reference's own resolution. In `href="Book_#01.htm"` the
reference parses as file `Book_` plus fragment `01.htm`; the manifest item goes
missing (RSC-001, "File ... could not be found"), and epubcheck never parses
the document at all.

Two gates are required. The reference's path portion, read the way epubcheck
parses it (the first `#` or `?` starts the fragment or query), must miss the
archive, so a working `doc.xhtml#intro` is never touched and where both `a` and
`a#b` exist the standard spelling wins. And the delimiter-encoded spelling must
match an archive entry.

Two values are refused outright: one whose attribute text carries a numeric
character reference anywhere (`&#`; the entity's own spelling contains a raw
`#`, and the rewrite would corrupt it), and one whose path portion is empty
(`#intro` is an in-document anchor, never filename damage). Entry names stay
raw-spelled, and a genuinely missing file stays as written. Runs on content
documents, the OPF, the NCX, SVG files, and stylesheet `url()` tokens and
bare-string `@import` targets, beside `--encode-ref-brackets`.

Acceptance has its own bar, keyed on this flag having fired: net-new fatals
reject, a candidate that is still fatal stays partial, and a fatal-free
candidate is accepted whatever the unmasking did to the error count. The spine
veto still overrides.

### `--fix-page-map`

drop nonstandard OPF page-map; adapt NCX pageLists for EPUBCheck.

Drop the nonstandard OPF spine page-map attribute. Separately, add
class="pages" to classless NCX pageList elements as an opt-in EPUBCheck
compatibility workaround, not an EPUB 2 requirement. If the pageList also lacks
a plain id, add bindery-pagelist (suffixed on collision). Existing classes stay
untouched; data-class and data-id do not count as the plain attributes. On the
pinned pagelist-id-no-class fixture, EPUBCheck 5.4.0 accepted the change (one
error to none); epubveri 0.58.0 was clean both ways and wrote no output. See
the spec for the fixture and NCX DTD.

### `--prune-missing-resources`

remove references to files the archive does not contain (RSC-007).

Remove references to files the archive does not contain (RSC-007, PKG-010):
dead `<link>` elements, anchors' `href` to absent files (the anchor text is
preserved), absent `<img>` sources (replaced by their alt text when they carry
one), the media elements' missing references (`audio`/`video`/`source` `src`,
video `poster`, `object` `data`, SVG `image` targets; the attribute goes, the
element and its fallback content stay), and orphaned non-spine OPF manifest
items.

Every package edge that pointed at a pruned item is rewritten: the spine's
`toc`, `media-overlay`, `fallback`, the EPUB 2 cover meta, and the OPF guide
`<reference>` elements naming the pruned files. A reference left behind would
read as new errors the prune itself manufactured. In a run that also drops stub
documents, a surviving document's link into a dropped stub is treated as absent
and stripped here, with its anchor text kept.

Spine documents are never pruned. A missing spine document is reported as a
damaged fragment, not silently dropped.

### `--strip-broken-anchors`

strip hrefs that cannot resolve; anchor text always preserved.

Strip `href` attributes that cannot resolve, keeping the anchor text byte for
byte. Two classes qualify: a `#fragment` the target document does not define
(RSC-020, RSC-012), and unresolvable URI schemes (`kindle:`, `file:`). NCX
navTargets and OPF guide references keep their document target, so chapter
navigation survives.

Fragments are percent-decoded before the existence check, so a valid link to a
non-ASCII id (`#caf%C3%A9` naming `id="café"`) is kept. When NCX fragments are
stripped, the always-on playOrder pass re-runs on the final navMap, so two
fragments collapsing onto one document cannot leave the playOrder contract
violated.

A link whose target is an `<a name="x">` anchor does not strip: before the
census, such anchors gain a matching `id` when the value is a valid XML name
that no existing id claims (Word's HTML export names every note anchor this
way), so the link keeps resolving. On EPUB 3 the obsolete `name` attribute
drops in the same edit; EPUB 2 keeps both spellings. A name that cannot convert
(a duplicate, or not a valid XML name) keeps the plain behavior: its inbound
hrefs strip as unresolvable.

### `--prune-dangling-ncx-targets`

remove NCX navPoints/pageTargets whose content src is absent (RSC-007).

Remove NCX `navPoint`, `navTarget`, and `pageTarget` elements whose `<content
src>` names a document the archive does not contain (RSC-007 at the toc).
`--prune-missing-resources` cannot reach this class, because the OPF never
declared the dropped file.

The prune is node-exact. A dead node whose whole subtree dies with it drops as
one span. A dead node above surviving descendants is spliced: its tags and its
own label go, and the children re-home one level up, because dropping live
navigation to repair a dead label is no repair. Scheme URLs, bare fragments,
and contentless nodes are never this class. An unbalanced walk aborts
unchanged, and a prune that would empty a container refuses, since an empty
navMap is itself an error.

When it fires, the always-on playOrder pass re-runs on the final navMap, so the
table of contents stays valid in one run.

### `--fix-missing-scripts`

recover or remove provably unavailable local &lt;script src&gt; elements.

For a local `<script src>` pointing to an absent archive member, first repoint
it if a unique `.js`/`.mjs` member shares the basename elsewhere in the
archive. Otherwise remove the element only when it is strictly empty,
executable JS/module, carries no `id`/`xml:id`/`role`/`integrity`/`nonce`, no
fallback content, no comments, and no remote or ambiguous URL. On EPUB 3,
re-evaluates `properties="scripted"` via `prune_stale_scripted` so live
scripts, forms, or event handlers keep the declaration while now-inert
documents drop it. Only documents this flag removed a script from are
considered; `--prune-stale-scripted` covers the whole book.

### `--fix-uri-refs`

encode disallowed RFC 3986 path chars and recover corroborated external links.

Percent-encode disallowed literal RFC 3986 path characters (`{`, `}`, `|`, `^`,
`` ` ``, `\`, `<`, `>`, `"`) in local OPF, NCX, XHTML, SVG, and CSS references
when the archive member uniquely exists and decoding preserves the exact path,
keeping existing escapes, queries, and fragments intact.

Also recovers clearly malformed external `<a href>` destinations when the
anchor's visible label independently corroborates the exact address (an email
rendered as `http(s)://user@example.com` -> `mailto:...`, or trailing sentence
punctuation omitted by the visible URL label). Never fetches remote URLs or
alters contradictory or valid links. Accepted under the no-worse bar.

### `--encode-url-spaces`

encode raw spaces in URLs; rename space-bearing entries (PKG-010).

Repair raw-space URLs two ways. It percent-encodes raw spaces in reference
attribute values (`src`, `href`, `poster`, `data`) across the package (OPF
manifest, NCX, content documents), because a URL with a literal space is not a
valid URL (RSC-020) and does not resolve on strict readers. And it renames
archive entries whose names carry raw spaces to their underscore spellings,
rewriting every reference to them (OPF, NCX, content, SVG files, CSS `url()`
and bare-string `@import`, and existing container rootfile paths), which clears
the PKG-010 space-in-filename advisories.

The rename uses underscores, never percent-encoding, because epubcheck decodes
references before entry lookup. `[` and `]` in a renamed reference are
percent-encoded, since epubcheck rejects them raw in a URL path. A rename that
two entries would both claim is refused per entry, and a book with a non-UTF-8
document that could need a reference rewrite keeps all of its entry names.
Unrelated XML sidecars do not block renames. Both halves rewrite only
attributes inside real start tags and processing instructions: a book that
displays HTML in its prose carries `href="..."` in its text, and a bare
attribute regex corrupts the next real tag.

Accepted under the no-worse bar: the rename half's gain sits on the warning
axis.

### `--fix-svg-dup-ids`

rename duplicate glyph ids in .svg entries (first keeps its name).

Rename duplicate `id` values inside standalone `.svg` entries, the shape old
calibre SVG page renders produce when they repeat glyph ids within one
document. The first occurrence keeps its name and later ones gain `_2`, `_3`,
and so on.

Internal references are deliberately not rewritten: they already resolve to the
first definition under every reader's first-match lookup. Duplicate ids in the
content documents themselves are `--fix-duplicate-ids`.

### `--fix-duplicate-ids`

rename duplicate ids in content documents (first keeps its name).

Rename duplicate `id` values within each content document (the RSC-005
"Duplicate id" class on `.xhtml` and `.html` carriers), by the same rule as the
SVG fix: the first occurrence keeps its name, later ones gain `_2`, `_3`, and
so on, and no reference is rewritten. `href="#x"` anchors, CSS `#x` selectors,
and cross-document fragments all resolve to the first definition, exactly as
readers resolved them before.

Commented-out and CDATA-hidden tags do not count as duplicates. They are
invisible to epubcheck and to every reader, and counting them would rename the
real definition away from its name.

### `--fix-css-images`

recover or neutralize missing local CSS image refs and inline dead @font-face.

Recover a missing local image referenced from `background`, `background-image`,
`list-style`, or `list-style-image` (in standalone CSS, inline `<style>`
blocks, and `style` attributes) when a unique archive image shares its
basename. When no image matches, replace only the dead `url(...)` with `none`
so multi-layer alignment, background colors, positions, repetitions, and
list-style fallbacks survive.

Also strips provably dead `@font-face` blocks inside inline `<style>` elements.
Live undeclared assets, remote URLs, `mask`, `filter`, `cursor`, `content`, and
unsupported image functions are left untouched.

## Structural repairs: package wiring

### `--recover-auxiliary-spine`

recover linked XHTML as auxiliary reading-order entries (RSC-008, RSC-011).

Append an XHTML document as a non-linear spine item when an authored hyperlink
from a linear chapter resolves to that one document and one real fragment.
Declare the document if necessary. Also recover already declared XHTML named by
an EPUB 3 navigation TOC link without a fragment. A readable linear XHTML entry
must already exist. Existing links and linear reading order stay.

### `--prune-orphaned-spine`

remove extra spine itemrefs with no possible archive target (OPF-049).

Remove an extra spine itemref whose ID has no declaration when no undeclared
content document could be its target and a readable linear XHTML entry
survives. Ambiguous and recoverable positions stay. The spine veto continues to
apply.

### `--fix-opf-scheme`

drop the EPUB 2 `opf:scheme` attribute from dc:identifier (EPUB 3 RSC-005).

Drop the `opf:scheme` attribute from every `<dc:identifier>` on an EPUB 3
package. The attribute is EPUB 2 vocabulary; under the EPUB 3 rules epubcheck
rejects it (RSC-005, `attribute "opf:scheme" not allowed here`), typically
after `calibredb embed_metadata` rewrote the package. The identifier keeps its
`id`, and the scheme value is converter metadata, not content. On an EPUB 2
package the attribute is legal and the flag removes nothing; an unknown package
version licenses nothing.

### `--fix-container`

generate container.xml when missing or stale (the gateway defect).

Generate `META-INF/container.xml` pointing at the located OPF when the
container is missing or names a file the archive does not contain. This is the
gateway defect: epubcheck stays fatal while the OPF is unfindable, so no repair
can be gate-accepted on such a book until the container exists.

### `--normalize-zip-compression`

recompress readable ZIP members using non-OCF compression.

Repack readable members that use a non-OCF method into Deflate, setting the
required extraction version for the new method. Preserve names, order, and
uncompressed bytes. Stored and Deflated members are kept.

### `--transcode-xml-utf8`

transcode explicitly declared legacy XHTML and package XML to UTF-8.

Transcode XHTML and its EPUB package when the XML declaration specifies
ISO-8859-1 or Windows-1252 and the bytes round-trip through that codec.
Conflicting BOMs, unknown declarations, and non-ASCII input that also decodes
as UTF-8 are left for review. Update only the declaration and encoding,
preserving the XML characters.

### `--fix-container-version`

normalize a missing or mistaken OCF container version.

Set the root version to `1.0` in a readable container that names an existing
EPUB package. Only an absent version or the literal `2.0` qualifies. Every
rootfile and its order are preserved.

### `--dedupe-guides`

deduplicate identical OPF guide blocks in EPUB 2.

Keep the first guide when all direct EPUB 2 package guide blocks are
byte-for-byte identical. Conflicting guides are left for review.

### `--fix-media-types`

normalize wrong manifest media-types (magic-byte confirmed).

Normalize wrong manifest media-type declarations (OPF-029, for example a JPEG
stamped `image/png` by an aggregator). The font slice is covered too: a `ttf`,
`otf`, `woff`, or `woff2` whose declared type is not the exact `font/*`
spelling (for example `application/x-font-ttf`) is rewritten to it.

For a recognized extension, the edit is attribute-only and quote-preserving,
and it fires only when the file's magic bytes confirm the extension, so a
misnamed-but-consistent file (a PNG renamed `.jpg`) is never made worse. `.eot`
is never touched, since epubcheck rejects EOT as a font source however it is
declared.

For RSC-032, an `application/octet-stream` item with no extension or an
`.unknown` extension is renamed when its signature identifies a JPEG, PNG, or
GIF. The archive name, manifest media-type, and references are updated
together. Ambiguous renames are refused.

Accepted under the no-worse bar: the font half's gain sits on the INFO axis,
which the counts do not measure.

### `--declare-missing-items`

declare referenced-but-undeclared files present in the archive (RSC-008).

Add the manifest `<item>` declarations the OPF never wrote for files the book
references and the archive carries (RSC-008): content `<img src>` and `<link
href>` targets, the media references (`audio`/`video`/`source` `src`, video
`poster`, `object` `data`, SVG `image` `href` and `xlink:href`, in markup and
in `.svg` files), bare-string CSS `@import "..."` targets alongside the `url()`
resources, and OPF guide references.

Ids are deterministic (`bindery-dN`, numbered in sorted-target order and
`_`-prefixed until free) and media types come from a blessed extension map
only; anything else is skipped rather than guessed. No `<itemref>` is ever
written, so the spine is untouched, and an itemref with no manifest item is
deliberately not repaired: which file it meant is underdetermined. NCX
`<content src>` targets are not scanned. Namespace-prefixed packages declare
too.

### `--fix-unique-identifier`

wire the dangling OPF unique-identifier onto the first dc:identifier (OPF-030).

Wire the dangling OPF unique-identifier (OPF-030, "The unique-identifier X was
not found"). The id the package's `unique-identifier` attribute names is added
to the first `dc:identifier` start tag when no element carries it. Only that id
is written; the `dc:` values are never touched.

The NCX `dtb:uid` is aligned in the same run, since the broken wiring was
masking that comparison.

It refuses to guess. An absent or empty attribute, an id that is not a valid
XML name, an OPF that is already wired, no `dc:identifier` element, or a first
identifier that already carries an id each leave the document untouched.

### `--fix-cover`

re-point or remove a dangling EPUB2 cover meta (no-worse bar).

Repair dangling EPUB 2 cover wiring. A `<meta name="cover">` whose content
names no manifest item is re-pointed at the image it was meant to name: the
image whose file name the meta carries, the image the OPF guide's cover
reference names, or the only image on the cover page that either one names. The
page itself is never used. If those do not settle on one image, the meta is
left alone, and it is removed only when nothing names a file in the manifest. A
meta that names the cover page's own manifest item moves to the only image on
that page. A cover meta whose `content` attribute is spelled before its `name`
has the two swapped (some readers, the Nook notably, only recognize the cover
when `name` comes first). EPUB 3's `properties="cover-image"` is deliberately
audit-only, since guessing which image is the cover is not deterministic.

Cover wiring is invisible to epubcheck, so cover-only repairs are accepted
under the no-worse bar rather than the normal gate.

### `--fix-ncx-ref`

wire the spine's missing toc= onto the single NCX (no-worse bar).

Add the `toc` attribute to a `<spine>` that carries none, naming the manifest's
single `application/x-dtbncx+xml` item: that reference is what tells readers
which NCX renders as the table of contents, and a book with the NCX declared
but unwired shows no ToC in most of them.

Exactly one NCX item with an id is required; two make the wiring ambiguous and
zero make it impossible, and either leaves the spine untouched. A spine that
already carries `toc` is never touched, even when it points nowhere (that class
belongs to the dangling-edge machinery). The wiring is invisible to epubcheck,
so repairs it fires alone are accepted under the no-worse bar.

### `--dedupe-opf-entries`

remove duplicate manifest hrefs and spine idrefs, all but the first (no-worse bar).

Remove the OPF's duplicate declarations: a manifest `<item>` whose `href`
appears twice, or a spine `<itemref>` whose `idref` does, is a schema violation
whose second spelling no reader needs. All but the first occurrence in document
order are removed, so ids, fallbacks, and cover metas naming the first copy
keep resolving.

Only self-closing `<item .../>` elements are removed (the spec's only legal
shape). The gate and the spine veto guard the edges: a removed duplicate that
was some reference's only declaration reads as a regression, not a repair. The
change is invisible to epubcheck, so repairs it fires alone are accepted under
the no-worse bar.

### `--strip-empty-identifiers`

remove empty dc:identifier elements (no-worse bar).

Remove `<dc:identifier>` elements with no text: schema junk the readers ignore.
The element named by the package's `unique-identifier` is never removed
(stripping it would break the wiring), and identifier VALUES are never edited;
this removes only the empty shells.

The removal is invisible to epubcheck, so repairs it fires alone are accepted
under the no-worse bar.

### `--fix-opf-dates`

join a dc:date's date and time with T instead of a space (OPF-053, OPF-054).

Write `2003-03-04 00:00:00-08:00` as `2003-03-04T00:00:00-08:00` in a package
`dc:date`. Only the separator changes. The date, time, and offset stay as
written, and a value without an offset is left alone because the right one is
not known.

### `--fix-spine-mimes`

normalize spine-carried HTML documents' media-type to application/xhtml+xml (no-worse bar).

Normalize the media-type of spine-carried HTML documents: an item the spine
carries whose href names an `.xhtml`/`.html`/`.htm` file but whose declared
media-type says something else reads as non-HTML to most readers, which refuse
to render it.

The rule is narrowed to the safe slice: only HTML-shaped targets are re-typed,
so a genuinely non-HTML spine item (an SVG, a PDF) is never mislabeled. The
spine order, the ids, and the files are untouched, and the change is invisible
to epubcheck, so repairs it fires alone are accepted under the no-worse bar.

### `--fix-comment-double-hyphen`

replace double hyphens inside XML comments with an en dash (RSC-016).

Replace `--` sequences inside XML comments with en-dashes. `--` is illegal
inside an XML comment (a fatal RSC-016: the book opens in lenient readers but
never passes epubcheck).

The edit stays inside comment bodies in content documents, the NCX, and the OPF
alike. Text nodes and CDATA sections are never touched, and each comment's
terminator is left intact. This is the one deliberate exception to the rule
that comments are never rewritten.

### `--fix-unbound-prefix`

bind an undeclared namespace prefix inline on the element that uses it.

Bind a prefix the OPF never declares in scope, inline on the element that uses
it (a fatal RSC-016, "prefix is not bound"). Two shapes left by calibre's
metadata writer qualify: a `dc:identifier` carrying `ns0:scheme` while its
`xmlns:ns0` declaration sits on a sibling, out of XML scope; and a `dc:`
element whose own name is unbound because every other `dc:` element
self-declares `xmlns:dc` except that one. Either one fatals the whole package.

The namespace URI is evidence-based, never guessed: the same prefix declared
elsewhere in the document, with every declaration agreeing, or the use site's
own namespace under an OPF-namespaced package (the OPF namespace for a Dublin
Core element's attributes, the DC namespace for a `dc:` element name). Anything
else refuses the document untouched.

Runs on the OPF only. Content documents are not touched; their unbound prefixes
have the `--strip-bad-attrs` drop.

### `--rewire-package-uid`

point a dangling or missing package UID at one existing identifier.

Wire the package's `unique-identifier` to the ID of its sole nonempty Dublin
Core identifier. Preserve valid wiring and identifier text. Duplicate IDs,
ambiguous metadata, and archives with encryption metadata are left untouched.

### `--recover-uid-from-ncx`

recover a missing or empty package identifier from a single NCX dtb:uid.

Restore a missing or empty `<dc:identifier>` in the package metadata from the
sole associated NCX document's `dtb:uid` meta value, keeping the identifier
value verbatim.

Existing nonempty identifiers are never replaced. Archives with encryption or
signature descriptors, multiple container rootfiles, multiple NCX candidates,
conflicting spine `toc` targets, or blank UID values are left untouched.

### `--fix-ncx-structure`

repair missing NCX version/ids/dtb:uid, duplicate NCX ids, and stale spine toc.

Complete deterministic NCX navigation wiring: add `version="2005-1"` when
missing on `<ncx>`, generate unique IDs for `navPoint`, `pageTarget`, and
`navTarget` elements that lack one, rename unreferenced duplicate NCX IDs
(first occurrence keeps the name), insert a missing `dtb:uid` meta into
`<head>` when a unique OPF identifier is known, and repair a missing, dangling,
or non-NCX `<spine toc>` attribute when the manifest declares exactly one NCX
item.

Chapters are never reordered, ToC labels are never synthesized, and conflicting
`dtb:uid` declarations or ambiguous multiple NCX items are left for human
review.

### `--fix-opf-metadata`

remove empty optional dc:* elements and normalize UTC/locale metadata lexemes.

Remove truly empty optional Dublin Core elements in package metadata (never
`dc:title`, `dc:language`, or `dc:identifier`, never Unicode whitespace such as
NBSP, and never elements carrying an `id`, semantic `opf:*` attributes,
children, or comments).

Normalize equivalent UTC suffixes (`+00:00`, `-00:00`, `+0000`, `-0000`, `z`)
to `Z` on EPUB 3 `dcterms:modified` without altering non-zero offsets, and
normalize `_` to `-` in `dc:language` when the result is valid BCP 47 syntax.

### `--fix-charset-encoding`

transcode byte-verified non-UTF-8 CSS and reconcile stale XHTML charset meta.

Transcode standalone `.css` files with verified UTF-16 BOMs or declared legacy
single-byte `@charset` encodings (`iso-8859-1`, `windows-1252`, `latin1`,
`us-ascii`) to UTF-8 with round-trip verification (updating stale labels on
ASCII or UTF-8 BOM stylesheets while refusing ambiguous non-ASCII UTF-8 bytes
under legacy labels and never emitting U+FFFD).

Also reconciles stale legacy `<meta charset>` and `<meta
http-equiv="Content-Type">` labels in verified UTF-8 XHTML documents to
`utf-8`, refusing contradictory charset declarations and leaving non-UTF-8 XML
declarations untouched. Accepted under the no-worse bar.

### `--normalize-media-types`

normalize OPF manifest media types from verified resource bytes.

Verify manifest member bytes and correct mismatched `media-type` declarations:
content-proven well-formed XHTML (including extensionless and non-spine items)
declared as `text/html` or generic XML/text/binary, conclusive raster
PNG/JPEG/GIF images even when the file extension is stale (without renaming the
file), and nonpreferred legacy font MIME types for unobfuscated fonts.

Fallback-chained items, external URLs, obfuscated or encrypted fonts, and
malformed HTML are left untouched. Accepted under the no-worse bar.

### `--fix-ocf-hygiene`

prune reserved manifest rows, empty ZIP directories, and leading-slash rootfiles.

Remove unreferenced manifest items pointing to reserved OCF paths (`mimetype`
or `META-INF/*`) while keeping the archive members intact, omit genuinely empty
optional ZIP directory entries (`PKG-014`), and strip an erroneous leading `/`
from `META-INF/container.xml` `rootfile` `full-path` attributes when the
relative path uniquely names an existing archive entry.

Non-empty directories, path traversal, colliding names, and referenced manifest
rows are left untouched. Accepted under the no-worse bar.

### `--fix-version-grammar`

strip redundant cross-version OPF attrs and infer version with structural proof.

On EPUB 2 packages, remove redundant EPUB 3 OPF attributes when an equivalent
EPUB 2 representation already exists: `properties="cover-image"` on an item
already named by `<meta name="cover">`, and
`page-progression-direction="default"` on `<spine>`. Non-default progression
directions (`rtl`/`ltr`) and sole cover properties stay.

When `<package>` has a missing or unrecognized version (never OEB 1.x), set
`2.0` or `3.0` only when package structure unanimously proves that single
version.

### `--prune-package-self-refs`

remove unused manifest items that point to the EPUB package.

Remove a manifest row whose href is empty, fragment-only, or points back to the
package document. The row must carry no OPF references or additional role
attributes. The actual package and its rootfile stay intact.

### `--fix-package-version`

normalize known EPUB package version tokens (OPF-001).

Rewrite only the actual package version. The supported spellings are `1.0` and
`2.0.1` to `2.0`, and `3.1` to `3.0`. Missing, ambiguous, and unknown versions
remain untouched.

### `--fix-doctype`

replace a forbidden DOCTYPE with the profile's expected form (HTM-004).

Replace each content document's DOCTYPE when it differs from the form its
package profile expects (HTM-004). EPUB 3 expects `<!DOCTYPE html>`, so an
XHTML 1.x public doctype is a violation. EPUB 2's OPS content docs are XHTML 1.1, so an XHTML 1.0 doctype, or a bare `<!DOCTYPE html>`, is replaced with the
XHTML 1.1 declaration. The package version must be known: an unknown version
licenses nothing.

A declaration that differs only in spacing is left alone, and an absent DOCTYPE
is legal in both profiles and is never inserted. A DOCTYPE carrying an internal
subset is never touched, since the subset declares entities and swapping it
would change what the parser resolves.

### `--prune-invalid-guide-refs`

remove guide references to a missing file or a non-content file (OPF-032).

Remove guide `<reference>` elements whose target is declared in the manifest
but is not an OPS content document (OPF-032; the common fingerprint is a Random
House guide block pointing cover references at JPEGs). Both self-closed and
paired elements are removed. The guide is furniture, so removal is
content-neutral.

A reference to a file that is in neither the manifest nor the book is removed
too (OPF-031 with RSC-007). It stays when a file of the same name is elsewhere
in the book. A file that is present but undeclared belongs to
`--declare-missing-items`. External references stay. A guide left with no
references is removed.

### `--fix-item-properties`

declare content properties on EPUB3 manifest items (OPF-014).

Scan each content document for what epubcheck wants declared (OPF-014, "The
property X should be declared in the OPF"): `scripted` from a classic script,
module, script processing directive, `<form>`, or standard event attribute,
including in a declared standalone SVG. Collect `svg` from an `<svg>` element,
and `remote-resources` from HTTP(S) references in `src`, `link href`, or a CSS
`url()` in an inline style or style block. Declare `mathml` for MathML and
`switch` for `<epub:switch>`. Data blocks, comments, and display text do not
count. The tokens are merged into the owning manifest item's `properties`
attribute, sorted and deduplicated.

EPUB 3 packages only: on EPUB 2 the attribute is itself a finding, so there the
flag does nothing and the finding stays in the report. Declares reality and
changes no content.

### `--prune-stale-scripted`

remove stale scripted declarations from inert EPUB3 documents (OPF-015).

Remove only the `scripted` token when the EPUB 3 item resolves to a readable
XHTML or SVG document with no scripting. JSON data blocks are inert. Scripts,
forms, event handlers, embedded documents, and unclear markup keep the
declaration. Other property tokens are preserved.

### `--fix-svg-xlink`

bind a missing XLink prefix in standalone SVG (RSC-016).

Add the standard XLink namespace to the SVG root when markup actually uses the
unbound `xlink` prefix. Existing bindings, references and other namespaces are
preserved. Conflicting bindings and other XML errors are left for manual
review.

## Lossy strips

*These delete converter-injected content; accepted on a no-worse bar.*

### `--strip-pagination`

LOSSY: page numbers/running heads baked into the body text.

Remove print page numbers and running headers that a PDF or OCR conversion
baked into the body text as literal paragraphs, where they reflow into the
middle of a sentence ("where the hay cart **16** was taking him"). It removes
only that injected furniture, never the author's prose. Where a number split a
sentence it rejoins the two paragraphs, closing up a word split like `compli-`
/ `mentary`, and it preserves roman chapter numbers, page-list nav anchors, and
years.

A roman numeral counts as a page number only when it is well-formed and under
100, so ordinary words (`mid`, `mix`, `civil`) are never mistaken for pages. A
book is treated as paginated only when it has both a dense run of arabic
numbers and several confident mid-sentence interrupts, so a merely
chapter-numbered book is left alone. Navigation anchors are real ids only (`id`
and `xml:id`); a `data-id` is arbitrary data no reader can resolve.

Every removal requires prose flow. A digit enclosed by foreign markup on both
sides (a lone recipe-quantity table cell) is layout content, never page
furniture, and a confident merge runs only when the whole corridor between the
merged paragraphs is plain text. A document whose standalone-number values are
substantially shared with other documents (25% or more) carries the book's own
numbering (verse stanzas, sections that restart per unit, so their values
reappear, unlike page numbers, which are unique), and the strip takes no
numbers from it.

Four safety nets guard every edit: character conservation, `p`/`a` tag balance,
an all-tag open/close delta check, and the epubcheck no-regression check. Any
failure leaves the document untouched.

### `--strip-broken-tags`

LOSSY: incomplete closing tags rendered as text (/p&gt;).

Remove leaked HTML closing tags missing their opening bracket (`/p>` rendered
as raw text at a whitespace or text-node boundary). Complete escaped tags, code
examples, and script data are preserved.

### `--strip-watermarks`

LOSSY: producer stamps (OceanofPDF ...) and marker files.

Remove known producer and distributor watermarks (OceanofPDF, ABC Amber LIT
Converter, and the like) and stray marker files. The pass locates the stamp and
deletes the outermost wrapper whose entire visible text is the stamp, so prose
that merely mentions the URL is preserved.

When the stamp link sits inline, the bare `<a>` element is deleted under one of
two conditions: it is the only `<a>` in the match and its body is tag-free text
no longer than a stamp (120 normalized characters) that carries the stamp's own
text; or its visible text is exactly the watermark. Anything larger, such as an
unclosed stamp anchor that swallowed prose, is refused, counted, and reported
for manual repair rather than deleted.

### `--strip-stub-docs`

LOSSY: repeated placeholder spine docs, full manifest/NCX cascade.

Drop spine documents whose entire visible body text is one identical short
placeholder repeated across the spine: the Bookmate-style export whose chapters
are all the same "content unavailable" notice, which passes epubcheck because
the placeholder is valid XHTML.

The drop cascades through the archive entries, manifest items, spine order, NCX
navPoints, nav toc entries, and the OPF guide references naming a dropped file.
The dropped files also count as absent to the broken-reference machinery, so
when `--prune-missing-resources` runs in the same pass, a surviving document's
link into a dropped stub is stripped, with its anchor text kept, instead of
dangling. The book then opens straight into its real chapters.

The identity rule is deliberately conservative: the same body text in at least
3 documents covering at least 30% of the spine, each short but not blank, with
the pool taken from the `<body>` span. Pages that carry an `<img>` or `<image>`
are exempt whatever short text they hold, since a cover or an illustrated
divider is never a stub however it is stamped.

A book whose every spine doc is the stub is refused outright: that book is
empty and needs a re-source, never a repair.

## Repairs by EPUBCheck code

Each code lists the repairs that can clear it. One code covers many defects, so
read the message, then the entry above. A repair without a code fixes something
the validator does not report.

| Code | Repairs |
|---|---|
| CSS-001 | `--fix-legacy-css` |
| CSS-004 | `--fix-charset-encoding` |
| CSS-007 | `--fix-media-types`, `--normalize-media-types` |
| CSS-008 | `--fix-css-syntax`, `--fix-legacy-css`, `--fix-cdata-terminator` |
| HTM-004 | `--fix-doctype` |
| HTM-046 | `--fix-svg-casing` |
| NCX-001 | `--fix-ncx-structure` |
| OPF-001 | `--fix-version-grammar`, `--fix-package-version` |
| OPF-002 | `--fix-container` |
| OPF-014 | `--fix-item-properties` |
| OPF-015 | `--fix-missing-scripts`, `--prune-stale-scripted` |
| OPF-029 | `--fix-media-types`, `--normalize-media-types` |
| OPF-030 | `--fix-unique-identifier`, `--rewire-package-uid`, `--recover-uid-from-ncx` |
| OPF-031 | `--prune-invalid-guide-refs` |
| OPF-032 | `--prune-invalid-guide-refs` |
| OPF-035 | `--fix-spine-mimes` |
| OPF-049 | `--prune-orphaned-spine`, `--fix-ncx-structure` |
| OPF-050 | `--fix-ncx-structure` |
| OPF-053 | `--fix-opf-dates`, `--fix-opf-metadata` |
| OPF-054 | `--fix-opf-dates` |
| OPF-060 | `--rename-case-collisions` |
| OPF-063 | `--fix-page-map` |
| OPF-074 | `--dedupe-opf-entries` |
| OPF-092 | `--fix-opf-metadata` |
| OPF-099 | `--fix-ocf-hygiene`, `--prune-package-self-refs` |
| PKG-010 | `--encode-url-spaces` |
| PKG-014 | `--fix-ocf-hygiene` |
| PKG-027 | `--normalize-zip-compression` |
| RSC-001 | `--prune-dead-spine`, `--encode-ref-delims`, `--prune-missing-resources` |
| RSC-005 | `--fix-ids`, `--add-img-alt`, `--strip-presentational-attrs`, `--fix-empty-body`, `--fix-missing-title`, `--fix-id-colons`, `--unwrap-block-in-inline`, `--strip-invalid-value`, `--unwrap-illegal-tags`, `--strip-epub3-attrs`, `--wrap-blockquote-inline`, `--relocate-table-filepos`, `--wrap-body-inline`, `--strip-empty-body-anchors`, `--fix-nested-anchors`, `--dedupe-landmarks`, `--prune-empty-nav`, `--fix-nav-aria-name`, `--fix-body-role`, `--fix-svg-casing`, `--fix-lang-dir`, `--fix-nested-lists`, `--fix-legacy-attrs`, `--convert-legacy-markup`, `--downgrade-epub3-tags`, `--wrap-bare-xhtml`, `--fix-page-map`, `--fix-svg-dup-ids`, `--fix-duplicate-ids`, `--fix-opf-scheme`, `--fix-container-version`, `--dedupe-guides`, `--fix-ncx-ref`, `--strip-empty-identifiers`, `--recover-uid-from-ncx`, `--fix-ncx-structure`, `--fix-opf-metadata`, `--fix-charset-encoding`, `--fix-version-grammar` |
| RSC-007 | `--repoint-missing-paths`, `--prune-missing-css-imports`, `--strip-dead-font-faces`, `--prune-missing-resources`, `--prune-dangling-ncx-targets`, `--fix-missing-scripts`, `--fix-css-images`, `--prune-invalid-guide-refs` |
| RSC-008 | `--declare-missing-items` |
| RSC-011 | `--recover-auxiliary-spine` |
| RSC-012 | `--repoint-moved-fragments`, `--strip-broken-anchors` |
| RSC-016 | `--reserialize`, `--strip-bad-attrs`, `--escape-unknown-entities`, `--fix-double-colon-tags`, `--fix-unterminated-entities`, `--fix-misnested-inline`, `--fix-stray-close`, `--fix-unterminated-attr`, `--fix-unclosed-inline`, `--wrap-bare-xhtml`, `--fix-comment-double-hyphen`, `--fix-unbound-prefix`, `--fix-svg-xlink` |
| RSC-017 | `--dedupe-guides` |
| RSC-020 | `--encode-ref-brackets`, `--strip-broken-anchors`, `--fix-uri-refs`, `--encode-url-spaces` |
| RSC-026 | `--fix-ocf-hygiene` |
| RSC-028 | `--transcode-xml-utf8` |
| RSC-032 | `--fix-media-types` |
