"""Tests for the deterministic repair transforms, using the real malformations the
2026 Calibre audit turned up. Each cleaned fragment is checked for the specific fix
and, where it forms a whole document, re-parsed to prove well-formedness."""

import unittest
import xml.etree.ElementTree as ET

from bindery.transforms import (
    HTML_TRANSFORMS,
    add_img_alt,
    apply_transforms,
    body_visible_text,
    css_protected_tags,
    drop_duplicate_xmlns,
    encode_url_spaces,
    escape_bare_amp,
    escape_unknown_entities,
    fix_cdata_terminator,
    fix_double_colon_tags,
    fix_duplicate_ids,
    fix_empty_body,
    fix_id_colons,
    fix_misnested_inline,
    fix_missing_title,
    fix_named_entities,
    fix_ncx_playorder,
    fix_ncx_src_fragments,
    fix_stray_close,
    fix_svg_dup_ids,
    fix_unbound_prefixes,
    fix_unclosed_inline,
    fix_unterminated_attr,
    self_close_void,
    strip_attrs_in_start_tags,
    strip_broken_tags,
    strip_invalid_attributes,
    strip_invalid_value,
    strip_prolog_junk,
    style_block_tags,
    unwrap_block_in_inline,
    unwrap_illegal_tags,
    walk_attrs,
)


class TestAddImgAlt(unittest.TestCase):
    def test_missing_alt_added(self):
        out, n = add_img_alt('<img src="index-1_1.jpg" class="calibre1"/>')
        self.assertEqual(n, 1)
        self.assertEqual(out, '<img src="index-1_1.jpg" class="calibre1" alt=""/>')

    def test_existing_alt_untouched_either_quote_style(self):
        for frag in (
            '<img src="a.jpg" alt="a photo"/>',
            "<img src='a.jpg' alt=''/>",
            '<img alt="" src="a.jpg"/>',
        ):
            self.assertEqual(add_img_alt(frag), (frag, 0), frag)

    def test_idempotent(self):
        out, _ = add_img_alt('<img src="a.jpg">')
        self.assertEqual(add_img_alt(out), (out, 0))

    def test_open_tag_form_kept_open(self):
        # self_close_void owns the slash; this transform must not add one.
        out, n = add_img_alt('<img src="a.jpg">')
        self.assertEqual((out, n), ('<img src="a.jpg" alt="">', 1))

    def test_data_alt_is_not_alt(self):
        out, n = add_img_alt('<img src="a.jpg" data-alt="x"/>')
        self.assertEqual(n, 1)
        self.assertIn('alt=""', out)
        self.assertIn('data-alt="x"', out)

    def test_gt_inside_attribute_value(self):
        out, n = add_img_alt('<img src="a.jpg" title="a > b"/>')
        self.assertEqual(n, 1)
        self.assertEqual(out, '<img src="a.jpg" title="a > b" alt=""/>')

    def test_cdata_and_comments_untouched(self):
        doc = '<img src="a.jpg"/><!-- <img src="b.jpg"/> -->'
        out, n = add_img_alt(doc)
        self.assertEqual(n, 1)
        self.assertIn('<!-- <img src="b.jpg"/> -->', out)

    def test_result_is_well_formed(self):
        out, _ = add_img_alt('<body><img src="a.jpg"/><p>x</p></body>')
        ET.fromstring(out)


class TestEscapeUnknownEntities(unittest.TestCase):
    def test_unknown_escaped_known_untouched(self):
        out, n = escape_unknown_entities("<p>&foo; &nbsp; &amp; &#160; &bar;</p>")
        self.assertEqual(n, 2)
        self.assertIn("&amp;foo;", out)
        self.assertIn("&amp;bar;", out)
        self.assertIn("&nbsp;", out)  # known: left for fix_named_entities
        self.assertIn("&#160;", out)  # numeric refs are never entity names
        # idempotent: the &amp; it produced is predefined and stays put
        self.assertEqual(escape_unknown_entities(out), (out, 0))

    def test_internal_subset_skips_whole_document(self):
        # An internal DTD subset can declare the entity, making it legitimate; the
        # escape would then change visible text, so such documents are left alone.
        doc = '<!DOCTYPE html [<!ENTITY foo "bar">]><html><p>&foo;</p></html>'
        self.assertEqual(escape_unknown_entities(doc), (doc, 0))

    def test_plain_doctype_does_not_skip(self):
        doc = "<!DOCTYPE html><html><p>&foo;</p></html>"
        out, n = escape_unknown_entities(doc)
        self.assertEqual(n, 1)
        self.assertIn("&amp;foo;", out)

    def test_cdata_and_comments_untouched(self):
        doc = "<p>&foo;</p><![CDATA[&foo;]]><!-- &foo; -->"
        out, n = escape_unknown_entities(doc)
        self.assertEqual(n, 1)
        self.assertIn("<![CDATA[&foo;]]>", out)
        self.assertIn("<!-- &foo; -->", out)


class TestCoreEntityInternalSubsetGuards(unittest.TestCase):
    """Issue #221: the CORE entity repairs skip internal-subset documents
    wholesale, like the opt-in escape always has. A DTD declaration (custom,
    or a redefinition of a table-known name) is authoritative; a table-driven
    rewrite would replace DTD-supplied text."""

    def test_named_entities_skip_redefined_name(self):
        # The subset redefines &copy; as its own text; the table's numeric
        # ref (&#169;) would overwrite the DTD's expansion.
        doc = (
            '<!DOCTYPE html [<!ENTITY copy "Editorial note">]>'
            "<html><p>&copy;</p></html>"
        )
        self.assertEqual(fix_named_entities(doc), (doc, 0))

    def test_bare_amp_skips_declared_underscore_name(self):
        # The bare-amp matcher only accepts [a-zA-Z0-9] names, so a declared
        # underscore entity reads as bare; escaping it would corrupt the text.
        doc = (
            '<!DOCTYPE html [<!ENTITY chapter_title "One">]>'
            "<html><p>&chapter_title;</p></html>"
        )
        self.assertEqual(escape_bare_amp(doc), (doc, 0))

    def test_protected_spans_do_not_end_the_document_subset_guard(self):
        for protected in (
            "<!-- publisher note -->",
            "<style>/*<![CDATA[*/p { color: black }/*]]>*/</style>",
        ):
            doc = (
                '<!DOCTYPE html [<!ENTITY copy "Editorial note">'
                '<!ENTITY chapter_title "One">]>'
                f"<html>{protected}<p>&copy; &chapter_title;</p></html>"
            )
            for transform in (fix_named_entities, escape_bare_amp):
                with self.subTest(transform=transform.__name__, protected=protected):
                    self.assertEqual(transform(doc), (doc, 0))

    def test_plain_doctype_still_repairs(self):
        for prefix in ("", "<?note <!DOCTYPE example [ ?><!-- publisher note -->"):
            with self.subTest(prefix=prefix):
                doc = (
                    f"{prefix}<!DOCTYPE html><html><p>&copy; &chapter_title;</p></html>"
                )
                named, n1 = fix_named_entities(doc)
                self.assertEqual(n1, 1)
                self.assertIn("&#169;", named)
                amp, n2 = escape_bare_amp(doc)
                self.assertEqual(n2, 1)
                self.assertIn("&amp;chapter_title;", amp)

    def test_subset_after_quoted_system_literal_still_skips(self):
        # The naive [^>\[]* scan stopped at the ">" inside the quoted system
        # literal, defeating the skip; the span scanner honours quotes, so a
        # real subset after one still guards (issue #221 review).
        doc = (
            '<!DOCTYPE html SYSTEM "a>b.dtd" [<!ENTITY copy "Editorial note">]>'
            "<html><p>&copy;</p></html>"
        )
        self.assertEqual(fix_named_entities(doc), (doc, 0))

    def test_quoted_system_literal_bracket_does_not_skip(self):
        # A "[" inside a quoted system literal is not a subset; the document
        # is subset-free and the core repairs run (issue #221 review).
        doc = '<!DOCTYPE html SYSTEM "a[b.dtd"><html><p>&copy;</p></html>'
        out, n = fix_named_entities(doc)
        self.assertEqual(n, 1)
        self.assertIn("&#169;", out)


class TestVoidElements(unittest.TestCase):
    def test_unclosed_link_br_img(self):
        for frag in (
            '<link href="x.css" rel="stylesheet">',
            "<br>",
            '<img src="a.jpg">',
        ):
            out, n = self_close_void(frag)
            self.assertEqual(n, 1, frag)
            self.assertTrue(out.endswith("/>"), out)

    def test_terminal_slash_spacing_and_quoted_slashes(self):
        for original, repaired in (
            ("<p>a<br / >b</p>", "<p>a<br/>b</p>"),
            ('<img src="a.jpg" /  >', '<img src="a.jpg"/>'),
            (
                '<link href="https://example.com/">',
                '<link href="https://example.com/"/>',
            ),
        ):
            with self.subTest(original=original):
                self.assertEqual(self_close_void(original), (repaired, 1))
                self.assertEqual(self_close_void(repaired), (repaired, 0))
        self.assertEqual(self_close_void("<br />"), ("<br />", 0))

    def test_orphaned_end_tag_swallowed(self):
        out, n = self_close_void('<img src="a.jpg"></img>')
        self.assertEqual(n, 2)
        self.assertEqual(out, '<img src="a.jpg"/>')

        out, n = self_close_void("<br></br>")
        self.assertEqual(n, 2)
        self.assertEqual(out, "<br/>")

    def test_already_self_closed_untouched(self):
        for frag in ("<br/>", '<img src="a.jpg"/>', '<link href="x"/>'):
            out, n = self_close_void(frag)
            self.assertEqual(n, 0)
            self.assertEqual(out, frag)

    def test_non_void_untouched(self):
        out, n = self_close_void("<p>hi</p><div>x</div>")
        self.assertEqual(n, 0)
        self.assertEqual(out, "<p>hi</p><div>x</div>")

    def test_void_name_as_prefix_of_other_tag_untouched(self):
        # Regression: `<col` must not match inside `<colgroup>` (the Purr bug, which
        # self-closed <colgroup> and orphaned its </colgroup>). Same for meta/source/etc.
        for frag in (
            "<colgroup><col/></colgroup>",
            "<metadata>x</metadata>",
            "<sourcefile>y</sourcefile>",
            "<embedded>z</embedded>",
        ):
            out, n = self_close_void(frag)
            self.assertEqual(n, 0, frag)
            self.assertEqual(out, frag)

    def test_gt_inside_attribute_value(self):
        # A `>` inside a quoted attribute must not end the tag early.
        out, n = self_close_void('<img alt="2 > 1" src="x.jpg">')
        self.assertEqual(n, 1)
        self.assertEqual(out, '<img alt="2 > 1" src="x.jpg"/>')

    def test_self_closed_with_space_untouched(self):
        out, n = self_close_void("<br />")
        self.assertEqual(n, 0)
        self.assertEqual(out, "<br />")

    def test_hyphenated_custom_element_untouched(self):
        # `-`, `:`, `.` are XML name characters but not \w, so the old `\b` boundary
        # still matched `<col` inside `<col-group>` and self-closed it.
        for frag in (
            "<col-group><p>a</p></col-group>",
            "<source-list>s</source-list>",
            "<img.caption>t</img.caption>",
        ):
            out, n = self_close_void(frag)
            self.assertEqual(n, 0, frag)
            self.assertEqual(out, frag)


class TestEntities(unittest.TestCase):
    def test_nbsp_deg_eacute_to_numeric(self):
        out, n = fix_named_entities("a&nbsp;b&deg;c&eacute;d")
        self.assertEqual(n, 3)
        self.assertEqual(out, "a&#160;b&#176;c&#233;d")

    def test_predefined_entities_kept(self):
        out, n = fix_named_entities("a &amp; b &lt; c &gt; d")
        self.assertEqual(n, 0)
        self.assertEqual(out, "a &amp; b &lt; c &gt; d")

    def test_unknown_entity_left_alone(self):
        out, n = fix_named_entities("&notarealentity;")
        self.assertEqual(n, 0)
        self.assertEqual(out, "&notarealentity;")

    def test_multi_codepoint_entity_expanded(self):
        # &NotEqualTilde; is U+2242 U+0338: one reference per codepoint, same glyph.
        out, n = fix_named_entities("a&NotEqualTilde;b")
        self.assertEqual(n, 1)
        self.assertEqual(out, "a&#8770;&#824;b")


class TestBareAmp(unittest.TestCase):
    def test_bare_amp_escaped(self):
        out, n = escape_bare_amp("Salt & Pepper")
        self.assertEqual(n, 1)
        self.assertEqual(out, "Salt &amp; Pepper")

    def test_valid_refs_not_doubled(self):
        s = "&amp; &nbsp; &#160; &#x1F600;"
        out, n = escape_bare_amp(s)
        self.assertEqual(n, 0)
        self.assertEqual(out, s)

    def test_bare_amp_in_url_attribute_is_core(self):
        # The HTM-025 'unescaped ampersand' shape in a query string: the core
        # transform already covers attribute values (transforms run on raw text).
        out, n = escape_bare_amp('<a href="page?a=1&b=2">x</a>')
        self.assertEqual(n, 1)
        self.assertEqual(out, '<a href="page?a=1&amp;b=2">x</a>')


class TestEncodeUrlSpaces(unittest.TestCase):
    def test_double_quoted(self):
        out, n = encode_url_spaces('<a href="a b.htm">x</a>')
        self.assertEqual((out, n), ('<a href="a%20b.htm">x</a>', 1))

    def test_single_quoted(self):
        out, n = encode_url_spaces("<img src='i 1.jpg'/>")
        self.assertEqual((out, n), ("<img src='i%201.jpg'/>", 1))

    def test_namespaced_prefix_covered(self):
        out, n = encode_url_spaces('<image xlink:href="a b.png"/>')
        self.assertEqual((out, n), ('<image xlink:href="a%20b.png"/>', 1))

    def test_data_href_is_not_href(self):
        s = '<a data-href="a b.htm" href="c d.htm">x</a>'
        out, n = encode_url_spaces(s)
        self.assertEqual(n, 1)
        self.assertIn('data-href="a b.htm"', out)
        self.assertIn('href="c%20d.htm"', out)

    def test_other_attributes_untouched(self):
        s = '<a title="a b" href="c.htm">x</a>'
        self.assertEqual(encode_url_spaces(s), (s, 0))

    def test_idempotent(self):
        out, _ = encode_url_spaces('<a href="a b.htm">x</a>')
        self.assertEqual(encode_url_spaces(out), (out, 0))

    def test_protected_spans_untouched(self):
        s = '<!-- keep href="a b.htm" --><a href="c d.htm">x</a>'
        out, n = encode_url_spaces(s)
        self.assertEqual(n, 1)
        self.assertIn('<!-- keep href="a b.htm" -->', out)
        self.assertIn('href="c%20d.htm"', out)

    def test_display_text_html_is_not_an_attribute(self):
        # issue #19: a book that TEACHES HTML carries href="..." in its
        # display text, and the unanchored regex paired the phantom quote
        # with the next real markup quote -- encoding a space inside the
        # real start tag's element name (two RSC-016 parse fatals on a
        # web-exploitation handbook). Only the real attribute encodes.
        s = (
            '<p>shown: &lt;a href="mailto:x@y.z?<br class="c"/>&gt;</p>'
            '<a href="real one.htm">x</a>'
        )
        out, n = encode_url_spaces(s)
        self.assertEqual(n, 1)
        self.assertIn('href="mailto:x@y.z?<br class="c"/>', out)
        self.assertIn('href="real%20one.htm"', out)

    def test_processing_instruction_href_is_encoded(self):
        # the xml-stylesheet PI carries a real reference too; the anchor
        # walk covers it so anchoring never loses a fix the text-level
        # regex used to make
        s = '<?xml version="1.0"?><?xml-stylesheet href="a b.css"?><r/>'
        out, n = encode_url_spaces(s)
        self.assertEqual(
            (out, n),
            ('<?xml version="1.0"?><?xml-stylesheet href="a%20b.css"?><r/>', 1),
        )

    def test_count_is_per_value_across_a_comment(self):
        # the anchored walk runs per protected-span segment; the count must
        # be the number of encoded values, not value x segment
        s = '<a href="a b.htm">x</a><!-- c --><a href="c d.htm">y</a>'
        out, n = encode_url_spaces(s)
        self.assertEqual(n, 2)
        self.assertEqual(out.count("%20"), 2)


class TestPrologAndXmlns(unittest.TestCase):
    def test_strip_bom_and_junk(self):
        out, n = strip_prolog_junk('﻿  <?xml version="1.0"?><r/>')
        self.assertEqual(n, 1)
        self.assertTrue(out.startswith("<?xml"))

    def test_clean_prolog_untouched(self):
        s = '<?xml version="1.0"?><r/>'
        out, n = strip_prolog_junk(s)
        self.assertEqual((out, n), (s, 0))

    def test_legal_leading_whitespace_is_not_a_fix(self):
        # Whitespace in the prolog is legal XML when no declaration follows it.
        # Counting it as a fix marked the document changed, which forced repair_epub's
        # decode("utf-8", "replace") round-trip on a file that had nothing wrong.
        s = '\n<!DOCTYPE html>\n<html xmlns="a"><body/></html>'
        self.assertEqual(strip_prolog_junk(s), (s, 0))

    def test_whitespace_before_xml_declaration_is_stripped(self):
        # A declaration must be the very first thing in the document, so here the
        # leading whitespace really is fatal.
        out, n = strip_prolog_junk('\n  <?xml version="1.0"?><r/>')
        self.assertEqual((out, n), ('<?xml version="1.0"?><r/>', 1))

    def test_bom_stripped_without_a_declaration(self):
        out, n = strip_prolog_junk("﻿<!DOCTYPE html><html/>")
        self.assertEqual((out, n), ("<!DOCTYPE html><html/>", 1))

    def test_calibre_cdata_style_wrapper_is_never_amputated(self):
        # the 2026-10-24 surgery: Calibre wraps inline CSS in
        # /*<![CDATA[*/ ... /*]]>*/; the bare CDATA protection ended at the
        # first ]]>, leaving the trailing */ as an outside segment that
        # strip_prolog_junk amputated (a phantom fix truncating the CSS
        # comment: one CSS-008 "Premature end of file" per wrapped file,
        # 111 gate-rejected books library-wide)
        s = (
            '<?xml version="1.0"?><html><head><style type="text/css">'
            "/*<![CDATA[*/ p { color: red } /*]]>*/</style></head>"
            "<body/></html>"
        )
        self.assertEqual(strip_prolog_junk(s), (s, 0))
        self.assertIn("/*]]>*/", s)

    def test_truncated_calibre_wrapper_still_reachable_for_the_terminator_fix(self):
        # a genuinely truncated closer (no trailing */) must stay outside the
        # protected span so --fix-cdata-terminator can still see and repair it
        s = (
            '<?xml version="1.0"?><html><head><style type="text/css">'
            "/*<![CDATA[*/ p { color: red } /*]]></style></head>"
            "<body/></html>"
        )
        self.assertEqual(strip_prolog_junk(s), (s, 0))
        self.assertNotIn("/*]]>*/", s)  # the truncated shape, preserved as-is

    def test_real_junk_still_stripped(self):
        out, n = strip_prolog_junk("\xef\xbb\xbfstray bytes<html/>")
        self.assertEqual(n, 1)
        self.assertTrue(out.startswith("<html/>"))

    def test_junk_stripped_without_a_declaration(self):
        out, n = strip_prolog_junk("stray<html/>")
        self.assertEqual((out, n), ("<html/>", 1))

    def test_text_after_inline_comment_survives(self):
        # issue #58: the prolog rule ran on every outside-protected segment,
        # so the text between a mid-document comment and the next tag was
        # amputated as "prolog", and the gate accepted the loss whenever
        # another document's repair let epubcheck pass the book. Prolog is
        # only ever the bytes before the document's first markup.
        s = "<html><body><p>keep <!-- note -->these words</p></body></html>"
        self.assertEqual(strip_prolog_junk(s), (s, 0))

    def test_text_after_cdata_survives(self):
        s = "<html><body><p>keep <![CDATA[x < y]]>tail words</p></body></html>"
        self.assertEqual(strip_prolog_junk(s), (s, 0))

    def test_junk_before_a_leading_comment_still_stripped(self):
        # The document may legally open with a comment: the comment's own `<`
        # bounds the scan, and junk before it is still prolog junk. The
        # comment itself is never touched.
        out, n = strip_prolog_junk("stray<!-- c --><html/>")
        self.assertEqual((out, n), ("<!-- c --><html/>", 1))

    def test_duplicate_xmlns_collapsed(self):
        s = '<html xmlns="http://www.w3.org/1999/xhtml" xmlns="http://www.w3.org/1999/xhtml"><body/></html>'
        out, n = drop_duplicate_xmlns(s)
        self.assertEqual(n, 1)
        self.assertEqual(out.count('xmlns="'), 1)
        ET.fromstring(out)  # now well-formed

    def test_namespaced_xmlns_kept(self):
        s = '<html xmlns="a" xmlns:epub="b"><body/></html>'
        out, n = drop_duplicate_xmlns(s)
        self.assertEqual(n, 0)
        self.assertEqual(out, s)


class TestStripInvalidAttributes(unittest.TestCase):
    def test_digit_led_attribute_dropped(self):
        # the real Rustonomicon case: a mangled `31=""`
        out, n = strip_invalid_attributes('<circle stroke-dasharray="31" 31="" r="7"/>')
        self.assertEqual(n, 1)
        self.assertEqual(out, '<circle stroke-dasharray="31" r="7"/>')

    def test_unbound_prefix_attribute_dropped(self):
        # the real Selfish Gene case: Office VML v:shapes with no xmlns:v
        out, n = strip_invalid_attributes(
            '<img src="a.jpg" v:shapes="Picture_356" class="x"/>'
        )
        self.assertEqual(n, 1)
        self.assertNotIn("v:shapes", out)
        self.assertIn('src="a.jpg"', out)
        self.assertIn('class="x"', out)

    def test_declared_prefix_kept(self):
        s = '<svg xmlns:xlink="http://www.w3.org/1999/xlink"><image xlink:href="c.png"/></svg>'
        out, n = strip_invalid_attributes(s)
        self.assertEqual(n, 0)
        self.assertEqual(out, s)

    def test_well_formed_untouched(self):
        s = '<p class="a" id="b">text</p><br/>'
        out, n = strip_invalid_attributes(s)
        self.assertEqual((out, n), (s, 0))

    def test_self_closing_slash_survives_unquoted_value(self):
        # The unquoted-value branch used to swallow the tag's own `/`, so dropping the
        # attribute left `<img>`: a well-formed self-closed tag turned into an unclosed
        # one, i.e. this fix introduced the very fatal it exists to remove.
        self.assertEqual(strip_invalid_attributes("<img 31=x/>"), ("<img/>", 1))
        self.assertEqual(strip_invalid_attributes("<p v:foo=bar/>"), ("<p/>", 1))

    def test_unquoted_value_may_end_in_a_slash(self):
        # A trailing `/` belongs to the tag only when `>` follows it; here it is part
        # of the URL and must survive alongside the dropped attribute.
        out, n = strip_invalid_attributes("<a href=http://example.com/ 31=x>t</a>")
        self.assertEqual((out, n), ("<a href=http://example.com/>t</a>", 1))

    def test_epub3_prefix_kept(self):
        s = '<html xmlns:epub="http://www.idpf.org/2007/ops" epub:prefix="math: http://www.w3.org/1998/Math/MathML z3998: http://www.daisy.org/"><body z3998:role="section"><math:math display="block"/></body></html>'
        out, n = strip_invalid_attributes(s)
        self.assertEqual(n, 0)
        self.assertEqual(out, s)


class TestProtectedSpans(unittest.TestCase):
    # Inside CDATA and comments a bare `&`, an entity name, or a `<br>` is literal,
    # legal content; rewriting it would change what renders.

    def test_cdata_left_alone(self):
        cdata = '<script><![CDATA[ if (a & b) say("<br>&nbsp;") ]]></script>'
        s = f"<p>Salt & Pepper</p>{cdata}"
        out, _ = apply_transforms(s, HTML_TRANSFORMS)
        self.assertIn("<p>Salt &amp; Pepper</p>", out)  # outside: still fixed
        self.assertIn(cdata, out)  # inside: byte-for-byte

    def test_comment_left_alone(self):
        comment = "<!-- legal & comment with <hr> and &nbsp; -->"
        s = f"{comment}<p>x<br></p>"
        out, _ = apply_transforms(s, HTML_TRANSFORMS)
        self.assertIn(comment, out)
        self.assertIn("<br/>", out)

    def test_invalid_attrs_in_comment_kept(self):
        s = '<!-- <img v:shapes="x"> --><img v:shapes="y" src="a.jpg"/>'
        out, n = strip_invalid_attributes(s)
        self.assertEqual(n, 1)
        self.assertIn('<!-- <img v:shapes="x"> -->', out)
        self.assertNotIn('v:shapes="y"', out)

    def test_broken_tags_strip_leaves_cdata_and_comments_alone(self):
        # reported 2026-09-08: the broken-tags strip edited inside CDATA and
        # comments, where a leaked-looking fragment is literal text
        text = "<p>x</p><![CDATA[ /p&gt; and &lt;/i&gt; stay ]]><!-- &lt;/b&gt; -->"
        out, n = strip_broken_tags(text)
        self.assertEqual((out, n), (text, 0))

    def test_broken_tags_strip_keeps_script_data_and_literally_authored_text(self):
        script = (
            '<h:script data-note="a > b" type="text/x-template">'
            '<![CDATA["</h:script>"]]>&lt;p&gt; /p&gt; &lt;/p&gt;</h:script>'
        )
        authored = (
            '<p title="quoted /p&gt;">Example &lt;p&gt; text &lt;/p&gt;.</p>'
            "<pre><code> /p&gt; </code> /p&gt; </pre>"
            "<p>See &lt;/p&gt; and path/p&gt;.</p>"
        )
        src = script + authored + "<p>prose /div&gt; continues</p>"
        out, count = strip_broken_tags(src)
        self.assertEqual(
            (out, count), (script + authored + "<p>prose  continues</p>", 1)
        )

    def test_broken_tags_strip_keeps_unclosed_literal_content(self):
        text = '<script type="text/x-template"> /div&gt;'
        self.assertEqual(strip_broken_tags(text), (text, 0))

    def test_illegal_tag_unwrap_leaves_cdata_and_comments_alone(self):
        text = "<p>y</p><![CDATA[if (a) { <w> } ]]><!-- <st>kept</st> -->"
        out, n = unwrap_illegal_tags(text)
        self.assertEqual((out, n), (text, 0))

    def test_illegal_tag_unwrap_still_fires_outside_spans(self):
        out, n = unwrap_illegal_tags("<p>a<w>x</w>b<st>c</st></p>")
        self.assertEqual((out, n), ("<p>axbc</p>", 4))

    def test_span_wrapping_block_with_gt_in_attribute_unwraps(self):
        # the reason the start-tag match is quote-aware at all: the `>` of
        # "a>b" is attribute content, and the span still wraps a block
        text = '<p><span title="a>b"><div class="k">x</div></span>tail</p>'
        out, n = unwrap_block_in_inline(text)
        self.assertEqual((out, n), ('<p><div class="k">x</div>tail</p>', 1))

    def test_failing_span_candidate_cannot_backtrack_explode(self):
        # REGRESSION (0.41.0, the Physics fixture): the quote-aware prefix
        # branches overlap ([^>] also matches quote characters), so in a
        # long apostrophe-rich run with no `>` after a <span, the engine
        # re-partitioned the prefix exponentially on the failing match and
        # spun CPU indefinitely (an 843k-char back-matter document never
        # finished). The possessive `*+` commits to the first partition and
        # makes failure linear. This shape is the guard: the old pattern
        # cannot finish this function call at all.
        import signal
        import time

        run = "don't can't won't it's a>kind of prose, isn't it " * 2000
        doc = "<p><span class='broken " + run + "and no closer.</p>"
        signal.alarm(20)  # belt: fail the test, never hang the suite
        try:
            t0 = time.perf_counter()
            out, n = unwrap_block_in_inline(doc)
            elapsed = time.perf_counter() - t0
        finally:
            signal.alarm(0)
        self.assertEqual(n, 0)
        self.assertEqual(out, doc)  # nothing matched: byte-for-byte
        self.assertLess(elapsed, 5.0)

    def test_illegal_tag_with_gt_in_attribute_value_is_removed_whole(self):
        # a bare [^>]* matcher ended the start tag at the `>` inside the
        # attribute value, mangled the edit, and the gate rejected the run
        # (a phantom fix count on a tag the fix never really removed)
        text = '<p><w title="a>b">x</w>tail</p>'
        out, n = unwrap_illegal_tags(text)
        # tags deleted whole, inner text preserved (the contract)
        self.assertEqual((out, n), ("<p>xtail</p>", 2))

    def test_broken_tags_strip_still_fires_outside_spans(self):
        out, n = strip_broken_tags("<p>end /p&gt; of</p>")
        self.assertEqual((out, n), ("<p>end  of</p>", 1))


class TestStructuralRepairsAreOptIn(unittest.TestCase):
    """The six structural repairs must never ride along in the default pipeline.

    Until v0.17 these ran on every book via HTML_TRANSFORMS, so a plain repair
    could delete attributes, unwrap elements, and fabricate content the author
    never wrote. The default pass is well-formedness only; each structural defect
    must survive it byte-for-byte and yield zero fix counts.
    """

    CASES = {
        "empty body": "<html><head><title>t</title></head><body> </body></html>",
        "missing title": "<html><head></head><body><p>x</p></body></html>",
        "id colons": '<p id="a:b">x</p><a href="#c:d">y</a>',
        "block in inline": "<span><div>x</div></span>",
        "invalid value": '<div class="c" value="7">x</div>',
        "illegal tags": "<w>bold</w><sentence>s</sentence><pagebreak/>",
        "url spaces": '<a href="a b.htm">x</a>',
    }

    def test_default_pipeline_leaves_every_structural_defect_alone(self):
        for name, doc in self.CASES.items():
            with self.subTest(defect=name):
                out, counts = apply_transforms(doc, HTML_TRANSFORMS)
                self.assertEqual((out, counts), (doc, {}))

    def test_each_function_still_fires_when_called_directly(self):
        functions = [
            fix_empty_body,
            fix_missing_title,
            fix_id_colons,
            unwrap_block_in_inline,
            strip_invalid_value,
            lambda s: unwrap_illegal_tags(s),
            encode_url_spaces,
        ]
        for fn, (_, doc) in zip(functions, self.CASES.items(), strict=True):
            with self.subTest(
                transform=fn.__name__ if hasattr(fn, "__name__") else "unwrap"
            ):
                _, n = fn(doc)
                self.assertGreaterEqual(n, 1)


class TestFixMissingTitleSelfClosed(unittest.TestCase):
    """v0.62.0: a self-closed `<title/>` counts as a title present, so the
    fill branch rewrites it instead of letting the injection branch run.
    The 2026-11-03 dry run measured 70 rejections (84 sampled docs, all
    exactly this shape) where the old detector treated `<title/>` as no
    title at all, injected beside it, and epubcheck answered with RSC-005
    'element "title" not allowed here' -- one more error than before."""

    def test_self_closed_title_is_filled_not_duplicated(self):
        doc = "<html><head><title/></head><body><p>x</p></body></html>"
        out, n = fix_missing_title(doc)
        self.assertEqual(n, 1)
        self.assertEqual(
            out, "<html><head><title>Unknown</title></head><body><p>x</p></body></html>"
        )
        self.assertEqual(out.count("<title"), 1)

    def test_empty_paired_title_is_still_filled(self):
        doc = "<html><head><title></title></head><body><p>x</p></body></html>"
        out, n = fix_missing_title(doc)
        self.assertEqual(n, 1)
        self.assertIn("<title>Unknown</title>", out)

    def test_absent_title_still_injects_into_head(self):
        doc = "<html><head></head><body><p>x</p></body></html>"
        out, n = fix_missing_title(doc)
        self.assertEqual(n, 1)
        self.assertIn("<head>\n<title>Unknown</title>", out)

    def test_real_title_still_means_noop(self):
        doc = "<html><head><title>Chapter</title></head><body><p>x</p></body></html>"
        self.assertEqual(fix_missing_title(doc), (doc, 0))


class TestFixEmptyBody(unittest.TestCase):
    """The injection is `<p>&#160;</p>` (issue #25): epubcheck validates EPUB2
    content docs against the XHTML 1.1 DTD, whose body content model is block
    elements only, so the bare `&nbsp;` this fix shipped with never cleared
    the error and was itself an undeclared-entity parse fatal (RSC-016) under
    every DOCTYPE epubcheck does not resolve locally."""

    def test_injects_numeric_entity_in_a_block(self):
        out, n = fix_empty_body("<html><body></body></html>")
        self.assertEqual(n, 1)
        self.assertEqual(out, "<html><body><p>&#160;</p></body></html>")

    def test_never_emits_the_named_entity(self):
        # the issue #25 regression class: &nbsp; is not one of XML's five
        # predefined entities, so it is a parse fatal under a DOCTYPE whose
        # DTD declares no HTML entity set
        out, _ = fix_empty_body("<body></body>")
        self.assertNotIn("&nbsp;", out)

    def test_whitespace_only_body_fires(self):
        out, n = fix_empty_body("<body>\r</body>")
        self.assertEqual(n, 1)
        self.assertEqual(out, "<body>\r<p>&#160;</p></body>")

    def test_body_attributes_and_leading_space_survive(self):
        out, n = fix_empty_body('<body class="chapter">\n</body>')
        self.assertEqual(n, 1)
        self.assertEqual(out, '<body class="chapter">\n<p>&#160;</p></body>')

    def test_case_insensitive_match(self):
        out, n = fix_empty_body("<BODY></BODY>")
        self.assertEqual(n, 1)
        self.assertEqual(out, "<BODY><p>&#160;</p></BODY>")

    def test_non_empty_body_untouched(self):
        for body in ("<body><p>x</p></body>", '<body><img src="a.png"/></body>'):
            with self.subTest(body=body):
                out, n = fix_empty_body(body)
                self.assertEqual((out, n), (body, 0))

    def test_multiple_empty_bodies_count_individually(self):
        # malformed (one body per document), but the count must stay honest
        out, n = fix_empty_body("<body></body><body></body>")
        self.assertEqual(n, 2)
        self.assertEqual(out.count("<p>&#160;</p>"), 2)


class TestFixNcxPlayorder(unittest.TestCase):
    def test_resequences_navpoint_attributes(self):
        ncx = (
            '<navPoint id="a" playOrder="3"/><navPoint id="b" playOrder="7"/>'
            "<navPoint id='c' playOrder='1'/>"
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual(n, 3)
        self.assertIn('<navPoint id="a" playOrder="1"/>', out)
        self.assertIn('<navPoint id="b" playOrder="2"/>', out)
        self.assertIn("<navPoint id='c' playOrder=\"3\"/>", out)

    def test_nav_label_text_is_not_rewritten(self):
        # reported 2026-09-08: the unanchored pattern rewrote the words
        # playOrder="3" inside a nav label's visible text. The fixture carries
        # a real violation ({5, 9}: distinct targets, a gap) so the transform
        # fires; a lone playOrder="5" is contract-clean under the v0.62.0
        # base-free clause and would not.
        ncx = (
            '<navPoint id="a" playOrder="5"><navLabel>'
            '<text>Chapter playOrder="3" text</text></navLabel>'
            '<content src="c.xhtml"/></navPoint>'
            '<navPoint id="b" playOrder="9"><content src="d.xhtml"/></navPoint>'
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual(n, 2)  # the attributes, not the label text
        self.assertEqual(out.count('playOrder="1"'), 1)
        self.assertEqual(out.count('playOrder="2"'), 1)
        self.assertIn("Chapter playOrder=", out)

    def test_already_sequential_playorder_is_not_counted_as_fixes(self):
        # found by the plugin work (2026-09-12): the already-correct
        # comparison read the attribute value WITH its quotes, so every
        # sequential navPoint counted as a fix on every pass. The rewritten
        # bytes were identical, which is why the deterministic-output tests
        # never caught it; only the fix counts were phantom (59 on a real
        # book, every run), and the plugin's zero-fixes contract broke.
        ncx = "".join(f'<navPoint id="p{i}" playOrder="{i}"/>' for i in range(1, 5))
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual(n, 0)
        self.assertEqual(out, ncx)

    def test_single_quoted_sequential_playorder_is_untouched(self):
        # the same bug's second face: already-correct markup must stay
        # untouched (single quotes preserved), not be rewritten to doubles
        ncx = "".join(f"<navPoint id='p{i}' playOrder='{i}'/>" for i in range(1, 5))
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual(n, 0)
        self.assertEqual(out, ncx)

    def test_resequence_count_still_counts_real_changes(self):
        # contract semantics (2026-10-24): two playOrder-bearing elements with
        # no <content> are distinct targets, so sharing one value violates the
        # distinctness rule; resequencing changes only the first (1) and the
        # second lands on 2 unchanged, so one attribute change
        ncx = '<navPoint playOrder="2"/><navPoint playOrder="2"/>'
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual(n, 1)
        self.assertIn('playOrder="1"', out)
        self.assertIn('playOrder="2"', out)

    def test_shared_target_valid_ncx_is_never_rewritten(self):
        # the steel-breeze shape from the 2026-10-24 surgery: two navPoints
        # whose <content src> point at the same file legitimately share one
        # playOrder; the old unconditional renumbering split them into a
        # finding and the gate rejected the book
        ncx = (
            '<navPoint id="num_1" playOrder="1"><content src="Text/split_000.html"/></navPoint>'
            '<navPoint id="num_2" playOrder="1"><content src="Text/split_000.html"/></navPoint>'
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_pagetarget_participates_in_the_sequence(self):
        # chronomancy's shape: valid navPoints 1..3 with a pageTarget pointing
        # at its own page far ahead is a sequence gap; the pageTarget joins
        # the sequence as value 4
        ncx = (
            '<navPoint playOrder="1"><content src="a.xhtml"/></navPoint>'
            '<navPoint playOrder="2"><content src="b.xhtml"/></navPoint>'
            '<navPoint playOrder="3"><content src="c.xhtml"/></navPoint>'
            '<pageTarget id="page_447" value="447" playOrder="442">'
            '<content src="page447.xhtml"/></pageTarget>'
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual(n, 1)
        self.assertIn('playOrder="4"', out)
        self.assertNotIn('playOrder="442"', out)

    def test_pagetarget_sequence_valid_is_untouched(self):
        ncx = (
            '<navPoint playOrder="1"><content src="a.xhtml"/></navPoint>'
            '<navPoint playOrder="2"><content src="b.xhtml"/></navPoint>'
            '<pageTarget id="pg" value="3" playOrder="3">'
            '<content src="c.xhtml"/></pageTarget>'
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_same_target_conflicting_values_share_one_value(self):
        ncx = (
            '<navPoint playOrder="1"><content src="a.xhtml"/></navPoint>'
            '<navPoint playOrder="2"><content src="a.xhtml"/></navPoint>'
            '<navPoint playOrder="3"><content src="b.xhtml"/></navPoint>'
        )
        out, n = fix_ncx_playorder(ncx)
        # groups in first-appearance order: a.xhtml -> 1 (shared by the first
        # two), b.xhtml -> 2; both the conflict (2) and the old 3 are rewritten
        self.assertEqual(n, 2)
        self.assertEqual(out.count('playOrder="1"'), 2)
        self.assertIn('playOrder="2"', out)
        self.assertNotIn('playOrder="3"', out)

    def test_zero_based_contiguous_run_is_untouched(self):
        # v0.62.0 tightening: epubcheck 5.3 polices sharing, distinctness, and
        # gaps, never the run's base (the 2026-11-03 observatory run measured
        # 107 whole-library firings that renumbered 0-based runs to 1-based
        # for zero measured change; Age of Innocence 0..43 validates clean)
        ncx = "".join(
            f'<navPoint playOrder="{i}"><content src="c{i}.xhtml"/></navPoint>'
            for i in range(0, 4)
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_offset_contiguous_run_is_untouched(self):
        # the base is free: 5..8 is as contract-clean as 1..4
        ncx = "".join(
            f'<navPoint playOrder="{i}"><content src="c{i}.xhtml"/></navPoint>'
            for i in range(5, 9)
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_contiguous_run_with_a_gap_still_fires(self):
        # the chronomancy clause survives the tightening: gaps are policed
        ncx = (
            '<navPoint playOrder="0"><content src="a.xhtml"/></navPoint>'
            '<navPoint playOrder="1"><content src="b.xhtml"/></navPoint>'
            '<navPoint playOrder="9"><content src="c.xhtml"/></navPoint>'
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual(n, 3)
        self.assertIn('playOrder="2"', out)
        self.assertNotIn('playOrder="9"', out)

    def test_nested_navpoints_with_parent_content_first_are_untouched(self):
        ncx = (
            '<navPoint id="a" playOrder="1"><navLabel><text>A</text></navLabel>'
            '<content src="a.xhtml"/>'
            '<navPoint id="b" playOrder="2"><navLabel><text>B</text></navLabel>'
            '<content src="b.xhtml"/></navPoint></navPoint>'
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_non_integer_playorder_is_resequenced(self):
        ncx = (
            '<navPoint playOrder="x"><content src="a.xhtml"/></navPoint>'
            '<navPoint playOrder="2"><content src="b.xhtml"/></navPoint>'
        )
        out, n = fix_ncx_playorder(ncx)
        self.assertEqual(n, 1)
        self.assertIn('playOrder="1"', out)


class TestStripInvalidValue(unittest.TestCase):
    def test_misplaced_value_is_stripped(self):
        out, n = strip_invalid_value('<li class="x" value="7">text</li>')
        self.assertEqual(n, 1)
        self.assertNotIn("value=", out)

    def test_data_value_is_not_value(self):
        # reported 2026-09-08: the old pattern's \b matched between `-` and
        # `v`, so the `value` inside data-value="42" was stripped, leaving a
        # malformed <span  data-> behind
        text = '<span data-value="42">x</span>'
        out, n = strip_invalid_value(text)
        self.assertEqual((out, n), (text, 0))

    def test_lookalike_names_survive(self):
        text = '<div xvalue="1" svalue="2" xml:value="3">x</div>'
        out, n = strip_invalid_value(text)
        self.assertEqual((out, n), (text, 0))


class TestFixIdColons(unittest.TestCase):
    def test_bare_id_and_internal_fragments_translate(self):
        doc = (
            '<p id="sec:1">one</p>'
            '<a href="#sec:1">self</a>'
            '<a href="ch1.xhtml#sec:2">doc</a>'
        )
        out, n = fix_id_colons(doc)
        self.assertEqual(n, 3)
        self.assertIn('id="sec_1"', out)
        self.assertIn('href="#sec_1"', out)
        self.assertIn('href="ch1.xhtml#sec_2"', out)

    def test_idref_attributes_sync_with_the_rename(self):
        # issue #70 item 1: the id rename without the IDREF half leaves
        # aria-labelledby / aria-describedby / headers / label for pointing
        # at the old id -- a dangling accessibility reference
        doc = (
            '<p id="sec:1" aria-labelledby="cap:1">body</p>'
            '<p id="cap:1" aria-describedby="note:1">caption</p>'
            '<p id="note:1">the note</p>'
            '<table><tr><td headers="h:1 h:2">cell</td></tr></table>'
            '<p id="h:1">h1</p><p id="h:2">h2</p>'
            '<label for="field:1">name</label><p id="field:1">value</p>'
            '<a href="#sec:1">link</a>'
        )
        out, n = fix_id_colons(doc)
        self.assertIn('id="sec_1"', out)
        self.assertIn('aria-labelledby="cap_1"', out)
        self.assertIn('aria-describedby="note_1"', out)
        self.assertIn('headers="h_1 h_2"', out)
        self.assertIn('for="field_1"', out)
        self.assertIn('href="#sec_1"', out)
        # the count: 6 ids + 1 href + 4 idref attributes
        self.assertEqual(n, 11)

    def test_idref_token_without_a_rename_survives(self):
        # an idref naming an id this document does not rename is left
        # verbatim: the sync never guesses across documents
        doc = '<p id="sec:1" aria-labelledby="elsewhere:1">x</p>'
        out, n = fix_id_colons(doc)
        self.assertIn('aria-labelledby="elsewhere:1"', out)
        self.assertIn('id="sec_1"', out)

    def test_data_labelledby_is_not_aria(self):
        doc = '<p id="sec:1" data-aria-labelledby="sec:1">x</p>'
        out, n = fix_id_colons(doc)
        self.assertIn('data-aria-labelledby="sec:1"', out)
        self.assertIn('id="sec_1"', out)

    def test_external_url_fragment_survives(self):
        # reported 2026-09-08: the fragment of an external URL names a
        # position in that other document; translating it broke the link
        doc = '<a href="http://example.com/page#sec:1">ext</a>'
        out, n = fix_id_colons(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_data_id_and_xml_id_survive(self):
        # reported 2026-09-08: data-id is arbitrary data and xml:id needs its
        # own reference graph; only the bare id attribute is in scope
        doc = '<div data-id="a:b">x</div><p xml:id="c:d">y</p>'
        out, n = fix_id_colons(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_colonless_ids_report_no_phantom_changes(self):
        # reported 2026-09-08: every id attribute was counted even when no
        # colon was replaced, so byte-identical reruns reported changes and
        # triggered the re-encode the untouched-file guard exists to prevent
        doc = '<p id="clean">x</p><a href="#also_clean">y</a>'
        out, n = fix_id_colons(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_ncx_src_fragments_follow_the_rename(self):
        ncx = (
            '<navMap><navPoint id="np1"><content src="c1.xhtml#sec:1"/></navPoint>'
            '<navPoint id="np2"><content src="c2.xhtml#keep"/></navPoint>'
            '<navPoint id="np3"><content src="http://example.com/x#a:b"/></navPoint>'
            "</navMap>"
        )
        out, n = fix_ncx_src_fragments(ncx)
        self.assertEqual(n, 1)
        self.assertIn('src="c1.xhtml#sec_1"', out)
        self.assertIn('src="c2.xhtml#keep"', out)
        self.assertIn('src="http://example.com/x#a:b"', out)


class TestFixCdataTerminator(unittest.TestCase):
    def test_truncated_closer_completed(self):
        # the Everything's Eventual shape (issue #4): the comment-wrapped
        # CDATA pattern whose closing `*/` the converter dropped, one
        # CSS-008 per affected document
        doc = (
            '<style type="text/css">/*<![CDATA[*/\n'
            "  div.sgc-2 {text-align: center;}\n"
            "/*]]></style>"
        )
        out, n = fix_cdata_terminator(doc)
        self.assertEqual(n, 1)
        self.assertIn("/*]]>*/</style>", out)

    def test_intact_block_untouched(self):
        doc = "<style>/*<![CDATA[*/ p { color: red; } /*]]>*/</style>"
        out, n = fix_cdata_terminator(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_spaced_closer_left_alone(self):
        # `/*]]> */` is already a closed CSS comment; rewriting it would
        # leave a stray second closer behind
        doc = "<style>/*<![CDATA[*/ p { color: red; } /*]]> */</style>"
        out, n = fix_cdata_terminator(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_only_style_blocks_are_judged(self):
        # a `/*]]>` in body text (itself illegal XML: `]]>` may not appear
        # in character data) is not this repair's class
        doc = "<p>token /*]]> here</p>"
        out, n = fix_cdata_terminator(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_idempotent(self):
        doc = "<style>/*<![CDATA[*/ p { color: red; } /*]]></style>"
        once, n1 = fix_cdata_terminator(doc)
        twice, n2 = fix_cdata_terminator(once)
        self.assertEqual(n1, 1)
        self.assertEqual((twice, n2), (once, 0))


class TestFixSvgDupIds(unittest.TestCase):
    def test_duplicate_renamed_first_kept(self):
        # the Terraplane shape (issue #2): old calibre SVG page renders
        # repeat glyph ids within one document
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<defs><path id="gl1" d="M0 0"/><path id="gl1" d="M1 1"/>'
            '<path id="gl2" d="M2 2"/><path id="gl1" d="M3 3"/></defs></svg>'
        )
        out, n = fix_svg_dup_ids(svg)
        self.assertEqual(n, 2)
        self.assertEqual(out.count('id="gl1"'), 1)
        self.assertIn('id="gl1_2"', out)
        self.assertIn('id="gl1_3"', out)
        self.assertIn('id="gl2"', out)

    def test_suffixed_name_colliding_with_existing_gets_prefixed(self):
        svg = '<svg><path id="gl1"/><path id="gl1"/><path id="gl1_2"/></svg>'
        out, n = fix_svg_dup_ids(svg)
        self.assertEqual(n, 1)
        self.assertIn('id="_gl1_2"', out)

    def test_references_untouched(self):
        # references already resolve to the first definition under every
        # reader's first-match lookup; renaming them could only move the
        # target, never fix it
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            '<use xlink:href="#gl1"/><rect fill="url(#gl1)"/>'
            '<path id="gl1"/><path id="gl1"/></svg>'
        )
        out, n = fix_svg_dup_ids(svg)
        self.assertEqual(n, 1)
        self.assertIn('xlink:href="#gl1"', out)
        self.assertIn("url(#gl1)", out)

    def test_idempotent_and_clean_svgs_untouched(self):
        svg = '<svg><path id="a"/><path id="b"/></svg>'
        out, n = fix_svg_dup_ids(svg)
        self.assertEqual((out, n), (svg, 0))
        once, _ = fix_svg_dup_ids('<svg><path id="a"/><path id="a"/></svg>')
        again, n2 = fix_svg_dup_ids(once)
        self.assertEqual((again, n2), (once, 0))

    def test_literal_id_text_outside_tags_untouched(self):
        svg = '<svg><text>the id="gl1" attribute</text><path id="gl1"/></svg>'
        out, n = fix_svg_dup_ids(svg)
        self.assertEqual((out, n), (svg, 0))


class TestFixMisnestedInline(unittest.TestCase):
    def test_drop_cap_pair_normalized(self):
        # the Life shape (issue #5): Mobipocket-sourced conversions close
        # the drop-cap pair in the wrong order
        doc = "<p>the sessions for <i><b>S</i></b> <i><b>ome</i></b> <i><b>irls</i></b></p>"
        out, n = fix_misnested_inline(doc)
        self.assertEqual(n, 3)
        self.assertIn("<i><b>S</b></i>", out)
        self.assertIn("<i><b>ome</b></i>", out)
        self.assertIn("<i><b>irls</b></i>", out)

    def test_punctuation_between_reversed_closers_moved_outside(self):
        # the Exile variant (Life, Txt_014): the trailing comma sits between
        # the two closers; both spans only share `xile`, so the comma lands
        # outside both, byte-preserved
        doc = "<p>soon after <i><b>E</b></i> <i><b>xile</i>,</b> so much</p>"
        out, n = fix_misnested_inline(doc)
        self.assertEqual(n, 1)
        self.assertIn("<i><b>xile</b></i>, so much", out)

    def test_letter_run_between_closers_is_ambiguous_and_refused(self):
        # `<i><b>S</i>ome</b>` spans b over `Some` and i over `S`: which
        # span keeps the letters has no deterministic answer, so the pair
        # stays for manual rescue
        doc = "<p><i><b>S</i>ome</b> word</p>"
        out, n = fix_misnested_inline(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_reversed_order_and_em_strong_variants(self):
        doc = "<p><b><i>x</b></i> <em><strong>y</strong></em></p>"
        out, n = fix_misnested_inline(doc)
        self.assertEqual(n, 1)
        self.assertIn("<b><i>x</i></b>", out)

    def test_wellformed_pairs_untouched(self):
        doc = "<p><i><b>fine</b></i> <i><i>same</i></i> plain</p>"
        out, n = fix_misnested_inline(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_crossing_spans_with_inner_tags_untouched(self):
        # `<i>foo<b>bar</i>baz</b>` has markup inside the run: not the
        # drop-cap class, no deterministic repair, left for the gate
        doc = "<p><i>foo<b>bar</i>baz</b></p>"
        out, n = fix_misnested_inline(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_survives_comments_and_cdata(self):
        doc = "<!-- <i><b>x</i></b> --><p><i><b>y</i></b></p>"
        out, n = fix_misnested_inline(doc)
        self.assertEqual(n, 1)
        self.assertIn("<!-- <i><b>x</i></b> -->", out)


class TestFixStrayClose(unittest.TestCase):
    def test_stray_extra_close_removed(self):
        # the Life cover-page shape (issue #5): a self-closed div followed
        # by an opened container, then TWO closes
        doc = (
            '<body><div class="wedge" />\n<div class="container">\n'
            '<img src="c.jpg" />\n</div></div>\n</body>'
        )
        out, n = fix_stray_close(doc)
        self.assertEqual(n, 1)
        self.assertIn("</div>\n</body>", out)
        self.assertEqual(out.count("</div>"), 1)

    def test_misnested_pair_never_touched(self):
        # `</div>` closes while span is open: mis-nesting, not stray; the
        # conservative no-pop rule also keeps the trailing `</span>` (its
        # name is still on the stack) from being read as stray
        doc = "<div><span></div></span>"
        out, n = fix_stray_close(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_self_closed_and_void_starts_do_not_open_frames(self):
        doc = '<body><br/><img src="x"/><hr></hr></body>'
        out, n = fix_stray_close(doc)
        self.assertEqual(n, 1)
        self.assertNotIn("<hr></hr>", out)

    def test_unclosed_comment_stops_the_walk(self):
        # everything after an unclosed `<!--` is comment content to the
        # parser; judging it as markup could only corrupt the repair
        doc = "<body><p>x</p><!-- oops <div></div>"
        out, n = fix_stray_close(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_script_text_never_read_as_markup(self):
        doc = (
            "<html><head><script>if (a</div>b) { }</script></head>"
            "<body><div><p>x</p></div></body></html>"
        )
        out, n = fix_stray_close(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_idempotent(self):
        doc = '<div class="wedge" /><div class="c"><p>x</p></div></div>'
        once, n1 = fix_stray_close(doc)
        twice, n2 = fix_stray_close(once)
        self.assertEqual(n1, 1)
        self.assertEqual((twice, n2), (once, 0))


class TestFixUnterminatedAttr(unittest.TestCase):
    def test_missing_quote_closed_at_tag_gt(self):
        # the Life footnote shape (issue #5): `<p class="footnote>` makes
        # the parser swallow prose into the class value until the next quote
        doc = '<p class="footnote>\n* The boys&rsquo; adventure series.\n</p>'
        out, n = fix_unterminated_attr(doc)
        self.assertEqual(n, 1)
        self.assertIn('<p class="footnote">', out)

    def test_legal_gt_in_attribute_untouched(self):
        # a well-formed value carrying `>` closes quote-first; the
        # no-quote-before-next-`<` guard keeps the rewrite off it
        doc = '<img alt="a > b" src="x.png"/>'
        out, n = fix_unterminated_attr(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_multiline_value_closing_later_untouched(self):
        doc = '<img alt="a >\nand more" src="x.png"/>'
        out, n = fix_unterminated_attr(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_value_with_markup_content_closes(self):
        doc = '<p class="footnote><b>bold</b> tail</p>'
        out, n = fix_unterminated_attr(doc)
        self.assertEqual(n, 1)
        self.assertIn('<p class="footnote"><b>bold</b>', out)

    def test_idempotent(self):
        doc = '<p class="footnote>\ntext</p>'
        once, _ = fix_unterminated_attr(doc)
        twice, n2 = fix_unterminated_attr(once)
        self.assertEqual((twice, n2), (once, 0))


def _scarred_opf(scar: str, healthy: str = "") -> str:
    """The Century Rain shape (issue #9): an EPUB2 package whose OPF
    namespace is the DEFAULT namespace, a healthy sibling declaring ns0
    inline, and one scarred element."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="ID1" '
        'version="2.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f"    {healthy}\n"
        f"    {scar}\n"
        "  </metadata>\n"
        "</package>"
    )


def _embed_scarred_opf(scar: str, healthy: str = "") -> str:
    """The Hackers shape (issue #22): the metadata element carries no
    xmlns:dc; every healthy dc: element self-declares one inline, exactly the
    embed writer's habit, and the scarred element misses its declaration."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="ID1" '
        'version="2.0">\n'
        "  <metadata>\n"
        f"    {healthy}\n"
        f"    {scar}\n"
        "  </metadata>\n"
        "</package>"
    )


class TestFixUnboundPrefixes(unittest.TestCase):
    SCAR = '<dc:identifier id="ID1" ns0:scheme="calibre">uuid-x</dc:identifier>'
    HEALTHY = (
        '<dc:creator xmlns:ns0="http://www.idpf.org/2007/opf" '
        'ns0:role="aut">A</dc:creator>'
    )

    def test_sibling_declaration_bound_inline(self):
        # The fixture shape: ns0 is declared on the sibling creator, out of
        # scope for the identifier; the fix declares it on the user.
        doc = _scarred_opf(self.SCAR, self.HEALTHY)
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertIn(
            '<dc:identifier xmlns:ns0="http://www.idpf.org/2007/opf" id="ID1" '
            'ns0:scheme="calibre">',
            out,
        )
        ET.fromstring(out)

    def test_clean_document_byte_identical(self):
        doc = _scarred_opf(
            '<dc:identifier id="ID1">uuid-x</dc:identifier>',
            self.HEALTHY,
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_own_declaration_satisfies(self):
        # An element declaring and using the prefix on itself is legal XML.
        doc = _scarred_opf(
            '<dc:identifier id="ID1" xmlns:ns0="http://www.idpf.org/2007/opf" '
            'ns0:scheme="calibre">u</dc:identifier>',
            self.HEALTHY,
        )
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_ancestor_declaration_satisfies(self):
        doc = _scarred_opf(
            '<dc:identifier id="ID1" opf:scheme="calibre">u</dc:identifier>'
        ).replace(
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">',
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:opf="http://www.idpf.org/2007/opf">',
        )
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_child_of_declarator_in_scope(self):
        doc = _scarred_opf(
            '<wrapper xmlns:ns7="http://www.idpf.org/2007/opf">'
            '<dc:identifier id="ID1" ns7:scheme="calibre">u</dc:identifier>'
            "</wrapper>"
        )
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_commented_declaration_is_not_evidence(self):
        # A commented-out xmlns spelling must never become binding evidence
        # (the code-reviewer bug): with the only ns0 inside a comment, the
        # prefix is declared nowhere, so rule 2 binds the OPF namespace on
        # this DC element, not the junk URI from the comment.
        doc = _scarred_opf(
            self.SCAR,
            '<!-- <dc:creator xmlns:ns0="http://comment.example/ns">X</dc:creator> -->',
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertIn(
            '<dc:identifier xmlns:ns0="http://www.idpf.org/2007/opf" id="ID1"',
            out,
        )
        # the comment itself is untouched
        self.assertIn("comment.example", out)

    def test_comment_conflict_does_not_poison_agreement(self):
        # The inverse: a comment's conflicting URI must not flip the
        # agreement check into refusing a fixable document.
        doc = _scarred_opf(
            self.SCAR,
            self.HEALTHY
            + '<!-- <dc:publisher xmlns:ns0="http://other.example/ns">P</dc:publisher> -->',
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertIn('xmlns:ns0="http://www.idpf.org/2007/opf"', out)

    def test_foreign_dc_binding_refuses_rule2_fallback(self):
        # The literal dc: fallback fires only when the dc prefix is itself
        # unbound; a dc bound to a foreign namespace is not Dublin Core, and
        # the document is refused untouched.
        doc = _scarred_opf(
            '<dc:identifier id="ID1" ns0:scheme="calibre">u</dc:identifier>'
        ).replace(
            'xmlns:dc="http://purl.org/dc/elements/1.1/"',
            'xmlns:dc="http://foreign.example/not-dc"',
        )
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_ambiguous_prefix_refuses_whole_document(self):
        doc = _scarred_opf(
            '<dc:identifier id="ID1" ns0:scheme="calibre">u</dc:identifier>',
            '<dc:creator xmlns:ns0="http://www.idpf.org/2007/opf">A</dc:creator>'
            '<dc:publisher xmlns:ns0="http://other.example/ns">P</dc:publisher>',
        )
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_no_evidence_not_dc_refuses(self):
        # An unbound prefix on a non-DC element with no document evidence:
        # no deterministic URI, so the document is refused untouched.
        doc = _scarred_opf('<meta ns9:thing="x" name="cover" content="c"/>')
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_never_declared_dc_element_gets_opf_ns(self):
        # Rule 2: the scar with no surviving declaration at all; a Dublin
        # Core element under an OPF-namespaced package binds the OPF
        # namespace, the canonical EPUB 2 opf:scheme shape.
        doc = _scarred_opf(
            '<dc:identifier id="ID1" ns0:scheme="calibre">u</dc:identifier>'
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertIn('<dc:identifier xmlns:ns0="http://www.idpf.org/2007/opf"', out)
        ET.fromstring(out)

    def test_never_declared_without_opf_package_refuses(self):
        # Rule 2 needs the package itself to carry the OPF namespace.
        doc = _scarred_opf(
            '<dc:identifier id="ID1" ns0:scheme="calibre">u</dc:identifier>'
        ).replace('xmlns="http://www.idpf.org/2007/opf" ', "")
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_xml_prefix_never_flagged(self):
        doc = _scarred_opf('<dc:identifier id="ID1" xml:lang="en">u</dc:identifier>')
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_self_closing_element_bound(self):
        doc = _scarred_opf(f'<dc:rights ns0:r="x"/>{self.SCAR}', self.HEALTHY)
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 2)
        self.assertIn('xmlns:ns0="http://www.idpf.org/2007/opf"', out)
        ET.fromstring(out)

    def test_comment_markup_never_touched(self):
        doc = _scarred_opf(
            f"{self.SCAR}",
            self.HEALTHY + '<!-- <dc:x ns1:scheme="nope"></dc:x> -->',
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertNotIn('xmlns:ns1="http://www.idpf.org/2007/opf" ', out)
        ET.fromstring(out)

    def test_single_quoted_evidence(self):
        doc = _scarred_opf(
            self.SCAR,
            "<dc:creator xmlns:ns0='http://www.idpf.org/2007/opf'>A</dc:creator>",
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        ET.fromstring(out)

    def test_idempotent(self):
        doc = _scarred_opf(self.SCAR, self.HEALTHY)
        once, _ = fix_unbound_prefixes(doc)
        twice, n2 = fix_unbound_prefixes(once)
        self.assertEqual((twice, n2), (once, 0))


_DC_DECL = 'xmlns:dc="http://purl.org/dc/elements/1.1/"'


class TestFixUnboundElementPrefixes(unittest.TestCase):
    """Issue #22, the element half of the embed scar: the writer
    self-declares xmlns:dc on every dc: element but one, so that element's
    own ELEMENT prefix is unbound (RSC-016 'The prefix "dc" for element
    "dc:date" is not bound'). Same evidence rules as the attribute half;
    the dc: element's rule-2 fallback is the DC namespace itself."""

    def test_unbound_element_prefix_bound_inline(self):
        # The Hackers specimen shape: healthy siblings self-declare, the
        # scarred element's declaration never made it in.
        doc = _embed_scarred_opf(
            "<dc:date>2001-01-02</dc:date>",
            f"<dc:title {_DC_DECL}>Hackers</dc:title>",
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertIn(
            f"<dc:date {_DC_DECL}>2001-01-02</dc:date>",
            out,
        )
        ET.fromstring(out)

    def test_element_and_attribute_scars_together(self):
        # The full scar: ns0:scheme unbound on the identifier AND dc:date's
        # element prefix unbound; one run binds both (2f -> 0f on the
        # specimen, where either alone masked the other).
        doc = _embed_scarred_opf(
            f'<dc:identifier {_DC_DECL} id="ID1" ns0:scheme="calibre">u</dc:identifier>'
            "<dc:date>2001-01-02</dc:date>",
            '<dc:creator xmlns:ns0="http://www.idpf.org/2007/opf" '
            f'{_DC_DECL} ns0:role="aut">A</dc:creator>',
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 2)
        self.assertIn('xmlns:ns0="http://www.idpf.org/2007/opf"', out)
        self.assertIn(f"<dc:date {_DC_DECL}>", out)
        ET.fromstring(out)

    def test_self_closing_element_prefix_bound(self):
        doc = _embed_scarred_opf("<dc:date/>", f"<dc:title {_DC_DECL}>H</dc:title>")
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertIn(f"<dc:date {_DC_DECL}/>", out)
        ET.fromstring(out)

    def test_never_declared_dc_element_gets_dc_ns(self):
        # Rule 2 for elements: no declaration anywhere; a dc:-prefixed
        # element under an OPF-namespaced package is Dublin Core by the
        # spec, so the DC namespace itself is the deterministic URI.
        doc = _embed_scarred_opf("<dc:date>2001-01-02</dc:date>")
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertIn(f"<dc:date {_DC_DECL}>", out)
        ET.fromstring(out)

    def test_element_prefix_uses_document_evidence(self):
        # Rule 1 outranks the dc-means-DC-NS intuition: the document's own
        # declarations say what its prefix means, and the fix matches them.
        doc = _embed_scarred_opf(
            "<dc:date>2001-01-02</dc:date>",
            '<dc:title xmlns:dc="http://foreign.example/not-dc">H</dc:title>',
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertIn('<dc:date xmlns:dc="http://foreign.example/not-dc">', out)
        ET.fromstring(out)

    def test_ambiguous_element_evidence_refuses(self):
        doc = _embed_scarred_opf(
            "<dc:date>2001-01-02</dc:date>",
            '<dc:title xmlns:dc="http://www.idpf.org/2007/opf">H</dc:title>'
            '<dc:publisher xmlns:dc="http://other.example/ns">P</dc:publisher>',
        )
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_no_evidence_not_dc_refuses(self):
        doc = _embed_scarred_opf("<ns9:date>2001-01-02</ns9:date>")
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_dc_element_without_opf_package_refuses(self):
        # Rule 2 needs the package itself to carry the OPF namespace; a
        # bare dc: spelling outside one means nothing deterministic.
        doc = _embed_scarred_opf("<dc:date>2001-01-02</dc:date>").replace(
            'xmlns="http://www.idpf.org/2007/opf" ', ""
        )
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_ancestor_declaration_satisfies(self):
        # The Century Rain fixture's shape: xmlns:dc on <metadata> covers
        # every dc: element name below it; nothing to do.
        doc = _scarred_opf("<dc:date>2001-01-02</dc:date>")
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_own_declaration_satisfies(self):
        doc = _embed_scarred_opf(f"<dc:date {_DC_DECL}>2001-01-02</dc:date>")
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_nested_element_prefixes_each_bound(self):
        # The each-use-site contract the attribute half established: an
        # inner element's unbound prefix gets its own inline declaration
        # even though the outer's edit will scope over it.
        doc = _embed_scarred_opf("<dc:meta><dc:date>2001-01-02</dc:date></dc:meta>")
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 2)
        ET.fromstring(out)

    def test_element_and_attribute_same_prefix_bound_once(self):
        # One declaration per prefix per start tag: an attribute sharing the
        # element's own unbound prefix never queues a second xmlns (the
        # code-review collision), and the element's Dublin Core identity
        # decides the URI for both.
        doc = _embed_scarred_opf('<dc:date dc:event="x">2001-01-02</dc:date>')
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        self.assertEqual(out.count("xmlns:dc="), 1)
        ET.fromstring(out)

    def test_two_attributes_same_prefix_bound_once(self):
        # The attribute half's own variant of the same collision (it
        # emitted a duplicate xmlns attribute before the dedupe). The
        # Century Rain fixture declares xmlns:dc on <metadata>, so only
        # the two same-prefix attributes are unbound here.
        doc = _scarred_opf(
            '<dc:identifier id="ID1" ns0:x="1" ns0:y="2">u</dc:identifier>',
            '<dc:creator xmlns:ns0="http://www.idpf.org/2007/opf">A</dc:creator>',
        )
        out, n = fix_unbound_prefixes(doc)
        self.assertEqual(n, 1)
        # the sibling's own declaration plus the one bind (never two binds)
        self.assertEqual(out.count("xmlns:ns0="), 2)
        ET.fromstring(out)

    def test_xml_prefix_never_flagged(self):
        doc = _embed_scarred_opf('<xml:stylesheet href="x"/>')
        self.assertEqual(fix_unbound_prefixes(doc), (doc, 0))

    def test_idempotent(self):
        doc = _embed_scarred_opf(
            "<dc:date>2001-01-02</dc:date>",
            f"<dc:title {_DC_DECL}>Hackers</dc:title>",
        )
        once, _ = fix_unbound_prefixes(doc)
        twice, n2 = fix_unbound_prefixes(once)
        self.assertEqual((twice, n2), (once, 0))


class TestCssProtectedTags(unittest.TestCase):
    def test_element_selector_protects(self):
        self.assertIn("st", css_protected_tags("st { color: red }"))
        self.assertIn("w", css_protected_tags("p st, x > w { margin: 0 }"))
        self.assertIn("o", css_protected_tags("@media print { o > sentence {} }"))
        # case-insensitive both ways
        self.assertIn("w", css_protected_tags("W:first-line { }"))

    def test_compound_selector_with_class_or_pseudo_protects(self):
        # `pagebreak.new` styles pagebreak ELEMENTS that carry class new; missing
        # this would let the unwrap destroy real formatting.
        self.assertIn("pagebreak", css_protected_tags("pagebreak.new:after {}"))

    def test_class_and_id_selectors_do_not_protect(self):
        self.assertEqual(css_protected_tags(".st { color: red }"), frozenset())
        self.assertEqual(css_protected_tags("#w { color: red }"), frozenset())
        self.assertEqual(css_protected_tags("div.st { }"), frozenset())

    def test_similar_names_do_not_match(self):
        # 'strong' contains 'st'; the selector-boundary regex must not care.
        self.assertNotIn("st", css_protected_tags("strong { font-weight: bold }"))

    def test_namespaced_and_functional_selector_forms_protect(self):
        # reported 2026-09-08: the `svg|st` namespaced form and the
        # `:is(st, w)` / `:where(...)` functional forms were missed, so a
        # styled tag could lose its protection and be unwrapped
        self.assertIn("st", css_protected_tags("svg|st { fill: red }"))
        self.assertIn("w", css_protected_tags(":is(st, w) { margin: 0 }"))
        self.assertIn("st", css_protected_tags("x:where(st) { color: red }"))

    def test_comments_are_ignored(self):
        self.assertEqual(css_protected_tags("/* w { } */ p { }"), frozenset())

    def test_style_block_tags_scans_inline_css(self):
        doc = "<style>w { }</style><p>hi</p>"
        self.assertIn("w", style_block_tags(doc))
        self.assertEqual(style_block_tags("<p>.w { }</p>"), frozenset())


class TestUnwrapBlockInInlineBalance(unittest.TestCase):
    """Issue #286: each span is paired with its own end tag."""

    CASES = (
        (  # the filed specimen
            "<div><span><div><span><div>T</div></span></div></span></div>",
            "<div><div><div>T</div></div></div>",
            2,
        ),
        ("<span><span><p>a</p></span></span>", "<p>a</p>", 2),
        ("<span><p>a<span>b</span></p></span>", "<p>a<span>b</span></p>", 1),
        ("<span> <p>a</p>mid<p>b</p> </span>", " <p>a</p>mid<p>b</p> ", 1),
        ("<SPAN><DIV>a</DIV></SPAN>", "<DIV>a</DIV>", 1),
        ("<span><!-- </span> --><p>a</p></span>", "<!-- </span> --><p>a</p>", 1),
        ("<span id='x' class='c'><p k='v'>a</p></span>", "<p id='x' k='v'>a</p>", 1),
        ("<span><p><br>a</p></span>", "<p><br>a</p>", 1),
    )
    UNTOUCHED = (
        "<span>text<p>a</p></span>",
        "<span><p>a</p>text</span>",
        "<span><b>a</b><p>b</p></span>",
        "<span><p>a</p><div>b</div></span>",
        "<span id='x'><p id='y'>a</p></span>",
        "<span id='x'/><p>a</p>",
        "<span><p>a</span></p>",
        "<span><p>a</p>",
        "<script>'<span><p>a</p></span>'</script>",
        "<!-- <span><p>a</p></span> -->",
    )

    def test_pairs_unwrap_and_converge(self):
        for doc, expected, count in self.CASES:
            with self.subTest(doc=doc):
                out, n = unwrap_block_in_inline(doc)
                self.assertEqual((out.strip(), n), (expected.strip(), count))
                self.assertEqual(unwrap_block_in_inline(out), (out, 0))
                self.assertEqual(body_visible_text(out), body_visible_text(doc))

    def test_other_shapes_are_left_alone(self):
        for doc in self.UNTOUCHED:
            with self.subTest(doc=doc):
                self.assertEqual(unwrap_block_in_inline(doc), (doc, 0))

    def test_nested_ids_never_share_one_block(self):
        doc = "<span id='a'><span id='b'><p>t</p></span></span>"
        out, n = unwrap_block_in_inline(doc)
        self.assertEqual((out, n), ("<span id='a'><p id='b'>t</p></span>", 1))
        self.assertEqual(unwrap_block_in_inline(out), (out, 0))

    def test_deep_and_stray_nesting_stays_linear(self):
        import time

        start = time.perf_counter()
        for doc in (
            "<span>" * 40000 + "</b>" * 40000,
            "<span>" * 40000 + "<p>x</p>" + "</span>" * 40000,
        ):
            unwrap_block_in_inline(doc)
        self.assertLess(time.perf_counter() - start, 5.0)


class TestFixUnclosedInline(unittest.TestCase):
    """Issue #267: formatting tags left open at a block's end."""

    FIXED = (
        ("<p><b>HETZAUS FOLLY</p>", "<p><b>HETZAUS FOLLY</b></p>", 1),
        ("<p><b><i>x</p><p>y</p>", "<p><b><i>x</i></b></p><p>y</p>", 2),
        ("<P><B class='t'>x</P>", "<P><B class='t'>x</B></P>", 1),
        ("<li><i>a<br>b</li>", "<li><i>a<br>b</i></li>", 1),
        ("<p>a</b></p><p><i>c</p>", "<p>a</b></p><p><i>c</i></p>", 1),
        ("<i><p>T <b>x</b></i></p>", "<p><i>T <b>x</b></i></p>", 1),
        ("<i class='n'> <p k='v'>T</i> </p>", " <p k='v'><i class='n'>T</i> </p>", 1),
        ("<p><!-- </b> --><b>x</p>", "<p><!-- </b> --><b>x</b></p>", 1),
    )
    UNTOUCHED = (
        "<p><b>fine</b></p>",
        "<p><b>one</p><p>two</b></p>",  # the bold may be meant for both
        "<p><a href='x'>link</p>",
        "<div><b>x<p>y</p></div>",
        "<div><p>x</div>",
        "<i><p>a</p><p>b</i></p>",
        "<i>lead<p>b</i></p>",
        "<i><p>b</i> tail</p>",
        "<i id='k'><p>b</i></p>",
        "<b><i>x</b></i>",
        "<p><b>x</p><div>",
        "<script>'<p><b>x</p>'</script>",
        "<!-- <p><b>x</p> -->",
    )

    def test_missing_and_crossed_ends_are_repaired_once(self):
        for doc, expected, count in self.FIXED:
            with self.subTest(doc=doc):
                out, n = fix_unclosed_inline(doc)
                self.assertEqual((out, n), (expected, count))
                self.assertEqual(fix_unclosed_inline(out), (out, 0))

    def test_uncertain_shapes_are_left_alone(self):
        for doc in self.UNTOUCHED:
            with self.subTest(doc=doc):
                self.assertEqual(fix_unclosed_inline(doc), (doc, 0))

    def test_deep_nesting_stays_linear(self):
        import time

        start = time.perf_counter()
        for doc in ("<div>" * 40000 + "</b>" * 40000, "<b>" * 40000 + "<p>" * 40000):
            fix_unclosed_inline(doc)
        self.assertLess(time.perf_counter() - start, 5.0)


class TestUnwrapIllegalTagsProtection(unittest.TestCase):
    def test_protected_tag_survives_unstyled_removed(self):
        doc = "<p><w>b</w></p><p><sentence>s</sentence></p>"
        out, n = unwrap_illegal_tags(doc, protected_tags=frozenset({"w"}))
        self.assertIn("<w>b</w>", out)
        self.assertNotIn("<sentence>", out)
        self.assertIn("s", out)  # inner text of removed tag survives
        self.assertEqual(n, 2)

    def test_default_removes_every_illegal_tag(self):
        out, n = unwrap_illegal_tags("<w>a</w><o>b</o>")
        self.assertEqual(out, "ab")
        self.assertEqual(n, 4)

    def test_case_insensitive_removal_and_protection(self):
        out, n = unwrap_illegal_tags("<W>x</W>")
        self.assertEqual((out, n), ("x", 2))
        out, _ = unwrap_illegal_tags("<W>x</W>", protected_tags=frozenset({"w"}))
        self.assertEqual(out, "<W>x</W>")


class TestPipeline(unittest.TestCase):
    def test_full_document_made_well_formed(self):
        doc = (
            '﻿<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns="http://www.w3.org/1999/xhtml">'
            '<head><link rel="stylesheet" href="s.css"></head>'
            "<body><p>Tom &amp; Jerry caf&eacute;&nbsp;time<br>done</p></body></html>"
        )
        out, counts = apply_transforms(doc, HTML_TRANSFORMS)
        self.assertIn("self_close_void", counts)
        self.assertIn("fix_named_entities", counts)
        self.assertIn("drop_duplicate_xmlns", counts)
        # The whole thing must now parse as XML.
        ET.fromstring(out)
        self.assertNotIn("&nbsp;", out)
        self.assertNotIn("&eacute;", out)


class TestFixDuplicateIds(unittest.TestCase):
    """The content-doc half of the duplicate-id rename (issue #14): the same
    first-keeps-name rule as the SVG fix, no reference rewritten."""

    def test_content_doc_duplicate_renamed_first_kept(self):
        doc = (
            '<html><body><h2 id="heading_id_2">first</h2>'
            '<h2 id="heading_id_2">second</h2>'
            '<div id="x"/><div id="x"/></body></html>'
        )
        out, n = fix_duplicate_ids(doc)
        self.assertEqual(n, 2)
        self.assertEqual(out.count('id="heading_id_2"'), 1)
        self.assertIn('id="heading_id_2_2"', out)
        self.assertIn('id="x_2"', out)

    def test_href_anchor_not_rewritten(self):
        doc = (
            '<html><body><a href="#toc">top</a><p id="toc"/><p id="toc"/></body></html>'
        )
        out, n = fix_duplicate_ids(doc)
        self.assertEqual(n, 1)
        self.assertIn('href="#toc"', out)
        self.assertIn('id="toc_2"', out)

    def test_unique_ids_untouched(self):
        doc = '<html><body><p id="a"/><p id="b"/></body></html>'
        self.assertEqual(fix_duplicate_ids(doc), (doc, 0))

    def test_commented_out_copy_is_not_a_duplicate(self):
        # issue #21 (Seven Principles): the id exists once in markup and once
        # inside an XML comment; epubcheck sees one definition, so the rename
        # must too. Counting the comment renamed the REAL definition away
        # from its name and dangled the index's cross-document fragment.
        doc = (
            "<html><body>"
            '<!--<div class="block_00"><a class="hlink" id="ind282a"></a></div>-->'
            '<p><a class="hlink" id="ind282a"></a>real</p>'
            "</body></html>"
        )
        self.assertEqual(fix_duplicate_ids(doc), (doc, 0))

    def test_real_duplicate_after_a_comment_still_renames(self):
        # the comment absorbs its own occurrence; the two markup copies are
        # still first + duplicate in document order
        doc = (
            "<html><body>"
            '<!--<p id="x"/>-->'
            '<p id="x">first</p>'
            '<p id="x">second</p>'
            "</body></html>"
        )
        out, n = fix_duplicate_ids(doc)
        self.assertEqual(n, 1)
        self.assertIn('<p id="x">first</p>', out)
        self.assertIn('id="x_2"', out)


class TestProtectedMarkupState(unittest.TestCase):
    def test_unwrap_does_not_pair_self_closing_span_with_outer_close(self):
        doc = '<span><span class="icon"/><div>hello</div></span>'
        self.assertEqual(unwrap_block_in_inline(doc), (doc, 0))
        ET.fromstring(doc)

    def test_ncx_playorder_is_global_and_accepts_prefixes(self):
        comment = '<!-- <navPoint playOrder="7"><content src="ghost"/></navPoint> -->'
        first = '<ncx:navPoint playOrder="9"><ncx:content src="a"/></ncx:navPoint>'
        last = '<ncx:navPoint playOrder="9"><ncx:content src="b"/></ncx:navPoint>'
        for force in (False, True):
            with self.subTest(force=force):
                out, count = fix_ncx_playorder(first + comment + last, force=force)
                self.assertEqual(count, 2)
                self.assertEqual(
                    out,
                    first.replace('"9"', '"1"') + comment + last.replace('"9"', '"2"'),
                )

    def test_idrefs_see_targets_before_a_comment(self):
        doc = '<h2 id="sec:1">Title</h2><!-- divider --><p aria-labelledby="sec:1"/>'
        self.assertEqual(fix_id_colons(doc), (doc.replace("sec:1", "sec_1"), 2))

    def test_title_checks_the_real_head(self):
        for doc in (
            "<head><!-- generated --><title>Real</title></head>",
            "<header><p>Prose</p></header>",
            "<head><title><![CDATA[Real]]></title></head>",
        ):
            with self.subTest(doc=doc):
                self.assertEqual(fix_missing_title(doc), (doc, 0))
        for opening in ("<head />", "<head></head>"):
            doc = f"<html>{opening}<body><svg><title>Chart</title></svg></body></html>"
            out, count = fix_missing_title(doc)
            self.assertEqual(count, 1)
            self.assertEqual(ET.fromstring(out).findtext("./head/title"), "Unknown")
            self.assertIn("<svg><title>Chart</title></svg>", out)

    def test_attribute_removal_counts_only_actual_edits(self):
        import re

        doc = '<p epub:type="chapter">A</p><!-- one --><p>B</p><!-- two --><p>C</p>'
        self.assertEqual(
            strip_attrs_in_start_tags(doc, re.compile(r' epub:type="chapter"')),
            (doc.replace(' epub:type="chapter"', ""), 1),
        )

    def test_multiline_attribute_remains_one_value(self):
        doc = "<p title='first\nid=\"fake:id\"' id='real:id'/>"
        attrs = [(name, value) for name, _, value, *_ in walk_attrs(doc, 1)]
        self.assertEqual(attrs, [("title", 'first\nid="fake:id"'), ("id", "real:id")])
        self.assertEqual(fix_id_colons(doc), (doc.replace("real:id", "real_id"), 1))
        nested = '<img title=\'first\nvalue="x"\' value="remove"/>'
        self.assertEqual(
            strip_invalid_value(nested), (nested.replace(' value="remove"', ""), 1)
        )

    def test_multiline_commented_declaration_supplies_no_prefix(self):
        opf = '<package><!-- marker >\n<item xmlns:x="urn:fake"/> --><item x:role="a"/></package>'
        self.assertEqual(fix_unbound_prefixes(opf), (opf, 0))


class TestRealAttributeRemoval(unittest.TestCase):
    def test_root_xmlns_uses_sequential_attributes(self):
        html = """<html title='see xmlns="b"' xmlns='a' xmlns="b"><p>Prose</p></html>"""
        result, count = drop_duplicate_xmlns(html)
        self.assertEqual(count, 1)
        self.assertEqual(result, html.replace(' xmlns="b"><p>', "><p>"))
        self.assertEqual(drop_duplicate_xmlns(result), (result, 0))

    def test_presentational_attributes_preserve_lookalikes_and_tooltips(self):
        from bindery.transforms import strip_presentational_attrs

        doc = """<body title='see bgcolor="red"' BGCOLOR = 'white'><p ALIGN="center" data-align="left" title='see align="center"'>text</p></body>"""
        patched, count = strip_presentational_attrs(doc)
        self.assertEqual(count, 2)
        self.assertEqual(
            patched,
            doc.replace(" BGCOLOR = 'white'", "").replace(' ALIGN="center"', ""),
        )
        ET.fromstring(patched)


class TestFixDoubleColonTags(unittest.TestCase):
    """--fix-double-colon-tags: an XML name can carry at most one colon, so
    a pseudo-tag whose name contains `::` is never markup -- every
    occurrence is unescaped author text and the parser dies on it with a
    fatal RSC-016 (the Book of Debugging's C++ samples, the library's last
    fatal). Escaping both ends restores the author's text; real markup is
    unreachable because the double colon lives in the name grammar."""

    def test_escapes_the_book_of_debugging_shape(self):
        doc = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body><pre><code><span>std::vector"
            "<std::shared_ptr>&gt; data;</span></code></pre></body></html>"
        )
        out, n = fix_double_colon_tags(doc)
        self.assertEqual(n, 1)
        self.assertIn("std::vector&lt;std::shared_ptr&gt;&gt; data;", out)

    def test_closing_pseudo_tags_escape_too(self):
        out, n = fix_double_colon_tags("<p>begin <b::c> x </b::c> end</p>")
        self.assertEqual(n, 2)
        self.assertIn("&lt;b::c&gt;", out)
        self.assertIn("&lt;/b::c&gt;", out)

    def test_real_tags_are_never_touched(self):
        doc = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            "</head><body><p>a:b</p><p>plain</p></body></html>"
        )
        self.assertEqual(fix_double_colon_tags(doc), (doc, 0))

    def test_prose_comparison_never_matches(self):
        doc = (
            "<html><head><title>t</title></head><body><p>if a &lt; b</p></body></html>"
        )
        self.assertEqual(fix_double_colon_tags(doc), (doc, 0))

    def test_nested_template_escapes_inner_first_then_outer(self):
        # `std::vector<std::string>` fully raw: the first pass escapes the
        # innermost construct, the second the outer one; the trailing `>`s
        # stay raw, which is legal text
        doc = (
            "<html><head><title>t</title></head><body><p>x"
            "<std::vector<std::string>>y</p></body></html>"
        )
        out, n = fix_double_colon_tags(doc)
        # one pass suffices: the tail crosses the nested `<` and the match
        # ends at the first raw `>`; the second trailing `>` stays raw,
        # which is legal text and renders as `>`
        self.assertEqual(n, 1)
        self.assertIn("x&lt;std::vector&lt;std::string&gt;>y", out)
        # the result carries no raw `<` from the pseudo-tags
        self.assertNotIn("<std::", out)

    def test_triple_colon_name_escapes(self):
        out, n = fix_double_colon_tags("<p><a::b::c></p>")
        self.assertEqual(n, 1)
        self.assertIn("&lt;a::b::c&gt;", out)

    def test_escaped_constructs_are_stable(self):
        doc = "<p>std::vector&lt;std::shared_ptr&gt;&gt; data;</p>"
        self.assertEqual(fix_double_colon_tags(doc), (doc, 0))


class TestDoubleColonAndAmpersands(unittest.TestCase):
    def test_already_escaped_and_bare_ampersands_render_identically(self):
        markup = "<p><ns::fn(a &amp; b & c)></p>"
        fixed, count = fix_double_colon_tags(markup)
        self.assertEqual(count, 1)
        self.assertEqual(fixed, "<p>&lt;ns::fn(a &amp; b &amp; c)&gt;</p>")


class TestFixDoubleColonTagsBounds(unittest.TestCase):
    """The v0.62.1 review's content-level risk, closed by the bounded tail:
    a pseudo-tag whose own bracket was escaped (only the leading `<` raw)
    used to run the lazy tail to the next REAL tag's `>` and swallow prose
    plus markup into display text -- damage the gate cannot always see."""

    def test_escaped_bracket_construct_does_not_run_away(self):
        doc = (
            "<html><head><title>t</title></head><body><p>x &lt; b::c stuff "
            "<p>real</p></body></html>"
        )
        out, n = fix_double_colon_tags(doc)
        self.assertEqual(n, 0)
        self.assertEqual(out, doc)

    def test_tail_over_one_hundred_twenty_chars_does_not_match(self):
        filler = "x" * 130
        doc = f"<html><head><title>t</title></head><body><p><a::b {filler}>y</p></body></html>"
        self.assertEqual(fix_double_colon_tags(doc), (doc, 0))

    def test_raw_ampersand_in_the_tail_is_escaped(self):
        out, n = fix_double_colon_tags("<p><b::c & d>x</p>")
        self.assertEqual(n, 1)
        self.assertIn("&lt;b::c &amp; d&gt;", out)


class TestFixMissingTitleHeadScope(unittest.TestCase):
    """v0.62.2: the empty-title fill is head-scoped -- an empty <title>
    inside <svg> is the image's accessibility name / hover tooltip, and
    filling it with "Unknown" is a visible text change the gate cannot
    measure."""

    def test_empty_svg_title_is_protected_when_a_head_exists(self):
        doc = (
            "<html><head><title>Real</title></head><body>"
            "<svg><title/></svg></body></html>"
        )
        self.assertEqual(fix_double_colon_tags(doc), (doc, 0))
        self.assertEqual(fix_missing_title(doc), (doc, 0))

    def test_head_empty_title_still_fills(self):
        doc = (
            "<html><head><title/></head><body>"
            "<svg><title>name</title></svg></body></html>"
        )
        out, n = fix_missing_title(doc)
        self.assertEqual(n, 1)
        self.assertIn("<head><title>Unknown</title>", out)
        self.assertIn("<svg><title>name</title></svg>", out)


class TestFixIdColonsNcNameBroadening(unittest.TestCase):
    """v0.63.0 broadened the predicate from colon-bearing to every value
    _is_invalid_ncname rejects -- digit-led scraped ids
    (`<body id="0-25c121ec...">`, apostrophe-bearing calibre ids) -- with
    the rename base the manifest half's _plan_renames uses (`id_` +
    sanitized), so both halves of a book agree."""

    def test_digit_led_id_gains_the_id_prefix(self):
        doc = '<html><body id="0-25c121ec3b"></body></html>'
        out, n = fix_id_colons(doc)
        self.assertEqual(n, 1)
        self.assertIn('id="id_0-25c121ec3b"', out)

    def test_digit_led_fragment_syncs(self):
        doc = (
            '<html><body id="0-25c121ec3b"></body></html>'
            '<p><a href="#0-25c121ec3b">x</a></p>'
        )
        out, n = fix_id_colons(doc)
        self.assertEqual(n, 2)
        self.assertIn('href="#id_0-25c121ec3b"', out)

    def test_apostrophe_id_sanitizes(self):
        doc = '<p id="Lisey\'s_story">x</p>'
        out, n = fix_id_colons(doc)
        self.assertEqual(n, 1)
        self.assertNotIn("'", out)

    def test_valid_ids_untouched(self):
        doc = '<p id="ok_name-2">x</p>'
        self.assertEqual(fix_id_colons(doc), (doc, 0))


class TestIssue28FragmentSync(unittest.TestCase):
    """issue #28: fix_ncx_src_fragments must follow the FULL fix_id_colons
    predicate (every NCName failure, not colons only) and the same
    id_+sanitized rename, and both fragment passes must carry the
    tempered-quote idiom so an apostrophe inside a double-quoted value
    cannot truncate the fragment."""

    def test_digit_led_ncx_fragment_follows_the_rename(self):
        # fix_id_colons renames id="0-25c" -> id="id_0-25c"; the old
        # colon-only NCX check left src="c1.xhtml#0-25c" untouched and the
        # ToC dangled against the renamed id
        ncx = (
            '<navMap><navPoint id="np1"><navLabel><text>A</text></navLabel>'
            '<content src="c1.xhtml#0-25c121ec"/></navPoint></navMap>'
        )
        out, n = fix_ncx_src_fragments(ncx)
        self.assertEqual(n, 1)
        self.assertIn('src="c1.xhtml#id_0-25c121ec"', out)

    def test_digit_colon_id_spelling_syncs_across_both_sides(self):
        # id="1:intro" renames to id_1_intro on the content side; the old
        # NCX half translated the same value to 1_intro (no prefix) and the
        # two spellings diverged
        doc = '<html><body id="1:intro"></body></html>'
        out, _ = fix_id_colons(doc)
        self.assertIn('id="id_1_intro"', out)
        ncx = '<navMap><navPoint id="n1"><content src="c1.xhtml#1:intro"/></navPoint></navMap>'
        ncx_out, n = fix_ncx_src_fragments(ncx)
        self.assertEqual(n, 1)
        self.assertIn('src="c1.xhtml#id_1_intro"', ncx_out)

    def test_apostrophe_ncx_fragment_translates(self):
        ncx = (
            '<navMap><navPoint id="np1"><navLabel><text>A</text></navLabel>'
            '<content src="chap.xhtml#Lisey\'s_story"/></navPoint></navMap>'
        )
        out, n = fix_ncx_src_fragments(ncx)
        self.assertEqual(n, 1)
        # L is a valid name start, so the sanitized rename needs no id_
        # prefix; the point is BOTH sides land on the same spelling
        self.assertIn('src="chap.xhtml#Lisey_s_story"', out)

    def test_apostrophe_href_fragment_translates(self):
        # the in-document half of the same truncation: href="c1.xhtml#Lisey's_story"
        # read as the valid fragment `Lisey` and never translated while the id
        # it named was renamed away
        doc = (
            '<html><body><h1 id="Lisey\'s_story">t</h1>'
            '<p><a href="c1.xhtml#Lisey\'s_story">back</a></p></body></html>'
        )
        out, n = fix_id_colons(doc)
        self.assertEqual(n, 2)
        self.assertIn('id="Lisey_s_story"', out)
        self.assertIn('href="c1.xhtml#Lisey_s_story"', out)

    def test_valid_ncx_fragments_untouched(self):
        ncx = (
            '<navMap><navPoint id="np1"><content src="c1.xhtml#sec_1"/></navPoint>'
            '<navPoint id="np2"><content src="http://example.com/x#a:b"/></navPoint>'
            "</navMap>"
        )
        out, n = fix_ncx_src_fragments(ncx)
        self.assertEqual((out, n), (ncx, 0))


class TestIssue30DataIdLookbehind(unittest.TestCase):
    """issue #30: the shared duplicate-id rename's id matcher must not fire
    after a hyphen or colon; data-id is arbitrary data, and counting it as
    THE id renamed the real definition away from the fragments pointing at
    it."""

    def test_data_id_is_not_a_duplicate_seed(self):
        doc = '<p data-id="c1">Intro</p><p id="c1">Target</p>'
        out, n = fix_duplicate_ids(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_real_duplicate_still_renames_beside_a_data_id(self):
        doc = '<p data-id="c1">Intro</p><p id="c1">First</p><p id="c1">Second</p>'
        out, n = fix_duplicate_ids(doc)
        self.assertEqual(n, 1)
        self.assertIn('data-id="c1"', out)
        self.assertIn('<p id="c1">First</p>', out)
        self.assertIn('<p id="c1_2">Second</p>', out)

    def test_xml_id_is_not_a_duplicate_seed(self):
        doc = '<p xml:id="c1">Intro</p><p id="c1">Target</p>'
        out, n = fix_duplicate_ids(doc)
        self.assertEqual((out, n), (doc, 0))


class TestIssue28EscapedFragmentRefusal(unittest.TestCase):
    """The code-review follow-up to #28: an ESCAPED fragment names its target
    under decoding (percent-escape, entity reference), not NCName spelling,
    so the broadened predicate must refuse it -- renaming the encoded form
    manufactures a target that exists nowhere and undoes the #29 decode
    match. The attribute anchoring keeps data-href/data-src out of scope."""

    def test_percent_encoded_fragment_refused(self):
        doc = (
            '<html><body><h2 id="caf\u00e9">x</h2>'
            '<p><a href="#caf%C3%A9">y</a></p></body></html>'
        )
        out, n = fix_id_colons(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_entity_ref_fragments_refused(self):
        doc = (
            '<html><body><p id="\u044b">x</p>'
            '<p><a href="#&#x44E;">y</a></p>'
            '<p><a href="#caf&eacute;">z</a></p></body></html>'
        )
        out, n = fix_id_colons(doc)
        # id="ы" is a valid NCName (untouched) and both escaped fragments are
        # refused: nothing in this document renames
        self.assertEqual((out, n), (doc, 0))

    def test_ncx_encoded_fragment_refused(self):
        ncx = (
            '<navMap><navPoint id="np1"><content src="a.xhtml#caf%C3%A9"/>'
            "</navPoint></navMap>"
        )
        out, n = fix_ncx_src_fragments(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_data_href_and_data_src_out_of_scope(self):
        doc = '<div data-href="notes.xhtml#12top">x</div>'
        out, n = fix_id_colons(doc)
        self.assertEqual((out, n), (doc, 0))

    def test_ncx_data_src_out_of_scope(self):
        ncx = '<navMap><navPoint id="np1" data-src="c1.xhtml#1:a"/></navMap>'
        out, n = fix_ncx_src_fragments(ncx)
        self.assertEqual((out, n), (ncx, 0))

    def test_xlink_href_still_in_scope(self):
        doc = '<html><body id="0-tgt"></body><use xlink:href="c1.xhtml#0-tgt"/></html>'
        out, n = fix_id_colons(doc)
        self.assertEqual(n, 2)
        self.assertIn('xlink:href="c1.xhtml#id_0-tgt"', out)


class TestScopeConfinedRewrites(unittest.TestCase):
    """The 2026-11-30 sweep's matching-integrity batch (#39, #41, #47, #48):
    rewrites land inside real start tags only, a quoted value never reads as
    an attribute, and an escaped bracket terminates the pseudo-tag match."""

    def test_id_colon_leaves_prose_and_quoted_values_alone(self):
        doc = (
            "<html><body>"
            '<p>the attribute id="sec:1" appears in prose</p>'
            '<pre><code>&lt;a id="0-hero"&gt;</code></pre>'
            '<a title="see id=\'c1\' here" href="#sec:1">x</a>'
            '<p id="sec:1">real</p>'
            "</body></html>"
        )
        out, n = fix_id_colons(doc)
        # the real id renamed, and the real internal fragment synced with it
        self.assertIn('<p id="sec_1">real</p>', out)
        self.assertIn('href="#sec_1"', out)
        self.assertEqual(n, 2)
        # the phantom shapes are untouched: prose, an escaped code sample,
        # and an id spelled inside another attribute's quoted value
        self.assertIn('the attribute id="sec:1" appears in prose', out)
        self.assertIn('id="0-hero"', out)
        self.assertIn("title=\"see id='c1' here\"", out)

    def test_duplicate_id_rename_ignores_quoted_value_phantoms(self):
        doc = (
            "<html><body>"
            '<div id="c1">first</div>'
            "<div title=\"see id='c1' here\">second</div>"
            '<div id="c1">third</div>'
            "</body></html>"
        )
        out, n = fix_duplicate_ids(doc)
        # only the second REAL occurrence renames; the phantom never counts
        self.assertEqual(n, 1)
        self.assertIn('id="c1_2"', out)
        self.assertIn("title=\"see id='c1' here\"", out)

    def test_uppercase_id_is_not_a_duplicate_seed(self):
        # XML attribute names are case-sensitive: ID="x" is a different
        # attribute, not an id anchor, and reading it as one renamed the
        # real id while its #x references deliberately never follow
        doc = '<html><body><div ID="x">a</div><div id="x">b</div></body></html>'
        out, n = fix_duplicate_ids(doc)
        self.assertEqual(n, 0)
        self.assertIn('id="x"', out)

    def test_strip_invalid_value_ignores_quoted_value_phantoms(self):
        doc = (
            "<html><body>"
            '<a title=\'see value="x" here\' href="c1.xhtml">t</a>'
            '<div value="x">drop</div>'
            '<div class="c" value="y">kept class</div>'
            "</body></html>"
        )
        out, n = strip_invalid_value(doc)
        self.assertEqual(n, 2)
        self.assertIn("title='see value=\"x\" here'", out)
        self.assertIn("<div>drop</div>", out)
        self.assertIn('<div class="c">kept class</div>', out)

    def test_stray_close_survives_a_self_closing_script(self):
        doc = (
            '<html><head><script src="a.js"/></head>'
            "<body><p>x</p>"
            "<script>var a = 1;</script>"
            "</body></html>"
        )
        out, n = fix_stray_close(doc)
        self.assertEqual(n, 0)
        self.assertIn("</body>", out)

    def test_double_colon_escaped_bracket_stops_at_the_entity(self):
        doc = "<p>template <b::c ends&gt; real <em>emphasis</em> stays</p>"
        out, n = fix_double_colon_tags(doc)
        # the construct terminates at its own escaped bracket; the real tag
        # after it is never reached, so the emphasis survives untouched
        self.assertEqual(n, 1)
        self.assertIn("&lt;b::c ends&gt;", out)
        self.assertIn("<em>emphasis</em>", out)

    def test_headless_svg_title_is_not_filled(self):
        doc = "<html><body><svg><title/></svg><p>prose</p></body></html>"
        out, n = fix_missing_title(doc)
        self.assertEqual(n, 0)
        self.assertIn("<svg><title/></svg>", out)
        # a headless document without svg keeps the document-wide fill
        out2, n2 = fix_missing_title("<html><body><title/></body></html>")
        self.assertEqual(n2, 1)
        self.assertIn("<title>Unknown</title>", out2)

    def test_fix_id_colons_avoids_collisions_and_syncs_same_doc_refs(self):
        # Issue #248: distinct invalid IDs sanitizing to the same NCName (or
        # colliding with an existing valid ID) must receive unique names.
        doc = (
            '<p id="sec:1">A</p><p id="sec/1">B</p>'
            '<a href="#sec:1">1</a><a href="#sec/1">2</a>'
            '<a href="other.xhtml#sec/1">3</a>'
            '<span aria-labelledby="sec:1 sec/1">lbl</span>'
        )
        out, n = fix_id_colons(doc)
        self.assertEqual(n, 6)
        self.assertIn('id="sec_1"', out)
        self.assertIn('id="sec_1_2"', out)
        self.assertIn('href="#sec_1"', out)
        self.assertIn('href="#sec_1_2"', out)
        # Cross-document fragment uses canonical _ncname_rename, not local suffix.
        self.assertIn('href="other.xhtml#sec_1"', out)
        self.assertIn('aria-labelledby="sec_1 sec_1_2"', out)

        doc2 = '<p id="id_1_2">keep</p><p id="1:2">bad</p><a href="#1:2">go</a>'
        out2, n2 = fix_id_colons(doc2)
        self.assertEqual(n2, 2)
        self.assertIn('id="id_1_2"', out2)
        self.assertIn('id="id_1_2_2"', out2)
        self.assertIn('href="#id_1_2_2"', out2)

    def test_fix_missing_title_scopes_head_and_ignores_self_closing_svg(self):
        # Issue #248: a stray <title> in <body> must not suppress injecting
        # <title> into an empty <head>, and <svg/> must not mask later markup.
        body_title = (
            "<html><head></head><body><title>not-head</title><p>hi</p></body></html>"
        )
        out, n = fix_missing_title(body_title, "Real")
        self.assertEqual(n, 1)
        self.assertIn("<head>\n<title>Real</title></head>", out)

        svg_self = "<html><body><svg/><title></title><svg><title>img</title></svg></body></html>"
        out2, n2 = fix_missing_title(svg_self, "Real")
        self.assertEqual(n2, 1)
        self.assertIn("<svg/><title>Real</title><svg><title>img</title></svg>", out2)

    def test_strip_broken_tags_is_idempotent_on_adjacent_tags(self):
        # Issue #248: adjacent broken closing tags must clear in a single pass.
        t1, n1 = strip_broken_tags("<p>foo /p&gt;/p&gt; bar</p>")
        t2, n2 = strip_broken_tags(t1)
        self.assertEqual((t1, n1), ("<p>foo  bar</p>", 2))
        self.assertEqual((t2, n2), (t1, 0))


if __name__ == "__main__":
    unittest.main()
