"""Link classification: Canvas objects become typed references; other hosts stay external."""

from canvas_mcp.core.canvas_links import (
    classify_url,
    extract_links,
    extract_links_checked,
    linked_file_ids,
)

ORIGIN = "https://canvas.example.test"


def test_classifies_canvas_object_links():
    cases = {
        "/courses/1/files/22/download?wrap=1": ("file", "1", "22"),
        "https://canvas.example.test/courses/1/files/22": ("file", "1", "22"),
        "/api/v1/courses/1/files/22": ("file", "1", "22"),
        "/files/23/preview": ("file", None, "23"),
        "/users/5/files/24/preview?verifier=x": ("file", None, "24"),
        "/courses/1/pages/lab-safety": ("page", "1", "lab-safety"),
        "/courses/1/wiki/old-style": ("page", "1", "old-style"),
        "/courses/1/assignments/7": ("assignment", "1", "7"),
        "/courses/1/quizzes/8": ("quiz", "1", "8"),
        "/courses/1/discussion_topics/9": ("discussion", "1", "9"),
        "/courses/1/modules/items/10": ("module_item", "1", "10"),
        "/courses/1/modules/11": ("module", "1", "11"),
    }
    for url, (kind, course, object_id) in cases.items():
        link = classify_url(url, ORIGIN)
        assert (link.kind, link.course_id, link.object_id) == (kind, course, object_id), url


def test_other_hosts_and_schemes():
    assert classify_url("https://example.org/a", ORIGIN).kind == "external"
    assert classify_url("http://canvas.example.test/courses/1/files/2", ORIGIN).kind == "external"
    assert classify_url("https://canvas.example.test:8443/courses/1/files/2", ORIGIN).kind == "external"
    assert classify_url("https://canvas.example.test/calendar", ORIGIN).kind == "other_canvas"
    for ignored in ("#top", "mailto:a@b.c", "javascript:alert(1)", "data:text/html,x", ""):
        assert classify_url(ignored, ORIGIN) is None


def test_extract_links_reads_anchor_text_and_dedupes():
    html = (
        '<p><a href="/courses/1/files/22/download">Lab <b>manual</b></a>'
        '<img src="/courses/1/files/22/preview" alt="manual image">'
        '<a href="https://example.org/x" title="Guide">here</a>'
        '<iframe data-api-endpoint="https://canvas.example.test/api/v1/courses/1/pages/p1"></iframe></p>'
    )
    links = extract_links(html, ORIGIN)
    kinds = [(link.kind, link.object_id, link.text) for link in links]
    assert ("file", "22", "Lab manual") in kinds
    assert ("external", None, "here") in kinds
    assert ("page", "p1", "") in kinds
    assert len([k for k in kinds if k[0] == "file"]) == 1
    assert linked_file_ids(html, ORIGIN) == ["22"]


def test_entities_in_attributes_are_decoded():
    links = extract_links('<a href="/courses/1/files/22?a=1&amp;b=2">x</a>', ORIGIN)
    assert links[0].object_id == "22"


def test_link_count_is_bounded():
    html = "".join(f'<a href="https://example.org/{n}">x</a>' for n in range(500))
    assert len(extract_links(html, ORIGIN)) == 200


def test_bounded_extraction_says_when_links_were_left_out():
    over = "".join(f'<a href="https://example.org/{n}">x</a>' for n in range(201))
    links, cut = extract_links_checked(over, ORIGIN)
    assert len(links) == 200 and cut
    # Exactly at the limit, or repeats of links already kept, are not a cut.
    exact = "".join(f'<a href="https://example.org/{n}">x</a>' for n in range(200))
    assert extract_links_checked(exact, ORIGIN) == (extract_links(exact, ORIGIN), False)
    assert extract_links_checked(exact + '<a href="https://example.org/5">again</a>', ORIGIN)[1] is False


def test_canvas_links_lose_their_query_and_malformed_links_are_skipped():
    link = classify_url("/courses/1/files/22/download?verifier=SECRET#x", ORIGIN)
    assert link.url == "https://canvas.example.test/courses/1/files/22/download"
    assert classify_url("https://canvas.example.test:notaport/x", ORIGIN) is None
    links = extract_links('<a href="http://[::1">x</a><a href="/courses/1/files/5">ok</a>', ORIGIN)
    assert [link.object_id for link in links] == ["5"]
