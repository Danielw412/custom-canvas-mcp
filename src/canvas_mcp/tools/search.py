"""search_all_courses: one query across every course the caller can see.

There is no persistent index. Each call reads the selected content types from
Canvas with the caller's token, scores it in memory, and returns the best
matches with excerpts, links and IDs. Listings and extracted attachment text
are cached in memory per credential for a few minutes (``CACHE_TTL`` and
``DOCUMENT_CACHE_TTL``), so a follow-up search is fast and cheap.

Canvas load is bounded: courses are read ``SEARCH_MAX_CONCURRENCY`` at a time
(each request still passes the client's ``MAX_CONCURRENT_REQUESTS`` limiter),
throttled reads (HTTP 429, or 403 "Rate Limit Exceeded") are retried with
jittered backoff, at most ``SEARCH_MAX_FILES`` attachments are downloaded per
call, and the whole search stops at ``SEARCH_TIMEOUT_SEC``. Anything skipped is
listed under "Coverage", so a partial answer is never presented as complete.

Attachment contents are searched with the text layer only (no OCR), so scanned
documents are reported as not searchable rather than silently missed.
"""

from __future__ import annotations

import asyncio
import math
import random
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from ..core.cache import resolve_numeric_course_id
from ..core.canvas_files import (
    CanvasFile,
    FileAccessError,
    cache_get_scoped,
    cache_put_scoped,
    canvas_web_base,
    document_size_limit,
    explain_canvas_error,
    file_from_record,
    file_html_url,
    get_file,
)
from ..core.canvas_links import extract_links
from ..core.client import fetch_all_paginated_results, make_canvas_request
from ..core.config import get_config
from ..core.dates import format_date, output_timezone, parse_date
from ..core.documents import KIND_LABELS
from ..core.html import strip_html_tags
from ..core.tool_results import FULL_CONTENT_TOOL_META
from ..core.untrusted_content import fence_untrusted_inline
from ..core.validation import coerce_canvas_id, path_segment_error, validate_params
from .documents import DocumentToolError, extract_file, load_file

ALL_TYPES = ("assignments", "pages", "modules", "announcements", "syllabus", "files", "discussions")
DEFAULT_TYPES = ("assignments", "pages", "modules", "announcements", "syllabus", "files")
TYPE_ALIASES = {
    "assignment": "assignments", "instructions": "assignments", "page": "pages", "wiki": "pages",
    "module": "modules", "announcement": "announcements", "syllabi": "syllabus",
    "file": "files", "attachments": "files", "attachment": "files", "discussion": "discussions",
}
MAX_QUERY_LENGTH = 300
MAX_TERMS = 12
MAX_RESULTS = 50
EXCERPT_RADIUS = 160
#: Attachments larger than this are not downloaded for content search.
SEARCH_MAX_FILE_BYTES = 20 * 1024 * 1024
#: Pages read one by one per course when the Pages list is disabled for
#: students and pages are reachable only through modules.
MAX_MODULE_PAGES = 60
SEARCHABLE_EXTENSIONS = frozenset({
    "pdf", "docx", "pptx", "xlsx", "txt", "csv", "md", "html", "htm", "json", "rtf",
})
TYPE_WEIGHT = {
    "assignment": 1.15, "page": 1.0, "syllabus": 1.0, "announcement": 0.95,
    "discussion": 0.9, "module": 0.85, "module item": 0.85, "file": 0.9, "file content": 1.0,
}
_WORD = re.compile(r"[\w][\w'’-]*", re.UNICODE)


@dataclass
class Item:
    """One searchable piece of Canvas content."""

    type: str
    course_id: str
    title: str
    body: str
    url: str
    ids: dict[str, str]
    date: str | None = None
    date_label: str = ""
    location: str = ""
    key: str = ""


@dataclass
class Hit:
    item: Item
    score: float
    excerpt: str


@dataclass
class Coverage:
    """What was and was not searched, grouped by reason for a compact report."""

    #: Per course, the categories whose reads completed (successfully, or
    #: failed with the failure recorded in ``problems``). Anything missing
    #: when the time limit hits was cut short.
    done: dict[str, set[str]] = field(default_factory=dict)
    problems: dict[str, list[str]] = field(default_factory=dict)
    files_searched: int = 0
    files_skipped: dict[str, int] = field(default_factory=dict)
    files_partial: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.files_skipped[reason] = self.files_skipped.get(reason, 0) + 1

    def partial(self, reason: str) -> None:
        self.files_partial[reason] = self.files_partial.get(reason, 0) + 1

    def problem(self, reason: str, course: str) -> None:
        courses = self.problems.setdefault(reason, [])
        if course not in courses:
            courses.append(course)


def _short_reason(error: str) -> str:
    """A few words for the coverage report (never the response body)."""
    lowered = error.lower()
    status = error[12:15] if error.startswith("HTTP error: ") else ""
    if "disabled for this course" in lowered:
        return "tab disabled for students"
    if "rate limit" in lowered or status == "429":
        return "rate limited by Canvas"
    if status in ("401", "403"):
        return f"not visible to you (HTTP {status})"
    if status == "404":
        return "not found (HTTP 404)"
    if status:
        return f"Canvas returned HTTP {status}"
    return "request failed"


async def _gather_all(tasks: list[asyncio.Future[Any]]) -> list[Any]:
    """``gather`` where no task outlives the call: on any exit (an error, the
    time limit) unfinished tasks are cancelled and every result is retrieved."""
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _unfinished(requested: set[str], done: set[str]) -> str:
    """Name what a course cut short by the time limit did not finish reading."""
    parts = sorted((requested - {"files"}) - done)
    if "files" in requested:
        # Content read only to find linked files (the requested types are
        # already named above), and the course file list itself.
        sources = sorted((LINK_SOURCES - requested) - done)
        if sources:
            parts.append("files linked from " + ", ".join(sources))
        if "files" not in done:
            parts.append("course file list")
    return ", ".join(parts) or "some content"


class _Deadline:
    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds

    def left(self) -> float:
        return self.end - time.monotonic()


# ---------------------------------------------------------------------------
# Canvas reads with throttle handling and caching
# ---------------------------------------------------------------------------

def _is_permanent(error: str) -> bool:
    """A 401/403/404 that is not throttling: worth remembering for the cache TTL."""
    return error[12:15] in ("401", "403", "404") and not _is_throttled(error)


def _is_throttled(error: str) -> bool:
    lowered = error.lower()
    return "429" in error[:20] or ("403" in error[:20] and "rate limit" in lowered)


async def _read_list(endpoint: str, params: dict[str, Any], deadline: _Deadline,
                     *, cache: bool = True) -> list[Any] | str:
    """Paginated GET with retries on Canvas throttling. Returns a list or an error."""
    key = ("list", endpoint, tuple(sorted((k, str(v)) for k, v in params.items())))
    cached = cache_get_scoped(key) if cache else None
    if isinstance(cached, list):
        return cached
    if isinstance(cached, tuple) and cached[:1] == ("error",):
        return str(cached[1])
    for attempt in range(4):
        result = await fetch_all_paginated_results(endpoint, params)
        if isinstance(result, dict) and "error" in result:
            error = str(result["error"])
            wait = min(8.0, 1.5 * (2 ** attempt)) * (0.75 + random.random() / 2)
            if _is_throttled(error) and attempt < 3 and deadline.left() > wait + 2:
                await asyncio.sleep(wait)
                continue
            if _is_permanent(error) and cache:
                # A disabled tab or a 403 file list answers the same way on the
                # next search; remember it as briefly as the listings themselves.
                cache_put_scoped(key, ("error", error), len(error) + 64)
            return error
        if not isinstance(result, list):
            return "unexpected response from Canvas"
        if cache:
            cache_put_scoped(key, result, sum(len(str(record)) for record in result) + 64)
        return result
    return "Canvas kept rate-limiting the request"


async def _read_page(course_id: str, slug: str, deadline: _Deadline) -> dict[str, Any] | str:
    """One course page, with the same throttle retries and caching."""
    key = ("page", course_id, slug)
    cached = cache_get_scoped(key)
    if isinstance(cached, dict):
        return cached
    for attempt in range(4):
        result = await make_canvas_request("get", f"/courses/{course_id}/pages/{slug}")
        if isinstance(result, dict) and "error" in result:
            error = str(result["error"])
            wait = min(8.0, 1.5 * (2 ** attempt)) * (0.75 + random.random() / 2)
            if _is_throttled(error) and attempt < 3 and deadline.left() > wait + 2:
                await asyncio.sleep(wait)
                continue
            return error
        if not isinstance(result, dict):
            return "unexpected response from Canvas"
        cache_put_scoped(key, result, len(str(result)) + 64)
        return result
    return "Canvas kept rate-limiting the request"


def _web_url(path: str) -> str:
    return f"{canvas_web_base()}{path}"


def _text(html: str | None) -> str:
    return strip_html_tags(html or "")


CATEGORY_OF = {
    "assignment": "assignments", "page": "pages", "module": "modules", "module item": "modules",
    "announcement": "announcements", "discussion": "discussions", "syllabus": "syllabus",
}
#: Content read only to discover linked files when "files" is requested alone.
LINK_SOURCES = frozenset({"assignments", "pages", "modules", "announcements", "syllabus"})


async def _course_items(course: dict[str, Any], types: set[str], deadline: _Deadline,
                        coverage: Coverage, file_refs: dict[str, dict[str, str]],
                        file_meta: dict[tuple[str, str], CanvasFile], sink: list[Item]) -> None:
    """Read and normalize one course's content.

    ``file_refs`` collects files linked from content or listed in the course
    (with the key of the item that links them and the link text as a name);
    ``file_meta`` collects listing metadata. Both belong to one search call.
    """
    course_id = str(course["id"])
    code = str(course.get("course_code") or course.get("name") or course_id)
    origin = canvas_web_base()
    done = coverage.done.setdefault(course_id, set())
    # Files live behind links: when files are searched, every content type that
    # can link to one is read, even if its own items are not requested.
    read = set(types) | (LINK_SOURCES if "files" in types else set())

    def emit(item: Item) -> None:
        # Appended as each category finishes, so a time limit keeps them.
        if CATEGORY_OF.get(item.type) in types:
            sink.append(item)
    module_pages: dict[str, str] = {}
    pages_list_failed: list[str] = []
    page_found = asyncio.Event()  # set whenever modules() finds another page link

    def note(kind: str, error: str) -> None:
        coverage.problem(f"{kind} not searched: {_short_reason(error)}", code)

    def remember_files(html: str | None, source: str, item_key: str) -> None:
        for link in extract_links(html, origin):
            if link.kind == "file" and link.object_id:
                file_refs.setdefault(link.object_id, {
                    "course_id": link.course_id or course_id, "source": source,
                    "item_key": item_key, "name": link.text,
                })

    def page_item(record: dict[str, Any], via: str = "") -> Item:
        body = record.get("body")
        slug = str(record["url"])
        key = f"page:{course_id}:{slug}"
        remember_files(body, f"page {record.get('title', '')}", key)
        return Item(
            type="page", course_id=course_id, title=str(record.get("title") or slug),
            body=_text(body), url=str(record.get("html_url") or _web_url(f"/courses/{course_id}/pages/{slug}")),
            ids={"page_url": slug, **({"page_id": str(record["page_id"])} if record.get("page_id") else {})},
            date=record.get("updated_at"), date_label="Updated", location=via, key=key,
        )

    async def assignments() -> None:
        records = await _read_list(f"/courses/{course_id}/assignments", {"per_page": 100}, deadline)
        done.add("assignments")
        if isinstance(records, str):
            return note("Assignments", records)
        for record in records:
            if not isinstance(record, dict) or record.get("id") is None:
                continue
            key = f"assignment:{course_id}:{record['id']}"
            description = record.get("description")
            remember_files(description, f"assignment {record.get('name', '')}", key)
            emit(Item(
                type="assignment", course_id=course_id, title=str(record.get("name") or "Untitled assignment"),
                body=_text(description), url=str(record.get("html_url") or _web_url(f"/courses/{course_id}/assignments/{record['id']}")),
                ids={"assignment_id": str(record["id"])}, date=record.get("due_at"), date_label="Due", key=key,
            ))

    async def pages() -> None:
        records = await _read_list(f"/courses/{course_id}/pages", {"per_page": 100, "include[]": ["body"]}, deadline)
        if isinstance(records, str):
            pages_list_failed.append(records)
            return
        for record in records:
            if isinstance(record, dict) and record.get("url"):
                emit(page_item(record))

    def module_entries(module_id: str, module_name: str, module_items: list[Any]) -> None:
        for entry in module_items:
            if not isinstance(entry, dict) or entry.get("id") is None:
                continue
            entry_type = str(entry.get("type") or "")
            key = f"module_item:{course_id}:{entry['id']}"
            title = str(entry.get("title") or "Untitled item")
            if entry_type == "File" and entry.get("content_id") is not None:
                file_refs.setdefault(str(entry["content_id"]), {
                    "course_id": course_id, "source": f"module {module_name}", "item_key": key, "name": title,
                })
            if entry_type == "Page" and entry.get("page_url"):
                module_pages.setdefault(str(entry["page_url"]), module_name)
                page_found.set()
            ids = {"module_id": module_id, "module_item_id": str(entry["id"])}
            if entry.get("content_id") is not None:
                ids["content_id"] = str(entry["content_id"])
            if entry.get("page_url"):
                ids["page_url"] = str(entry["page_url"])
            emit(Item(
                type="module item", course_id=course_id, title=title,
                body=f"{entry_type} in module {module_name}".strip(),
                url=str(entry.get("html_url") or entry.get("external_url") or _web_url(f"/courses/{course_id}/modules/items/{entry['id']}")),
                ids=ids, location=f"{entry_type} in {module_name}", key=key,
            ))

    async def modules() -> None:
        records = await _read_list(f"/courses/{course_id}/modules", {"per_page": 100, "include[]": ["items"]}, deadline)
        if isinstance(records, str):
            done.add("modules")
            return note("Modules", records)
        separate: list[tuple[str, str]] = []
        for module in records:
            if not isinstance(module, dict) or module.get("id") is None:
                continue
            module_id = str(module["id"])
            module_name = str(module.get("name") or f"Module {module_id}")
            emit(Item(
                type="module", course_id=course_id, title=module_name, body="",
                url=_web_url(f"/courses/{course_id}/modules/{module_id}"), ids={"module_id": module_id},
                date=module.get("unlock_at"), date_label="Unlocks", key=f"module:{course_id}:{module_id}",
            ))
            module_items = module.get("items")
            if module_items is None:
                separate.append((module_id, module_name))  # Canvas leaves items out of large modules
            elif isinstance(module_items, list):
                module_entries(module_id, module_name, module_items)
        # Every inline item (and page link) is recorded before any separate
        # read starts; those run a few at a time, so one slow module holds
        # back nothing already known.
        limit = asyncio.Semaphore(3)

        async def separate_items(module_id: str, module_name: str) -> None:
            async with limit:
                fetched = await _read_list(f"/courses/{course_id}/modules/{module_id}/items", {"per_page": 100}, deadline)
            if isinstance(fetched, str):
                note("Items of some modules", fetched)
            else:
                module_entries(module_id, module_name, fetched)

        await _gather_all([asyncio.ensure_future(separate_items(*module)) for module in separate])
        done.add("modules")

    async def topics(announcements: bool) -> None:
        kind = "announcements" if announcements else "discussions"
        params: dict[str, Any] = {"per_page": 100}
        if announcements:
            params["only_announcements"] = "true"
        records = await _read_list(f"/courses/{course_id}/discussion_topics", params, deadline)
        done.add(kind)
        if isinstance(records, str):
            return note(kind.capitalize(), records)
        for record in records:
            if not isinstance(record, dict) or record.get("id") is None:
                continue
            if not announcements and record.get("is_announcement"):
                continue
            key = f"topic:{course_id}:{record['id']}"
            message = record.get("message")
            remember_files(message, f"{kind[:-1]} {record.get('title', '')}", key)
            for attachment in record.get("attachments") or []:
                if isinstance(attachment, dict) and attachment.get("id") is not None:
                    file_refs.setdefault(str(attachment["id"]), {
                        "course_id": course_id, "source": f"{kind[:-1]} attachment", "item_key": key,
                        "name": str(attachment.get("display_name") or ""),
                    })
            emit(Item(
                type="announcement" if announcements else "discussion", course_id=course_id,
                title=str(record.get("title") or "Untitled"), body=_text(message),
                url=str(record.get("html_url") or _web_url(f"/courses/{course_id}/discussion_topics/{record['id']}")),
                ids={("announcement_id" if announcements else "topic_id"): str(record["id"])},
                date=record.get("posted_at") or record.get("delayed_post_at") or record.get("created_at"),
                date_label="Posted", key=key,
            ))

    async def files_list() -> None:
        records = await _read_list(f"/courses/{course_id}/files", {"per_page": 100}, deadline)
        done.add("files")
        if isinstance(records, str):
            coverage.problem(
                f"Course file list {_short_reason(records)}; files linked from course content were searched instead",
                code,
            )
            return
        for record in records:
            if isinstance(record, dict) and record.get("id") is not None:
                file = file_from_record(record, course_id)
                if file is not None:
                    file_meta[(course_id, file.file_id)] = file
                    file_refs.setdefault(file.file_id, {
                        "course_id": course_id, "source": "course files", "item_key": "", "name": file.display_name,
                    })

    # The syllabus came with the course list: no request, so it goes first.
    if "syllabus" in read:
        body = course.get("syllabus_body")
        if body:
            remember_files(body, "syllabus", f"syllabus:{course_id}")
            emit(Item(
                type="syllabus", course_id=course_id, title="Syllabus", body=_text(body),
                url=_web_url(f"/courses/{course_id}/assignments/syllabus"), ids={}, key=f"syllabus:{course_id}",
            ))
        done.add("syllabus")

    async def pages_with_fallback(modules_job: asyncio.Future[None] | None) -> None:
        await pages()
        if not pages_list_failed:
            done.add("pages")
            return
        # Where the Pages tab is disabled for students, module items are the
        # only route to a course's pages. Each page is requested as soon as a
        # module links it, so neither another category nor a slow module can
        # hold back the pages already found.
        reason = _short_reason(pages_list_failed[0])
        started: set[str] = set()
        reads: list[asyncio.Future[bool]] = []

        async def fallback_page(slug: str) -> bool:
            result = await _read_page(course_id, slug, deadline)
            if isinstance(result, dict) and result.get("url"):
                try:
                    item = page_item(result, via=f"linked from module {module_pages[slug]}")
                except (TypeError, ValueError, AttributeError, KeyError):
                    result = "unexpected response from Canvas"  # a malformed page record
                else:
                    emit(item)
                    return True
            # Recorded on arrival, so a stalled sibling cannot hide it.
            error = result if isinstance(result, str) else "unexpected response from Canvas"
            coverage.problem(f"Some pages linked from modules could not be read ({_short_reason(error)})", code)
            return False

        def start_new_reads() -> None:
            for slug in list(module_pages):
                if slug in started or len(started) >= MAX_MODULE_PAGES or path_segment_error("page", slug):
                    continue
                started.add(slug)
                reads.append(asyncio.ensure_future(fallback_page(slug)))

        try:
            while modules_job is not None and not modules_job.done():
                start_new_reads()
                waiter: asyncio.Future[Any] = asyncio.ensure_future(page_found.wait())
                watched: set[asyncio.Future[Any]] = {modules_job, waiter}
                try:
                    await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    waiter.cancel()
                page_found.clear()
            start_new_reads()
            pages_read = sum(await _gather_all(reads))
        finally:
            for read in reads:
                if not read.done():
                    read.cancel()
            if reads:
                await asyncio.gather(*reads, return_exceptions=True)
        done.add("pages")
        if not started:
            if "pages" in types:
                note("Pages", pages_list_failed[0])
            else:  # pages were read only to find the files they link to
                coverage.problem(f"Pages list {reason}; files linked only from course pages may be missing", code)
            return
        if pages_read == 0:
            consequence = "pages not searched" if "pages" in types else "files linked only from pages may be missing"
            coverage.problem(
                f"Pages list {reason}, and none of the {len(started)} pages linked from modules could be read; "
                f"{consequence}",
                code,
            )
        elif "pages" in types:
            coverage.problem(f"Pages list {reason}; searched the pages linked from modules instead", code)
        else:
            coverage.problem(
                f"Pages list {reason}; files linked from pages were found only through pages linked from modules",
                code,
            )
        if len(module_pages) > MAX_MODULE_PAGES:
            coverage.problem(f"Only the first {MAX_MODULE_PAGES} module pages were read", code)

    jobs: list[asyncio.Future[None]] = []
    modules_job: asyncio.Future[None] | None = None
    if "modules" in read or "pages" in read:
        modules_job = asyncio.ensure_future(modules())
        jobs.append(modules_job)
    if "pages" in read:
        jobs.append(asyncio.ensure_future(pages_with_fallback(modules_job)))
    if "assignments" in read:
        jobs.append(asyncio.ensure_future(assignments()))
    if "announcements" in read:
        jobs.append(asyncio.ensure_future(topics(True)))
    if "discussions" in read:
        jobs.append(asyncio.ensure_future(topics(False)))
    if "files" in read:
        jobs.append(asyncio.ensure_future(files_list()))
    # On a failure or the time limit, no category read outlives the course.
    await _gather_all(jobs)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def query_terms(query: str) -> list[str]:
    terms: list[str] = []
    for word in _WORD.findall(query.lower()):
        word = word.strip("'’-")
        if len(word) < 2 and not word.isdigit():
            continue
        if word not in terms:
            terms.append(word)
    return terms[:MAX_TERMS]


def _term_pattern(term: str) -> re.Pattern[str]:
    # Word-start match: "lab" finds "labs" and "laboratory", not "collaborate".
    return re.compile(r"(?<![\w])" + re.escape(term), re.IGNORECASE)


def score_text(title: str, body: str, terms: list[str], phrase: str) -> tuple[float, int]:
    """Score a title/body pair. Returns (score, matched term count)."""
    score = 0.0
    matched = 0
    title_l = title.lower()
    body_l = body.lower()
    for term in terms:
        pattern = _term_pattern(term)
        in_title = len(pattern.findall(title_l))
        in_body = len(pattern.findall(body_l[:400_000]))
        if in_title or in_body:
            matched += 1
        score += 3.0 * min(in_title, 3) + math.log1p(min(in_body, 50))
    if not matched:
        return 0.0, 0
    coverage = matched / len(terms)
    score *= 0.4 + coverage
    if matched == len(terms) and len(terms) > 1:
        score += 2.0
    if phrase and len(terms) > 1:
        if phrase in title_l:
            score += 6.0
        elif phrase in body_l:
            score += 3.0
    return score, matched


def make_excerpt(text: str, terms: list[str], phrase: str) -> str:
    if not text:
        return ""
    lowered = text.lower()
    position = lowered.find(phrase) if phrase and len(terms) > 1 else -1
    if position < 0:
        for term in terms:
            match = _term_pattern(term).search(lowered)
            if match and (position < 0 or match.start() < position):
                position = match.start()
    if position < 0:
        position = 0
    start = max(0, position - EXCERPT_RADIUS)
    end = min(len(text), position + EXCERPT_RADIUS)
    if start > 0:
        space = text.rfind(" ", 0, start + 20)
        start = space + 1 if space > start - 20 else start
    if end < len(text):
        space = text.find(" ", end - 20)
        end = space if 0 < space < end + 20 else end
    snippet = re.sub(r"\s+", " ", text[start:end]).strip()
    return ("… " if start > 0 else "") + snippet + (" …" if end < len(text) else "")


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_bound(value: str | None, end_of_day: bool) -> datetime | None:
    """A filter bound. A bare date means that whole day in the output time zone
    (TIMEZONE), the zone the results' dates are shown in."""
    if not value:
        return None
    text = value.strip()
    zone = output_timezone()
    if _DATE_ONLY.match(text):
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"Could not read the date {value!r}; use YYYY-MM-DD or ISO 8601.") from exc
        moment = datetime.combine(day, dtime.min, tzinfo=zone)
        return moment + timedelta(days=1) - timedelta(microseconds=1) if end_of_day else moment
    parsed = parse_date(text)
    if parsed is None:
        raise ValueError(f"Could not read the date {value!r}; use YYYY-MM-DD or ISO 8601.")
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=zone)


def _timestamp(value: str | None) -> float:
    parsed = parse_date(value) if value else None
    return parsed.timestamp() if parsed is not None else 0.0


def _in_range(item: Item, start: datetime | None, end: datetime | None) -> bool:
    if start is None and end is None:
        return True
    if not item.date:
        return False
    when = parse_date(item.date)
    if when is None:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (start is None or when >= start) and (end is None or when <= end)


# ---------------------------------------------------------------------------
# Attachment contents
# ---------------------------------------------------------------------------

async def _search_files(
    refs: dict[str, dict[str, str]],
    terms: list[str],
    phrase: str,
    deadline: _Deadline,
    coverage: Coverage,
    budget: int,
    name_hits: set[str],
    file_meta: dict[tuple[str, str], CanvasFile],
    matched_keys: set[str],
) -> list[Hit]:
    """Download (or reuse cached) attachments and score their text.

    Opened first: files whose name matches, then files linked from items that
    matched the query, then the rest, newest (highest ID) first.
    """
    hits: list[Hit] = []
    if budget <= 0 or not refs:
        if refs:
            coverage.skip("attachment search disabled on this server (SEARCH_MAX_FILES=0)")
        return hits

    def priority(entry: tuple[str, dict[str, str]]) -> tuple[int, int]:
        file_id, ref = entry
        rank = 0 if file_id in name_hits else 1 if ref.get("item_key") in matched_keys else 2
        return (rank, -int(file_id))

    max_file = min(SEARCH_MAX_FILE_BYTES, document_size_limit())
    ordered = sorted(refs.items(), key=priority)
    selected = ordered[:budget]
    if len(ordered) > budget:
        coverage.files_skipped[f"not opened (limit of {budget} attachments per search)"] = len(ordered) - budget
    semaphore = asyncio.Semaphore(3)

    async def one(file_id: str, ref: dict[str, str]) -> None:
        async with semaphore:
            if deadline.left() < 3:
                coverage.skip("not opened (search time limit)")
                return
            await open_and_score(file_id, ref)

    async def open_and_score(file_id: str, ref: dict[str, str]) -> None:
        course_id = ref["course_id"]
        file = file_meta.get((course_id, file_id))
        try:
            if file is None:
                file = await get_file(file_id, course_id)
            name_score, name_matched = score_text(file.display_name, "", terms, phrase)
            if name_matched and file_id not in name_hits:
                name_hits.add(file_id)
                hits.append(Hit(item=Item(
                    type="file", course_id=course_id, title=file.display_name, body="", url=file.html_url,
                    ids={"file_id": file.file_id}, date=file.updated_at or None, date_label="Updated",
                    location=f"found via {ref.get('source', 'course files')}",
                ), score=name_score * TYPE_WEIGHT["file"], excerpt=""))
            if file.extension and file.extension not in SEARCHABLE_EXTENSIONS and not file.content_type.startswith("text/"):
                coverage.skip("not a searchable document type")
                return
            if file.size > max_file:
                coverage.skip(f"larger than {max_file / 1048576:.0f} MB")
                return
            if file.locked_for_user or not file.download_url:
                coverage.skip("locked or not downloadable for you")
                return
            file, data, kind = await load_file(file.file_id, course_id, max_bytes=max_file)
            if kind == "image":
                coverage.skip("image (needs OCR; use extract_file_text)")
                return
            extraction = await extract_file(file, data, kind, pages=None, ocr="off")
        except (FileAccessError, DocumentToolError) as exc:
            message = str(exc)
            if "not supported" in message.lower() or "unsupported" in message.lower():
                coverage.skip("unsupported file format")
            elif "access denied" in message.lower() or "locked" in message.lower():
                coverage.skip("locked or not visible to you")
            else:
                coverage.skip("could not be read")
            return
        # Slide titles and sheet names are searchable even without body text.
        headed = extraction.unit in ("slide", "sheet")
        if not headed and not any(segment.text.strip() for segment in extraction.segments):
            coverage.skip("no text layer (scanned; use extract_file_text with OCR)")
            return
        coverage.files_searched += 1
        if extraction.incomplete:
            coverage.partial("pages without a text layer or past the extraction limit were not searched")
        best: tuple[float, Any] | None = None
        for segment in extraction.segments:
            # Slide titles and sheet names live in the heading.
            heading = segment.heading if extraction.unit in ("slide", "sheet") else ""
            score, matched = score_text(heading, segment.text, terms, phrase)
            if matched and (best is None or score > best[0]):
                best = (score, segment)
        if best is None:
            return
        score, segment = best
        where = segment.heading if extraction.unit else ""
        item = Item(
            type="file content", course_id=course_id, title=file.display_name, body=segment.text,
            url=file.html_url, ids={"file_id": file.file_id, **({extraction.unit: str(segment.number)} if extraction.unit and segment.number else {})},
            date=file.updated_at or None, date_label="Updated",
            location=f"{KIND_LABELS.get(kind, kind)}{', ' + where if where else ''}; found via {ref.get('source', 'course files')}",
        )
        hits.append(Hit(item=item, score=score * TYPE_WEIGHT["file content"], excerpt=make_excerpt(segment.text, terms, phrase)))

    tasks = [asyncio.ensure_future(one(file_id, ref)) for file_id, ref in selected]
    try:
        _done, pending = await asyncio.wait(tasks, timeout=max(1.0, deadline.left())) if tasks else (set(), set())
    finally:
        unfinished = [task for task in tasks if not task.done()]
        for task in unfinished:
            task.cancel()
        if unfinished:
            await asyncio.gather(*unfinished, return_exceptions=True)
    if pending:
        coverage.files_skipped["not finished (search time limit)"] = len(pending)
    return hits


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _format_hit(index: int, hit: Hit, course_labels: dict[str, str]) -> str:
    item = hit.item
    course = course_labels.get(item.course_id, f"course {item.course_id}")
    header = f"{index}. [{item.type}] {fence_untrusted_inline(item.title, item.type + ' title')}"
    lines = [header, f"   Course: {course} (course_id={item.course_id})"]
    meta = ", ".join(f"{key}={value}" for key, value in item.ids.items())
    if item.date:
        meta = f"{item.date_label}: {format_date(item.date)}" + (f" | {meta}" if meta else "")
    if meta:
        lines.append(f"   {meta}")
    if item.location:
        lines.append(f"   Where: {fence_untrusted_inline(item.location, 'location')}")
    lines.append(f"   URL: {item.url}")
    if hit.excerpt:
        lines.append(f"   Excerpt: {fence_untrusted_inline(hit.excerpt, 'excerpt')}")
    return "\n".join(lines)


def _render(query: str, hits: list[Hit], total_matches: int, courses: list[dict[str, Any]],
            course_labels: dict[str, str], types: list[str], coverage: Coverage,
            include_concluded: bool, date_note: str) -> str:
    lines = [
        f"Search: {fence_untrusted_inline(query, 'search query')}",
        f"Showing {len(hits)} of {total_matches} match(es) across {len(courses)} course(s); "
        f"content types: {', '.join(types)}.{date_note}",
        "",
    ]
    if hits:
        lines.extend(_format_hit(i, hit, course_labels) + "\n" for i, hit in enumerate(hits, start=1))
    else:
        lines.append("No matches.\n")
    lines.append("Coverage:")
    searched_courses = ", ".join(course_labels[str(c["id"])] for c in courses)
    lines.append(f"- Courses searched: {searched_courses or 'none'}"
                 + ("" if include_concluded else " (active enrollments; pass include_concluded=true to add past courses)"))
    if "files" in types:
        lines.append(f"- Attachments searched by content (text layer, no OCR): {coverage.files_searched}")
        for reason, count in sorted(coverage.files_partial.items()):
            lines.append(f"- Attachments searched in part, {reason}: {count} (use extract_file_text)")
        for reason, count in sorted(coverage.files_skipped.items()):
            lines.append(f"- Attachments skipped, {reason}: {count}")
    for reason, problem_courses in coverage.problems.items():
        lines.append(f"- {reason}: {', '.join(problem_courses)}")
    lines.append("Use get_assignment_context, get_page_content or extract_file_text with the IDs above to read an item in full.")
    return "\n".join(lines)


def register_search_tools(mcp: FastMCP) -> None:
    """Register search_all_courses (all roles)."""

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True), meta=FULL_CONTENT_TOOL_META)
    @validate_params
    async def search_all_courses(
        query: str,
        course_identifiers: list[str] | None = None,
        content_types: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        include_concluded: bool = False,
        search_file_contents: bool = True,
        max_results: int = 20,
    ) -> str:
        """Search every accessible course at once: assignment instructions, pages, modules, announcements, syllabi and attachment contents.

        Returns ranked matches with an excerpt, the course, a Canvas link, and
        the IDs needed by other tools (assignment_id, page_url, file_id, ...).
        Attachment contents (PDF, DOCX, PPTX, XLSX, text, HTML) are searched
        by their text layer; scanned files are listed as skipped. A "Coverage"
        section lists everything that could not be searched.

        Args:
            query: Words to find, e.g. "lab report rubric" (word-start matching,
                case-insensitive; the exact phrase ranks higher).
            course_identifiers: Limit to these courses (codes or IDs).
                Default: all active courses.
            content_types: Any of assignments, pages, modules, announcements,
                syllabus, files, discussions. Default: all except discussions.
            start_date: Only items dated on/after this (YYYY-MM-DD or ISO 8601).
                Uses due date, post date or last update; undated items such as
                the syllabus and modules are left out when a date is given.
            end_date: Only items dated on/before this.
            include_concluded: Also search concluded (past) courses. Default False.
            search_file_contents: Open attachments and search inside them
                (default True). False matches file names only.
            max_results: Results to return, 1-50 (default 20).
        """
        query = (query or "").strip()
        if not query:
            return "Error: query must not be empty."
        if len(query) > MAX_QUERY_LENGTH:
            return f"Error: query is longer than {MAX_QUERY_LENGTH} characters."
        terms = query_terms(query)
        if not terms:
            return "Error: query has no searchable words."
        phrase = " ".join(terms)
        if max_results < 1:
            return "Error: max_results must be at least 1."
        max_results = min(max_results, MAX_RESULTS)

        types: list[str] = []
        for raw in content_types or list(DEFAULT_TYPES):
            name = TYPE_ALIASES.get(str(raw).strip().lower(), str(raw).strip().lower())
            if name not in ALL_TYPES:
                return f"Error: unknown content type {raw!r}. Use: {', '.join(ALL_TYPES)}."
            if name not in types:
                types.append(name)
        try:
            start = _parse_bound(start_date, end_of_day=False)
            end = _parse_bound(end_date, end_of_day=True)
        except ValueError as exc:
            return f"Error: {exc}"
        if start and end and start > end:
            return "Error: start_date is after end_date."

        config = get_config()
        deadline = _Deadline(config.search_timeout_sec)
        coverage = Coverage()
        file_meta: dict[tuple[str, str], CanvasFile] = {}

        params: dict[str, Any] = {"per_page": 100, "include[]": ["term"]}
        if "syllabus" in types or "files" in types:
            params["include[]"].append("syllabus_body")
        if include_concluded:
            params["state[]"] = ["available", "completed"]
        else:
            params["enrollment_state"] = "active"
        # Never cached: this read is the access check. A revoked token fails
        # here, and cached course content is reused only for courses Canvas
        # still lists for the caller right now.
        try:
            courses = await asyncio.wait_for(
                _read_list("/courses", params, deadline, cache=False), timeout=max(1.0, deadline.left())
            )
        except TimeoutError:
            return "Error: Canvas did not list your courses within the search time limit; try again."
        if isinstance(courses, str):
            return "Error: " + explain_canvas_error(courses, "Could not list your courses")
        courses = [c for c in courses if isinstance(c, dict) and coerce_canvas_id(c.get("id", "")) is not None]

        if course_identifiers:
            chosen: list[dict[str, Any]] = []
            for identifier in course_identifiers:
                course_id, error = await resolve_numeric_course_id(identifier, courses=courses)
                match = next((c for c in courses if str(c["id"]) == str(course_id)), None) if course_id else None
                if match is None:
                    hint = "" if include_concluded else " (if it is a past course, pass include_concluded=true)"
                    return f"Error: {error or f'Could not find course {identifier}'} among your courses{hint}."
                if match not in chosen:
                    chosen.append(match)
            courses = chosen
        if not courses:
            return "No courses to search." + ("" if include_concluded else " Pass include_concluded=true to search past courses.")

        course_labels = {str(c["id"]): str(c.get("course_code") or c.get("name") or c["id"]) for c in courses}
        file_refs: dict[str, dict[str, str]] = {}
        semaphore = asyncio.Semaphore(config.search_max_concurrency)
        all_items: list[Item] = []
        requested = set(types)

        async def read_course(course: dict[str, Any]) -> None:
            async with semaphore:
                await _course_items(course, requested, deadline, coverage, file_refs, file_meta, all_items)

        # Content phase: leave time for attachments when they are searched.
        reserve = min(30.0, deadline.left() / 3) if "files" in types and search_file_contents else 0.0
        tasks = [asyncio.ensure_future(read_course(course)) for course in courses]
        try:
            done, pending = await asyncio.wait(tasks, timeout=max(1.0, deadline.left() - reserve))
        finally:
            # Also on caller cancellation: never leave course reads running.
            unfinished = [task for task in tasks if not task.done()]
            for task in unfinished:
                task.cancel()
            if unfinished:
                await asyncio.gather(*unfinished, return_exceptions=True)
        for task, course in zip(tasks, courses, strict=True):
            course_id = str(course["id"])
            if task in pending:
                coverage.problem(
                    f"Not finished within the search time limit ({_unfinished(requested, coverage.done.get(course_id, set()))})",
                    course_labels[course_id],
                )
            elif task in done and not task.cancelled() and task.exception() is not None:
                coverage.problem(
                    f"Internal error while reading the course ({type(task.exception()).__name__})",
                    course_labels[course_id],
                )

        hits: list[Hit] = []
        name_hits: set[str] = set()
        matched_keys: set[str] = set()
        for item in all_items:
            score, matched = score_text(item.title, item.body, terms, phrase)
            if not matched:
                continue
            if item.key:
                matched_keys.add(item.key)
            if _in_range(item, start, end):
                hits.append(Hit(item=item, score=score * TYPE_WEIGHT.get(item.type, 1.0),
                                excerpt=make_excerpt(item.body, terms, phrase)))

        if "files" in types:
            for file_id, ref in file_refs.items():
                file = file_meta.get((ref["course_id"], file_id))
                name = file.display_name if file is not None else ref.get("name", "")
                if not name or (file is None and (start or end)):
                    # A link has no date: under a date filter the attachment
                    # phase scores the name once it has the file's metadata.
                    continue
                score, matched = score_text(name, "", terms, phrase)
                if matched:
                    name_hits.add(file_id)
                    item = Item(
                        type="file", course_id=ref["course_id"], title=name, body="",
                        url=file.html_url if file is not None else file_html_url(file_id, ref["course_id"]),
                        ids={"file_id": file_id}, date=(file.updated_at or None) if file is not None else None,
                        date_label="Updated", location=f"found via {ref.get('source', 'course files')}",
                    )
                    if _in_range(item, start, end):
                        hits.append(Hit(item=item, score=score * TYPE_WEIGHT["file"], excerpt=""))
            if search_file_contents:
                budget = config.search_max_files
                content_hits = await _search_files(
                    file_refs, terms, phrase, deadline, coverage, budget, name_hits, file_meta, matched_keys
                )
                hits.extend(hit for hit in content_hits if _in_range(hit.item, start, end))
            elif file_refs:
                coverage.files_skipped["not opened (search_file_contents=false)"] = len(file_refs)

        # One entry per object: keep the best-scoring hit for the same file.
        best: dict[tuple[str, str, str], Hit] = {}
        for hit in hits:
            key = (hit.item.type if hit.item.type not in ("file", "file content") else "file",
                   hit.item.course_id, hit.item.url)
            if key not in best or hit.score > best[key].score:
                best[key] = hit
        ranked = sorted(best.values(), key=lambda h: (-h.score, -_timestamp(h.item.date)))
        date_note = ""
        if start or end:
            date_note = (
                f" Date range: {start_date or 'any'} to {end_date or 'any'} "
                "(undated items such as the syllabus and modules are excluded)."
            )
        return _render(query, ranked[:max_results], len(ranked), courses, course_labels, types,
                       coverage, include_concluded, date_note)
