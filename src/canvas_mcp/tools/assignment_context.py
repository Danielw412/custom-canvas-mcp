"""get_assignment_context: everything needed to understand one assignment.

One call gathers, with the caller's own token and in parallel where possible:

- the assignment (instructions, every date Canvas reports incl. section dates
  and checkpoints, submission types, allowed extensions and attempts, points,
  grading type, group and peer-review settings, lock state);
- the caller's own submission state (students; nothing for staff);
- the rubric attached to the assignment;
- quiz settings for quiz assignments and the prompt of a graded discussion;
- where the assignment sits in the course modules (previous/next item);
- every link in the instructions: Canvas files are downloaded and their text
  extracted (OCR when needed, within a budget), Canvas pages are read,
  assignments/quizzes/discussions are looked up, and links to other sites are
  listed but never opened.

Each section names its source, and anything that could not be read is listed
under "Could not retrieve" with the reason, so a gap is never silent. All
Canvas-authored text is fenced as untrusted content. The tool never submits or
changes anything; submitting stays with the existing submit tools and their
confirmation step.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from ..core.cache import resolve_numeric_course_id
from ..core.canvas_files import (
    canvas_web_base,
    explain_canvas_error,
    file_html_url,
)
from ..core.canvas_links import MAX_LINKS, CanvasLink, extract_links_checked
from ..core.client import make_canvas_request
from ..core.config import get_config
from ..core.dates import format_date
from ..core.documents import (
    KIND_LABELS,
    VALID_OCR_MODES,
    combined_text,
    format_ranges,
    window,
)
from ..core.html import strip_html_tags
from ..core.raw_dates import CHECKPOINTED_NOTE, assignment_raw_dates, render_raw_dates
from ..core.tool_results import FULL_CONTENT_TOOL_META
from ..core.untrusted_content import fence_untrusted, fence_untrusted_inline
from ..core.validation import (
    coerce_canvas_id,
    numeric_id_error,
    path_segment_error,
    validate_params,
)
from .documents import DocumentToolError, read_file_text

MAX_ATTACHMENTS = 10
MAX_LINKED_PAGES = 5
MAX_LINKED_LOOKUPS = 10
MAX_EXTERNAL_LINKS = 50
LINKED_PAGE_CHARS = 4000
ATTACHMENT_OCR_PAGES = 5
SUBMISSION_TYPE_LABELS = {
    "online_upload": "file upload",
    "online_text_entry": "text entry",
    "online_url": "website URL",
    "media_recording": "media recording",
    "student_annotation": "annotate a document",
    "online_quiz": "quiz",
    "discussion_topic": "discussion post",
    "external_tool": "external tool",
    "on_paper": "on paper (not submitted online)",
    "none": "no submission",
    "not_graded": "not graded",
    "wiki_page": "page",
    "basic_lti_launch": "external tool",
}


@dataclass
class Context:
    """Collected sections and failures for one call."""

    sources: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def failed(self, what: str, error: Any) -> None:
        self.failures.append(explain_canvas_error(error, what))


def _checked(context: Context, what: str, endpoint: str, response: Any) -> dict[str, Any] | None:
    """Record a single-object read as a source, or its failure with a reason."""
    if isinstance(response, dict) and "error" in response:
        context.failed(what, response["error"])
        return None
    if not isinstance(response, dict):
        context.failures.append(f"{what}: unexpected response from Canvas.")
        return None
    context.sources.append(f"{what}: GET /api/v1{endpoint}")
    return response


def _yes(value: Any) -> str:
    return "yes" if value else "no"


def _deadline_lines(assignment: dict[str, Any]) -> list[str]:
    lines = [
        f"Due: {format_date(assignment.get('due_at')) if assignment.get('due_at') else 'no due date'}",
        f"Available from: {format_date(assignment.get('unlock_at')) if assignment.get('unlock_at') else 'no start restriction'}",
        f"Available until: {format_date(assignment.get('lock_at')) if assignment.get('lock_at') else 'no end restriction'}",
    ]
    all_dates = assignment.get("all_dates")
    if isinstance(all_dates, list) and len(all_dates) > 1:
        lines.append("Dates differ by section or group (the one that applies to you is shown above when Canvas knows it):")
        for entry in all_dates[:20]:
            if not isinstance(entry, dict):
                continue
            label = "Everyone else" if entry.get("base") else fence_untrusted_inline(entry.get("title") or "override", "section or group name")
            lines.append(
                f"  - {label}: due {format_date(entry.get('due_at')) if entry.get('due_at') else 'none'}"
                f", from {format_date(entry.get('unlock_at')) if entry.get('unlock_at') else 'any time'}"
                f", until {format_date(entry.get('lock_at')) if entry.get('lock_at') else 'no limit'}"
            )
    checkpoints = assignment.get("checkpoints")
    if isinstance(checkpoints, list) and checkpoints:
        lines.append(CHECKPOINTED_NOTE)
        for checkpoint in checkpoints:
            if isinstance(checkpoint, dict):
                tag = {"reply_to_topic": "Initial post", "reply_to_entry": "Replies"}.get(str(checkpoint.get("tag")), str(checkpoint.get("tag")))
                lines.append(f"  - {tag}: due {format_date(checkpoint.get('due_at')) if checkpoint.get('due_at') else 'none'}")
    if assignment.get("locked_for_user"):
        explanation = strip_html_tags(assignment.get("lock_explanation") or "") or "locked"
        lines.append(f"Locked for you: yes — {fence_untrusted_inline(explanation, 'lock explanation')}")
    else:
        lines.append("Locked for you: no")
    return lines


def _requirement_lines(assignment: dict[str, Any]) -> list[str]:
    types = [SUBMISSION_TYPE_LABELS.get(str(t), str(t)) for t in assignment.get("submission_types") or []]
    lines = [f"Submission types: {', '.join(types) if types else 'not specified'}"]
    extensions = assignment.get("allowed_extensions")
    if extensions:
        lines.append(f"Allowed file types: {', '.join(str(e) for e in extensions)}")
    attempts = assignment.get("allowed_attempts")
    if attempts not in (None, -1):
        lines.append(f"Allowed attempts: {attempts}")
    else:
        lines.append("Allowed attempts: unlimited")
    lines.append(
        f"Points possible: {assignment.get('points_possible', 'n/a')} | Grading type: {assignment.get('grading_type', 'n/a')}"
    )
    if assignment.get("omit_from_final_grade"):
        lines.append("Does not count toward the final grade.")
    if assignment.get("group_category_id"):
        lines.append(
            "Group assignment: yes"
            + (" (graded individually)" if assignment.get("grade_group_students_individually") else "")
        )
    if assignment.get("peer_reviews"):
        count = assignment.get("peer_review_count")
        due = assignment.get("peer_reviews_assign_at")
        lines.append(
            "Peer reviews: yes"
            + (f", {count} per student" if count else "")
            + (f", assigned {format_date(due)}" if due else "")
        )
    if assignment.get("anonymous_grading") or assignment.get("anonymous_submissions"):
        lines.append("Anonymous grading: yes")
    if "can_submit" in assignment:
        lines.append(f"Canvas says you can submit now: {_yes(assignment.get('can_submit'))}")
    tool = assignment.get("external_tool_tag_attributes")
    if isinstance(tool, dict) and tool.get("url"):
        lines.append(f"External tool (opened in Canvas, not by this server): {tool['url']}")
    if not assignment.get("published", True):
        lines.append("Published: no")
    return lines


def _submission_lines(submission: Any) -> list[str]:
    if not isinstance(submission, dict) or not submission:
        return ["No submission record for you (staff view, or Canvas returned none)."]
    state = submission.get("workflow_state", "unknown")
    lines = [f"State: {state}"]
    if submission.get("submitted_at"):
        lines.append(f"Submitted: {format_date(submission['submitted_at'])} (attempt {submission.get('attempt') or 1})")
    else:
        lines.append("Submitted: not yet")
    flags = [name for name in ("late", "missing", "excused") if submission.get(name)]
    if flags:
        lines.append(f"Flags: {', '.join(flags)}")
    if submission.get("score") is not None and submission.get("posted_at", True) is not None:
        lines.append(f"Score: {submission.get('score')} (grade {submission.get('grade')})")
    if submission.get("submission_type"):
        lines.append(f"Submitted as: {SUBMISSION_TYPE_LABELS.get(submission['submission_type'], submission['submission_type'])}")
    return lines


def _rubric_text(assignment: dict[str, Any]) -> str | None:
    rubric = assignment.get("rubric")
    if not isinstance(rubric, list) or not rubric:
        return None
    settings = assignment.get("rubric_settings") or {}
    lines = []
    if isinstance(settings, dict) and (settings.get("title") or settings.get("points_possible") is not None):
        lines.append(f"Rubric: {settings.get('title') or 'untitled'} ({settings.get('points_possible', '?')} points)")
    for criterion in rubric:
        if not isinstance(criterion, dict):
            continue
        header = f"- {criterion.get('description') or 'Criterion'} ({criterion.get('points', '?')} pts)"
        if criterion.get("criterion_use_range"):
            header += " [range]"
        lines.append(header)
        long_description = strip_html_tags(criterion.get("long_description") or "")
        if long_description:
            lines.append(f"  {long_description}")
        for rating in criterion.get("ratings") or []:
            if isinstance(rating, dict):
                detail = strip_html_tags(rating.get("long_description") or "")
                lines.append(
                    f"  * {rating.get('description') or 'Rating'}: {rating.get('points', '?')} pts"
                    + (f" — {detail}" if detail else "")
                )
    if assignment.get("use_rubric_for_grading"):
        lines.append("The rubric is used for grading.")
    return "\n".join(lines)


async def _module_lines(context: Context, course_id: str, assignment_id: str) -> list[str]:
    response = await make_canvas_request(
        "get", f"/courses/{course_id}/module_item_sequence",
        params={"asset_type": "Assignment", "asset_id": assignment_id},
    )
    if isinstance(response, dict) and "error" in response:
        context.failed("Module placement", response["error"])
        return []
    if not isinstance(response, dict):
        context.failures.append("Module placement: unexpected response from Canvas.")
        return []
    context.sources.append(f"Module placement: GET /api/v1/courses/{course_id}/module_item_sequence")
    modules = {str(m.get("id")): m for m in response.get("modules") or [] if isinstance(m, dict)}
    lines = []
    for entry in response.get("items") or []:
        if not isinstance(entry, dict):
            continue
        current = entry.get("current") or {}
        module = modules.get(str(current.get("module_id")), {})
        name = module.get("name") or f"module {current.get('module_id')}"
        lines.append(f"Module: {fence_untrusted_inline(name, 'module name')}")
        for label in ("prev", "next"):
            neighbor = entry.get(label)
            if isinstance(neighbor, dict):
                title = neighbor.get("title") or "untitled"
                lines.append(
                    f"  {'Previous' if label == 'prev' else 'Next'} item: "
                    f"{fence_untrusted_inline(title, 'module item title')} ({neighbor.get('type', '')}) {neighbor.get('html_url', '')}".rstrip()
                )
    if not lines:
        lines.append("Not placed in any module.")
    return lines


async def _quiz_lines(context: Context, course_id: str, quiz_id: Any) -> list[str]:
    quiz_id = str(quiz_id)
    if numeric_id_error(quiz_id=quiz_id):
        context.failures.append("Quiz settings: Canvas returned an invalid quiz ID for this assignment.")
        return []
    quiz = _checked(
        context, "Quiz settings", f"/courses/{course_id}/quizzes/{quiz_id}",
        await make_canvas_request("get", f"/courses/{course_id}/quizzes/{quiz_id}"),
    )
    if quiz is None:
        return []
    lines = [
        f"Quiz ID: {quiz_id} | Questions: {quiz.get('question_count', '?')} | Points: {quiz.get('points_possible', '?')}",
        f"Time limit: {str(quiz.get('time_limit')) + ' minutes' if quiz.get('time_limit') else 'none'}"
        f" | Allowed attempts: {'unlimited' if quiz.get('allowed_attempts') in (-1, None) else quiz.get('allowed_attempts')}",
    ]
    if quiz.get("one_question_at_a_time"):
        lines.append("One question at a time" + ("; no going back" if quiz.get("cant_go_back") else ""))
    if quiz.get("access_code"):
        lines.append("Requires an access code.")
    description = strip_html_tags(quiz.get("description") or "")
    if description:
        lines.append("Quiz instructions:\n" + fence_untrusted(description, "quiz instructions"))
    lines.append("(Questions are not read by this tool.)")
    context.skipped.append(f"Quiz questions (quiz_id={quiz_id}): not read by this tool")
    return lines


async def _attachment_section(
    context: Context, links: list[CanvasLink], course_id: str, *, include_text: bool,
    per_file_chars: int, budget: list[int], ocr: str,
) -> list[str]:
    files = [link for link in links if link.kind == "file" and link.object_id]
    if not files:
        return []
    lines = [f"## Attachments ({len(files)})"]
    for link in files[:MAX_ATTACHMENTS]:
        file_course = link.course_id or course_id
        label = fence_untrusted_inline(link.text or f"file {link.object_id}", "link text")
        file_url = file_html_url(str(link.object_id), file_course)
        if not include_text:
            lines.append(f"- {label}: file_id={link.object_id} {file_url}")
            continue
        if budget[0] <= 0:
            lines.append(f"- {label}: file_id={link.object_id} {file_url} (text not included: output budget used)")
            context.skipped.append(
                f"Attachment {label} (file_id={link.object_id}): text not included, output budget "
                "used; read it with extract_file_text"
            )
            continue
        try:
            file, extraction = await read_file_text(
                str(link.object_id), file_course, ocr=ocr, ocr_budget=min(ATTACHMENT_OCR_PAGES, get_config().ocr_max_pages),
            )
        except DocumentToolError as exc:
            context.failures.append(f"Attachment {label} (file_id={link.object_id}): {exc}")
            continue
        context.sources.append(f"Attachment file_id={file.file_id}: GET /api/v1/{'courses/' + file_course + '/' if file_course else ''}files/{file.file_id} + download")
        text, starts = combined_text(extraction)
        allowance = min(per_file_chars, budget[0])
        cut = window(text, starts, 0, allowance)
        budget[0] -= len(cut.text)
        units = ""
        if extraction.unit and extraction.total_units is not None:
            units = f", {extraction.total_units}{'' if extraction.total_known else '+'} {extraction.unit}(s)"
        lines.append(
            f"### {fence_untrusted_inline(file.display_name, 'file name')} "
            f"(file_id={file.file_id}, {KIND_LABELS.get(extraction.kind, extraction.kind)}{units})"
        )
        lines.append(f"Link: {file.html_url}")
        if extraction.ocr_pages:
            lines.append(f"OCR ({extraction.ocr_backend}) used on {extraction.unit or 'page'}(s) {format_ranges(sorted(extraction.ocr_pages))}.")
        for note in extraction.notes:
            lines.append(f"Note: {note}")
        if cut.end < cut.total:
            lines.append(
                f"Showing characters 0-{cut.end} of {cut.total}; read the rest with "
                f"extract_file_text(file_id={file.file_id}, offset={cut.end})."
            )
        lines.append(fence_untrusted(cut.text or "[no text found]", "attachment text"))
        if cut.end < cut.total:
            context.skipped.append(
                f"Attachment {label} (file_id={file.file_id}): only characters 0-{cut.end} of {cut.total} "
                f"shown; read the rest with extract_file_text(file_id={file.file_id}, offset={cut.end})"
            )
        if extraction.incomplete:
            context.skipped.append(
                f"Attachment {label} (file_id={file.file_id}): part of the file was not extracted "
                "(see its notes above)"
            )
    if not include_text:
        context.skipped.append(
            f"Text of the {len(files[:MAX_ATTACHMENTS])} attachment(s) listed above: not extracted "
            "(include_attachment_text=false); read it with extract_file_text"
        )
    for link in files[MAX_ATTACHMENTS:]:
        context.skipped.append(
            f"Attachment file_id={link.object_id}: not opened (limit of {MAX_ATTACHMENTS} per call); "
            "use extract_file_text"
        )
    if len(files) > MAX_ATTACHMENTS:
        lines.append(f"({len(files) - MAX_ATTACHMENTS} more attachment link(s) not opened; see Not included.)")
    return lines


async def _linked_section(context: Context, links: list[CanvasLink], budget: list[int]) -> list[str]:
    lines: list[str] = []
    pages = [link for link in links if link.kind == "page"]
    lookups = [link for link in links if link.kind in ("assignment", "quiz", "discussion")]
    others = [link for link in links if link.kind in ("module", "module_item", "other_canvas")]
    summarized: list[str] = []

    async def read_page(link: CanvasLink) -> str | None:
        slug = link.object_id or ""
        if path_segment_error("page", slug):
            context.failures.append(f"Linked page {link.url}: the link is not a valid page address.")
            return None
        page = _checked(
            context, f"Linked page '{slug}'", f"/courses/{link.course_id}/pages/{slug}",
            await make_canvas_request("get", f"/courses/{link.course_id}/pages/{slug}"),
        )
        if page is None:
            return None
        body = strip_html_tags(page.get("body") or "")
        allowance = max(0, min(LINKED_PAGE_CHARS, budget[0]))
        excerpt = body[:allowance]
        budget[0] -= len(excerpt)
        if len(body) > len(excerpt):
            context.skipped.append(
                f"Linked page '{slug}': only the first {len(excerpt)} of {len(body)} characters "
                "shown; read it with get_page_content"
            )
        more = f"\n[{len(body) - len(excerpt)} more characters; use get_page_content]" if len(body) > len(excerpt) else ""
        return (
            f"- [page] {fence_untrusted_inline(page.get('title') or slug, 'page title')} "
            f"(course_id={link.course_id}, page_url={page.get('url') or slug}) {page.get('html_url') or link.url}\n"
            + (fence_untrusted(excerpt + more, "linked page") if excerpt else "  (page body not included: output budget used)")
        )

    async def look_up(link: CanvasLink) -> str | None:
        course, object_id = link.course_id, link.object_id
        if link.kind == "assignment":
            path = f"/courses/{course}/assignments/{object_id}"
            response = await make_canvas_request("get", f"/courses/{course}/assignments/{object_id}")
        elif link.kind == "quiz":
            path = f"/courses/{course}/quizzes/{object_id}"
            response = await make_canvas_request("get", f"/courses/{course}/quizzes/{object_id}")
        else:
            path = f"/courses/{course}/discussion_topics/{object_id}"
            response = await make_canvas_request("get", f"/courses/{course}/discussion_topics/{object_id}")
        record = _checked(context, f"Linked {link.kind} {object_id}", path, response)
        if record is None:
            return None
        summarized.append(f"{link.kind} {object_id}")
        title = record.get("name") or record.get("title") or f"{link.kind} {link.object_id}"
        due = record.get("due_at")
        return (
            f"- [{link.kind}] {fence_untrusted_inline(title, link.kind + ' title')} "
            f"(course_id={link.course_id}, {link.kind}_id={link.object_id})"
            + (f", due {format_date(due)}" if due else "")
            + f" {record.get('html_url') or link.url}"
        )

    results = await asyncio.gather(
        *(read_page(link) for link in pages[:MAX_LINKED_PAGES]),
        *(look_up(link) for link in lookups[:MAX_LINKED_LOOKUPS]),
    )
    found = [line for line in results if line]
    if summarized:
        context.skipped.append(
            f"Linked {', '.join(summarized)}: title and due date only (read an assignment with "
            "get_assignment_context, or open the link)"
        )
    for link in pages[MAX_LINKED_PAGES:] + lookups[MAX_LINKED_LOOKUPS:]:
        found.append(f"- [{link.kind}] {link.url} (not opened: link limit)")
        context.skipped.append(f"Linked {link.kind} {link.url}: not opened (per-call link limit)")
    for link in others:
        text = fence_untrusted_inline(link.text, "link text") + " " if link.text else ""
        found.append(f"- [{link.kind.replace('_', ' ')}] {text}{link.url}")
    if others:
        context.skipped.append(
            f"{len(others)} link(s) to modules or other Canvas pages were listed, not opened "
            "(use list_module_items or the URL)"
        )
    if found:
        lines.append("## Linked Canvas resources")
        lines.extend(found)
    return lines


def register_assignment_context_tools(mcp: FastMCP) -> None:
    """Register get_assignment_context (all roles)."""

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True), meta=FULL_CONTENT_TOOL_META)
    @validate_params
    async def get_assignment_context(
        course_identifier: str | int,
        assignment_id: str | int,
        include_attachment_text: bool = True,
        max_attachment_chars: int = 8000,
        max_total_chars: int = 60000,
        ocr: str = "auto",
    ) -> str:
        """Everything needed to understand an assignment, in one call.

        Instructions, all deadlines (section dates, checkpoints, availability
        window, lock state), submission requirements (types, file extensions,
        attempts, points, group and peer-review settings), your submission
        status, the rubric, quiz settings or discussion prompt, module
        placement, the text of attached/linked files (with OCR for scans),
        linked Canvas pages, assignments, quizzes and discussions, and links to
        other sites (listed, not opened). Ends with the sources used and a
        "Could not retrieve" list of anything that failed, with reasons.

        Args:
            course_identifier: Course code or Canvas ID.
            assignment_id: Canvas assignment ID.
            include_attachment_text: Extract the text of linked files (default True).
            max_attachment_chars: Characters of text per attachment (default 8000).
            max_total_chars: Budget for attachment and linked-page text together
                (default 60000; the instructions themselves are always complete).
            ocr: For attachments: "auto" (OCR scanned pages, up to 5 per file;
                default), "force", or "off".
        """
        if id_error := numeric_id_error(assignment_id=assignment_id):
            return id_error
        if ocr not in VALID_OCR_MODES:
            return f"Error: ocr must be one of auto, force, off (got {ocr!r})."
        if max_attachment_chars <= 0 or max_total_chars <= 0:
            return "Error: max_attachment_chars and max_total_chars must be positive."
        course_id, course_error = await resolve_numeric_course_id(course_identifier)
        if course_id is None:
            return f"Error: {course_error}"
        assignment_id = str(assignment_id).strip()
        context = Context()

        assignment_task = make_canvas_request(
            "get", f"/courses/{course_id}/assignments/{assignment_id}",
            params={"all_dates": "true", "include[]": ["submission", "checkpoints", "can_submit"]},
        )
        course_task = make_canvas_request("get", f"/courses/{course_id}")
        module_task = _module_lines(context, course_id, assignment_id)
        assignment_response, course, module_lines = await asyncio.gather(assignment_task, course_task, module_task)
        assignment = _checked(
            context, "Assignment", f"/courses/{course_id}/assignments/{assignment_id}", assignment_response
        )
        if assignment is None:
            reasons = "; ".join(context.failures) or "unknown error"
            return f"Error: could not read assignment {assignment_id} in course {course_id}: {reasons}"

        course_label = course_id
        if isinstance(course, dict) and "error" not in course:
            course_label = f"{course.get('course_code') or course_id} — {course.get('name') or ''}".rstrip(" —")
        else:
            context.failed("Course name", course.get("error") if isinstance(course, dict) else course)

        origin = canvas_web_base()
        description_html = assignment.get("description") or ""
        links, links_cut = extract_links_checked(description_html, origin)
        topic = assignment.get("discussion_topic") if isinstance(assignment.get("discussion_topic"), dict) else None
        if topic:
            topic_links, topic_cut = extract_links_checked(topic.get("message"), origin)
            links += [link for link in topic_links if link not in links]
            links_cut = links_cut or topic_cut
            for attachment in topic.get("attachments") or []:
                if isinstance(attachment, dict) and attachment.get("id") is not None:
                    attachment_id = coerce_canvas_id(attachment["id"])
                    if attachment_id is None:
                        continue
                    # Never Canvas's own "url": it is a signed download link.
                    links.append(CanvasLink(
                        kind="file", url=file_html_url(attachment_id, course_id),
                        text=str(attachment.get("display_name") or ""),
                        course_id=course_id, object_id=attachment_id,
                    ))
        if links_cut:
            context.skipped.append(
                f"Links after the first {MAX_LINKS} in the instructions: not examined "
                "(open the assignment in Canvas for the rest)"
            )

        name = assignment.get("name") or f"Assignment {assignment_id}"
        out = [
            f"# Assignment context: {fence_untrusted_inline(name, 'assignment name')}",
            f"Course: {fence_untrusted_inline(course_label, 'course name')} (course_id={course_id}) | assignment_id={assignment_id}",
            f"Link: {assignment.get('html_url') or f'{origin}/courses/{course_id}/assignments/{assignment_id}'}",
            "",
            "## Deadlines",
            *_deadline_lines(assignment),
            "",
            "## Submission requirements",
            *_requirement_lines(assignment),
            "",
            "## Your submission",
            *_submission_lines(assignment.get("submission")),
            "",
            "## Instructions",
            fence_untrusted(strip_html_tags(description_html) or "[no instructions in the assignment description]", "assignment instructions"),
        ]
        rubric = _rubric_text(assignment)
        if rubric:
            rubric_section = fence_untrusted(rubric, "rubric")
        elif assignment.get("use_rubric_for_grading") or assignment.get("rubric_settings"):
            rubric_section = "A rubric is attached, but Canvas did not return its criteria."
            context.failures.append("Rubric: attached to the assignment but its criteria were not returned to you.")
        else:
            rubric_section = "No rubric is attached to this assignment."
        out += ["", "## Rubric", rubric_section]

        submission_types = assignment.get("submission_types") or []
        if "online_quiz" in submission_types and assignment.get("quiz_id"):
            quiz_lines = await _quiz_lines(context, course_id, assignment["quiz_id"])
            if quiz_lines:
                out += ["", "## Quiz", *quiz_lines]
        if topic:
            out += [
                "", "## Discussion prompt",
                f"Topic: {fence_untrusted_inline(topic.get('title') or '', 'discussion title')} (topic_id={topic.get('id')}) {topic.get('html_url') or ''}".rstrip(),
            ]
            if topic.get("require_initial_post"):
                out.append("You must post before you can see other replies.")
            out.append(fence_untrusted(strip_html_tags(topic.get("message") or "") or "[empty prompt]", "discussion prompt"))

        out += ["", "## Module placement", *(module_lines or ["Unknown (see Could not retrieve)."])]

        budget = [max_total_chars]
        attachment_lines = await _attachment_section(
            context, links, course_id, include_text=include_attachment_text,
            per_file_chars=max_attachment_chars, budget=budget, ocr=ocr,
        )
        if attachment_lines:
            out += ["", *attachment_lines]
        linked_lines = await _linked_section(context, links, budget)
        if linked_lines:
            out += ["", *linked_lines]
        external = [link for link in links if link.kind == "external"]
        if external:
            out += ["", "## Links to other sites (not opened by this tool)"]
            for link in external[:MAX_EXTERNAL_LINKS]:
                text = fence_untrusted_inline(link.text, "link text") + " " if link.text else ""
                out.append(f"- {text}{link.url}")
            unlisted = len(external) - MAX_EXTERNAL_LINKS
            if unlisted > 0:
                out.append(f"({unlisted} more not listed.)")
            context.skipped.append(
                f"{len(external)} link(s) to other sites: listed, not opened"
                + (f"; {unlisted} not listed (limit {MAX_EXTERNAL_LINKS})" if unlisted > 0 else "")
            )

        out += ["", "## Exact dates (as Canvas returned them)", render_raw_dates(assignment_raw_dates(assignment)).strip()]
        out += ["", "## Sources", *(f"- {source}" for source in dict.fromkeys(context.sources))]
        out += ["", "## Could not retrieve"]
        out += [f"- {failure}" for failure in context.failures] or ["- Nothing failed."]
        out += ["", "## Not included"]
        if context.skipped:
            out += [f"- {item}" for item in context.skipped]
        elif context.failures:
            out.append("- Nothing else: every reference not listed under Could not retrieve was read in full.")
        else:
            out.append("- Nothing: every referenced resource was read in full.")
        return "\n".join(out)
