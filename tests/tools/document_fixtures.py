"""Build small, deterministic documents for the document-tool tests.

Everything is generated in memory, so the suite needs no binary fixtures and
the expected text is visible next to the code that produces it.
"""

from __future__ import annotations

import io
import zipfile


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def text_pdf(pages: list[list[str]], *, page_labels: list[str] | None = None) -> bytes:
    """A minimal PDF whose pages carry a real text layer (Helvetica)."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add(b"")  # placeholder, filled below
    pages_id = add(b"")
    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids = []
    for lines in pages:
        ops = ["BT", "/F1 14 Tf", "72 720 Td", "18 TL"]
        for line in lines:
            ops.append(f"({_pdf_escape(line)}) Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        content_id = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_ids.append(add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
            % (pages_id, font_id, content_id)
        ))
    kids = b" ".join(b"%d 0 R" % pid for pid in page_ids)
    objects[pages_id - 1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_ids))
    labels = b""
    if page_labels:
        nums = b" ".join(
            b"%d << /P (%s) >>" % (i, label.encode("latin-1")) for i, label in enumerate(page_labels)
        )
        labels = b" /PageLabels << /Nums [%s] >>" % nums
    objects[catalog_id - 1] = b"<< /Type /Catalog /Pages %d 0 R%s >>" % (pages_id, labels)

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
              % (len(objects) + 1, catalog_id, xref))
    return out.getvalue()


def text_image(lines: list[str], size: tuple[int, int] = (1400, 500)) -> bytes:
    """A PNG with large black text on white (for OCR)."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 44)
    except OSError:
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 44)
        except OSError:
            font = ImageFont.load_default(size=44)
    for index, line in enumerate(lines):
        draw.text((40, 40 + index * 90), line, fill="black", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def scanned_pdf(lines: list[str]) -> bytes:
    """An image-only PDF page (no text layer), like a scan."""
    from PIL import Image

    image = Image.open(io.BytesIO(text_image(lines, size=(1700, 2200))))
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PDF", resolution=200.0)
    return buffer.getvalue()


def mixed_pdf(text_lines: list[str], scanned_lines: list[str]) -> bytes:
    """Page 1 has a text layer; page 2 is an image-only scan."""
    import pypdfium2 as pdfium

    merged = pdfium.PdfDocument(text_pdf([text_lines]))
    merged.import_pages(pdfium.PdfDocument(scanned_pdf(scanned_lines)))
    buffer = io.BytesIO()
    merged.save(buffer)
    return buffer.getvalue()


def titles_only_pptx(titles: list[str]) -> bytes:
    """Slides with a title and no body text (e.g. picture slides)."""
    from pptx import Presentation

    presentation = Presentation()
    for title in titles:
        presentation.slides.add_slide(presentation.slide_layouts[5]).shapes.title.text = title
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def docx_bytes(*, with_page_break: bool = True) -> bytes:
    import docx

    document = docx.Document()
    document.add_heading("Lab Report Instructions", level=1)
    document.add_paragraph("Write a two page report on titration.")
    document.add_paragraph("Include a data table", style="List Bullet")
    document.add_paragraph("Cite at least two sources", style="List Bullet")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Criterion"
    table.cell(0, 1).text = "Points"
    table.cell(1, 0).text = "Accuracy"
    table.cell(1, 1).text = "10"
    if with_page_break:
        document.add_page_break()
        document.add_heading("Appendix", level=2)
        document.add_paragraph("Second page text about burettes.")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def pptx_bytes() -> bytes:
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    first = presentation.slides.add_slide(presentation.slide_layouts[1])
    first.shapes.title.text = "Photosynthesis"
    first.placeholders[1].text_frame.text = "Light reactions happen in the thylakoid"
    first.notes_slide.notes_text_frame.text = "Mention chlorophyll absorption peaks."
    second = presentation.slides.add_slide(presentation.slide_layouts[5])
    second.shapes.title.text = "Calvin Cycle"
    rows = second.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(6), Inches(1)).table
    rows.cell(0, 0).text = "Input"
    rows.cell(0, 1).text = "Output"
    rows.cell(1, 0).text = "CO2"
    rows.cell(1, 1).text = "G3P"
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def xlsx_bytes() -> bytes:
    import datetime

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Grades"
    sheet.append(["Assignment", "Score", "Due"])
    sheet.append(["Quiz 1", 9.5, datetime.datetime(2026, 9, 1)])
    sheet.append(["Quiz 2", 10, datetime.datetime(2026, 9, 8)])
    second = workbook.create_sheet("Notes")
    second.append(["Bring a calculator"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def zip_bomb_docx(size_mb: int = 20) -> bytes:
    """A zip that claims to be a DOCX and inflates far past the server limit."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<w:document/>")
        archive.writestr("word/media/padding.bin", b"\x00" * (size_mb * 1024 * 1024))
    return buffer.getvalue()
