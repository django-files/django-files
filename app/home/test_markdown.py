from django.test import SimpleTestCase
from home.util.markdown import render_markdown, sanitize_html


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
