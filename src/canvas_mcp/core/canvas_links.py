"""Find and classify links inside Canvas-authored HTML.

Assignment descriptions, pages, announcements and syllabi link to files,
other pages, assignments, quizzes, discussions and modules. This module turns
those links into typed references so callers can fetch them through the normal
Canvas API (``make_canvas_request`` with the caller's token) — never by
following the URL itself. Links to any other host are classified as
``external`` and only ever listed, never fetched.

Parsing uses the bounded tokenizer in ``core.html``; nothing here performs I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from .html import iter_html_tags, strip_html_tags, unescape_html

#: Links returned per document; a page with thousands of links is not useful.
MAX_LINKS = 200

_ATTRIBUTES = ("href", "src", "data-api-endpoint")
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("file", re.compile(r"^/(?:api/v\d+/)?courses/(\d+)/files/(\d+)(?:/|$)")),
    ("file", re.compile(r"^/(?:api/v\d+/)?(?:users/\d+/)?files/(\d+)(?:/|$)")),
    ("page", re.compile(r"^/(?:api/v\d+/)?courses/(\d+)/(?:pages|wiki)/([^/?#]+)")),
    ("assignment", re.compile(r"^/(?:api/v\d+/)?courses/(\d+)/assignments/(\d+)(?:/|$)")),
    ("quiz", re.compile(r"^/(?:api/v\d+/)?courses/(\d+)/quizzes/(\d+)(?:/|$)")),
    ("discussion", re.compile(r"^/(?:api/v\d+/)?courses/(\d+)/discussion_topics/(\d+)(?:/|$)")),
    ("module_item", re.compile(r"^/(?:api/v\d+/)?courses/(\d+)/modules/items/(\d+)(?:/|$)")),
    ("module", re.compile(r"^/(?:api/v\d+/)?courses/(\d+)/modules/(\d+)(?:/|$)")),
]


@dataclass(frozen=True)
class CanvasLink:
    """One link. ``kind`` is a Canvas object type, ``other_canvas`` or ``external``."""

    kind: str
    url: str
    text: str
    course_id: str | None = None
    object_id: str | None = None


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80 if parts.scheme == "http" else None
    return (parts.scheme.lower(), (parts.hostname or "").lower(), port)


def classify_url(url: str, canvas_origin: str) -> CanvasLink | None:
    """Classify an absolute or root-relative URL against the Canvas origin.

    Canvas-origin links come back canonical (no query or fragment): a query on
    a Canvas link can be a capability, e.g. ``verifier=`` opens a file without
    a login, and must never be echoed to a client. Malformed URLs return None.
    """
    url = url.strip()
    if not url or url.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return None
    try:
        absolute = urljoin(canvas_origin.rstrip("/") + "/", url)
        parts = urlsplit(absolute)
        if parts.scheme not in ("http", "https"):
            return None
        same_origin = _origin(absolute) == _origin(canvas_origin)
    except ValueError:  # e.g. a non-numeric port in an authored link
        return None
    if not same_origin:
        return CanvasLink(kind="external", url=absolute, text="")
    absolute = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    path = unquote(parts.path)
    for kind, pattern in _PATTERNS:
        match = pattern.match(path)
        if not match:
            continue
        groups = match.groups()
        if kind == "file" and len(groups) == 1:
            return CanvasLink(kind="file", url=absolute, text="", object_id=groups[0])
        course_id, object_id = groups[0], groups[1]
        if kind == "page" and object_id in ("", ".", ".."):
            break
        return CanvasLink(kind=kind, url=absolute, text="", course_id=course_id, object_id=object_id)
    return CanvasLink(kind="other_canvas", url=absolute, text="")


def extract_links(html: str | None, canvas_origin: str) -> list[CanvasLink]:
    """Distinct links in ``html`` (anchors, images, embeds, API endpoints), at most ``MAX_LINKS``."""
    return extract_links_checked(html, canvas_origin)[0]


def extract_links_checked(html: str | None, canvas_origin: str) -> tuple[list[CanvasLink], bool]:
    """Like ``extract_links``, plus whether distinct links beyond ``MAX_LINKS`` were left out."""
    if not html:
        return [], False
    found: dict[tuple[str, str | None, str | None, str], CanvasLink] = {}
    tags = list(iter_html_tags(html))
    for index, tag in enumerate(tags):
        if tag.closing:
            continue
        for attribute in _ATTRIBUTES:
            value = tag.attributes.get(attribute)
            if value is None or not value.value.strip():
                continue
            link = classify_url(unescape_html(value.value), canvas_origin)
            if link is None:
                continue
            text = ""
            if tag.name == "a":
                closing = next(
                    (t for t in tags[index + 1:index + 200] if t.closing and t.name == "a"), None
                )
                if closing is not None:
                    text = strip_html_tags(html[tag.end:closing.start])[:200]
            if not text:
                for name in ("title", "alt", "data-filename"):
                    if tag.attributes.get(name) is not None:
                        text = unescape_html(tag.attributes[name].value)[:200]
                        break
            key = (link.kind, link.course_id, link.object_id, link.url if link.object_id is None else "")
            if key not in found and len(found) >= MAX_LINKS:
                return list(found.values()), True
            if key in found:
                if text and not found[key].text:
                    found[key] = CanvasLink(link.kind, link.url, text, link.course_id, link.object_id)
                continue
            found[key] = CanvasLink(link.kind, link.url, text, link.course_id, link.object_id)
    return list(found.values()), False


def linked_file_ids(html: str | None, canvas_origin: str) -> list[str]:
    """File IDs linked or embedded in ``html``, in document order."""
    return [link.object_id for link in extract_links(html, canvas_origin) if link.kind == "file" and link.object_id]
