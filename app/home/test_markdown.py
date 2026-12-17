from html.parser import HTMLParser

from django.test import SimpleTestCase
from home.util.markdown import render_markdown, sanitize_html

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
        self.assertIn('id="fn:1"', rendered)
        self.assertIn('id="fnref:1"', rendered)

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
