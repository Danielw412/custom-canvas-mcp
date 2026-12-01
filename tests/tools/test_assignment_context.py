"""get_assignment_context: one call, every section, sources and explicit gaps."""

from __future__ import annotations

import pytest
from fastmcp import FastMCP

from canvas_mcp.core import canvas_files
from canvas_mcp.core.canvas_files import clear_document_cache
from canvas_mcp.core.config import reset_config
from canvas_mcp.tools import assignment_context as module

from . import document_fixtures as fx
from .canvas_fakes import API, FakeCanvas, http_error

DESCRIPTION = (
    "<h2>Titration report</h2><p>Follow the <a href=\"/courses/1/files/501/download\">lab manual</a>, "
    "read <a href=\"https://canvas.example.test/courses/1/pages/safety-rules\">the safety page</a>, "
    "finish <a href=\"/courses/1/assignments/12\">the reading quiz</a> first, see the "
    "<a href=\"https://example.org/guide\">external guide</a>, and the "
    "<a href=\"/courses/1/files/777\">answer key</a>.</p>"
    "<img src=\"/courses/1/files/502/preview\" alt=\"diagram\">"
)

ASSIGNMENT = {
    "id": 11,
    "name": "Titration Lab Report",
    "html_url": "https://canvas.example.test/courses/1/assignments/11",
    "description": DESCRIPTION,
    "due_at": "2026-09-10T23:59:00Z",
    "unlock_at": "2026-09-01T00:00:00Z",
    "lock_at": "2026-09-12T23:59:00Z",
    "all_dates": [
        {"base": True, "due_at": "2026-09-10T23:59:00Z", "unlock_at": None, "lock_at": None},
        {"id": 3, "title": "Section B", "due_at": "2026-09-11T23:59:00Z", "unlock_at": None, "lock_at": None},
    ],
    "submission_types": ["online_upload"],
    "allowed_extensions": ["pdf", "docx"],
    "allowed_attempts": 2,
    "points_possible": 20,
    "grading_type": "points",
    "can_submit": True,
    "published": True,
    "use_rubric_for_grading": True,
    "rubric_settings": {"title": "Lab rubric", "points_possible": 20},
    "rubric": [
        {"id": "c1", "description": "Data table", "points": 10, "long_description": "<p>All trials recorded</p>",
         "ratings": [{"description": "Complete", "points": 10, "long_description": ""},
                     {"description": "Missing trials", "points": 4, "long_description": "Fewer than 3"}]},
    ],
    "submission": {"workflow_state": "submitted", "submitted_at": "2026-09-09T20:00:00Z",
                   "attempt": 1, "late": False, "score": None, "submission_type": "online_upload"},
}


@pytest.fixture
def canvas(monkeypatch):
    monkeypatch.setenv("CANVAS_API_URL", API)
    monkeypatch.setenv("CANVAS_API_TOKEN", "test-token")
    monkeypatch.setenv("DOCUMENT_ISOLATION", "thread")
    monkeypatch.setenv("OCR_BACKEND", "off")
    reset_config()
    clear_document_cache()
    fake = FakeCanvas()
    fake.routes["/courses/1/assignments/11"] = ASSIGNMENT
    fake.routes["/courses/1"] = {"id": 1, "course_code": "CHEM 101", "name": "Chemistry"}
    fake.routes["/courses/1/module_item_sequence"] = {
        "items": [{"prev": {"title": "Week 1 notes", "type": "Page", "html_url": "https://canvas.example.test/x"},
                   "current": {"module_id": 70, "title": "Titration Lab Report"},
                   "next": {"title": "Quiz 2", "type": "Quiz", "html_url": "https://canvas.example.test/y"}}],
        "modules": [{"id": 70, "name": "Week 1: Acids"}],
    }
    fake.routes["/courses/1/pages/safety-rules"] = {
        "url": "safety-rules", "title": "Safety rules",
        "html_url": "https://canvas.example.test/courses/1/pages/safety-rules",
        "body": "<p>Goggles at all times.</p>",
    }
    fake.routes["/courses/1/assignments/12"] = {"id": 12, "name": "Reading Quiz", "due_at": "2026-09-05T23:59:00Z"}
    fake.add_file(501, fx.text_pdf([["Lab manual", "Find the endpoint"], ["Page two"]]), "manual.pdf",
                  course_id=1, content_type="application/pdf")
    fake.add_file(502, fx.text_image(["diagram"]), "diagram.png", course_id=1, content_type="image/png")
    fake.routes["/courses/1/files/777"] = http_error(403)
    fake.routes["/files/777"] = http_error(403)
    monkeypatch.setattr(module, "make_canvas_request", fake.request)
    monkeypatch.setattr(canvas_files, "make_canvas_request", fake.request)
    monkeypatch.setattr(canvas_files, "canvas_file_download_client", fake.download_client)
    yield fake
    clear_document_cache()


@pytest.fixture
async def context_tool():
    server = FastMCP("context-test")
    module.register_assignment_context_tools(server)
    tools = {t.name: t for t in await server.list_tools(run_middleware=False)}
    return tools["get_assignment_context"].fn


def section(text: str, title: str) -> str:
    return text.split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]


class TestAssignmentContext:
    async def test_every_section(self, canvas, context_tool):
        text = await context_tool(course_identifier="1", assignment_id="11")

        assert "Course: <<<UNTRUSTED CANVAS CONTENT (course name" in text and "CHEM 101" in text
        deadlines = section(text, "Deadlines")
        assert "Due: 2026-09-10T23:59:00Z" in deadlines
        assert "Available from: 2026-09-01T00:00:00Z" in deadlines
        assert "Section B" in deadlines and "2026-09-11T23:59:00Z" in deadlines
        requirements = section(text, "Submission requirements")
        assert "Submission types: file upload" in requirements
        assert "Allowed file types: pdf, docx" in requirements
        assert "Allowed attempts: 2" in requirements
        assert "Points possible: 20" in requirements
        assert "Canvas says you can submit now: yes" in requirements
        submission = section(text, "Your submission")
        assert "State: submitted" in submission and "attempt 1" in submission
        instructions = section(text, "Instructions")
        assert instructions.startswith("<<<UNTRUSTED CANVAS CONTENT (assignment instructions)")
        assert "Titration report" in instructions
        rubric = section(text, "Rubric")
        assert "Lab rubric (20 points)" in rubric and "- Data table (10 pts)" in rubric
        assert "* Missing trials: 4 pts — Fewer than 3" in rubric
        assert "The rubric is used for grading." in rubric
        modules = section(text, "Module placement")
        assert "Week 1: Acids" in modules and "Previous item" in modules and "Next item" in modules

    async def test_attachments_are_read_and_failures_listed(self, canvas, context_tool):
        text = await context_tool(course_identifier="1", assignment_id="11")
        attachments = section(text, "Attachments (3)")
        assert "manual.pdf" in attachments and "file_id=501, PDF, 2 page(s)" in attachments
        assert "--- Page 1 ---\nLab manual" in attachments
        assert "diagram.png" in attachments  # image read (OCR off here: empty text)
        failures = section(text, "Could not retrieve")
        assert "file_id=777" in failures and "access denied" in failures
        sources = section(text, "Sources")
        assert "Assignment: GET /api/v1/courses/1/assignments/11" in sources
        assert "Attachment file_id=501" in sources

    async def test_linked_canvas_resources_and_external_links(self, canvas, context_tool):
        text = await context_tool(course_identifier="1", assignment_id="11")
        linked = section(text, "Linked Canvas resources")
        assert "[page]" in linked and "page_url=safety-rules" in linked and "Goggles" in linked
        assert "[assignment]" in linked and "assignment_id=12" in linked and "2026-09-05" in linked
        external = section(text, "Links to other sites (not opened by this tool)")
        assert "https://example.org/guide" in external
        # External links are listed, never fetched.
        assert not any("example.org" in url for url in canvas.download_log)
        assert not any("example.org" in endpoint for endpoint in canvas.endpoints())

    async def test_request_contract_is_read_only(self, canvas, context_tool):
        await context_tool(course_identifier="1", assignment_id="11")
        assert {method for method, _e, _p in canvas.calls} == {"get"}
        params = dict(next(p for _m, e, p in canvas.calls if e == "/courses/1/assignments/11"))
        assert params["all_dates"] == "true"
        assert set(params["include[]"]) >= {"submission", "checkpoints"}

    async def test_budget_truncates_attachment_text(self, canvas, context_tool):
        text = await context_tool(course_identifier="1", assignment_id="11", max_attachment_chars=20)
        assert "read the rest with extract_file_text(file_id=501, offset=20)" in text

    async def test_attachment_text_can_be_skipped(self, canvas, context_tool):
        text = await context_tool(course_identifier="1", assignment_id="11", include_attachment_text=False)
        assert canvas.download_log == []
        assert "file_id=501" in section(text, "Attachments (3)")

    async def test_missing_assignment(self, canvas, context_tool):
        text = await context_tool(course_identifier="1", assignment_id="999")
        assert text.startswith("Error: could not read assignment 999") and "not found" in text

    @pytest.mark.parametrize("bad", ["11/submissions/5", "abc"])
    async def test_invalid_assignment_id_makes_no_request(self, canvas, context_tool, bad):
        text = await context_tool(course_identifier="1", assignment_id=bad)
        assert text.startswith("Error:") and canvas.calls == []

    async def test_quiz_settings_without_questions(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": "", "submission_types": ["online_quiz"], "quiz_id": 55,
        }
        canvas.routes["/courses/1/quizzes/55"] = {
            "id": 55, "question_count": 10, "points_possible": 20, "time_limit": 30, "allowed_attempts": 1,
            "description": "<p>Closed notes</p>",
        }
        text = await context_tool(course_identifier="1", assignment_id="11")
        quiz = section(text, "Quiz")
        assert "Questions: 10" in quiz and "Time limit: 30 minutes" in quiz and "Closed notes" in quiz
        assert not any("questions" in endpoint for endpoint in canvas.endpoints())

    async def test_discussion_prompt_and_its_attachments(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": "", "submission_types": ["discussion_topic"],
            "discussion_topic": {"id": 40, "title": "Debate", "message": "<p>Argue for or against.</p>",
                                 "require_initial_post": True,
                                 "attachments": [{"id": 501, "display_name": "manual.pdf"}]},
        }
        text = await context_tool(course_identifier="1", assignment_id="11")
        prompt = section(text, "Discussion prompt")
        assert "Argue for or against." in prompt and "must post before" in prompt
        assert "manual.pdf" in section(text, "Attachments (1)")


class TestNoSecretsAndHonestGaps:
    async def test_signed_urls_never_reach_the_output(self, canvas, context_tool):
        signed = "https://canvas.example.test/files/501/download?verifier=SIGNEDSECRET"
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT,
            "description": f'<a href="{signed}">manual</a> <a href="/courses/1/pages/safety-rules?verifier=X2SECRET">p</a>',
            "submission_types": ["discussion_topic"],
            "discussion_topic": {"id": 40, "title": "T", "message": "",
                                 "attachments": [{"id": 501, "display_name": "manual.pdf", "url": signed}]},
        }
        for include in (True, False):
            text = await context_tool(course_identifier="1", assignment_id="11", include_attachment_text=include)
            assert "SECRET" not in text and "verifier" not in text
            assert "https://canvas.example.test/courses/1/files/501" in text

    async def test_malformed_link_does_not_hide_valid_ones(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": '<a href="https://bad:port/x">bad</a><a href="/courses/1/files/501">manual</a>',
        }
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert "manual.pdf" in text and "Lab manual" in text

    async def test_failures_and_omissions_are_both_reported(self, canvas, context_tool):
        canvas.routes["/courses/1"] = http_error(500)
        text = await context_tool(course_identifier="1", assignment_id="11", max_total_chars=10)
        failures = section(text, "Could not retrieve")
        assert "Course name" in failures
        omitted = section(text, "Not included")
        assert "output budget used" in omitted
        assert "Nothing" not in omitted

    async def test_nothing_omitted_only_when_everything_was_read(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT,
            "description": '<a href="/courses/1/files/501">manual</a> <a href="/courses/1/pages/safety-rules">p</a>',
        }
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert section(text, "Not included").strip() == "- Nothing: every referenced resource was read in full."

    async def test_attachments_listed_without_text_are_not_included(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": '<a href="/courses/1/files/501">manual</a>',
        }
        text = await context_tool(course_identifier="1", assignment_id="11", include_attachment_text=False)
        omitted = section(text, "Not included")
        assert "Nothing" not in omitted
        assert "include_attachment_text=false" in omitted and "1 attachment" in omitted

    async def test_truncated_attachment_is_not_included_in_full(self, canvas, context_tool):
        text = await context_tool(course_identifier="1", assignment_id="11", max_attachment_chars=20)
        omitted = section(text, "Not included")
        assert "file_id=501" in omitted and "offset=20" in omitted

    async def test_scanned_attachment_without_ocr_is_not_included(self, canvas, context_tool):
        canvas.add_file(503, fx.scanned_pdf(["Scanned worksheet"]), "scan.pdf",
                        course_id=1, content_type="application/pdf")
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": '<a href="/courses/1/files/503">worksheet</a>',
        }
        text = await context_tool(course_identifier="1", assignment_id="11")  # OCR_BACKEND=off
        omitted = section(text, "Not included")
        assert "file_id=503" in omitted and "not extracted" in omitted

    async def test_external_links_are_reported_and_counted_beyond_the_listing_limit(self, canvas, context_tool):
        links = "".join(f'<a href="https://example.org/{n}">x</a>' for n in range(60))
        canvas.routes["/courses/1/assignments/11"] = {**ASSIGNMENT, "description": links}
        text = await context_tool(course_identifier="1", assignment_id="11")
        listed = section(text, "Links to other sites (not opened by this tool)")
        assert "https://example.org/49" in listed and "https://example.org/50" not in listed
        assert "10 more" in listed
        omitted = section(text, "Not included")
        assert "60 link(s) to other sites" in omitted and "10 not listed" in omitted

    async def test_quiz_questions_are_not_included(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": "", "submission_types": ["online_quiz"], "quiz_id": 55,
        }
        canvas.routes["/courses/1/quizzes/55"] = {"id": 55, "question_count": 10}
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert "Quiz questions" in section(text, "Not included")

    async def test_unreadable_quiz_id_is_reported(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": "", "submission_types": ["online_quiz"], "quiz_id": "55/questions",
        }
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert "Quiz settings" in section(text, "Could not retrieve")
        assert not any("quizzes" in endpoint for endpoint in canvas.endpoints())

    async def test_unexpected_module_placement_response_is_reported(self, canvas, context_tool):
        canvas.routes["/courses/1/module_item_sequence"] = ["not", "an", "object"]
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert "Module placement" in section(text, "Could not retrieve")

    async def test_a_failure_never_comes_with_read_in_full(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": '<a href="/courses/1/files/777">answer key</a>',
        }
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert "file_id=777" in section(text, "Could not retrieve")
        omitted = section(text, "Not included")
        assert "every referenced resource was read in full" not in omitted
        assert "not listed under Could not retrieve" in omitted

    async def test_linked_lookups_are_summaries_not_full_reads(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {
            **ASSIGNMENT, "description": '<a href="/courses/1/assignments/12">reading quiz</a>',
        }
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert "Reading Quiz" in section(text, "Linked Canvas resources")
        omitted = section(text, "Not included")
        assert "Linked assignment 12: title and due date only" in omitted
        assert "read in full" not in omitted

    async def test_links_beyond_the_parser_limit_are_reported(self, canvas, context_tool):
        links = "".join(f'<a href="/courses/1/assignments/{n}">a</a>' for n in range(1000, 1201))
        canvas.routes["/courses/1/assignments/11"] = {**ASSIGNMENT, "description": links}
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert "Links after the first 200 in the instructions: not examined" in section(text, "Not included")

    async def test_rubric_attached_but_not_returned(self, canvas, context_tool):
        canvas.routes["/courses/1/assignments/11"] = {**ASSIGNMENT, "rubric": None}
        text = await context_tool(course_identifier="1", assignment_id="11")
        assert "Canvas did not return its criteria" in section(text, "Rubric")
        assert "Rubric:" in section(text, "Could not retrieve")
