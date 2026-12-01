"""Page-aware text extraction and page rendering for Canvas files.

Pure document processing: bytes in, text or images out. Nothing here talks to
Canvas, reads a caller-chosen path, or keeps a file on disk (the tesseract OCR
backend gets a private temporary image that ``core.ocr`` removes). Canvas
access and caching live in ``core.canvas_files``; the MCP surface lives in
``tools/documents.py``, ``tools/search.py`` and ``tools/assignment_context.py``.

Supported inputs: PDF, DOCX, PPTX, XLSX, plain text (txt, csv, md, json, ...),
HTML, and images (OCR only). Legacy binary Office files (.doc, .ppt, .xls) are
recognized and refused with an explanation.

Resource limits, because file content is chosen by whoever uploaded it:

- Office files are zip archives. Before any parser opens one, the archive is
  checked for entry count, declared uncompressed size and compression ratio
  (``DOCUMENT_MAX_UNCOMPRESSED_MB``). Python's zipfile never inflates a member
  past its declared size, so the declared sizes bound the real work.
- python-docx and python-pptx parse XML with entity resolution off; openpyxl
  uses defusedxml (a declared dependency) for the same protection.
- Images are refused above ``MAX_IMAGE_PIXELS`` before they are decoded, and
  rendered PDF pages are scaled down to ``RENDER_MAX_LONG_EDGE`` pixels and a
  per-call byte budget.
- Every job runs in a worker thread behind a process-wide limit
  (``DOCUMENT_WORKERS``), and PDFium calls are serialized because PDFium is not
  thread-safe.
"""

from __future__ import annotations

import codecs
import datetime
import io
import re
import threading
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from . import ocr as ocr_engine
from .config import get_config
from .html import strip_html_tags

T = TypeVar("T")

OcrMode = Literal["auto", "force", "off"]
VALID_OCR_MODES: frozenset[str] = frozenset({"auto", "force", "off"})

KIND_LABELS: dict[str, str] = {
    "pdf": "PDF",
    "docx": "Word document (DOCX)",
    "pptx": "PowerPoint presentation (PPTX)",
    "xlsx": "Excel workbook (XLSX)",
    "text": "plain text",
    "html": "HTML",
    "image": "image",
}

#: Largest image (in pixels) decoded for OCR or re-encoding.
MAX_IMAGE_PIXELS = 50_000_000
#: Resolution used to rasterize a PDF page for OCR.
OCR_DPI = 200
#: A page whose text layer has fewer letters/digits than this is treated as
#: scanned when ``ocr="auto"``.
SPARSE_TEXT_THRESHOLD = 25
#: Hard cap on the text one extraction may produce (all selected units).
MAX_EXTRACTED_CHARS = 3_000_000
#: Spreadsheet rows read per sheet, and characters kept per cell and per row.
MAX_SHEET_ROWS = 5_000
MAX_CELL_CHARS = 2_000
MAX_ROW_CHARS = 20_000
#: Zip archive limits for DOCX/PPTX/XLSX.
MAX_ZIP_ENTRIES = 5_000
MAX_ZIP_RATIO = 200
#: Upper bound on the bytes of images returned by one render call.
MAX_RENDER_BYTES = 8 * 1024 * 1024
#: Largest single encoded image before PNG falls back to JPEG.
MAX_SINGLE_IMAGE_BYTES = 4 * 1024 * 1024
#: Longest accepted ``pages`` specification.
MAX_PAGE_SPEC_LENGTH = 200

_TEXT_EXTENSIONS = frozenset({
    "txt", "text", "csv", "tsv", "md", "markdown", "json", "xml", "yaml", "yml",
    "log", "ini", "cfg", "tex", "bib", "rst", "py", "java", "c", "h", "cpp",
    "cs", "js", "ts", "sql", "r", "m", "ipynb", "srt", "vtt",
})
_HTML_EXTENSIONS = frozenset({"html", "htm", "xhtml"})
_LEGACY_OFFICE_EXTENSIONS = {"doc": "DOC", "ppt": "PPT", "xls": "XLS"}

# PDFium is not thread-safe, even across documents.
_PDFIUM_LOCK = threading.Lock()


class DocumentError(Exception):
    """A user-facing explanation of why a document could not be processed."""


class UnsupportedDocumentError(DocumentError):
    """The file type is not one these tools can read."""


# ---------------------------------------------------------------------------
# Worker processes
# ---------------------------------------------------------------------------

async def run_document_job(fn: Callable[..., T], *args: Any) -> T:
    """Run a module-level document function in an isolated worker.

    See ``core.doc_workers``: process isolation, time limit, busy limit.
    """
    from .doc_workers import run_job

    return await run_job(fn, *args)


# ---------------------------------------------------------------------------
# Type detection
# ---------------------------------------------------------------------------

def _extension(filename: str | None) -> str:
    if not filename or "." not in filename:
        return ""
    return filename.rsplit(".", 1)[-1].strip().lower()


def _zip_entry_count(data: bytes) -> int | None:
    """Entry count from the end-of-central-directory record, without parsing it.

    Cheap enough for the event loop; ``zipfile`` would build an object per
    entry first. 0xFFFF means a ZIP64 archive, which no Office file needs.
    """
    tail = data[-(65535 + 22):]
    index = tail.rfind(b"PK\x05\x06")
    if index < 0 or len(tail) - index < 22:
        return None
    return int.from_bytes(tail[index + 10:index + 12], "little")


def _zip_kind(data: bytes) -> str | None:
    count = _zip_entry_count(data)
    if count is None:
        return None
    if count > MAX_ZIP_ENTRIES:
        raise DocumentError("The Office file has too many internal parts to process safely.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
    except (zipfile.BadZipFile, ValueError, OSError):
        return None
    if "word/document.xml" in names:
        return "docx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    return None


def _is_image(data: bytes) -> bool:
    return (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"\xff\xd8\xff")
        or data.startswith((b"GIF87a", b"GIF89a"))
        or data.startswith(b"BM")
        or data.startswith((b"II*\x00", b"MM\x00*"))
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


def _looks_like_text(data: bytes) -> bool:
    sample = data[:8192]
    if not sample:
        return True
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return True
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError as exc:
        # A multi-byte character cut by the sample boundary is still text.
        return exc.start >= len(sample) - 4


def detect_kind(data: bytes, content_type: str | None, filename: str | None) -> str:
    """Classify file bytes. Magic bytes win over the uploader-supplied type.

    Raises UnsupportedDocumentError (with a reason) for anything else.
    """
    ext = _extension(filename)
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    head = data[:1024]

    if b"%PDF-" in head:
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        kind = _zip_kind(data)
        if kind:
            return kind
        raise UnsupportedDocumentError(
            "This is a zip archive that is not a DOCX, PPTX or XLSX file."
        )
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        legacy = _LEGACY_OFFICE_EXTENSIONS.get(ext, "Office 97-2003")
        raise UnsupportedDocumentError(
            f"Legacy {legacy} files are not supported. Ask for a DOCX, PPTX, "
            "XLSX or PDF version."
        )
    if _is_image(data):
        return "image"

    if not _looks_like_text(data):
        raise UnsupportedDocumentError(
            f"Unsupported file type ({ctype or 'unknown type'}"
            f"{', .' + ext if ext else ''})."
        )
    stripped = data[:512].lstrip().lower()
    if (
        ext in _HTML_EXTENSIONS
        or ctype in ("text/html", "application/xhtml+xml")
        or stripped.startswith((b"<!doctype html", b"<html"))
    ):
        return "html"
    return "text"


# ---------------------------------------------------------------------------
# Page ranges
# ---------------------------------------------------------------------------

_RANGE_PART = re.compile(r"^\s*(\d*)\s*(?:(-)\s*(\d*))?\s*$")


def range_parts(spec: str, unit: str = "page") -> list[tuple[int, int | None]]:
    """Validate a selection like ``"1-3,5,8-"`` into ``(start, end)`` pairs.

    ``end`` is None for an open range ("8-"). Raises DocumentError for
    malformed input. No document size is involved.
    """
    text = spec.strip()
    if len(text) > MAX_PAGE_SPEC_LENGTH:
        raise DocumentError(f"The {unit} selection is too long.")
    parts: list[tuple[int, int | None]] = []
    for part in text.split(","):
        if not part.strip():
            continue
        match = _RANGE_PART.match(part)
        if not match or (not match.group(1) and not match.group(2)):
            raise DocumentError(
                f"Invalid {unit} selection {part.strip()!r}. Use forms like "
                f"'3', '1-5', '2,4,7-9' or '10-' (to the end)."
            )
        start_text, dash, end_text = match.groups()
        start = int(start_text) if start_text else 1
        end: int | None = start if not dash else (int(end_text) if end_text else None)
        if start < 1 or (end is not None and end < start):
            raise DocumentError(
                f"Invalid {unit} range {part.strip()!r}: {unit}s are numbered from 1."
            )
        parts.append((start, end))
    return parts


def parse_page_ranges(spec: str | None, total: int, unit: str = "page") -> tuple[list[int], list[str]]:
    """Parse a 1-based selection like ``"1-3,5,8-"`` against ``total`` units.

    Returns ``(numbers, notes)``: ascending unique numbers, plus notes about
    requested numbers past the end. ``None``, ``""`` and ``"all"`` select
    everything. Raises DocumentError for malformed input or a selection with
    nothing inside the document.
    """
    if total <= 0:
        return [], []
    if spec is None or not str(spec).strip() or str(spec).strip().lower() == "all":
        return list(range(1, total + 1)), []
    text = str(spec).strip()
    chosen: set[int] = set()
    beyond = False
    for start, end in range_parts(text, unit):
        last = max(total, start) if end is None else end  # "N-" runs to the end
        if last > total:
            beyond = True
            last = total
        if start <= last:
            chosen.update(range(start, last + 1))

    if not chosen:
        raise DocumentError(
            f"The document has {total} {unit}{'s' if total != 1 else ''}; "
            f"{text!r} selects none of them."
        )
    notes = (
        [f"Requested {unit}s past {total} were ignored (the document has {total})."]
        if beyond
        else []
    )
    return sorted(chosen), notes


def format_ranges(numbers: list[int]) -> str:
    """``[1,2,3,5]`` -> ``"1-3,5"``."""
    if not numbers:
        return ""
    parts: list[str] = []
    start = prev = numbers[0]
    for number in numbers[1:]:
        if number == prev + 1:
            prev = number
            continue
        parts.append(f"{start}-{prev}" if start != prev else str(start))
        start = prev = number
    parts.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(parts)


# ---------------------------------------------------------------------------
# Extraction results
# ---------------------------------------------------------------------------

@dataclass
class Segment:
    """One page, slide, sheet, or the whole document when it has no units."""

    number: int | None
    heading: str
    text: str
    method: str
    note: str = ""


@dataclass
class Extraction:
    kind: str
    unit: str | None
    total_units: int | None
    segments: list[Segment]
    notes: list[str] = field(default_factory=list)
    ocr_pages: list[int] = field(default_factory=list)
    ocr_backend: str | None = None
    #: Set by each extractor when it actually discarded text or skipped units
    #: at the server's limits (with a note saying where).
    truncated: bool = False
    #: False when ``total_units`` only counts units read before the extraction
    #: limit (a Word file's pages are known only up to where reading stopped).
    total_known: bool = True

    @property
    def incomplete(self) -> bool:
        """Part of the selected content is missing from ``segments``: the text
        was cut at the extraction limit, or a page, slide, sheet or image has
        no extracted text (no text layer without OCR, OCR failed or skipped,
        rows cut). Each such segment carries a ``note``."""
        return self.truncated or any(segment.note for segment in self.segments)

    @property
    def selected(self) -> list[int]:
        return [s.number for s in self.segments if s.number is not None]


@dataclass
class TextWindow:
    text: str
    start: int
    end: int
    total: int
    next_unit: int | None


def combined_text(extraction: Extraction) -> tuple[str, list[tuple[int, int | None]]]:
    """Join segments with ``--- heading ---`` markers.

    Returns the text and ``(offset, unit number)`` for each segment start, so a
    window cut can say which unit to continue from.
    """
    parts: list[str] = []
    starts: list[tuple[int, int | None]] = []
    offset = 0
    show_headings = extraction.unit is not None or len(extraction.segments) > 1
    for segment in extraction.segments:
        body = segment.text.strip() or "[no text found on this " + (
            extraction.unit or "document"
        ) + "]"
        if segment.note:
            body += f"\n[{segment.note}]"
        chunk = f"--- {segment.heading} ---\n{body}\n" if show_headings else f"{body}\n"
        starts.append((offset, segment.number))
        parts.append(chunk)
        offset += len(chunk) + 1
    return "\n".join(parts).rstrip("\n"), starts


def window(text: str, starts: list[tuple[int, int | None]], offset: int, max_chars: int) -> TextWindow:
    """Cut ``text`` to ``[offset, offset+max_chars)`` and find where to resume."""
    total = len(text)
    start = max(0, min(offset, total))
    end = min(total, start + max(1, max_chars))
    next_unit: int | None = None
    if end < total:
        # Resume from the unit the cut falls in, so nothing is skipped.
        for seg_start, number in starts:
            if seg_start <= end:
                next_unit = number
            else:
                break
    return TextWindow(text=text[start:end], start=start, end=end, total=total, next_unit=next_unit)


# ---------------------------------------------------------------------------
# Format-specific extraction (synchronous; run through run_document_job)
# ---------------------------------------------------------------------------

def _letters(text: str) -> int:
    return sum(1 for ch in text if ch.isalnum())


def _clean_lines(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0b", "\n")
    text = text.replace("\x00", "")
    lines = [line.rstrip() for line in text.split("\n")]
    cleaned = "\n".join(lines).strip("\n")
    return re.sub(r"\n{4,}", "\n\n\n", cleaned)


def _open_pdf(data: bytes) -> Any:
    import pypdfium2 as pdfium

    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        message = str(exc).lower()
        if "password" in message:
            raise DocumentError("The PDF is password-protected.") from exc
        raise DocumentError(f"The PDF could not be opened ({exc}).") from exc


def _pdf_page_label(document: Any, index: int) -> str:
    try:
        label = document.get_page_label(index)
    except Exception:
        return ""
    return str(label or "").strip()


def _render_page_image(page: Any, dpi: int, max_long_edge: int, grayscale: bool) -> Any:
    width_pt, height_pt = page.get_size()
    scale = dpi / 72.0
    long_edge_pt = max(width_pt, height_pt, 1.0)
    if long_edge_pt * scale > max_long_edge:
        scale = max_long_edge / long_edge_pt
    if width_pt * height_pt * scale * scale > MAX_IMAGE_PIXELS:
        scale = (MAX_IMAGE_PIXELS / max(width_pt * height_pt, 1.0)) ** 0.5
    bitmap = page.render(scale=scale, grayscale=grayscale, draw_annots=True)
    try:
        return bitmap.to_pil()
    finally:
        bitmap.close()


def _extract_pdf(data: bytes, pages: str | None, ocr_mode: str, ocr_budget: int) -> Extraction:
    segments: list[Segment] = []
    pending_ocr: list[tuple[Segment, Any]] = []
    notes: list[str] = []
    budget = ocr_budget
    skipped_for_budget: list[int] = []
    produced = 0
    truncated = False

    with _PDFIUM_LOCK:
        document = _open_pdf(data)
        try:
            total = len(document)
            selected, range_notes = parse_page_ranges(pages, total, "page")
            notes.extend(range_notes)
            for number in selected:
                if produced >= MAX_EXTRACTED_CHARS:
                    truncated = True
                    notes.append(
                        f"Stopped after page {segments[-1].number}: the extracted text "
                        "reached the server limit. Request later pages separately."
                    )
                    break
                page = document[number - 1]
                try:
                    textpage = page.get_textpage()
                    try:
                        text = textpage.get_text_bounded()
                    finally:
                        textpage.close()
                    full = _clean_lines(text)
                    text = full[: MAX_EXTRACTED_CHARS - produced]
                    cut = len(text) < len(full)
                    if cut:
                        truncated = True
                        notes.append(f"Page {number} was cut at the server's extraction limit.")
                    label = _pdf_page_label(document, number - 1)
                    heading = f"Page {number}"
                    if label and label != str(number):
                        heading += f" (printed label {label})"
                    segment = Segment(number=number, heading=heading, text=text, method="text layer")
                    wants_ocr = not cut and (ocr_mode == "force" or (
                        ocr_mode == "auto" and _letters(text) < SPARSE_TEXT_THRESHOLD
                    ))
                    if ocr_mode == "off" and not text.strip():
                        segment.note = "no text layer (likely scanned); OCR was turned off for this call"
                    if wants_ocr:
                        if budget > 0:
                            budget -= 1
                            image = _render_page_image(page, OCR_DPI, 3000, grayscale=True)
                            pending_ocr.append((segment, image))
                        else:
                            skipped_for_budget.append(number)
                    segments.append(segment)
                    produced += len(text)
                finally:
                    page.close()
        finally:
            document.close()

    extraction = Extraction(
        kind="pdf", unit="page", total_units=total, segments=segments, notes=notes, truncated=truncated
    )
    _apply_ocr(extraction, pending_ocr, ocr_mode)
    if skipped_for_budget:
        extraction.notes.append(
            f"OCR was skipped on page(s) {format_ranges(skipped_for_budget)} "
            f"(limit {ocr_budget} OCR page(s) per call). Request them with "
            f"pages='{format_ranges(skipped_for_budget)}'."
        )
        for segment in segments:
            if segment.number in skipped_for_budget and not segment.text.strip():
                segment.note = "no text layer; OCR skipped (per-call limit)"
    return extraction


def _apply_ocr(extraction: Extraction, pending: list[tuple[Segment, Any]], ocr_mode: str) -> None:
    if not pending:
        return
    backend = ocr_engine.resolve_backend()
    if backend is None:
        reason = ocr_engine.unavailable_reason()
        extraction.notes.append(f"OCR unavailable: {reason}")
        for segment, _image in pending:
            if not segment.text.strip():
                segment.note = "no text layer (likely scanned); OCR unavailable"
        return
    for segment, image in pending:
        try:
            result = ocr_engine.ocr_image(image)
        except (ocr_engine.OcrFailedError, ocr_engine.OcrUnavailableError) as exc:
            segment.note = f"OCR failed: {exc}"
            continue
        finally:
            image.close()
        if ocr_mode == "force" or _letters(result.text) > _letters(segment.text):
            segment.text = result.text[:MAX_EXTRACTED_CHARS]
            segment.method = f"OCR ({result.backend})"
            if segment.number is not None:
                extraction.ocr_pages.append(segment.number)
            extraction.ocr_backend = result.backend


def _check_zip(data: bytes) -> None:
    limit = int(get_config().document_max_uncompressed_mb * 1024 * 1024)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise DocumentError("The file is a damaged Office document.") from exc
    if len(infos) > MAX_ZIP_ENTRIES:
        raise DocumentError("The Office file has too many internal parts to process safely.")
    total = 0
    for info in infos:
        total += info.file_size
        if info.file_size > 5 * 1024 * 1024 and info.file_size > MAX_ZIP_RATIO * max(info.compress_size, 1):
            raise DocumentError("The Office file is compressed suspiciously well; refusing to expand it.")
    if total > limit:
        raise DocumentError(
            f"The Office file expands to more than {get_config().document_max_uncompressed_mb:g} MB."
        )


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_PAGE_BREAK = object()


def _docx_style_names(document: Any) -> dict[str, str]:
    names: dict[str, str] = {}
    try:
        for style in document.styles:
            style_id = getattr(style, "style_id", None)
            if style_id:
                names[style_id] = str(getattr(style, "name", "") or "").lower()
    except Exception:
        pass
    return names


def _docx_paragraph_prefix(paragraph: Any, style_names: dict[str, str]) -> str:
    ppr = paragraph.find(f"{_W}pPr")
    if ppr is None:
        return ""
    style = ppr.find(f"{_W}pStyle")
    name = style_names.get(style.get(f"{_W}val", ""), "") if style is not None else ""
    match = re.match(r"heading (\d)", name)
    if match:
        return "#" * min(6, int(match.group(1))) + " "
    if name == "title":
        return "# "
    if name == "subtitle":
        return "## "
    outline = ppr.find(f"{_W}outlineLvl")
    if outline is not None:
        try:
            return "#" * min(6, int(outline.get(f"{_W}val", "0")) + 1) + " "
        except ValueError:
            pass
    numbering = ppr.find(f"{_W}numPr")
    if numbering is not None:
        level_el = numbering.find(f"{_W}ilvl")
        try:
            level = int(level_el.get(f"{_W}val", "0")) if level_el is not None else 0
        except ValueError:
            level = 0
        return "  " * max(0, min(level, 8)) + "- "
    # "List Bullet", "List Number 2", ...: the numbering lives on the style.
    style_level = re.match(r"list (?:bullet|number|continue|paragraph)(?: (\d))?", name)
    if style_level:
        level = int(style_level.group(1) or 1) - 1
        return "  " * max(0, min(level, 8)) + "- "
    return ""


def _docx_runs(paragraph: Any) -> list[Any]:
    """Paragraph content as text pieces and _PAGE_BREAK markers, in order."""
    pieces: list[Any] = []
    buffer: list[str] = []
    for run in paragraph.iter(f"{_W}r"):
        for child in run:
            tag = child.tag
            if tag == f"{_W}t":
                buffer.append(child.text or "")
            elif tag == f"{_W}tab":
                buffer.append("\t")
            elif tag == f"{_W}br":
                if child.get(f"{_W}type") == "page":
                    pieces.append("".join(buffer))
                    buffer = []
                    pieces.append(_PAGE_BREAK)
                else:
                    buffer.append("\n")
            elif tag == f"{_W}cr":
                buffer.append("\n")
            elif tag == f"{_W}lastRenderedPageBreak":
                pieces.append("".join(buffer))
                buffer = []
                pieces.append(_PAGE_BREAK)
            elif tag in (f"{_W}noBreakHyphen", f"{_W}softHyphen"):
                buffer.append("-")
    pieces.append("".join(buffer))
    return pieces


def _docx_cell_text(cell: Any) -> str:
    texts = []
    for paragraph in cell.iter(f"{_W}p"):
        text = "".join(p for p in _docx_runs(paragraph) if p is not _PAGE_BREAK).strip()
        if text:
            texts.append(text)
    return " ".join(texts).replace("|", "\\|").replace("\n", " ")


def _docx_table_lines(table: Any) -> list[str]:
    lines = []
    for row in table.iter(f"{_W}tr"):
        if row.getparent() is not table:
            continue  # rows of a nested table are read through their cell
        cells = [_docx_cell_text(cell) for cell in row.findall(f"{_W}tc")]
        if any(cells):
            lines.append("| " + " | ".join(cells) + " |")
    return lines


def _docx_blocks(parent: Any) -> Any:
    for child in parent:
        if child.tag in (f"{_W}p", f"{_W}tbl"):
            yield child
        elif child.tag == f"{_W}sdt":
            content = child.find(f"{_W}sdtContent")
            if content is not None:
                yield from _docx_blocks(content)


def _extract_docx(data: bytes, pages: str | None) -> Extraction:
    _check_zip(data)
    import docx

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:
        raise DocumentError(f"The Word document could not be read ({type(exc).__name__}).") from exc
    style_names = _docx_style_names(document)

    pages_text: list[list[str]] = [[]]
    produced = 0
    breaks = 0
    cut = False

    def page_has_content() -> bool:
        return any(line.strip() for line in pages_text[-1])

    def add(text: str) -> bool:
        """Append one line within the extraction budget (its newline counts too);
        returns False once anything was cut."""
        nonlocal produced, cut
        room = MAX_EXTRACTED_CHARS - produced - 1
        if not text and room < 0:
            return not cut  # a blank separator that does not fit loses nothing
        if len(text) > room:
            cut = True
            if room <= 0:
                return False
            text = text[:room]
        pages_text[-1].append(text)
        produced += len(text) + 1
        return not cut

    for block in _docx_blocks(document.element.body):
        if cut or produced >= MAX_EXTRACTED_CHARS:
            cut = True  # blocks remain unread
            break
        if block.tag == f"{_W}tbl":
            for table_line in _docx_table_lines(block):
                if not add(table_line):
                    break
            add("")
            continue
        prefix = _docx_paragraph_prefix(block, style_names)
        fragments = _docx_runs(block)
        line: list[str] = []
        for fragment in fragments:
            if fragment is _PAGE_BREAK:
                if "".join(line).strip():
                    if not add(prefix + "".join(line).strip()):
                        # Nothing after the cut is read, not even this page
                        # break: the clipped page stays the last page.
                        line = []
                        break
                    prefix = ""
                line = []
                # Word writes an explicit break and then a rendered break for
                # the same page turn; only a page with content starts a new one.
                if page_has_content():
                    pages_text.append([])
                    breaks += 1
                continue
            line.append(fragment)
        full = "".join(line).strip()
        if full and add(prefix + full) and prefix.startswith("#"):
            add("")

    by_page = bool(pages) and str(pages).strip().lower() not in ("", "all", "1")
    if breaks == 0:
        if by_page:
            if cut:
                raise DocumentError(
                    "This Word document reaches the server's extraction limit before its "
                    "first saved page break, so it cannot be selected by page; only its "
                    "beginning can be read (omit 'pages')."
                )
            raise DocumentError(
                "This Word document has no saved page breaks, so it cannot be "
                "selected by page. Omit 'pages' and use offset/max_chars instead."
            )
        text = _clean_lines("\n".join(pages_text[0]))
        return Extraction(
            kind="docx", unit=None, total_units=None,
            segments=[Segment(number=None, heading="Document", text=text, method="docx")],
            notes=["The document was cut at the server's extraction limit."] if cut else [],
            truncated=cut,
        )

    total = len(pages_text)
    reaches_cut = False
    if cut:
        # Reading stopped on page ``total``: pages are known only that far, so
        # the selection is checked against what was read, and a request for a
        # later page is cut content, not a page "past the end".
        if not pages or str(pages).strip().lower() == "all":
            selected, reaches_cut = list(range(1, total + 1)), True
        else:
            parts = range_parts(str(pages), "page")
            selected = sorted({
                n for start, end in parts for n in range(start, min(total if end is None else end, total) + 1)
            })
            reaches_cut = any(end is None or end >= total for _start, end in parts)
            if not selected:
                raise DocumentError(
                    f"Only pages 1-{total} of this Word document fit within the server's "
                    f"extraction limit; page {min(start for start, _end in parts)} was not read."
                )
        notes: list[str] = []
    else:
        selected, notes = parse_page_ranges(pages, total, "page")
    segments = [
        Segment(
            number=n, heading=f"Page {n}", text=_clean_lines("\n".join(pages_text[n - 1])), method="docx"
        )
        for n in selected
    ]
    notes.append(
        "Word page numbers come from the page breaks saved in the file by the "
        "last program that laid it out; they can differ slightly from a printout."
    )
    if reaches_cut:
        notes.append(
            f"The document was cut at the server's extraction limit on page {total}; "
            "later pages were not read, so the page count is incomplete."
        )
    return Extraction(kind="docx", unit="page", total_units=total, segments=segments, notes=notes,
                      truncated=reaches_cut, total_known=not cut)


def _pptx_shape_lines(shape: Any, lines: list[str], skip_id: int | None, counters: dict[str, int]) -> None:
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    if getattr(shape, "shape_id", None) == skip_id:
        return
    shape_type = getattr(shape, "shape_type", None)
    if shape_type == MSO_SHAPE_TYPE.GROUP:
        for child in _sorted_shapes(shape.shapes):
            _pptx_shape_lines(child, lines, skip_id, counters)
        return
    if getattr(shape, "has_table", False):
        for row in shape.table.rows:
            cells = [_clean_lines(cell.text).replace("\n", " ").replace("|", "\\|") for cell in row.cells]
            if any(cells):
                lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
        return
    if getattr(shape, "has_chart", False):
        chart = shape.chart
        title = ""
        try:
            if chart.has_title and chart.chart_title.has_text_frame:
                title = chart.chart_title.text_frame.text
        except Exception:
            title = ""
        lines.append(f"[chart{': ' + title if title else ''}]")
        return
    if getattr(shape, "has_text_frame", False):
        for paragraph in shape.text_frame.paragraphs:
            text = _clean_lines(paragraph.text)
            if text.strip():
                indent = "  " * min(int(paragraph.level or 0), 8)
                lines.append(f"{indent}{text}")
        return
    if shape_type == MSO_SHAPE_TYPE.PICTURE:
        counters["images"] = counters.get("images", 0) + 1


def _sorted_shapes(shapes: Any) -> list[Any]:
    def key(shape: Any) -> tuple[int, int]:
        top = shape.top if getattr(shape, "top", None) is not None else 1 << 40
        left = shape.left if getattr(shape, "left", None) is not None else 1 << 40
        return (int(top), int(left))

    return sorted(shapes, key=key)


def _extract_pptx(data: bytes, pages: str | None) -> Extraction:
    _check_zip(data)
    from pptx import Presentation

    try:
        presentation = Presentation(io.BytesIO(data))
    except Exception as exc:
        raise DocumentError(f"The presentation could not be read ({type(exc).__name__}).") from exc
    slides = list(presentation.slides)
    total = len(slides)
    if total == 0:
        return Extraction(kind="pptx", unit="slide", total_units=0, segments=[], notes=["The presentation has no slides."])
    selected, notes = parse_page_ranges(pages, total, "slide")
    segments = []
    produced = 0
    truncated = False
    for number in selected:
        if produced >= MAX_EXTRACTED_CHARS:
            truncated = True
            notes.append(f"Stopped before slide {number}: the server's extraction limit was reached.")
            break
        slide = slides[number - 1]
        title_shape = None
        try:
            title_shape = slide.shapes.title
        except Exception:
            title_shape = None
        title = _clean_lines(title_shape.text_frame.text) if title_shape is not None and title_shape.has_text_frame else ""
        lines: list[str] = []
        counters: dict[str, int] = {}
        skip_id = title_shape.shape_id if title_shape is not None else None
        for shape in _sorted_shapes(slide.shapes):
            _pptx_shape_lines(shape, lines, skip_id, counters)
        if counters.get("images"):
            lines.append(f"[{counters['images']} image(s) on this slide; use render tools or OCR for their content]")
        if slide.has_notes_slide:
            notes_frame = slide.notes_slide.notes_text_frame
            notes_text = _clean_lines(notes_frame.text) if notes_frame is not None else ""
            if notes_text.strip():
                lines.extend(["", "Speaker notes:", notes_text])
        heading = f"Slide {number}" + (f": {title.splitlines()[0][:150]}" if title.strip() else "")
        full = _clean_lines("\n".join(lines))
        slide_text = full[: MAX_EXTRACTED_CHARS - produced]
        if len(slide_text) < len(full):
            truncated = True
            notes.append(f"Slide {number} was cut at the server's extraction limit.")
        produced += len(slide_text)
        segments.append(Segment(number=number, heading=heading, text=slide_text, method="pptx"))
    return Extraction(kind="pptx", unit="slide", total_units=total, segments=segments, notes=notes, truncated=truncated)


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime.datetime):
        if value.time() == datetime.time(0, 0):
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return format(value, ".10g")
    return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _extract_xlsx(data: bytes, pages: str | None) -> Extraction:
    _check_zip(data)
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise DocumentError(f"The workbook could not be read ({type(exc).__name__}).") from exc
    try:
        sheets = list(workbook.worksheets)
        total = len(sheets)
        if total == 0:
            return Extraction(kind="xlsx", unit="sheet", total_units=0, segments=[], notes=["The workbook has no worksheets."])
        selected, notes = parse_page_ranges(pages, total, "sheet")
        segments = []
        produced = 0
        cells_cut = stopped = False
        for number in selected:
            sheet = sheets[number - 1]
            rows: list[str] = []
            truncated = False
            for row in sheet.iter_rows(values_only=True):
                values = [_cell_text(v) for v in row]
                while values and not values[-1]:
                    values.pop()
                if not values:
                    continue
                if any(len(value) > MAX_CELL_CHARS for value in values):
                    cells_cut = True
                    values = [value[:MAX_CELL_CHARS] for value in values]
                line = "\t".join(values)
                if len(line) > MAX_ROW_CHARS:
                    cells_cut = True
                    line = line[:MAX_ROW_CHARS]
                rows.append(line)
                produced += len(line)
                if len(rows) >= MAX_SHEET_ROWS or produced > MAX_EXTRACTED_CHARS:
                    truncated = True
                    break
            note = f"stopped after {len(rows)} non-empty rows" if truncated else ""
            segments.append(Segment(
                number=number, heading=f"Sheet {number}: {sheet.title}",
                text="\n".join(rows), method="xlsx (cell values)", note=note,
            ))
            if produced > MAX_EXTRACTED_CHARS:
                if number != selected[-1]:
                    stopped = True
                    notes.append("Stopped at the server's extraction limit; request later sheets separately.")
                break
        if cells_cut:
            notes.append(
                f"Cells longer than {MAX_CELL_CHARS:,} characters and rows longer than "
                f"{MAX_ROW_CHARS:,} were cut."
            )
        notes.append(
            "Formulas are shown as the values last saved in the file; a cell whose "
            "value was never calculated appears empty."
        )
        return Extraction(kind="xlsx", unit="sheet", total_units=total, segments=segments, notes=notes,
                          truncated=cells_cut or stopped)
    finally:
        workbook.close()


def decode_text(data: bytes, *, partial: bool = False) -> str:
    """Decode text bytes: BOM, then strict UTF-8, then Windows-1252.

    ``partial``: ``data`` is a prefix of a longer file, so it may end inside a
    UTF-8 sequence; that incomplete tail does not make the file Windows-1252.
    """
    if data.startswith(codecs.BOM_UTF8):
        return data[len(codecs.BOM_UTF8):].decode("utf-8", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if partial and exc.reason == "unexpected end of data" and exc.start >= len(data) - 3:
            return data[: exc.start].decode("utf-8")
        return data.decode("cp1252", errors="replace")


def _single_unit(pages: str | None, kind: str) -> None:
    if pages and str(pages).strip().lower() not in ("", "all", "1"):
        raise DocumentError(
            f"A {KIND_LABELS.get(kind, kind)} file has no pages to select. Omit "
            "'pages' and use offset/max_chars to read it in parts."
        )


_CUT_NOTE = "The file was cut at the server's extraction limit."


def _extract_text(data: bytes, pages: str | None) -> Extraction:
    _single_unit(pages, "text")
    window = MAX_EXTRACTED_CHARS * 2
    text = _clean_lines(decode_text(data[:window], partial=len(data) > window))
    truncated = len(data) > window or len(text) > MAX_EXTRACTED_CHARS
    return Extraction(kind="text", unit=None, total_units=None,
                      segments=[Segment(None, "Document", text[:MAX_EXTRACTED_CHARS], "plain text")],
                      notes=[_CUT_NOTE] if truncated else [], truncated=truncated)


def _extract_html(data: bytes, pages: str | None) -> Extraction:
    _single_unit(pages, "html")
    window = MAX_EXTRACTED_CHARS * 4
    text = _clean_lines(strip_html_tags(decode_text(data[:window], partial=len(data) > window)))
    truncated = len(data) > window or len(text) > MAX_EXTRACTED_CHARS
    return Extraction(kind="html", unit=None, total_units=None,
                      segments=[Segment(None, "Document", text[:MAX_EXTRACTED_CHARS], "html")],
                      notes=[_CUT_NOTE] if truncated else [], truncated=truncated)


def open_image(data: bytes) -> Any:
    """Decode an image safely: pixel cap before decoding, EXIF rotation applied."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        image = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError) as exc:
        raise DocumentError("The image could not be decoded.") from exc
    width, height = image.size
    if width * height > MAX_IMAGE_PIXELS:
        image.close()
        raise DocumentError(
            f"The image is {width}x{height} pixels, above the {MAX_IMAGE_PIXELS:,}-pixel limit."
        )
    try:
        image.seek(0)
        image.load()
        return ImageOps.exif_transpose(image)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise DocumentError("The image could not be decoded.") from exc


def _extract_image(data: bytes, pages: str | None, ocr_mode: str) -> Extraction:
    _single_unit(pages, "image")
    image = open_image(data)
    segment = Segment(number=None, heading="Image", text="", method="none")
    extraction = Extraction(kind="image", unit=None, total_units=None, segments=[segment])
    if ocr_mode == "off":
        image.close()
        segment.note = "image file; OCR was turned off for this call"
        return extraction
    _apply_ocr(extraction, [(segment, image)], "force")
    if extraction.ocr_backend is None and not segment.note:
        segment.note = "image file; OCR unavailable"
    return extraction


def extract(
    data: bytes,
    kind: str,
    *,
    pages: str | None = None,
    ocr_mode: str = "auto",
    ocr_budget: int | None = None,
) -> Extraction:
    """Extract text from ``data`` (already classified by ``detect_kind``).

    Synchronous and CPU-bound; call through ``run_document_job``.
    """
    if ocr_mode not in VALID_OCR_MODES:
        raise DocumentError(f"ocr must be one of auto, force, off (got {ocr_mode!r}).")
    budget = get_config().ocr_max_pages if ocr_budget is None else max(0, ocr_budget)
    return _extract_kind(data, kind, pages, ocr_mode, budget)


def _extract_kind(data: bytes, kind: str, pages: str | None, ocr_mode: str, budget: int) -> Extraction:
    if kind == "pdf":
        return _extract_pdf(data, pages, ocr_mode, budget)
    if kind == "docx":
        return _extract_docx(data, pages)
    if kind == "pptx":
        return _extract_pptx(data, pages)
    if kind == "xlsx":
        return _extract_xlsx(data, pages)
    if kind == "html":
        return _extract_html(data, pages)
    if kind == "text":
        return _extract_text(data, pages)
    if kind == "image":
        return _extract_image(data, pages, ocr_mode)
    raise UnsupportedDocumentError(f"Unsupported document kind: {kind}")


def extract_job(data: bytes, kind: str, pages: str | None, ocr_mode: str, ocr_budget: int | None) -> Extraction:
    """Positional entry point for worker processes (see run_document_job)."""
    return extract(data, kind, pages=pages, ocr_mode=ocr_mode, ocr_budget=ocr_budget)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

@dataclass
class RenderedPage:
    number: int
    label: str
    width: int
    height: int
    mime_type: str
    data: bytes


@dataclass
class RenderResult:
    total_pages: int
    pages: list[RenderedPage]
    notes: list[str] = field(default_factory=list)


def _encode(image: Any, image_format: str) -> tuple[bytes, str]:
    """Encode for an MCP image block.

    A PNG over MAX_SINGLE_IMAGE_BYTES (photos, scans) is re-encoded as JPEG,
    because several clients reject single images of about 5 MB.
    """
    if image_format != "jpeg":
        buffer = io.BytesIO()
        png = image if image.mode in ("RGB", "L", "RGBA", "LA", "P") else image.convert("RGB")
        png.save(buffer, format="PNG", optimize=False, compress_level=6)
        if buffer.tell() <= MAX_SINGLE_IMAGE_BYTES:
            return buffer.getvalue(), "image/png"
    buffer = io.BytesIO()
    jpeg = image if image.mode in ("RGB", "L") else image.convert("RGB")
    jpeg.save(buffer, format="JPEG", quality=85, optimize=True)
    return buffer.getvalue(), "image/jpeg"


def render_pdf(
    data: bytes,
    pages: str | None,
    *,
    dpi: int,
    image_format: str,
    grayscale: bool,
    max_pages: int,
    max_long_edge: int,
) -> RenderResult:
    """Rasterize selected PDF pages. Synchronous; call via run_document_job."""
    notes: list[str] = []
    rendered: list[RenderedPage] = []
    used = 0
    with _PDFIUM_LOCK:
        document = _open_pdf(data)
        try:
            total = len(document)
            selected, range_notes = parse_page_ranges(pages or "1", total, "page")
            notes.extend(range_notes)
            if len(selected) > max_pages:
                notes.append(
                    f"Only the first {max_pages} selected pages were rendered "
                    f"(limit per call); next: pages='{format_ranges(selected[max_pages:])}'."
                )
                selected = selected[:max_pages]
            for number in selected:
                page = document[number - 1]
                try:
                    image = _render_page_image(page, dpi, max_long_edge, grayscale)
                finally:
                    page.close()
                try:
                    payload, mime = _encode(image, image_format)
                    width, height = image.size
                finally:
                    image.close()
                if rendered and used + len(payload) > MAX_RENDER_BYTES:
                    remaining = [n for n in selected if n >= number]
                    notes.append(
                        "Stopped before the response grew too large; request "
                        f"pages='{format_ranges(remaining)}' next, or lower dpi."
                    )
                    break
                used += len(payload)
                rendered.append(RenderedPage(
                    number=number, label=_pdf_page_label(document, number - 1),
                    width=width, height=height, mime_type=mime, data=payload,
                ))
        finally:
            document.close()
    return RenderResult(total_pages=total, pages=rendered, notes=notes)


def render_pdf_job(
    data: bytes, pages: str | None, dpi: int, image_format: str, grayscale: bool,
    max_pages: int, max_long_edge: int,
) -> RenderResult:
    """Positional entry point for worker processes."""
    return render_pdf(
        data, pages, dpi=dpi, image_format=image_format, grayscale=grayscale,
        max_pages=max_pages, max_long_edge=max_long_edge,
    )


def render_image_job(data: bytes, image_format: str, grayscale: bool, max_long_edge: int) -> RenderResult:
    """Positional entry point for worker processes."""
    return render_image_file(data, image_format=image_format, grayscale=grayscale, max_long_edge=max_long_edge)


def render_image_file(data: bytes, *, image_format: str, grayscale: bool, max_long_edge: int) -> RenderResult:
    """Re-encode an image file as one page, scaled to ``max_long_edge``."""
    image = open_image(data)
    try:
        if grayscale:
            image = image.convert("L")
        width, height = image.size
        longest = max(width, height)
        if longest > max_long_edge:
            ratio = max_long_edge / longest
            image = image.resize((max(1, int(width * ratio)), max(1, int(height * ratio))))
        payload, mime = _encode(image, image_format)
        width, height = image.size
    finally:
        image.close()
    return RenderResult(total_pages=1, pages=[RenderedPage(1, "", width, height, mime, payload)])
