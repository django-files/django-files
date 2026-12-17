from html.parser import HTMLParser

from django.test import SimpleTestCase
from home.util.markdown import _safe_url, render_markdown, sanitize_html

_VOID = {"br", "hr", "img"}


class _BalanceChecker(HTMLParser):
    """Independent strict re-parse: every start tag closes in order, nothing else does."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag not in _VOID:
            self.errors.append(f"self-closing <{tag} />")

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        else:
            self.errors.append(f"unexpected </{tag}> with {self.stack}")


class _Anchors(HTMLParser):
    """Collect the ids and the same-document link targets of an output."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids: list[str] = []
        self.fragments: list[str] = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name == "id":
                self.ids.append(value)
            elif name == "href" and value.startswith("#") and len(value) > 1:
                self.fragments.append(value[1:])

    handle_startendtag = handle_starttag


def anchors(output: str) -> _Anchors:
    collected = _Anchors()
    collected.feed(output)
    collected.close()
    return collected


def unbalanced(output: str) -> list[str]:
    checker = _BalanceChecker()
    checker.feed(output)
    checker.close()
    return checker.errors + [f"left open <{tag}>" for tag in checker.stack]


class MarkdownSanitizeTest(SimpleTestCase):
    def test_raw_html_event_handler_is_stripped(self):
        rendered = render_markdown("<img src=x onerror=alert(1)>")
        self.assertNotIn("onerror", rendered.lower())
        self.assertNotIn("alert", rendered)

    def test_javascript_link_is_stripped(self):
        rendered = render_markdown("[x](javascript:alert(1))")
        self.assertNotIn("javascript:", rendered.lower())
        self.assertIn(">x<", rendered)

    def test_script_element_and_contents_are_dropped(self):
        rendered = sanitize_html("<script>alert(1)</script><p>ok</p>")
        self.assertNotIn("script", rendered.lower())
        self.assertNotIn("alert", rendered)
        self.assertIn("<p>ok</p>", rendered)

    def test_svg_is_dropped(self):
        rendered = sanitize_html('<svg onload="alert(1)"><script>alert(1)</script></svg><p>ok</p>')
        self.assertNotIn("svg", rendered.lower())
        self.assertNotIn("alert", rendered)
        self.assertIn("<p>ok</p>", rendered)

    def test_ordinary_markdown_is_kept(self):
        rendered = render_markdown("# Title\n\nA [link](https://example.com/a) and `code`.")
        self.assertIn("<h1", rendered)
        self.assertIn('href="https://example.com/a"', rendered)
        self.assertIn("<code>code</code>", rendered)

    def test_void_tag_does_not_blank_the_rest(self):
        rendered = sanitize_html('<meta charset="utf-8"><p>after</p>')
        self.assertIn("<p>after</p>", rendered)
        self.assertNotIn("meta", rendered.lower())

    def test_relative_links_with_colons_are_kept(self):
        rendered = render_markdown("[x](docs/a:b.md)\n\n[y](?q=a:b)")
        self.assertIn('href="docs/a:b.md"', rendered)
        self.assertIn('href="?q=a:b"', rendered)

    def test_table_alignment_and_footnote_ids_survive(self):
        rendered = render_markdown("| a | b |\n| --- | ---: |\n| 1 | 2 |\n\nText[^1]\n\n[^1]: note\n")
        self.assertIn("text-align: right", rendered)
        self.assertIn('id="user-content-fn:1"', rendered)
        self.assertIn('id="user-content-fnref:1"', rendered)

    def test_definition_list_and_details_are_kept(self):
        rendered = sanitize_html("<dl><dt>term</dt><dd>def</dd></dl><details><summary>S</summary>body</details>")
        self.assertIn("<dt>term</dt>", rendered)
        self.assertIn("<summary>S</summary>", rendered)

    def test_style_is_not_a_general_escape(self):
        rendered = sanitize_html('<td style="background:url(javascript:alert(1))">x</td>')
        self.assertNotIn("javascript", rendered.lower())
        self.assertIn("<td>x</td>", rendered)


class MarkdownBalanceTest(SimpleTestCase):
    """The output sits inside a host element, so it must open and close every tag itself."""

    def test_unclosed_anchor_cannot_swallow_the_page(self):
        rendered = render_markdown('<a href="https://evil.example/phish">x')
        self.assertEqual(rendered, '<p><a href="https://evil.example/phish">x</a></p>')

    def test_unclosed_table_cells_are_closed(self):
        rendered = render_markdown("<table><tr><td>x")
        self.assertEqual(rendered, "<table><tr><td>x</td></tr></table>")

    def test_self_closing_non_void_tag_becomes_an_empty_element(self):
        self.assertEqual(sanitize_html("<p/>x"), "<p></p>x")
        self.assertEqual(sanitize_html('<a href="/ok"/>x'), '<a href="/ok"></a>x')
        self.assertEqual(render_markdown("<p/>x"), "<p></p>\n<p>x</p>")

    def test_void_tags_stay_void(self):
        rendered = sanitize_html('<p>a<br>b<br/>c</p><hr><img src="/i.png">')
        self.assertEqual(rendered, '<p>a<br />b<br />c</p><hr /><img src="/i.png" />')

    def test_leftover_tags_are_closed_at_the_end_in_order(self):
        self.assertEqual(sanitize_html("<ul><li><b>x"), "<ul><li><b>x</b></li></ul>")

    def test_stray_end_tags_are_ignored(self):
        self.assertEqual(sanitize_html("</b>x</i></p></div>y"), "xy")
        self.assertEqual(sanitize_html("<p>a</p></p></p>b"), "<p>a</p>b")
        self.assertEqual(sanitize_html("</br>x"), "x")

    def test_misnested_tags_are_closed_down_to_the_match(self):
        self.assertEqual(sanitize_html("<b><i>x</b>y</i>"), "<b><i>x</i></b>y")
        self.assertEqual(sanitize_html("<p><b>x</p>y</b>"), "<p><b>x</b></p>y")

    def test_end_tag_only_closes_the_matching_open_tag(self):
        rendered = sanitize_html("<b>1<i>2</i>3</b>4")
        self.assertEqual(rendered, "<b>1<i>2</i>3</b>4")

    def test_disallowed_wrappers_leave_nothing_open(self):
        self.assertEqual(sanitize_html("<div><span>hi</span>"), "hi")
        self.assertEqual(sanitize_html("<form><input>hi"), "hi")

    def test_dropped_content_does_not_unbalance_the_tree(self):
        rendered = sanitize_html("<p><script></p>x</script>y")
        self.assertEqual(rendered, "<p>y</p>")
        self.assertEqual(sanitize_html("<b><svg></b>z</svg>w"), "<b>w</b>")

    def test_unclosed_dropped_element_still_closes_open_tags(self):
        self.assertEqual(sanitize_html("<p>a<script>b"), "<p>a</p>")

    def test_hostile_and_sloppy_inputs_come_out_balanced(self):
        samples = [
            '<a href="https://evil.example/phish">x',
            "<table><tr><td>x",
            "<table><tr><td><table></td></table>",
            "<b><i>x</b>y</i>",
            "<p/>x<a/>y<b/>z",
            "</td></tr></table></div>after",
            "<ul><li>a<li>b<ul><li>c",
            "<details><summary>s<p>body",
            "<h1><a>x</h1></a>",
            "<dl><dt>t<dd>d",
            "<sup id=a><a href=#b>x",
            "<<a>>x<</b>",
            "<a " * 50,
            "<b>" * 300 + "x",
            "[x](<a>\n\n<b>\n\n</i>",
            "# head\n\n<td>x\n\n| a |\n| - |\n| <b>1 |\n",
        ]
        for sample in samples:
            for func in (render_markdown, sanitize_html):
                with self.subTest(func=func.__name__, sample=sample[:40]):
                    self.assertEqual(unbalanced(func(sample)), [])

    def test_well_formed_markdown_output_is_unchanged(self):
        source = "# T\n\npara *em* **b** `c`\n\n- a\n- b\n\n1. x\n\n> q\n\n| a | b |\n| - | -: |\n| 1 | 2 |\n\n![i](/i.png)\n\n---\n"
        rendered = render_markdown(source)
        self.assertEqual(unbalanced(rendered), [])
        self.assertIn("<h1", rendered)
        self.assertIn("<em>em</em>", rendered)
        self.assertIn('<td style="text-align: right;">2</td>', rendered)
        self.assertIn('<img alt="i" src="/i.png" />', rendered)
        self.assertIn("<hr />", rendered)


class MarkdownIdScopeTest(SimpleTestCase):
    """Author ids must not be able to shadow the host page's elements."""

    HOST_IDS = [
        "toast",
        "text-preview",
        "md-source",
        "mdViewSource",
        "preview-sidebar",
        "md-rendered",
        "file-preview-panel",
    ]

    def test_heading_ids_are_prefixed(self):
        rendered = render_markdown("# text-preview\n\n## Section")
        self.assertIn('id="user-content-text-preview"', rendered)
        self.assertIn('id="user-content-section"', rendered)
        self.assertNotIn('id="text-preview"', rendered)

    def test_raw_html_ids_cannot_match_host_ids(self):
        for host_id in self.HOST_IDS:
            source = f'<h1 id="{host_id}">a</h1><a id="{host_id}">b</a><sup id="{host_id}">c</sup><ul><li id="{host_id}">d</li></ul>'
            for func in (render_markdown, sanitize_html):
                with self.subTest(host_id=host_id, func=func.__name__):
                    found = anchors(func(source)).ids
                    self.assertEqual(len(found), 4)
                    self.assertEqual(found, [f"user-content-{host_id}"] * 4)

    def test_every_emitted_id_is_prefixed(self):
        source = "[TOC]\n\n# One\n\n## One\n\nText[^1] again[^1]\n\n<a id='x'>y</a> <sup id='z'>w</sup>\n\n[^1]: n\n"
        found = anchors(render_markdown(source)).ids
        self.assertGreaterEqual(len(found), 7)
        self.assertTrue(all(value.startswith("user-content-") for value in found), found)

    def test_footnote_ids_and_links_are_prefixed(self):
        rendered = render_markdown("A[^1] B[^1] C[^2]\n\n[^1]: one\n[^2]: two\n")
        for expected in (
            'id="user-content-fnref:1"',
            'id="user-content-fnref2:1"',
            'id="user-content-fnref:2"',
            'id="user-content-fn:1"',
            'id="user-content-fn:2"',
            'href="#user-content-fn:1"',
            'href="#user-content-fnref:1"',
            'href="#user-content-fnref2:1"',
        ):
            self.assertIn(expected, rendered)

    def test_fragment_links_follow_the_ids(self):
        self.assertIn('href="#user-content-frag"', render_markdown("[x](#frag)"))
        self.assertIn('href="#user-content-frag"', sanitize_html('<a href="#frag">x</a>'))
        self.assertIn('href="#user-content-frag"', sanitize_html('<a href=" \t#frag ">x</a>'))

    def test_prefix_is_not_applied_twice(self):
        self.assertEqual(sanitize_html('<a href="#user-content-x">a</a>'), '<a href="#user-content-x">a</a>')
        self.assertEqual(sanitize_html('<h2 id="user-content-x">a</h2>'), '<h2 id="user-content-x">a</h2>')
        once = render_markdown("[TOC]\n\n# One\n\nA[^1]\n\n[^1]: n\n")
        self.assertEqual(sanitize_html(once), once)

    def test_bare_hash_and_other_urls_are_left_alone(self):
        for value in (
            "#",
            "https://example.com/#frag",
            "docs/a.md#sec",
            "?q=#x",
            "/page#frag",
            "mailto:a@example.com",
        ):
            with self.subTest(value=value):
                self.assertEqual(sanitize_html(f'<a href="{value}">x</a>'), f'<a href="{value}">x</a>')

    def test_rejected_urls_are_still_dropped_not_rewritten(self):
        self.assertEqual(sanitize_html('<a href="//evil.example/#x">x</a>'), "<a>x</a>")
        self.assertEqual(sanitize_html('<a href="javascript:#x">x</a>'), "<a>x</a>")

    def test_invalid_ids_are_still_dropped(self):
        self.assertEqual(sanitize_html('<a id="bad id">x</a>'), "<a>x</a>")
        self.assertEqual(sanitize_html('<a id="1a">x</a>'), "<a>x</a>")

    def test_no_dangling_same_document_links(self):
        source = (
            "[TOC]\n\n# Title\n\n## Title\n\n## Title\n\n# Other Part\n\n"
            "Text[^1] and again[^1] and[^2].\n\n[^1]: note one\n[^2]: note two\n\n"
            '<a id="rawid">anchor</a> <a href="#rawid">jump</a> <a href="#">bare</a>\n'
        )
        found = anchors(render_markdown(source))
        self.assertGreaterEqual(len(found.fragments), 10)
        self.assertEqual([frag for frag in found.fragments if frag not in found.ids], [])
        self.assertEqual(len(found.ids), len(set(found.ids)))
        for expected in (
            "user-content-title",
            "user-content-title_1",
            "user-content-title_2",
            "user-content-other-part",
        ):
            self.assertIn(expected, found.fragments)
            self.assertIn(expected, found.ids)


class MarkdownUrlTest(SimpleTestCase):
    """Browsers read a backslash as a slash in http(s) URLs, so it cannot dodge the // rule."""

    REJECTED = [
        "//evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "\\/evil.example",
        "/\\/evil.example",
        "\\\\\\evil.example",
        "/\t\\evil.example",
        " \\\\evil.example",
        "javascript:alert(1)",
        "java\tscript:alert(1)",
        "javascript:\\alert(1)",
        "data:text/html,x",
    ]
    ACCEPTED = [
        "docs/a:b.md",
        "?q=a:b",
        "?q=\\\\x",
        "#frag",
        "/path/ok",
        "/path\\ok",
        "docs\\a.md",
        "a\\b",
        "https://example.com/a\\b",
        "http://example.com",
        "mailto:a@example.com",
    ]

    def test_protocol_relative_forms_are_rejected(self):
        for value in self.REJECTED:
            with self.subTest(value=value):
                self.assertFalse(_safe_url(value))

    def test_ordinary_links_are_accepted(self):
        for value in self.ACCEPTED:
            with self.subTest(value=value):
                self.assertTrue(_safe_url(value))

    def test_backslash_urls_are_dropped_from_href_and_src(self):
        for value in ("/\\evil.example", "\\\\evil.example", "\\/evil.example"):
            with self.subTest(value=value):
                self.assertEqual(sanitize_html(f'<a href="{value}">x</a>'), "<a>x</a>")
                self.assertEqual(sanitize_html(f'<img src="{value}">'), "<img />")

    def test_accepted_value_is_emitted_as_written(self):
        self.assertEqual(sanitize_html('<a href="docs\\a.md">x</a>'), '<a href="docs\\a.md">x</a>')
        self.assertEqual(sanitize_html('<a href="?q=\\\\x">x</a>'), '<a href="?q=\\\\x">x</a>')

    def test_markdown_link_with_backslash_authority_is_dropped(self):
        rendered = render_markdown("[x](/\\evil.example)")
        self.assertNotIn("evil.example", rendered)
        self.assertIn(">x<", rendered)
