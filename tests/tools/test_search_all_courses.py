"""search_all_courses: coverage, ranking, filters, attachment search, limits.

The fake Canvas mirrors what a live student token returned on 2026-12-01:
course file lists answer 403, the Pages list answers 404 "That page has been
disabled for this course", and pages are reachable only through modules.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastmcp import FastMCP

from canvas_mcp.core import canvas_files
from canvas_mcp.core.canvas_files import clear_document_cache
from canvas_mcp.core.config import reset_config
from canvas_mcp.tools import search as search_module

from . import document_fixtures as fx
from .canvas_fakes import API, FakeCanvas, http_error

DISABLED = {"error": "HTTP error: 404, Details: {'message': 'That page has been disabled for this course'}"}
THROTTLED = {"error": "HTTP error: 403, Text: 403 Forbidden (Rate Limit Exceeded)"}

CHEM = {"id": 1, "course_code": "CHEM 101", "name": "Chemistry",
        "syllabus_body": "<p>Grading: labs are 40% of the grade.</p>"}
BIO = {"id": 2, "course_code": "BIO 200", "name": "Biology"}


def build_canvas() -> FakeCanvas:
    fake = FakeCanvas()
    fake.routes["/courses"] = lambda params: [CHEM, BIO]
    fake.routes["/courses/1/assignments"] = [
        {"id": 11, "name": "Titration Lab Report", "due_at": "2026-09-10T23:59:00Z",
         "html_url": "https://canvas.example.test/courses/1/assignments/11",
         "description": '<p>Write up the titration. Use the <a href="/courses/1/files/501">lab manual</a>.</p>'},
        {"id": 12, "name": "Reading Quiz", "due_at": "2026-10-01T23:59:00Z", "description": "<p>Chapter 2</p>"},
    ]
    fake.routes["/courses/1/pages"] = DISABLED
    fake.routes["/courses/1/modules"] = [
        {"id": 70, "name": "Week 1", "items": [
            {"id": 701, "type": "Page", "title": "Safety rules", "page_url": "safety-rules",
             "html_url": "https://canvas.example.test/courses/1/modules/items/701"},
            {"id": 702, "type": "File", "title": "Lab manual.pdf", "content_id": 501},
        ]},
    ]
    fake.routes["/courses/1/pages/safety-rules"] = {
        "url": "safety-rules", "title": "Safety rules", "updated_at": "2026-08-01T00:00:00Z",
        "body": "<p>Goggles are required during every titration.</p>",
    }
    fake.routes["/courses/1/discussion_topics"] = [
        {"id": 90, "title": "Lab moved", "posted_at": "2026-09-05T12:00:00Z",
         "message": "<p>The titration lab moved to Thursday.</p>"},
    ]
    fake.routes["/courses/1/files"] = http_error(403)
    manual = fx.text_pdf([["Lab manual", "Safety first"], ["Find the endpoint of the titration", "using an indicator"]])
    fake.add_file(501, manual, "Lab manual.pdf", course_id=1, content_type="application/pdf")

    fake.routes["/courses/2/assignments"] = [
        {"id": 21, "name": "Cell essay", "due_at": "2026-09-20T23:59:00Z", "description": "<p>Mitochondria.</p>"},
    ]
    fake.routes["/courses/2/pages"] = [
        {"url": "intro", "title": "Intro", "updated_at": "2026-09-02T00:00:00Z",
         "body": "<p>No acid-base titration in this course.</p>"},
    ]
    fake.routes["/courses/2/modules"] = []
    fake.routes["/courses/2/discussion_topics"] = []
    fake.routes["/courses/2/files"] = []
    return fake


@pytest.fixture
def canvas(monkeypatch):
    monkeypatch.setenv("CANVAS_API_URL", API)
    monkeypatch.setenv("CANVAS_API_TOKEN", "test-token")
    monkeypatch.setenv("DOCUMENT_ISOLATION", "thread")
    monkeypatch.setenv("OCR_BACKEND", "off")
    reset_config()
    clear_document_cache()
    fake = build_canvas()
    monkeypatch.setattr(search_module, "fetch_all_paginated_results", fake.paginated)
    monkeypatch.setattr(search_module, "make_canvas_request", fake.request)
    monkeypatch.setattr(canvas_files, "make_canvas_request", fake.request)
    monkeypatch.setattr(canvas_files, "canvas_file_download_client", fake.download_client)
    yield fake
    clear_document_cache()


@pytest.fixture
async def search():
    server = FastMCP("search-test")
    search_module.register_search_tools(server)
    tools = {t.name: t for t in await server.list_tools(run_middleware=False)}
    return tools["search_all_courses"].fn


def result_blocks(text: str) -> list[str]:
    body = text.split("\nCoverage:", 1)[0]
    return [block for block in body.split("\n\n") if block[:1].isdigit()]


class TestSearchCoverage:
    async def test_finds_every_content_type(self, canvas, search):
        text = await search(query="titration")
        blocks = result_blocks(text)
        joined = "\n".join(blocks)
        assert "[assignment]" in joined and "assignment_id=11" in joined
        assert "[announcement]" in joined and "announcement_id=90" in joined
        assert "[page]" in joined and "page_url=safety-rules" in joined
        assert "page_url=intro" in joined
        assert "[file content]" in joined and "file_id=501, page=2" in joined
        assert "Course: CHEM 101 (course_id=1)" in joined and "Course: BIO 200 (course_id=2)" in joined
        assert "URL: https://canvas.example.test/courses/1/assignments/11" in joined

    async def test_title_match_ranks_first(self, canvas, search):
        blocks = result_blocks(await search(query="titration lab report"))
        assert "Titration Lab Report" in blocks[0]

    async def test_reports_what_it_could_not_search(self, canvas, search):
        text = await search(query="titration")
        coverage = text.split("\nCoverage:", 1)[1]
        assert "Pages list tab disabled for students; searched the pages linked from modules instead: CHEM 101" in coverage
        assert "Course file list not visible to you (HTTP 403)" in coverage and "CHEM 101" in coverage
        assert "Attachments searched by content (text layer, no OCR): 1" in coverage
        assert "active enrollments" in coverage

    async def test_canvas_text_is_fenced_and_no_signed_url_leaks(self, canvas, search):
        text = await search(query="titration")
        for block in result_blocks(text):
            assert "[" in block.splitlines()[0]
            assert "<<<UNTRUSTED CANVAS CONTENT (" in block.splitlines()[0]
        assert "Excerpt: <<<UNTRUSTED CANVAS CONTENT (excerpt" in text
        assert "SECRET" not in text and "verifier" not in text

    async def test_only_get_requests(self, canvas, search):
        await search(query="titration")
        assert {method for method, _endpoint, _params in canvas.calls} == {"get"}


class TestFilters:
    async def test_course_filter_limits_requests(self, canvas, search):
        text = await search(query="titration", course_identifiers=["BIO 200"])
        assert "page_url=intro" in text and "CHEM 101 (course_id" not in text
        assert not any(endpoint.startswith("/courses/1/") for endpoint in canvas.endpoints())

    async def test_unknown_course_is_an_error(self, canvas, search):
        text = await search(query="titration", course_identifiers=["HIST 9"])
        assert text.startswith("Error:") and "include_concluded=true" in text

    async def test_content_type_filter(self, canvas, search):
        text = await search(query="titration", content_types=["announcements"])
        assert "[announcement]" in text and "[assignment]" not in text
        requested = {e for e in canvas.endpoints() if e != "/courses"}
        assert requested == {"/courses/1/discussion_topics", "/courses/2/discussion_topics"}

    async def test_type_aliases_and_unknown_types(self, canvas, search):
        assert "[assignment]" in await search(query="titration", content_types=["assignment"])
        assert (await search(query="xy", content_types=["grades"])).startswith("Error: unknown content type")

    async def test_date_range_filters_dated_items_and_drops_undated(self, canvas, search):
        text = await search(query="titration lab", start_date="2026-09-08", end_date="2026-09-30")
        joined = "\n".join(result_blocks(text))
        assert "assignment_id=11" in joined          # due 09-10
        assert "announcement_id=90" not in joined   # posted 09-05
        assert "safety-rules" not in joined          # updated 08-01
        assert "[syllabus]" not in joined            # undated
        assert "Date range: 2026-09-08 to 2026-09-30" in text

    async def test_concluded_courses_use_state_filter(self, canvas, search):
        seen: list[dict] = []
        canvas.routes["/courses"] = lambda params: seen.append(params) or [CHEM, BIO]
        await search(query="xy", include_concluded=True)
        clear_document_cache()
        await search(query="yz")
        assert seen[0]["state[]"] == ["available", "completed"] and "enrollment_state" not in seen[0]
        assert seen[1]["enrollment_state"] == "active"

    async def test_file_contents_can_be_skipped(self, canvas, search):
        text = await search(query="endpoint", search_file_contents=False)
        assert canvas.download_log == []
        assert "not opened (search_file_contents=false)" in text

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"query": "  "}, "must not be empty"),
            ({"query": "x" * 400}, "longer than"),
            ({"query": "!!"}, "no searchable words"),
            ({"query": "a"}, "no searchable words"),
            ({"query": "ab", "start_date": "someday"}, "Could not read the date"),
            ({"query": "lab", "start_date": "2026-10-01", "end_date": "2026-09-01"}, "after end_date"),
            ({"query": "lab", "max_results": 0}, "at least 1"),
        ],
    )
    async def test_validation(self, canvas, search, kwargs, message):
        text = await search(**kwargs)
        assert text.startswith("Error:") and message in text
        assert canvas.calls == []

    async def test_max_results(self, canvas, search):
        text = await search(query="titration", max_results=2)
        assert len(result_blocks(text)) == 2
        assert "Showing 2 of" in text


class TestLimits:
    async def test_throttled_reads_are_retried(self, canvas, search, monkeypatch):
        answers = [THROTTLED, canvas.routes["/courses/2/assignments"]]
        canvas.routes["/courses/2/assignments"] = lambda params: answers.pop(0)
        sleep = AsyncMock()
        monkeypatch.setattr(search_module.asyncio, "sleep", sleep)
        text = await search(query="mitochondria")
        assert "assignment_id=21" in text
        assert sleep.await_count == 1

    async def test_attachment_budget(self, canvas, search, monkeypatch):
        monkeypatch.setenv("SEARCH_MAX_FILES", "0")
        reset_config()
        text = await search(query="endpoint")
        assert canvas.download_log == []
        assert "attachment search disabled" in text

    async def test_time_limit_returns_partial_results(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        real = search_module._course_items

        async def slow_for_bio(course, *args, **kwargs):
            if course["id"] == 2:
                await asyncio.sleep(30)
            return await real(course, *args, **kwargs)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_course_items", slow_for_bio)
        text = await search(query="titration", search_file_contents=False)
        assert "assignment_id=11" in text
        assert "Not finished within the search time limit (" in text and "): BIO 200" in text

    async def test_course_list_is_rechecked_and_content_reused(self, canvas, search):
        await search(query="titration", search_file_contents=False)
        first = len(canvas.calls)
        await search(query="goggles", search_file_contents=False)
        # Only the access check (the course list) is repeated.
        assert [endpoint for _m, endpoint, _p in canvas.calls[first:]] == ["/courses"]


class TestCacheNeverOutlivesAccess:
    async def test_revoked_token_gets_nothing_from_the_cache(self, canvas, search):
        assert "assignment_id=11" in await search(query="titration", search_file_contents=False)
        canvas.routes["/courses"] = http_error(401, "{'errors': [{'message': 'Invalid access token.'}]}")
        text = await search(query="titration", search_file_contents=False)
        assert text.startswith("Error:") and "assignment_id=11" not in text and "titration" not in text.lower()

    async def test_a_course_no_longer_listed_is_not_served_from_the_cache(self, canvas, search):
        assert "assignment_id=11" in await search(query="titration", search_file_contents=False)
        canvas.routes["/courses"] = lambda params: [BIO]  # enrollment in CHEM ended
        text = await search(query="titration", search_file_contents=False)
        assert "assignment_id=11" not in text and "CHEM 101" not in text

    async def test_listings_expire_with_cache_ttl(self, canvas, search, monkeypatch):
        monkeypatch.setenv("CACHE_TTL", "0")
        reset_config()
        await search(query="titration", search_file_contents=False)
        first = len(canvas.calls)
        await search(query="titration", search_file_contents=False)
        assert len(canvas.calls) == 2 * first

    async def test_course_discovery_is_inside_the_deadline(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        async def stalled_courses(endpoint, params, deadline, **kwargs):
            await asyncio.sleep(30)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_list", stalled_courses)
        started = asyncio.get_running_loop().time()
        text = await search(query="titration")
        assert text.startswith("Error:") and "time limit" in text
        assert asyncio.get_running_loop().time() - started < 5


def test_query_terms_and_scoring():
    assert search_module.query_terms("Lab-report: the LAB report!") == ["lab-report", "the", "lab", "report"]
    title, _ = search_module.score_text("Lab report", "", ["lab", "report"], "lab report")
    body, _ = search_module.score_text("", "lab report", ["lab", "report"], "lab report")
    assert title > body > 0
    assert search_module.score_text("Collaborate", "", ["lab"], "lab") == (0.0, 0)
    excerpt = search_module.make_excerpt("x " * 300 + "the titration endpoint " + "y " * 300, ["titration"], "titration")
    assert "titration" in excerpt and excerpt.startswith("…") and excerpt.endswith("…")


class TestReviewRegressions:
    async def test_files_only_search_still_follows_links_under_a_date_filter(self, canvas, search):
        canvas.routes["/files/501"]["updated_at"] = "2026-09-15T00:00:00Z"
        canvas.routes["/courses/1/files/501"]["updated_at"] = "2026-09-15T00:00:00Z"
        text = await search(query="endpoint indicator", content_types=["files"],
                            start_date="2026-09-01", end_date="2026-09-30")
        assert "[file content]" in text and "file_id=501, page=2" in text
        assert "[assignment]" not in text  # read only to discover links

    async def test_a_stalled_category_keeps_the_finished_ones(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        async def stalled_page(course_id, slug, deadline):
            await asyncio.sleep(30)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_page", stalled_page)
        text = await search(query="titration", search_file_contents=False)
        assert "assignment_id=11" in text and "announcement_id=90" in text
        assert "Not finished within the search time limit (pages): CHEM 101" in text

    async def test_unfinished_link_discovery_is_reported_for_a_files_only_search(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        real = search_module._read_list

        async def stalled_assignments(endpoint, params, deadline, **kwargs):
            if endpoint == "/courses/2/assignments":
                await asyncio.sleep(30)
            return await real(endpoint, params, deadline, **kwargs)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_list", stalled_assignments)
        text = await search(query="endpoint", content_types=["files"], search_file_contents=False)
        assert "Not finished within the search time limit" in text and "BIO 200" in text
        assert "files linked from assignments" in text

    async def test_modules_count_as_searched_only_after_their_items(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        canvas.routes["/courses/1/modules"] = [{"id": 70, "name": "Week 1"}]  # items left out
        real = search_module._read_list

        async def stalled_items(endpoint, params, deadline, **kwargs):
            if endpoint == "/courses/1/modules/70/items":
                await asyncio.sleep(30)
            return await real(endpoint, params, deadline, **kwargs)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_list", stalled_items)
        text = await search(query="titration", content_types=["modules"], search_file_contents=False)
        assert "Not finished within the search time limit (modules): CHEM 101" in text

    async def test_a_failing_course_is_named_and_the_others_still_return(self, canvas, search, monkeypatch):
        real = search_module._course_items

        async def broken_for_bio(course, *args, **kwargs):
            if course["id"] == 2:
                raise RuntimeError("boom")
            return await real(course, *args, **kwargs)

        monkeypatch.setattr(search_module, "_course_items", broken_for_bio)
        text = await search(query="titration", search_file_contents=False)
        assert "assignment_id=11" in text
        assert "Internal error while reading the course (RuntimeError): BIO 200" in text
        assert "boom" not in text and "time limit" not in text

    async def test_fallback_pages_count_as_they_arrive(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        canvas.routes["/courses/1/modules"][0]["items"].append(
            {"id": 703, "type": "Page", "title": "Slow page", "page_url": "slow-page"},
        )
        real = search_module._read_page

        async def one_stalls(course_id, slug, deadline):
            if slug == "slow-page":
                await asyncio.sleep(30)
            return await real(course_id, slug, deadline)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_page", one_stalls)
        text = await search(query="goggles", search_file_contents=False)
        assert "page_url=safety-rules" in text
        assert "Not finished within the search time limit (pages): CHEM 101" in text

    async def test_a_stalled_unrelated_category_does_not_hold_back_fallback_pages(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        real = search_module._read_list

        async def stalled_assignments(endpoint, params, deadline, **kwargs):
            if endpoint == "/courses/1/assignments":
                await asyncio.sleep(30)
            return await real(endpoint, params, deadline, **kwargs)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_list", stalled_assignments)
        text = await search(query="goggles", search_file_contents=False)
        assert "page_url=safety-rules" in text
        assert "Not finished within the search time limit (assignments): CHEM 101" in text

    async def test_unreadable_fallback_pages_are_reported_as_such(self, canvas, search):
        canvas.routes["/courses/1/pages/safety-rules"] = http_error(500)
        text = await search(query="endpoint", content_types=["files"], search_file_contents=False)
        assert ("none of the 1 pages linked from modules could be read; "
                "files linked only from pages may be missing: CHEM 101") in text
        assert "Some pages linked from modules could not be read (Canvas returned HTTP 500): CHEM 101" in text
        assert "found only through pages linked from modules" not in text
        assert "locked or unpublished" not in text

    async def test_a_slow_module_does_not_hold_back_pages_already_found(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        canvas.routes["/courses/1/modules"].append({"id": 71, "name": "Week 2"})  # items left out
        real = search_module._read_list

        async def slow_items(endpoint, params, deadline, **kwargs):
            if endpoint == "/courses/1/modules/71/items":
                await asyncio.sleep(30)
            return await real(endpoint, params, deadline, **kwargs)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_list", slow_items)
        text = await search(query="goggles", search_file_contents=False)
        assert "page_url=safety-rules" in text

    async def test_an_earlier_slow_module_does_not_hold_back_later_inline_pages(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        canvas.routes["/courses/1/modules"].insert(0, {"id": 69, "name": "Week 0"})  # items left out
        real = search_module._read_list

        async def slow_items(endpoint, params, deadline, **kwargs):
            if endpoint == "/courses/1/modules/69/items":
                await asyncio.sleep(30)
            return await real(endpoint, params, deadline, **kwargs)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_list", slow_items)
        text = await search(query="goggles", search_file_contents=False)
        assert "page_url=safety-rules" in text

    async def test_a_malformed_page_record_is_a_reported_failure(self, canvas, search, recwarn):
        canvas.routes["/courses/1/pages/safety-rules"] = {"url": "safety-rules", "title": "Safety", "body": 42}
        text = await search(query="goggles", search_file_contents=False)
        assert "Some pages linked from modules could not be read (request failed): CHEM 101" in text
        assert not [w for w in recwarn if "never retrieved" in str(w.message)]

    async def test_a_failed_page_is_reported_even_when_a_sibling_stalls(self, canvas, search, monkeypatch):
        class QuickDeadline(search_module._Deadline):
            def __init__(self, seconds: float) -> None:
                super().__init__(1.0)

        canvas.routes["/courses/1/modules"][0]["items"].append(
            {"id": 703, "type": "Page", "title": "Slow page", "page_url": "slow-page"},
        )
        canvas.routes["/courses/1/pages/safety-rules"] = http_error(403)
        real = search_module._read_page

        async def one_stalls(course_id, slug, deadline):
            if slug == "slow-page":
                await asyncio.sleep(30)
            return await real(course_id, slug, deadline)

        monkeypatch.setattr(search_module, "_Deadline", QuickDeadline)
        monkeypatch.setattr(search_module, "_read_page", one_stalls)
        text = await search(query="goggles", search_file_contents=False)
        assert "Some pages linked from modules could not be read (not visible to you (HTTP 403)): CHEM 101" in text

    async def test_no_request_outlives_a_failed_course(self, canvas, search, monkeypatch):
        cancelled = []
        real_list = search_module._read_list

        async def broken_assignments(endpoint, params, deadline, **kwargs):
            if endpoint == "/courses/1/assignments":
                await asyncio.sleep(0.2)
                raise TypeError("malformed record")
            return await real_list(endpoint, params, deadline, **kwargs)

        async def slow_page(course_id, slug, deadline):
            try:
                await asyncio.sleep(30)
            finally:
                cancelled.append(slug)

        monkeypatch.setattr(search_module, "_read_list", broken_assignments)
        monkeypatch.setattr(search_module, "_read_page", slow_page)
        text = await search(query="titration", search_file_contents=False)
        assert "Internal error while reading the course (TypeError): CHEM 101" in text
        assert cancelled == ["safety-rules"]

    async def test_files_only_search_reports_page_discovery_gaps(self, canvas, search):
        canvas.routes["/courses/1/modules"] = []  # Pages tab disabled and no module pages
        text = await search(query="endpoint", content_types=["files"], search_file_contents=False)
        assert "files linked only from course pages may be missing: CHEM 101" in text

    async def test_files_only_search_says_pages_came_from_modules(self, canvas, search):
        text = await search(query="endpoint", content_types=["files"], search_file_contents=False)
        assert "files linked from pages were found only through pages linked from modules: CHEM 101" in text

    async def test_partly_scanned_attachment_is_reported(self, canvas, search):
        canvas.add_file(601, fx.mixed_pdf(["Cover page with the word endpoint on it"], ["scanned part"]),
                        "mixed.pdf", course_id=2, content_type="application/pdf")
        canvas.routes["/courses/2/assignments"] = [
            {"id": 22, "name": "Packet", "description": '<a href="/courses/2/files/601">packet</a>'},
        ]
        text = await search(query="endpoint", course_identifiers=["2"])
        assert "file_id=601, page=1" in text
        assert "Attachments searched in part, pages without a text layer" in text

    async def test_titles_only_deck_is_searched(self, canvas, search):
        canvas.add_file(602, fx.titles_only_pptx(["Intro", "Krebs Cycle Diagram"]), "deck.pptx", course_id=2)
        canvas.routes["/courses/2/assignments"] = [
            {"id": 22, "name": "Slides", "description": '<a href="/courses/2/files/602">deck</a>'},
        ]
        text = await search(query="krebs", course_identifiers=["2"])
        assert "file_id=602, slide=2" in text
        assert "no text layer" not in text

    async def test_search_never_downloads_past_the_server_limit(self, canvas, search, monkeypatch):
        monkeypatch.setenv("DOCUMENT_MAX_FILE_MB", "1")
        reset_config()
        canvas.add_file(603, b"%PDF" + b"0" * (2 * 1024 * 1024), "big.pdf", course_id=2,
                        content_type="application/pdf")
        canvas.routes["/courses/2/assignments"] = [
            {"id": 22, "name": "Big", "description": '<a href="/courses/2/files/603">big</a>'},
        ]
        text = await search(query="endpoint", course_identifiers=["2"])
        assert "Attachments skipped, larger than 1 MB: 1" in text
        assert canvas.download_log == []

    async def test_slide_titles_count(self, canvas, search):
        canvas.add_file(601, fx.pptx_bytes(), "bio.pptx", course_id=2)
        canvas.routes["/courses/2/assignments"] = [
            {"id": 22, "name": "Slides", "description": '<a href="/courses/2/files/601">slides</a>'},
        ]
        text = await search(query="calvin cycle")
        assert "file_id=601, slide=2" in text

    async def test_date_only_bounds_use_the_local_day(self, canvas, search, monkeypatch):
        monkeypatch.setenv("TIMEZONE", "America/New_York")
        reset_config()
        canvas.routes["/courses/1/discussion_topics"] = [
            {"id": 91, "title": "Titration late notice", "posted_at": "2026-09-08T03:30:00Z", "message": ""},
        ]  # 23:30 on Sept 7 in New York
        on_8th = await search(query="titration notice", content_types=["announcements"], start_date="2026-09-08")
        clear_document_cache()
        on_7th = await search(query="titration notice", content_types=["announcements"],
                              start_date="2026-09-07", end_date="2026-09-07")
        assert "announcement_id=91" not in on_8th
        assert "announcement_id=91" in on_7th
