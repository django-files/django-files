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
