"""Render user-supplied markdown without letting it become stored XSS.

Python-Markdown passes raw HTML through, and the preview template marks the
result safe. The preview page is same-origin, so an unsanitized file is an
account-takeover payload for anyone who opens it. Rebuild the HTML from an
allowlist instead of trusting the converter.
"""

import html
import re
from html.parser import HTMLParser

import markdown

_ALLOWED_TAGS = frozenset(
    {
        "a",
        "abbr",
        "b",
        "blockquote",
        "br",
        "code",
        "del",
        "em",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "i",
        "img",
        "li",
        "ol",
        "p",
        "pre",
        "s",
        "strong",
        "sub",
        "sup",
        "table",
        "tbody",
        "td",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
_VOID_TAGS = frozenset({"br", "hr", "img"})
# Tags whose contents are active or not text. Drop the element and its children.
_DROP_CONTENT = frozenset(
    {"script", "style", "iframe", "object", "embed", "svg", "math", "link", "meta", "textarea", "title"}
)
_URL_ATTRS = frozenset({"href", "src"})
_ALLOWED_ATTRS = {
    "a": frozenset({"href", "title"}),
    "img": frozenset({"src", "alt", "title"}),
    "th": frozenset({"align"}),
    "td": frozenset({"align"}),
}
_ID_RE = re.compile(r"^[A-Za-z][\w:.-]{0,127}$")
_UNSAFE_SCHEME = re.compile(r"^(javascript|vbscript|data):", re.IGNORECASE)


def render_markdown(text: str) -> str:
    rendered = markdown.markdown(text or "", extensions=["extra", "toc"])
    return sanitize_html(rendered)


def sanitize_html(raw: str) -> str:
    parser = _Sanitizer()
    parser.feed(raw or "")
    parser.close()
    return "".join(parser.parts)


def _safe_url(value: str) -> bool:
    # Browsers ignore ASCII whitespace inside a scheme, so strip it before the check.
    compact = "".join(value.split())
    if not compact or _UNSAFE_SCHEME.match(compact):
        return False
    lower = compact.lower()
    if lower.startswith(("http://", "https://", "mailto:")):
        return True
    if compact.startswith("#") or (compact.startswith("/") and not compact.startswith("//")):
        return True
    # Relative markdown links and images. A colon here is a scheme we didn't allow.
    return ":" not in compact and "//" not in compact


def _render_attrs(tag: str, attrs) -> str:
    allowed = set(_ALLOWED_ATTRS.get(tag, ()))
    if tag.startswith("h") and tag[1:].isdigit():
        allowed.add("id")
    rendered = []
    for name, value in attrs:
        name = (name or "").lower()
        if name not in allowed or value is None:
            continue
        if name in _URL_ATTRS and not _safe_url(value):
            continue
        if name == "id" and not _ID_RE.match(value):
            continue
        rendered.append(f' {name}="{html.escape(value, quote=True)}"')
    return "".join(rendered)


class _Sanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs, close=False)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, close=True)

    def _start(self, tag, attrs, close: bool):
        tag = tag.lower()
        if tag in _DROP_CONTENT:
            if not close:
                self._skip += 1
            return
        if self._skip or tag not in _ALLOWED_TAGS:
            return
        void = close or tag in _VOID_TAGS
        slash = " /" if void else ""
        self.parts.append(f"<{tag}{_render_attrs(tag, attrs)}{slash}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP_CONTENT and self._skip:
            self._skip -= 1
            return
        if self._skip or tag not in _ALLOWED_TAGS or tag in _VOID_TAGS:
            return
        self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(html.escape(data))

    def handle_comment(self, data):
        return

    def handle_decl(self, decl):
        return

    def unknown_decl(self, data):
        return
