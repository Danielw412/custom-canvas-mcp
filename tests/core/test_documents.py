"""Document engine: type detection, page ranges, extraction, OCR fallback, rendering, limits.

Everything here runs the real parsers (pypdfium2, python-docx, python-pptx,
openpyxl, Pillow) on documents generated in memory by
tests/tools/document_fixtures.py. OCR is replaced by a fake backend except in
the one test that exercises a real engine (skipped when none is installed).
"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import document_fixtures as fx  # noqa: E402

from canvas_mcp.core import documents as d  # noqa: E402
from canvas_mcp.core import ocr as ocr_engine  # noqa: E402


@pytest.fixture
def fake_ocr(monkeypatch):
    """Replace the OCR backend with a deterministic fake that records calls."""
    calls: list[tuple[int, int]] = []

    def fake(image):
        calls.append(image.size)
        return ocr_engine.OcrText(text=f"OCR TEXT {len(calls)} recognized words here", backend="fake")

    monkeypatch.setattr(ocr_engine, "resolve_backend", lambda: "fake")
    monkeypatch.setattr(ocr_engine, "ocr_image", fake)
    return calls


@pytest.fixture
def no_ocr(monkeypatch):
    monkeypatch.setattr(ocr_engine, "resolve_backend", lambda: None)
    monkeypatch.setattr(ocr_engine, "unavailable_reason", lambda: "No OCR engine is installed.")


# ---------------------------------------------------------------------------
# Type detection
# ---------------------------------------------------------------------------

class TestDetectKind:
    def test_magic_bytes_beat_uploader_content_type(self):
        pdf = fx.text_pdf([["hello"]])
        assert d.detect_kind(pdf, "text/plain", "notes.txt") == "pdf"

    @pytest.mark.parametrize(
        ("builder", "kind"),
        [(fx.docx_bytes, "docx"), (fx.pptx_bytes, "pptx"), (fx.xlsx_bytes, "xlsx")],
    )
    def test_office_formats_by_archive_contents(self, builder, kind):
        assert d.detect_kind(builder(), "application/octet-stream", "file.bin") == kind

    def test_image(self):
        assert d.detect_kind(fx.text_image(["x"]), None, None) == "image"

    def test_html_by_sniffing_and_extension(self):
        assert d.detect_kind(b"<!DOCTYPE html><p>x</p>", None, "page") == "html"
        assert d.detect_kind(b"<p>x</p>", None, "page.htm") == "html"

    def test_plain_text(self):
        assert d.detect_kind(b"just text\nmore", "text/plain", "a.txt") == "text"

    def test_legacy_office_refused_with_explanation(self):
        ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600
        with pytest.raises(d.UnsupportedDocumentError, match="Legacy DOC"):
            d.detect_kind(ole, "application/msword", "essay.doc")

    def test_non_office_zip_refused(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("readme.txt", "hi")
        with pytest.raises(d.UnsupportedDocumentError, match="zip archive"):
            d.detect_kind(buffer.getvalue(), "application/zip", "a.zip")

    def test_binary_refused(self):
        with pytest.raises(d.UnsupportedDocumentError):
            d.detect_kind(b"\x00\x01\x02binary\xff\xfe" * 50, "application/octet-stream", "blob.bin")


# ---------------------------------------------------------------------------
# Page ranges and windows
# ---------------------------------------------------------------------------

class TestPageRanges:
    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            (None, [1, 2, 3, 4, 5]),
            ("all", [1, 2, 3, 4, 5]),
            ("2", [2]),
            ("1-3", [1, 2, 3]),
            ("4-", [4, 5]),
            ("-2", [1, 2]),
            ("5,1,3", [1, 3, 5]),
            (" 2 - 3 , 2 ", [2, 3]),
        ],
    )
    def test_valid_specs(self, spec, expected):
        assert d.parse_page_ranges(spec, 5)[0] == expected

    def test_numbers_past_the_end_are_clamped_with_a_note(self):
        numbers, notes = d.parse_page_ranges("4-9", 5)
        assert numbers == [4, 5]
        assert notes and "past 5" in notes[0]

    @pytest.mark.parametrize("spec", ["0", "3-1", "a", "1-2-3", "1;2", "--"])
    def test_invalid_specs_raise(self, spec):
        with pytest.raises(d.DocumentError):
            d.parse_page_ranges(spec, 5)

    def test_selection_entirely_outside_raises(self):
        with pytest.raises(d.DocumentError, match="has 5 pages"):
            d.parse_page_ranges("9", 5)

    def test_overlong_spec_refused(self):
        with pytest.raises(d.DocumentError, match="too long"):
            d.parse_page_ranges(",".join(["1"] * 200), 5)

    def test_format_ranges(self):
        assert d.format_ranges([1, 2, 3, 5, 7, 8]) == "1-3,5,7-8"


class TestWindow:
    def test_window_reports_next_unit(self):
        extraction = d.Extraction(
            kind="pdf", unit="page", total_units=3,
            segments=[d.Segment(n, f"Page {n}", "x" * 100, "text layer") for n in (1, 2, 3)],
        )
        text, starts = d.combined_text(extraction)
        cut = d.window(text, starts, 0, 150)
        assert cut.start == 0 and cut.end == 150 and cut.total == len(text)
        assert cut.next_unit == 2
        assert text.startswith("--- Page 1 ---")

    def test_offset_past_end_returns_empty(self):
        cut = d.window("abc", [(0, None)], 10, 5)
        assert cut.text == "" and cut.start == 3


# ---------------------------------------------------------------------------
# Extraction per format
# ---------------------------------------------------------------------------

class TestPdf:
    def test_pages_and_printed_labels(self, no_ocr):
        pdf = fx.text_pdf([["First page words here"], ["Second page words here"]], page_labels=["i", "ii"])
        result = d.extract(pdf, "pdf")
        assert result.unit == "page" and result.total_units == 2
        assert [s.number for s in result.segments] == [1, 2]
        assert result.segments[0].heading == "Page 1 (printed label i)"
        assert "First page words here" in result.segments[0].text
        assert result.segments[1].method == "text layer"

    def test_page_selection(self, no_ocr):
        pdf = fx.text_pdf([[f"Page {n} body text content"] for n in range(1, 6)])
        result = d.extract(pdf, "pdf", pages="2,4")
        assert [s.number for s in result.segments] == [2, 4]
        assert "Page 4 body" in result.segments[1].text

    def test_scanned_page_uses_ocr_in_auto_mode(self, fake_ocr):
        result = d.extract(fx.scanned_pdf(["Scanned"]), "pdf")
        assert result.ocr_pages == [1]
        assert result.segments[0].method == "OCR (fake)"
        assert "OCR TEXT 1" in result.segments[0].text
        assert len(fake_ocr) == 1

    def test_text_layer_pages_skip_ocr_in_auto_mode(self, fake_ocr):
        d.extract(fx.text_pdf([["A page with plenty of real text on it"]]), "pdf")
        assert fake_ocr == []

    def test_force_ocr(self, fake_ocr):
        result = d.extract(fx.text_pdf([["Text layer text here and more"]]), "pdf", ocr_mode="force")
        assert result.segments[0].method == "OCR (fake)"

    def test_ocr_off(self, fake_ocr):
        result = d.extract(fx.scanned_pdf(["Scanned"]), "pdf", ocr_mode="off")
        assert fake_ocr == [] and result.ocr_pages == []
        # The empty page is flagged, so callers never present it as complete.
        assert "OCR was turned off" in result.segments[0].note
        assert result.incomplete

    def test_complete_text_pdf_is_not_incomplete(self, no_ocr):
        result = d.extract(fx.text_pdf([["A page with plenty of real text on it"]]), "pdf", ocr_mode="off")
        assert not result.incomplete and not result.truncated

    def test_extraction_limit_truncates_and_stops(self, no_ocr, monkeypatch):
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 30)
        pdf = fx.text_pdf([[f"Page {n} has a long line of real text"] for n in range(1, 5)])
        result = d.extract(pdf, "pdf", ocr_mode="off")
        assert result.truncated and result.incomplete
        # Pages after the limit are not returned as empty (scanned-looking) pages.
        assert [s.number for s in result.segments] == [1]
        assert any(note.startswith("Stopped after page 1") for note in result.notes)

    def test_ocr_budget_is_enforced_and_reported(self, fake_ocr):
        scanned = fx.scanned_pdf(["one"])
        import pypdfium2 as pdfium

        merged = pdfium.PdfDocument.new()
        source = pdfium.PdfDocument(scanned)
        for _ in range(3):
            merged.import_pages(source)
        buffer = io.BytesIO()
        merged.save(buffer)
        result = d.extract(buffer.getvalue(), "pdf", ocr_budget=1)
        assert len(fake_ocr) == 1
        assert result.ocr_pages == [1]
        assert any("OCR was skipped on page(s) 2-3" in note for note in result.notes)

    def test_unavailable_ocr_is_reported_not_raised(self, no_ocr):
        result = d.extract(fx.scanned_pdf(["Scanned"]), "pdf")
        assert any("OCR unavailable" in note for note in result.notes)
        assert "OCR unavailable" in result.segments[0].note

    def test_corrupt_pdf(self):
        with pytest.raises(d.DocumentError):
            d.extract(b"%PDF-1.4\nthis is not really a pdf", "pdf")


class TestDocx:
    def test_structure_and_page_breaks(self):
        result = d.extract(fx.docx_bytes(), "docx")
        assert result.unit == "page" and result.total_units == 2
        first = result.segments[0].text
        assert first.startswith("# Lab Report Instructions")
        assert "- Include a data table" in first
        assert "| Criterion | Points |" in first
        assert result.segments[1].text.startswith("## Appendix")
        assert any("page breaks" in note for note in result.notes)

    def test_page_selection(self):
        result = d.extract(fx.docx_bytes(), "docx", pages="2")
        assert [s.number for s in result.segments] == [2]

    def test_document_without_breaks_rejects_pages(self):
        data = fx.docx_bytes(with_page_break=False)
        assert d.extract(data, "docx").unit is None
        with pytest.raises(d.DocumentError, match="no saved page breaks"):
            d.extract(data, "docx", pages="2")


class TestPptx:
    def test_slides_titles_tables_and_notes(self):
        result = d.extract(fx.pptx_bytes(), "pptx")
        assert result.unit == "slide" and result.total_units == 2
        first, second = result.segments
        assert first.heading == "Slide 1: Photosynthesis"
        assert "thylakoid" in first.text
        assert "Speaker notes:" in first.text and "chlorophyll" in first.text
        assert second.heading == "Slide 2: Calvin Cycle"
        assert "| CO2 | G3P |" in second.text

    def test_slide_selection(self):
        result = d.extract(fx.pptx_bytes(), "pptx", pages="2")
        assert [s.number for s in result.segments] == [2]


class TestXlsx:
    def test_sheets_and_values(self):
        result = d.extract(fx.xlsx_bytes(), "xlsx")
        assert result.unit == "sheet" and result.total_units == 2
        grades = result.segments[0]
        assert grades.heading == "Sheet 1: Grades"
        assert "Quiz 1\t9.5\t2026-09-01" in grades.text
        assert "Quiz 2\t10\t2026-09-08" in grades.text
        assert result.segments[1].text == "Bring a calculator"

    def test_sheet_selection(self):
        result = d.extract(fx.xlsx_bytes(), "xlsx", pages="2")
        assert [s.heading for s in result.segments] == ["Sheet 2: Notes"]


class TestTextHtmlImage:
    def test_text_encodings(self):
        assert d.decode_text("café".encode()) == "café"
        assert d.decode_text(b"\xef\xbb\xbfbom") == "bom"
        assert d.decode_text("naïve".encode("cp1252")) == "naïve"
        assert d.decode_text("hi".encode("utf-16")) == "hi"

    def test_text_rejects_pages(self):
        with pytest.raises(d.DocumentError, match="no pages"):
            d.extract(b"hello", "text", pages="2")

    def test_html_strips_markup_and_scripts(self):
        result = d.extract(b"<h1>Title</h1><p>Hello <b>world</b></p><script>steal()</script>", "html")
        text = result.segments[0].text
        assert "Title" in text and "Hello world" in text and "steal" not in text

    def test_image_ocr(self, fake_ocr):
        result = d.extract(fx.text_image(["Homework"]), "image")
        assert result.segments[0].text.startswith("OCR TEXT")
        assert result.ocr_backend == "fake"

    def test_image_without_ocr_explains(self, no_ocr):
        result = d.extract(fx.text_image(["Homework"]), "image")
        assert result.segments[0].text == ""
        assert "OCR unavailable" in result.segments[0].note

    def test_oversized_image_refused_before_decoding(self, monkeypatch, fake_ocr):
        monkeypatch.setattr(d, "MAX_IMAGE_PIXELS", 1000)
        with pytest.raises(d.DocumentError, match="pixel limit"):
            d.extract(fx.text_image(["big"]), "image")
        assert fake_ocr == []


def test_real_ocr_engine_reads_a_scanned_page():
    """End-to-end OCR with whichever engine is installed (rapidocr or tesseract)."""
    if ocr_engine.resolve_backend() is None:
        pytest.skip("no OCR engine installed")
    result = d.extract(fx.scanned_pdf(["Scanned quiz", "Question 4 entropy"]), "pdf")
    assert result.ocr_pages == [1]
    assert "quiz" in result.segments[0].text.lower()


# ---------------------------------------------------------------------------
# Archive limits
# ---------------------------------------------------------------------------

class TestZipLimits:
    def test_highly_compressed_member_refused(self):
        with pytest.raises(d.DocumentError, match="compressed suspiciously"):
            d.extract(fx.zip_bomb_docx(20), "docx")

    def test_total_uncompressed_size_limit(self, monkeypatch):
        monkeypatch.setenv("DOCUMENT_MAX_UNCOMPRESSED_MB", "0.01")
        from canvas_mcp.core.config import reset_config

        reset_config()
        with pytest.raises(d.DocumentError, match="expands to more than"):
            d.extract(fx.docx_bytes(), "docx")

    def test_too_many_entries(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_ZIP_ENTRIES", 3)
        with pytest.raises(d.DocumentError, match="too many internal parts"):
            d.extract(fx.docx_bytes(), "docx")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

class TestRender:
    def test_renders_selected_pages_at_requested_dpi(self):
        pdf = fx.text_pdf([["one"], ["two"], ["three"]])
        result = d.render_pdf(pdf, "2-3", dpi=72, image_format="png", grayscale=False,
                              max_pages=10, max_long_edge=4000)
        assert result.total_pages == 3
        assert [p.number for p in result.pages] == [2, 3]
        page = result.pages[0]
        assert (page.width, page.height) == (612, 792)
        assert page.mime_type == "image/png" and page.data.startswith(b"\x89PNG")

    def test_long_edge_is_clamped(self):
        result = d.render_pdf(fx.text_pdf([["x"]]), "1", dpi=300, image_format="jpeg",
                              grayscale=True, max_pages=10, max_long_edge=500)
        page = result.pages[0]
        assert max(page.width, page.height) <= 500
        assert page.mime_type == "image/jpeg"

    def test_page_count_limit_reports_the_rest(self):
        pdf = fx.text_pdf([[str(n)] for n in range(1, 6)])
        result = d.render_pdf(pdf, "all", dpi=36, image_format="png", grayscale=False,
                              max_pages=2, max_long_edge=2000)
        assert [p.number for p in result.pages] == [1, 2]
        assert any("pages='3-5'" in note for note in result.notes)

    def test_byte_budget_stops_early(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_RENDER_BYTES", 10)
        pdf = fx.text_pdf([["a"], ["b"], ["c"]])
        result = d.render_pdf(pdf, "all", dpi=36, image_format="png", grayscale=False,
                              max_pages=10, max_long_edge=2000)
        assert len(result.pages) == 1
        assert any("pages='2-3'" in note for note in result.notes)

    def test_large_png_falls_back_to_jpeg(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_SINGLE_IMAGE_BYTES", 100)
        result = d.render_pdf(fx.text_pdf([["a"]]), "1", dpi=72, image_format="png",
                              grayscale=False, max_pages=1, max_long_edge=2000)
        assert result.pages[0].mime_type == "image/jpeg"

    def test_image_file_single_page(self):
        result = d.render_image_file(fx.text_image(["x"]), image_format="png", grayscale=True, max_long_edge=700)
        assert result.total_pages == 1
        assert max(result.pages[0].width, result.pages[0].height) == 700


class TestTruncationIsExplicit:
    """``truncated`` is set exactly when an extractor discards text, never guessed."""

    def test_docx_cut_at_a_space_is_still_truncated(self, monkeypatch):
        import docx

        document = docx.Document()
        document.add_paragraph("alpha beta gamma delta epsilon")
        document.add_paragraph("a second paragraph that is never read")
        buffer = io.BytesIO()
        document.save(buffer)
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 11)  # cut lands on the space after "beta"
        result = d.extract(buffer.getvalue(), "docx")
        assert result.truncated and result.incomplete
        assert "cut at the server's extraction limit" in " ".join(result.notes)

    def test_docx_pages_after_the_cut_are_reported_not_called_missing(self, monkeypatch):
        import docx

        document = docx.Document()
        document.add_paragraph("One")
        document.add_page_break()
        document.add_paragraph("Page two very long")
        document.add_page_break()
        document.add_paragraph("Three")
        buffer = io.BytesIO()
        document.save(buffer)
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 12)  # stops inside page 2
        early = d.extract(buffer.getvalue(), "docx", pages="1")
        assert not early.truncated and "One" in early.segments[0].text
        mixed = d.extract(buffer.getvalue(), "docx", pages="1,3")
        assert mixed.truncated and mixed.selected == [1]
        assert any("page count is incomplete" in note for note in mixed.notes)
        assert not any("past" in note for note in mixed.notes)
        with pytest.raises(d.DocumentError, match="page 3 was not read"):
            d.extract(buffer.getvalue(), "docx", pages="3")

    @staticmethod
    def _three_page_docx() -> bytes:
        import docx

        document = docx.Document()
        document.add_paragraph("One")
        document.add_page_break()
        document.add_paragraph("Page two very long")
        document.add_page_break()
        document.add_paragraph("Three")
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    def test_docx_page_count_after_a_cut_is_a_lower_bound(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 12)
        early = d.extract(self._three_page_docx(), "docx", pages="1")
        assert early.total_units == 2 and not early.total_known
        open_ended = d.extract(self._three_page_docx(), "docx", pages="1,3-")
        assert open_ended.selected == [1] and open_ended.truncated

    def test_docx_cut_before_the_first_break_explains_itself(self, monkeypatch):
        import docx

        document = docx.Document()
        document.add_paragraph("A long first paragraph before any page break")
        document.add_page_break()
        document.add_paragraph("Second page")
        buffer = io.BytesIO()
        document.save(buffer)
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 10)
        with pytest.raises(d.DocumentError, match="before its first saved page break"):
            d.extract(buffer.getvalue(), "docx", pages="2")

    def test_docx_tables_and_text_before_a_break_count_toward_the_cap(self, monkeypatch):
        import docx

        document = docx.Document()
        document.add_paragraph("Intro")
        table = document.add_table(rows=1, cols=1)
        table.cell(0, 0).text = "x" * 100
        buffer = io.BytesIO()
        document.save(buffer)
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 40)
        result = d.extract(buffer.getvalue(), "docx")
        assert result.truncated
        assert sum(len(segment.text) for segment in result.segments) <= 40 + 10  # table markup aside

        document = docx.Document()
        run = document.add_paragraph().add_run("y" * 60)
        run.add_break(docx.enum.text.WD_BREAK.PAGE)
        run.add_text("after the break")
        buffer = io.BytesIO()
        document.save(buffer)
        result = d.extract(buffer.getvalue(), "docx")
        assert result.truncated and "after the break" not in "".join(s.text for s in result.segments)

    def test_a_cut_just_before_an_inline_break_keeps_the_clipped_page_last(self, monkeypatch):
        import docx

        document = docx.Document()
        run = document.add_paragraph().add_run("z" * 60)
        run.add_break(docx.enum.text.WD_BREAK.PAGE)
        run.add_text("second page")
        document.add_page_break()
        document.add_paragraph("third page")
        buffer = io.BytesIO()
        document.save(buffer)
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 40)  # page 1 itself is clipped
        result = d.extract(buffer.getvalue(), "docx")
        assert result.truncated
        # No page break was read before the cut, so the text is one unpaged document.
        assert result.unit is None and result.segments[0].heading == "Document"
        assert "second page" not in result.segments[0].text

    def test_a_clipped_first_page_is_never_called_complete(self, monkeypatch):
        import docx

        document = docx.Document()
        document.add_paragraph("intro")
        document.add_page_break()
        run = document.add_paragraph().add_run("w" * 60)
        run.add_break(docx.enum.text.WD_BREAK.PAGE)
        run.add_text("after")
        buffer = io.BytesIO()
        document.save(buffer)
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 30)  # page 2 is clipped
        result = d.extract(buffer.getvalue(), "docx", pages="2")
        assert result.selected == [2] and result.truncated

    def test_docx_line_breaks_and_separators_count_toward_the_cap(self, monkeypatch):
        import docx

        document = docx.Document()
        for letter in "ABC":
            document.add_heading(letter, level=1)
        buffer = io.BytesIO()
        document.save(buffer)
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 10)
        result = d.extract(buffer.getvalue(), "docx")
        assert result.truncated
        assert len(result.segments[0].text) <= 10

    def test_huge_page_numbers_after_a_cut_never_invent_a_page_count(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 12)
        data = self._three_page_docx()
        with pytest.raises(d.DocumentError, match="page 100003 was not read") as error:
            d.extract(data, "docx", pages="100003-")
        assert "100002" not in str(error.value)
        mixed = d.extract(data, "docx", pages="1,100003-")
        assert mixed.selected == [1] and mixed.truncated

    def test_range_parts_validates_without_a_document_size(self):
        assert d.range_parts("1-3, 5,8-") == [(1, 3), (5, 5), (8, None)]
        assert d.range_parts("-2") == [(1, 2)]
        for bad in ("0", "3-1", "x", "1--2"):
            with pytest.raises(d.DocumentError):
                d.range_parts(bad)

    def test_open_range_past_the_end_selects_nothing_rather_than_erroring(self):
        assert d.parse_page_ranges("1,3-", 2, "page")[0] == [1]
        with pytest.raises(d.DocumentError, match="selects none"):
            d.parse_page_ranges("3-", 2, "page")

    def test_html_cut_inside_a_comment_is_truncated(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 10)
        html = b"<p>Short</p><!-- " + b"x" * 100 + b" --><p>Hidden after the comment</p>"
        result = d.extract(html, "html")
        assert result.truncated and "Hidden" not in result.segments[0].text

    def test_text_exactly_at_the_limit_is_complete(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 10)
        assert not d.extract(b"0123456789", "text").truncated
        assert d.extract(b"0123456789A", "text").truncated

    def test_a_prefix_ending_inside_utf8_is_not_misread_as_cp1252(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 3)  # byte window 6 ends inside "é"
        result = d.extract("abcdeé and more".encode(), "text")
        assert result.segments[0].text == "abc" and result.truncated
        assert "Ã" not in d.decode_text("abcdeé".encode()[:6], partial=True)

    def test_long_xlsx_cells_are_reported(self):
        from openpyxl import Workbook

        workbook = Workbook()
        workbook.active.append(["x" * (d.MAX_CELL_CHARS + 5)])
        buffer = io.BytesIO()
        workbook.save(buffer)
        result = d.extract(buffer.getvalue(), "xlsx")
        assert result.truncated and any("were cut" in note for note in result.notes)
        assert len(result.segments[0].text) == d.MAX_CELL_CHARS

    def test_complete_office_files_are_not_truncated(self):
        assert not d.extract(fx.docx_bytes(), "docx").truncated
        assert not d.extract(fx.pptx_bytes(), "pptx").truncated
        assert not d.extract(fx.xlsx_bytes(), "xlsx").truncated

    def test_pptx_slide_cut_is_truncated(self, monkeypatch):
        monkeypatch.setattr(d, "MAX_EXTRACTED_CHARS", 10)
        result = d.extract(fx.pptx_bytes(), "pptx")
        assert result.truncated and any("Slide 1 was cut" in note for note in result.notes)
