"""Tool ``read_google_embed``: text of a Google Slides deck or Doc embedded in Canvas.

Canvas pages often embed a Google Slides deck or Google Doc that the teacher
"published to the web". The page tools list the iframe; this tool reads what
is inside it. See ``core/google_embeds.py`` for how the fetch is restricted.
"""

from __future__ import annotations

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from ..core.documents import (
    DocumentError,
    combined_text,
    format_ranges,
    parse_page_ranges,
    range_parts,
    window,
)
from ..core.google_embeds import (
    GoogleEmbedError,
    PublishedContent,
    parse_published_url,
    read_published,
)
from ..core.tool_results import FULL_CONTENT_TOOL_META
from ..core.untrusted_content import fence_untrusted, fence_untrusted_inline
from ..core.validation import validate_params

DEFAULT_MAX_CHARS = 20_000
MAX_MAX_CHARS = 200_000
MAX_URL_LENGTH = 2_000


def _error(message: str) -> str:
    return f"Error: {message}"


def _format(content: PublishedContent, slides: str | None, max_chars: int, offset: int) -> str:
    extraction = content.extraction
    lines = [
        f"{content.file.label} (published to the web)"
        + (f": {fence_untrusted_inline(content.title, 'Google file title')}" if content.title else ""),
        f"Link: {content.file.view_url}",
    ]
    notes: list[str] = []
    if extraction.unit == "slide":
        total = extraction.total_units or 0
        selected, notes = parse_page_ranges(slides, total, "slide")
        chosen = set(selected)
        extraction = type(extraction)(
            kind=extraction.kind,
            unit=extraction.unit,
            total_units=total,
            segments=[segment for segment in extraction.segments if segment.number in chosen],
        )
        lines.append(f"Slides: {total} in deck; returned {format_ranges(selected)}")
    elif slides and slides.strip().lower() not in ("1", "all"):
        notes.append("A Google Doc has no slides; the slides argument was ignored.")
    text, starts = combined_text(extraction)
    cut = window(text, starts, offset, max_chars)
    lines.append(f"Characters: {cut.start}-{cut.end} of {cut.total}")
    if cut.end < cut.total:
        resume = [f"offset={cut.end}" + (f" (same slides='{slides}')" if slides else "")]
        if extraction.unit == "slide" and cut.next_unit is not None:
            remaining = [n for n in extraction.selected if n >= cut.next_unit]
            if remaining and remaining[0] != extraction.selected[0]:
                resume.insert(0, f"slides='{format_ranges(remaining)}' (the slides not yet fully shown)")
        lines.append("Truncated. Continue with " + " or ".join(resume) + ".")
    if cut.start >= cut.total and cut.total:
        lines.append("The offset is past the end of the text.")
    lines.extend(f"Note: {note}" for note in notes)
    if extraction.unit == "slide":
        lines.append(
            "Note: Slide text comes from the deck's text boxes and link labels. Text that is "
            "part of a picture, chart or video is not included; image alt text is listed."
        )
    body = cut.text if cut.text.strip() else "[no text was found in the selected part of the file]"
    lines.append(fence_untrusted(body, f"published {content.file.label} text"))
    return "\n".join(lines)


def register_google_embed_tools(mcp: FastMCP) -> None:
    """Register read_google_embed (all roles)."""

    @mcp.tool(
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
        meta=FULL_CONTENT_TOOL_META,
    )
    @validate_params
    async def read_google_embed(
        url: str,
        slides: str | None = None,
        max_chars: int = DEFAULT_MAX_CHARS,
        offset: int = 0,
    ) -> str:
        """Read the text of a Google Slides deck or Google Doc embedded in a Canvas page.

        Teachers often embed a Google Slides deck (daily agendas, notes) or a
        Google Doc in a Canvas page as an iframe. get_page_content and
        get_front_page show the iframe's URL but not what is inside it; pass
        that URL here.

        Works for files "published to the web" (URLs containing /d/e/2PACX-).
        Slides come back as "--- Slide N ---" sections with the slide text,
        its links (Google's redirect wrappers removed) and image alt text.
        For a link to an unpublished Google file (/d/<fileId>/edit), the
        error names the file ID and the Google Workspace tool that can read
        it with an account that has access.

        Only docs.google.com is contacted, with no credentials.

        Args:
            url: The iframe src or link, e.g.
                https://docs.google.com/presentation/d/e/2PACX-.../pubembed?start=false
            slides: Slides to read, 1-based: "1", "1-5", "2,4,7-9", "10-".
                Default: all. Decks used as daily agendas usually put the
                newest day first.
            max_chars: Characters to return (default 20000, max 200000).
            offset: Character offset to continue a truncated read (default 0).
        """
        if len(url) > MAX_URL_LENGTH:
            return _error("The URL is too long.")
        if max_chars <= 0:
            return _error(f"max_chars must be positive (got {max_chars}).")
        if offset < 0:
            return _error(f"offset must be 0 or more (got {offset}).")
        max_chars = min(max_chars, MAX_MAX_CHARS)
        try:
            if slides and slides.strip().lower() != "all":
                range_parts(slides, "slide")  # a malformed selection fails before any fetch
            file = parse_published_url(url)
            content = await read_published(file)
            return _format(content, slides, max_chars, offset)
        except (GoogleEmbedError, DocumentError) as exc:
            return _error(str(exc))
