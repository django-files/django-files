"""Render user-supplied markdown without letting it become stored XSS.

Python-Markdown passes raw HTML through, and the preview template marks the
result safe. The preview page is same-origin, so an unsanitized file is an
account-takeover payload for anyone who opens it. Rebuild the HTML from an
allowlist instead of trusting the converter.
"""

import html
import re
from collections import Counter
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
        "dd",
        "del",
        "details",
        "dl",
        "dt",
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
        "summary",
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
# Void tags (meta, link, embed) are simply not in the allowlist: putting them
# here would increment _skip with no end tag to decrement it, blanking the rest
# of the document.
_DROP_CONTENT = frozenset({"script", "style", "iframe", "object", "svg", "math", "textarea", "title"})
_URL_ATTRS = frozenset({"href", "src"})
_ALLOWED_ATTRS = {
    "a": frozenset({"href", "title", "id"}),
    "img": frozenset({"src", "alt", "title", "width", "height"}),
    "li": frozenset({"id"}),
    "p": frozenset({"align"}),
    "sup": frozenset({"id"}),
    "td": frozenset({"align", "style"}),
    "th": frozenset({"align", "style"}),
}
_ID_RE = re.compile(r"^[A-Za-z][\w:.-]{0,127}$")
# The rendered markdown sits ahead of the preview chrome in the DOM, so an
# author id like "toast" or "text-preview" would win getElementById for the
# host page. Namespace every id the author can emit (GitHub does the same).
_ID_PREFIX = "user-content-"
_ALIGN_RE = re.compile(r"^(left|center|right|justify)$", re.IGNORECASE)
_DIM_RE = re.compile(r"^\d{1,4}$")
# Markdown extra emits table alignment as a style, not an align attribute.
_TEXT_ALIGN_RE = re.compile(r"^text-align:\s*(left|right|center|justify)\s*;?$", re.IGNORECASE)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_UNSAFE_SCHEME = re.compile(r"^(javascript|vbscript|data):", re.IGNORECASE)


def render_markdown(text: str) -> str:
    rendered = markdown.markdown(text or "", extensions=["extra", "toc"])
    return sanitize_html(rendered)


def sanitize_html(raw: str) -> str:
    parser = _Sanitizer()
    parser.feed(raw or "")
    parser.close()
    return parser.render()


def _safe_url(value: str) -> bool:
    # Browsers ignore ASCII whitespace inside a scheme, so strip it before the check.
    # They also read a backslash as a slash in http(s) URLs, which makes "/\evil.example"
    # as protocol-relative as "//evil.example". Normalize for the checks only: the
    # emitted value stays as written, and a backslash in a query or fragment keeps
    # its meaning.
    compact = "".join(value.split()).replace("\\", "/")
    if not compact or any(ord(char) < 32 or ord(char) == 127 for char in compact):
        return False
    if compact.startswith("//") or _UNSAFE_SCHEME.match(compact):
        return False
    lower = compact.lower()
    if lower.startswith(("http://", "https://", "mailto:")):
        return True
    # Relative links may contain a colon (docs/a:b.md, ?q=a:b). A leading scheme
    # we did not allow above is rejected.
    return not _SCHEME_RE.match(compact)


def _heading_allows_id(tag: str) -> bool:
    return len(tag) == 2 and tag[0] == "h" and tag[1].isdigit()


def _attr_value_ok(name: str, value: str) -> bool:
    if name in _URL_ATTRS:
        return _safe_url(value)
    if name == "id":
        return _ID_RE.match(value) is not None
    if name == "align":
        return _ALIGN_RE.match(value.strip()) is not None
    if name in {"width", "height"}:
        return _DIM_RE.match(value.strip()) is not None
    if name == "style":
        return _TEXT_ALIGN_RE.match(value.strip()) is not None
    return True


def _scoped_id(name: str) -> str:
    # Idempotent, so sanitizing already-sanitized output does not drift.
    return name if name.startswith(_ID_PREFIX) else _ID_PREFIX + name


def _scoped_href(value: str) -> str:
    # Same-document links follow the ids they point at. A bare "#" stays as is.
    target = value.strip()
    if len(target) > 1 and target.startswith("#"):
        return "#" + _scoped_id(target[1:])
    return value


def _scoped_value(name: str, value: str) -> str:
    if name == "id":
        return _scoped_id(value)
    if name == "href":
        return _scoped_href(value)
    return value


def _render_attrs(tag: str, attrs) -> str:
    allowed = set(_ALLOWED_ATTRS.get(tag, ()))
    if _heading_allows_id(tag):
        allowed.add("id")
    rendered = []
    for name, value in attrs:
        name = (name or "").lower()
        if name in allowed and value is not None and _attr_value_ok(name, value):
            rendered.append(f' {name}="{html.escape(_scoped_value(name, value), quote=True)}"')
    return "".join(rendered)


class _Sanitizer(HTMLParser):
    """Re-emit only allowlisted tags, and always as a balanced tree.

    The preview page puts this output inside a host element, so a tag left open
    (an unclosed <a>, <td>, ...) would swallow the page chrome that follows it.
    Track the open allowed tags, ignore end tags that match nothing, close
    whatever sits above a matching end tag, and close the leftovers at the end.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._open: list[str] = []
        self._depth: Counter[str] = Counter()  # open count per tag, so end tags match in O(1)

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
        opening = f"<{tag}{_render_attrs(tag, attrs)}"
        if tag in _VOID_TAGS:
            self.parts.append(f"{opening} />")
        elif close:
            # Browsers read <p /> as an open tag, so spell out the empty element.
            self.parts.append(f"{opening}></{tag}>")
        else:
            self.parts.append(f"{opening}>")
            self._open.append(tag)
            self._depth[tag] += 1

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP_CONTENT:
            self._skip = max(self._skip - 1, 0)
        elif not self._skip and self._depth[tag]:
            self._close_through(tag)

    def _close_through(self, tag: str):
        top = None
        while top != tag:
            top = self._open.pop()
            self._depth[top] -= 1
            self.parts.append(f"</{top}>")

    def render(self) -> str:
        leftovers = "".join(f"</{tag}>" for tag in reversed(self._open))
        return "".join(self.parts) + leftovers

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(html.escape(data))

    def handle_comment(self, data):
        return

    def handle_decl(self, decl):
        return

    def unknown_decl(self, data):
        return
