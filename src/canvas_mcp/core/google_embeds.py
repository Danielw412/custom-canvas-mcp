"""Read Google Slides and Docs that Canvas pages embed after "Publish to the web".

Teachers often put a Google Slides deck or Google Doc in a Canvas page as an
``<iframe>`` whose ``src`` is a "Publish to the web" link such as
``https://docs.google.com/presentation/d/e/2PACX-.../pubembed``. The page tools
list that iframe, but its content lives on Google, not in Canvas.

A published link carries a publish ID (``2PACX-...``), not the file's Drive
ID, and Google does not reveal the Drive ID on the published page. So the
Slides/Drive APIs (and a Google Workspace MCP server) cannot open it, but the
published page itself is public and holds the full text:

- Slides: one ``SK_svgData = '<svg ...>'`` script per slide. Text boxes are
  ``<g id="a11y-..." aria-label="...">`` groups, links are ``<a xlink:href>``
  and pictures are ``<image aria-label="alt text">``.
- Docs: ordinary HTML in ``<div id="contents">``.

Safety: this is the one place the server fetches a non-Canvas URL. The fetch
URL is rebuilt from a validated publish ID on the fixed host
``docs.google.com``, so no caller-supplied host, path or query reaches the
network; no credentials or cookies are sent; redirects are not followed (an
unpublished file redirects to a Google sign-in page, which is reported); the
body is capped and the request time-limited. Parsing uses linear scans only.
Everything returned is authored by the file's owner and must be fenced as
untrusted content by the caller.

A link to a Google file that is *not* published (``/d/<fileId>/edit``) is not
fetched. The error names the file ID and the Google Workspace tool that can
read it with an account that has access.
"""

from __future__ import annotations

import asyncio
import html
import re
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpx

from .canvas_files import (
    FileAccessError,
    _content_decoder,
    cache_get_scoped,
    cache_put_scoped,
)
from .config import get_config
from .documents import Extraction, Segment

GOOGLE_DOCS_HOST = "docs.google.com"
#: Largest published page read. A 69-slide deck is about 7 MB of HTML.
MAX_BYTES = 30 * 1024 * 1024
#: Overall time limit for one fetch, in seconds (at least this, or 4x API_TIMEOUT).
MIN_FETCH_SECONDS = 30
USER_AGENT = "canvas-mcp (published Google embed reader)"

_KIND_PATHS = {"presentation": "slides", "document": "doc"}
_KIND_LABELS = {"slides": "Google Slides", "doc": "Google Doc"}
_PUBLISH_ID = r"2PACX-[A-Za-z0-9_-]{20,300}"
_PUBLISHED_PATH = re.compile(
    rf"^/(?P<kind>presentation|document|spreadsheets)/d/e/(?P<id>{_PUBLISH_ID})"
    r"/(?P<view>pub|pubembed|embed|pubhtml)/?$"
)
_FILE_PATH = re.compile(
    r"^/(?P<kind>presentation|document|spreadsheets)/d/(?P<id>[A-Za-z0-9_-]{20,100})(?:/[^?#]*)?$"
)
_WORKSPACE_TOOLS = {
    "presentation": ("get_presentation", "presentation_id"),
    "document": ("get_doc_content", "document_id"),
    "spreadsheets": ("read_sheet_values", "spreadsheet_id"),
}


class GoogleEmbedError(Exception):
    """A URL that cannot be read, or a fetch that failed; the message is for the caller."""


@dataclass(frozen=True)
class PublishedGoogleFile:
    kind: str  # "slides" or "doc"
    publish_id: str

    @property
    def label(self) -> str:
        return _KIND_LABELS[self.kind]

    @property
    def fetch_url(self) -> str:
        if self.kind == "slides":
            return f"https://{GOOGLE_DOCS_HOST}/presentation/d/e/{self.publish_id}/pubembed?start=false&loop=false"
        return f"https://{GOOGLE_DOCS_HOST}/document/d/e/{self.publish_id}/pub"

    @property
    def view_url(self) -> str:
        path = "presentation" if self.kind == "slides" else "document"
        return f"https://{GOOGLE_DOCS_HOST}/{path}/d/e/{self.publish_id}/pub"


def _google_path(url: str) -> str | None:
    """The path of a docs.google.com URL, or None for any other URL."""
    try:
        parts = urlsplit(html.unescape(str(url)).strip())
    except ValueError:
        return None
    if parts.scheme.lower() not in ("https", "http") or parts.username or parts.password:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").rstrip(".").lower()
    if host != GOOGLE_DOCS_HOST or port not in (None, 443, 80):
        return None
    return parts.path


def parse_published_url(url: str) -> PublishedGoogleFile:
    """Validate a published Google Slides/Doc URL. Raises GoogleEmbedError."""
    path = _google_path(url)
    if path is None:
        raise GoogleEmbedError(
            "Only docs.google.com links are read: a Google Slides deck or Google Doc "
            "that was published to the web (a link containing /d/e/2PACX-...)."
        )
    if match := _PUBLISHED_PATH.match(path):
        kind = _KIND_PATHS.get(match["kind"])
        if kind is None:
            raise GoogleEmbedError(
                "This is a published Google Sheet. Only published Google Slides and Google "
                "Docs are read; open the sheet in a browser instead."
            )
        return PublishedGoogleFile(kind=kind, publish_id=match["id"])
    if match := _FILE_PATH.match(path):
        tool, argument = _WORKSPACE_TOOLS[match["kind"]]
        raise GoogleEmbedError(
            f"This links to a Google file directly (file ID {match['id']}), not to a copy "
            "published to the web, so this server cannot read it without a Google account. "
            f"If a Google Workspace MCP server is connected with an account that can open "
            f"the file, read it there with {tool}({argument}=\"{match['id']}\")."
        )
    raise GoogleEmbedError(
        "This docs.google.com link is not a published Google Slides deck or Google Doc "
        "(expected .../presentation/d/e/2PACX-.../pub or .../document/d/e/2PACX-.../pub)."
    )


def google_embed_kind(url: str) -> str | None:
    """"published" for a readable published Slides/Doc URL, "file" for a direct
    Google file link, None otherwise. Never raises."""
    path = _google_path(url)
    if path is None:
        return None
    if (match := _PUBLISHED_PATH.match(path)) and match["kind"] in _KIND_PATHS:
        return "published"
    if _FILE_PATH.match(path):
        return "file"
    return None


def google_embed_note(media: list[dict[str, str]]) -> str:
    """A server note, for outside the untrusted fence, pointing at Google embeds.

    Returns '' when the page embeds no Google Slides or Docs.
    """
    published = 0
    files = 0
    for item in media:
        kind = google_embed_kind(item.get("src") or "")
        if kind == "published":
            published += 1
        elif kind == "file":
            files += 1
    if not published and not files:
        return ""
    lines = ["\n\nServer note:"]
    if published:
        lines.append(
            f"- {published} embedded Google Slides/Doc item(s) above are published to the web. "
            "Their slide or page text is not part of this page: read it with "
            "read_google_embed(url=<the iframe src>)."
        )
    if files:
        lines.append(
            f"- {files} embedded Google file link(s) above are not published to the web. "
            "read_google_embed explains which Google Workspace tool can open each one."
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

def _default_client() -> httpx.AsyncClient:
    # A fresh client per fetch: no cookie jar survives between calls, and no
    # Canvas credentials are ever attached.
    return httpx.AsyncClient(
        timeout=get_config().api_timeout,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        follow_redirects=False,
    )


#: Replaced in tests with a client on a controlled transport.
client_factory: Callable[[], httpx.AsyncClient] = _default_client


async def fetch_published(file: PublishedGoogleFile) -> bytes:
    """Fetch the published page. Raises GoogleEmbedError."""
    buffer = bytearray()

    async def run() -> None:
        async with client_factory() as client:
            request = client.build_request("GET", file.fetch_url)
            response = await client.send(request, stream=True, follow_redirects=False)
            try:
                status = response.status_code
                if 300 <= status < 400:
                    location = response.headers.get("location", "")
                    if "accounts.google.com" in location or "ServiceLogin" in location:
                        raise GoogleEmbedError(
                            f"Google asks for a sign-in to open this {file.label}: it is no "
                            "longer published to the web, or is limited to an organization."
                        )
                    raise GoogleEmbedError(
                        f"Google redirected the request for this {file.label}; redirects are not followed."
                    )
                if status in (404, 410):
                    raise GoogleEmbedError(
                        f"Google has no published {file.label} at this link (HTTP {status}): "
                        "it was unpublished or deleted."
                    )
                if status in (401, 403):
                    raise GoogleEmbedError(
                        f"Google refused access to this {file.label} (HTTP {status})."
                    )
                if not 200 <= status < 300:
                    raise GoogleEmbedError(f"Google returned HTTP {status} for this {file.label}.")
                content_type = response.headers.get("content-type", "").lower()
                if content_type and "html" not in content_type:
                    raise GoogleEmbedError(
                        f"Google returned {content_type.split(';')[0]} instead of a web page."
                    )
                decoder = _content_decoder(response.headers.get("content-encoding", ""))
                async for raw in response.aiter_raw(chunk_size=65536):
                    chunk = raw if decoder is None else decoder.feed(raw, MAX_BYTES - len(buffer))
                    if len(buffer) + len(chunk) > MAX_BYTES:
                        raise GoogleEmbedError(
                            f"The published {file.label} is larger than "
                            f"{MAX_BYTES // 1048576} MB; not read."
                        )
                    buffer.extend(chunk)
                if decoder is not None:
                    decoder.finish()
            finally:
                await response.aclose()

    try:
        await asyncio.wait_for(run(), timeout=max(MIN_FETCH_SECONDS, get_config().api_timeout * 4))
    except GoogleEmbedError:
        raise
    except TimeoutError as exc:
        raise GoogleEmbedError(f"Reading the published {file.label} timed out.") from exc
    except (FileAccessError, zlib.error) as exc:
        raise GoogleEmbedError(f"Google's reply for this {file.label} could not be decoded.") from exc
    except httpx.HTTPError as exc:
        raise GoogleEmbedError(
            f"Could not reach Google to read this {file.label} ({type(exc).__name__})."
        ) from exc
    return bytes(buffer)


# ---------------------------------------------------------------------------
# Parse (pure functions; linear scans only)
# ---------------------------------------------------------------------------

_SVG_ASSIGNMENT = "SK_svgData = '"
# Body of a single-quoted JS string, unrolled so the match is linear.
_JS_STRING_BODY = re.compile(r"[^'\\]*(?:\\.[^'\\]*)*", re.S)
_JS_ESCAPE = re.compile(r"\\(?:x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|(.))", re.S)
_JS_SIMPLE = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
_TAG_NAME = re.compile(r"(/?)([A-Za-z][A-Za-z0-9:]{0,30})(?=[\s/]|$)")
# Names are bounded so a long letter run cannot make every start position rescan it.
_ATTRIBUTE = re.compile(r"([A-Za-z_:][-A-Za-z0-9_:.]{0,60})=\"([^\"]*)\"")
_TITLE = re.compile(r"<title>([^<]{0,500})</title>", re.I)
_TITLE_SUFFIX = re.compile(r"\s+-\s+Google (?:Slides|Docs)$")


def _tags(text: str) -> Iterator[tuple[int, int, bool, str, str]]:
    """``(start, end, closing, name, attributes)`` for each complete tag, in order.

    One forward pass: each ``>`` closes the nearest ``<`` before it, and the
    ranges searched never overlap, so hostile input (thousands of unclosed
    ``<g``) costs linear time rather than a regex rescan from every ``<``.
    """
    position = 0
    while (close := text.find(">", position)) != -1:
        start = text.rfind("<", position, close)
        if start != -1 and (match := _TAG_NAME.match(text, start + 1, close)):
            yield start, close + 1, bool(match.group(1)), match.group(2).lower(), text[match.end():close]
        position = close + 1


def _unescape_js(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group(1):
            return chr(int(match.group(1), 16))
        if match.group(2):
            return chr(int(match.group(2), 16))
        char = match.group(3)
        return _JS_SIMPLE.get(char, char)

    decoded = _JS_ESCAPE.sub(replace, text)
    # 😀 pairs become one character; a lone surrogate becomes U+FFFD.
    return decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _attributes(raw: str) -> dict[str, str]:
    return {name.lower(): html.unescape(value) for name, value in _ATTRIBUTE.findall(raw)}


def unwrap_google_redirect(url: str) -> str:
    """``https://www.google.com/url?q=TARGET&...`` -> TARGET; other URLs unchanged."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if (parts.hostname or "").lower() in ("www.google.com", "google.com") and parts.path == "/url":
        target = parse_qs(parts.query).get("q")
        if target and target[0]:
            return target[0]
    return url


def _clean_block(text: str) -> str:
    lines: list[str] = []
    for line in text.replace("\r", "\n").split("\n"):
        line = " ".join(line.split())
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip()


def _page_title(page: str) -> str:
    match = _TITLE.search(page)
    if not match:
        return ""
    return _TITLE_SUFFIX.sub("", " ".join(html.unescape(match.group(1)).split()))


def _slide_svgs(page: str) -> list[str]:
    svgs: list[str] = []
    position = 0
    while (start := page.find(_SVG_ASSIGNMENT, position)) != -1:
        body_start = start + len(_SVG_ASSIGNMENT)
        match = _JS_STRING_BODY.match(page, body_start)
        end = match.end() if match else body_start
        if end >= len(page) or page[end] != "'":
            break  # unterminated string: the page was cut off
        svgs.append(_unescape_js(page[body_start:end]))
        position = end + 1
    return svgs


def _slide_text(svg: str) -> str:
    blocks: list[str] = []
    links: list[tuple[str, str]] = []
    images: list[str] = []
    for _start, _end, closing, tag, raw in _tags(svg):
        if closing or tag not in ("g", "a", "image"):
            continue
        attrs = _attributes(raw)
        label = attrs.get("aria-label", "")
        if tag == "g":
            if attrs.get("id", "").startswith("a11y-") and (block := _clean_block(label)):
                blocks.append(block)
        elif tag == "a":
            href = attrs.get("xlink:href") or attrs.get("href") or ""
            if href:
                link = (" ".join(label.split()), unwrap_google_redirect(href))
                if link not in links:
                    links.append(link)
        elif tag == "image" and (alt := " ".join(label.split())) and alt not in images:
            images.append(alt)
    parts = ["\n\n".join(blocks)] if blocks else []
    if links:
        parts.append("Links:\n" + "\n".join(
            f"- {text}: {target}" if text else f"- {target}" for text, target in links
        ))
    if images:
        parts.append("Images (alt text): " + "; ".join(images))
    return "\n\n".join(parts)


def parse_published_slides(page: str) -> tuple[str, list[Segment]]:
    """``(title, one Segment per slide)`` from a published deck's HTML."""
    segments = [
        Segment(number=index, heading=f"Slide {index}", text=_slide_text(svg), method="published slides")
        for index, svg in enumerate(_slide_svgs(page), start=1)
    ]
    return _page_title(page), segments


def parse_published_doc(page: str) -> tuple[str, list[Segment]]:
    """``(title, [one Segment])`` from a published Google Doc's HTML."""
    from .html import strip_html_tags

    start = page.find('id="contents"')
    end = page.find('id="footer"', start if start != -1 else 0)
    body = page[start if start != -1 else 0: end if end != -1 else len(page)]
    if start != -1:
        body = body[body.find(">") + 1:]
    text = strip_html_tags(body)
    links: list[tuple[str, str]] = []
    open_href: str | None = None
    text_start = 0
    for start, end, closing, tag, raw in _tags(body):
        if tag != "a":
            continue
        if not closing:
            open_href = _attributes(raw).get("href", "")
            text_start = end
        elif open_href is not None:
            href, open_href = open_href, None
            if not href or href.startswith("#"):
                continue
            label = " ".join(strip_html_tags(body[text_start:start]).split())
            link = (label, unwrap_google_redirect(href))
            if link not in links:
                links.append(link)
    if links:
        text += "\n\nLinks:\n" + "\n".join(
            f"- {label}: {target}" if label else f"- {target}" for label, target in links
        )
    return _page_title(page), [Segment(number=None, heading="Document", text=text, method="published doc")]


@dataclass
class PublishedContent:
    file: PublishedGoogleFile
    title: str
    extraction: Extraction


def parse_published(file: PublishedGoogleFile, data: bytes) -> PublishedContent:
    """Parse fetched bytes. Raises GoogleEmbedError when nothing is recognizable."""
    page = data.decode("utf-8", "replace")
    if file.kind == "slides":
        title, segments = parse_published_slides(page)
        if not segments:
            raise GoogleEmbedError(
                "Google returned the published deck, but no slides were found in it "
                "(Google may have changed its page format)."
            )
        extraction = Extraction(kind="google-slides", unit="slide", total_units=len(segments), segments=segments)
    else:
        title, segments = parse_published_doc(page)
        extraction = Extraction(kind="google-doc", unit=None, total_units=None, segments=segments)
    return PublishedContent(file=file, title=title, extraction=extraction)


async def read_published(file: PublishedGoogleFile) -> PublishedContent:
    """Fetch and parse, cached for CACHE_TTL per caller."""
    key = ("google-embed", file.kind, file.publish_id)
    cached = cache_get_scoped(key)
    if isinstance(cached, PublishedContent):
        return cached
    data = await fetch_published(file)
    content = await asyncio.to_thread(parse_published, file, data)
    size = sum(len(segment.text) for segment in content.extraction.segments) + 512
    cache_put_scoped(key, content, size)
    return content
