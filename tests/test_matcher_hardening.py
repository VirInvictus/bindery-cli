"""Regression net for the 2026-09-16 per-matcher hardening (the roadmap's
matcher-audit follow-up box, executed).

The 0.41.1 hotfix made three rewritten patterns possessive; the audit that
followed found six more greedy patterns of the same exponential class
(the quote-aware loop whose branches overlap) and five lazy patterns of
the quadratic class. The greedy loops are now possessive `*+` (byte-
identical on success: the loop is always followed by a literal `>` that
the `[^>]` branch cannot consume, so backtracking only ever happened on
failure). The lazy loops got a disjoint branch 3 (`[^>"']`: the catch-all
no longer eats quote characters), which makes re-partitioning impossible
and stops an unterminated quote inside a tag from pairing with a distant
quote and matching across markup.

A1 behavioral pins (success cases unchanged) and A2 pins (unterminated-
quote tags are now skipped rather than mis-paired) live beside the spin
guards here. The spin guard is the same shape as the 0.41.0 test: a
failing candidate over an apostrophe-rich run must finish, not hang."""

import re
import signal
import time
import unittest

from bindery import (
    _css_repairs,
    _epub2_markup,
    _markup_repairs,
    _text_uri_repairs,
    epub,
    transforms,
)
from bindery.transforms import _START_TAG_RE


def _apostrophe_run(times: int = 2000) -> str:
    return "don't can't won't it's kind of prose, isn't it " * times


class GreedyStartTagSpin(unittest.TestCase):
    """_START_TAG_RE runs under repair --all on every content doc: the same
    input class as the Physics fixture (an apostrophe-rich run with no `>`
    after the tag opener) must fail linearly."""

    def test_spin_shape_fails_fast(self):
        doc = "<p class='broken " + _apostrophe_run() + "and still no closer in sight"
        signal.alarm(20)
        try:
            t0 = time.perf_counter()
            m = _START_TAG_RE.search(doc)
            elapsed = time.perf_counter() - t0
        finally:
            signal.alarm(0)
        self.assertIsNone(m)
        self.assertLess(elapsed, 5.0)

    def test_content_markup_with_unterminated_quote_finishes(self):
        doc = "<p title='broken " + _apostrophe_run() + " /p&gt;"
        signal.alarm(20)
        try:
            self.assertEqual(transforms.strip_broken_tags(doc), (doc, 0))
        finally:
            signal.alarm(0)

    def test_success_shape_is_unchanged(self):
        text = "<p class='x' data-y=\"a>b\">body</p>"
        m = _START_TAG_RE.search(text)
        self.assertEqual(m.group(0), "<p class='x' data-y=\"a>b\">")
        # the `>` inside the quoted attribute stays attribute content
        self.assertNotIn("body", m.group(0))


class OpfTagMatchersSpin(unittest.TestCase):
    """The OPF matchers iterate manifest/spine/guide tags: a truncated OPF
    that ends inside an apostrophe-rich attribute run must fail linearly."""

    SPIN_PREFIX = "<item id='id1' href='text/part1.xhtml' media-type='application/xhtml+xml' extra='"

    def _assert_fast_no_match(self, regex, text):
        signal.alarm(20)
        try:
            t0 = time.perf_counter()
            m = regex.search(text)
            elapsed = time.perf_counter() - t0
        finally:
            signal.alarm(0)
        self.assertIsNone(m)
        self.assertLess(elapsed, 5.0)

    def test_item_tag_spin_shape(self):
        self._assert_fast_no_match(
            epub._ITEM_TAG_RE, self.SPIN_PREFIX + _apostrophe_run(500)
        )

    def test_itemref_tag_spin_shape(self):
        text = "<itemref idref='id1' extra='" + _apostrophe_run(500)
        self._assert_fast_no_match(epub._SPINE_ITEM_RE, text)

    def test_cover_meta_spin_shape(self):
        text = '<meta name="cover" content="' + _apostrophe_run(500)
        self._assert_fast_no_match(epub._META_TAG_RE, text)

    def test_guide_reference_spin_shape(self):
        text = "<reference type='text' title='" + _apostrophe_run(500)
        self._assert_fast_no_match(epub._GUIDE_REF_RE, text)

    def test_success_shapes_unchanged(self):
        opf = (
            '<package><item id="id1" href="a.xhtml" media-type="application/xhtml+xml"/>'
            "<itemref idref='id1'/>"
            '<meta name="cover" content="cover-image"/>'
            "<reference type='text' title='t' href='a.xhtml'/></package>"
        )
        item = epub._ITEM_TAG_RE.search(opf)
        self.assertEqual(
            item.group(0),
            '<item id="id1" href="a.xhtml" media-type="application/xhtml+xml"/>',
        )
        self.assertIsNotNone(epub._SPINE_ITEM_RE.search(opf))
        self.assertIsNotNone(epub._META_TAG_RE.search(opf))
        self.assertIsNotNone(epub._GUIDE_REF_RE.search(opf))

    def test_prune_dangling_edges_spin_shape(self):
        # prune_dangling_edges' inline spine|item|itemref matcher over a
        # truncated OPF: linear failure, no hang.
        opf = '<package><spine toc="ncx"><itemref idref=\'broken ' + _apostrophe_run(
            500
        )
        signal.alarm(20)
        try:
            t0 = time.perf_counter()
            epub.prune_dangling_edges(opf, {"gone"})
            elapsed = time.perf_counter() - t0
        finally:
            signal.alarm(0)
        self.assertLess(elapsed, 5.0)


class UnboundPrefixTokenizerSpin(unittest.TestCase):
    """fix_unbound_prefixes' tokenizer (issue #9) walks every OPF it runs
    on: a scarred document that ends inside an unterminated tag or comment
    must fail linearly, and its success shapes must carve at real tag
    boundaries."""

    def test_unterminated_tag_spin_shape(self):
        from bindery.transforms import fix_unbound_prefixes

        opf = "<package><metadata><dc:identifier ns0:scheme='" + _apostrophe_run(500)
        signal.alarm(20)
        try:
            t0 = time.perf_counter()
            fix_unbound_prefixes(opf)
            elapsed = time.perf_counter() - t0
        finally:
            signal.alarm(0)
        self.assertLess(elapsed, 5.0)

    def test_unterminated_comment_spin_shape(self):
        from bindery.transforms import fix_unbound_prefixes

        opf = "<package><metadata><!-- " + _apostrophe_run(500)
        signal.alarm(20)
        try:
            t0 = time.perf_counter()
            fix_unbound_prefixes(opf)
            elapsed = time.perf_counter() - t0
        finally:
            signal.alarm(0)
        self.assertLess(elapsed, 5.0)

    def test_tokenizer_success_shapes(self):
        tok = transforms._OPF_TOKEN_RE
        m = tok.search('<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">')
        self.assertIsNotNone(m)
        self.assertEqual(m.group(3), "metadata")
        # a bare attribute-less tag keeps its full name (a mandatory-one-char
        # body loop would steal the final name character and orphan the
        # end-tag match)
        m = tok.search("<metadata>")
        self.assertEqual((m.group(3), m.group(4)), ("metadata", ""))
        m = tok.search("</dc:identifier>")
        self.assertEqual(m.group(1), "dc:identifier")
        # a `>` inside a quoted attribute stays attribute content; the
        # self-closing slash lands in the body (the catch-all is disjoint
        # from `>` but not from `/`), where the transform reads it
        m = tok.search('<item href="a>b.xhtml"/>')
        self.assertIsNotNone(m)
        self.assertTrue(m.group(4).rstrip().endswith("/"))
        # comments and CDATA are opaque tokens with no tag groups
        m = tok.search("<!-- <dc:x ns1:y='z'></dc:x> -->")
        self.assertIsNotNone(m)
        self.assertIsNone(m.group(1))
        self.assertIsNone(m.group(3))


class LazyMatcherDisjointBranch(unittest.TestCase):
    """The lazy matchers (_VOID_RE, the img/link/a tag matchers) now use a
    disjoint branch 3 ([^>"']): an unterminated quote inside a tag can no
    longer pair with a distant quote, so the mis-pairing match is gone.
    Every well-formed shape is byte-identical."""

    def test_void_unterminated_quote_skipped(self):
        # OLD: this matched, pairing the quote with a distant one and
        # mis-styling markup after the tag. NEW: no match, text untouched.
        text = '<br x="a> and more prose follows here'
        self.assertIsNone(transforms._VOID_RE.search(text))

    def test_void_wellformed_shapes_still_match(self):
        for tag in ("<br/>", "<br />", '<br class="x"/>', "<hr class='x' />"):
            self.assertIsNotNone(transforms._VOID_RE.search(tag), tag)

    def test_img_unterminated_quote_skipped(self):
        text = '<img src="a> more prose'
        self.assertIsNone(transforms._IMG_TAG_RE.search(text))

    def test_img_wellformed_rebuild_identical(self):
        tag = '<img src="pic.png" alt="a photo" />'
        out, count = transforms.add_img_alt("<html><body>" + tag + "</body></html>")
        self.assertEqual(count, 0)  # alt already present; tag untouched
        self.assertIn(tag, out)

    def test_prune_img_unterminated_quote_skipped(self):
        text = '<img src="a> more prose'
        self.assertIsNone(epub._PRUNE_IMG_TAG_RE.search(text))

    def test_link_and_anchor_unterminated_quote_skipped(self):
        self.assertIsNone(epub._LINK_TAG_RE.search('<link href="a> prose'))
        self.assertIsNone(epub._ANCHOR_TAG_RE.search("<a href='a> prose"))

    def test_link_and_anchor_wellformed_match(self):
        self.assertIsNotNone(
            epub._LINK_TAG_RE.search('<link href="a.css" rel="stylesheet"/>')
        )
        self.assertIsNotNone(epub._ANCHOR_TAG_RE.search('<a href="b.xhtml">text</a>'))

    def test_media_ref_unterminated_quote_skipped(self):
        # the new quote-aware lazy tag matcher of the media-reference graph
        # (#70): an unterminated quote must skip, never pair with a distant
        # quote and swallow markup
        self.assertIsNone(epub._MEDIA_REF_TAG_RE.search('<video src="a> prose'))

    def test_media_ref_wellformed_match(self):
        m = epub._MEDIA_REF_TAG_RE.search(
            '<video src="clip.mp4" poster="shot.png"></video>'
        )
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1).lower(), "video")
        self.assertIsNotNone(
            epub._MEDIA_REF_TAG_RE.search("<audio src='a.mp3'></audio>")
        )


class UpgradeRootTagMatcher(unittest.TestCase):
    """_HTML_ROOT_TAG_RE (the 2.0-C port's root-element matcher) is the same
    quote-aware lazy class: an unterminated quote skips, well-formed roots
    match."""

    def test_unterminated_quote_skipped(self):
        from bindery.upgrade import _HTML_ROOT_TAG_RE

        self.assertIsNone(_HTML_ROOT_TAG_RE.search('<html lang="a> prose'))

    def test_wellformed_root_matches(self):
        from bindery.upgrade import _HTML_ROOT_TAG_RE

        m = _HTML_ROOT_TAG_RE.search('<html xmlns="u" xml:lang="fr"><body/></html>')
        self.assertIsNotNone(m)
        self.assertIn('xml:lang="fr"', m.group(1))


class AttrWalkerSpin(unittest.TestCase):
    """The sequential attribute walker (#47): _ATTR_STEP_RE is the one new
    matching surface; a failing candidate over an apostrophe-rich run must
    fail fast, and a quoted value must never read as an attribute."""

    def test_spin_shape_fails_fast(self):
        doc = "<p class='broken " + _apostrophe_run() + "and still no closer"
        signal.alarm(20)
        try:
            list(transforms.walk_attrs(doc, 1))
        finally:
            signal.alarm(0)

    def test_quoted_value_is_never_an_attribute(self):
        tag = '<a title="see id=\'c1\' here" id="c1">'
        found = [
            (name.lower(), val)
            for name, q, val, *_ in transforms.walk_attrs(tag, 1)
            if q
        ]
        self.assertEqual(found, [("title", "see id='c1' here"), ("id", "c1")])


class RawTextElementSpin(unittest.TestCase):
    """The script and style matchers (issue #371) run on every content doc
    their repairs touch: a truncated element must fail without spinning."""

    def test_truncated_elements_finish(self):
        cdata = "<![CDATA[ x ]]> < <!-- y --> </scrip> "
        for doc in (
            "<script>" + cdata * 400,
            "<script>" * 400,
            "<style>" + _apostrophe_run() + "<",
            "<script a='" + _apostrophe_run(),
        ):
            for matcher in (transforms._RAW_TEXT_RE, epub._STYLE_OR_SKIPPED_RE):
                with self.subTest(doc=doc[:20], matcher=matcher.pattern[:20]):
                    signal.alarm(20)
                    try:
                        t0 = time.perf_counter()
                        for _ in matcher.finditer(doc):
                            pass
                        elapsed = time.perf_counter() - t0
                    finally:
                        signal.alarm(0)
                    self.assertLess(elapsed, 5.0)


class VendoredRepairMatchersSpin(unittest.TestCase):
    """Every compiled pattern in the vendored repair modules (issue #378). The
    census is read from the modules, so a new matcher joins it by existing."""

    MODULES = (_css_repairs, _epub2_markup, _markup_repairs, _text_uri_repairs)

    def test_hostile_runs_finish(self):
        size = 100_000
        shapes = {
            "apostrophes": "<p class='broken " + _apostrophe_run(),
            "truncated style": "<style a='" + _apostrophe_run(),
            "body roles": "<body " + " role" * (size // 5),
            "open rules": "a{" * (size // 2),
            **{f"run of {c!r}": c * size for c in 'a1 -\\"'},
        }
        for module in self.MODULES:
            for name, matcher in vars(module).items():
                if not isinstance(matcher, re.Pattern):
                    continue
                for shape, text in shapes.items():
                    data = text.encode() if isinstance(matcher.pattern, bytes) else text
                    with self.subTest(matcher=f"{module.__name__}.{name}", shape=shape):
                        signal.alarm(20)
                        try:
                            t0 = time.perf_counter()
                            for _ in matcher.finditer(data):
                                pass
                            elapsed = time.perf_counter() - t0
                        finally:
                            signal.alarm(0)
                        self.assertLess(elapsed, 5.0)

    def test_tag_matchers_are_quote_aware(self):
        for matcher, complete, truncated in (
            (_markup_repairs._START_TAG_RE, b'<p title="a > b">', b'<p title="a> b'),
            (_text_uri_repairs._START_TAG_RE, b'<p title="a > b">', b'<p title="a> b'),
            (_text_uri_repairs._TAG_SPLIT_RE, '<p title="a > b">', '<p title="a> b'),
            (_epub2_markup._START_TAG, b'<p title="a > b">', b'<p title="a> b'),
            (
                _markup_repairs._INLINE_STYLE_RE,
                '<style title="a > b">p{}</style>',
                '<style title="a>p{}</style>',
            ),
            (
                epub._GUIDE_REF_ELEMENT_RE,
                '<reference title="a /> b" href="x"/>',
                '<reference title="a/>',
            ),
            (
                epub._PREPAGINATED_META_RE,
                '<meta title="a > b">pre-paginated</meta>',
                '<meta title="a>pre-paginated</meta>',
            ),
        ):
            with self.subTest(pattern=matcher.pattern):
                self.assertIsNotNone(matcher.fullmatch(complete))
                self.assertIsNone(matcher.search(truncated))

    def test_attribute_hints_read_real_attributes_only(self):
        hint = _epub2_markup._BODY_ROLE_HINT
        for tag in (
            '<body role="x">',
            '<h:body title="a>b" role="x">',
            "<body\nrole='x'>",
        ):
            self.assertIsNotNone(hint.search(tag), tag)
        for tag in (
            '<body data-role="x">',
            '<body title=" role=">',
            "<body><p role='x'>",
        ):
            self.assertIsNone(hint.search(tag), tag)

    def test_a_guide_reference_never_swallows_its_sibling(self):
        text = '<reference href="a"><reference href="b"></reference>'
        self.assertEqual(
            epub._GUIDE_REF_ELEMENT_RE.findall(text),
            ['<reference href="b"></reference>'],
        )

    def test_css_rules_read_the_same_after_hardening(self):
        css = "@import 'x'; a, b {c:d} ; e{} @media print { f{g:h} i {j:k} } l{m"
        self.assertEqual(
            _epub2_markup._CSS_RULE.findall(css),
            re.findall(r"([^{};]+)\{([^{}]*)\}", css),
        )

    def test_viewport_dimensions_need_both_on_one_line(self):
        dims = _markup_repairs._VIEWPORT_DIMS_RE
        self.assertIsNotNone(dims.search("x\nheight = 5, width=10"))
        self.assertIsNone(dims.search("width=10\nheight=5"))
        self.assertIsNone(dims.search("width=device-width, height=5"))


class ReferenceMatcherBoundaries(unittest.TestCase):
    def test_completed_tokens_match_but_truncated_tokens_do_not(self):
        for matcher, complete, truncated in (
            (transforms._STRAY_TOKEN_RE, '<p title="a > b">', '<p title="a'),
            (
                transforms._START_TAG_OR_PI_RE,
                '<?xml-stylesheet href="a > b"?>',
                '<?xml-stylesheet href="a',
            ),
            (epub._NCXP_TOKEN_RE, '<navPoint id="a > b">', '<navPoint id="a'),
            (epub._RENAME_CSS_URL_QUOTED_RE, 'url("a > b")', 'url("a'),
        ):
            with self.subTest(pattern=matcher.pattern):
                self.assertIsNotNone(matcher.fullmatch(complete))
                self.assertIsNone(matcher.search(truncated))

    def test_downgrade_leaves_truncated_start_tag_alone(self):
        self.assertEqual(
            epub.downgrade_epub3_tags('<figure title="a'), ('<figure title="a', 0)
        )
        self.assertEqual(
            epub.downgrade_epub3_tags('<figure title="a > b">'),
            ('<div title="a > b" class="figure">', 1),
        )


if __name__ == "__main__":
    unittest.main()
