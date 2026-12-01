"""Optical character recognition for scanned PDF pages and images.

Two optional backends, chosen with ``OCR_BACKEND``:

- ``tesseract``: the Tesseract command-line program (``OCR_TESSERACT_CMD``,
  default ``tesseract`` on ``PATH``). Installed separately (apt, brew, or the
  Windows installer).
- ``rapidocr``: the ``rapidocr`` + ``onnxruntime`` Python packages
  (``pip install "canvas-mcp[ocr]"``). The models ship inside the wheel, so it
  needs no system packages and makes no network requests.

``auto`` (default) uses tesseract when it is installed and rapidocr otherwise;
``off`` disables OCR. When no backend is available, the document tools still
work and say that OCR was unavailable instead of failing.

All functions here are synchronous and CPU-bound: call them from a worker
thread (``core.documents`` does), never on the event loop.
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .config import get_config

if TYPE_CHECKING:
    from PIL.Image import Image

VALID_OCR_BACKENDS = frozenset({"auto", "tesseract", "rapidocr", "off"})
#: Text kept from one tesseract run (a page of text is a few KB).
MAX_OCR_OUTPUT_BYTES = 1024 * 1024


class OcrUnavailableError(RuntimeError):
    """No OCR backend is configured or installed."""


class OcrFailedError(RuntimeError):
    """The backend ran but could not produce text (timeout, crash)."""


@dataclass(frozen=True)
class OcrText:
    text: str
    backend: str


_rapidocr_engine: Any = None
_rapidocr_lock = threading.Lock()
_rapidocr_import_error: str | None = None


def _tesseract_path() -> str | None:
    return shutil.which(get_config().ocr_tesseract_cmd)


def _rapidocr_available() -> bool:
    global _rapidocr_import_error
    if _rapidocr_import_error is not None:
        return False
    try:
        importlib.import_module("rapidocr")
    except Exception as exc:  # ImportError, or onnxruntime failing to load
        _rapidocr_import_error = f"{type(exc).__name__}: {exc}"
        return False
    return True


def resolve_backend() -> str | None:
    """The backend OCR would use right now, or None when OCR is unavailable."""
    choice = get_config().ocr_backend
    if choice not in VALID_OCR_BACKENDS or choice == "off":
        return None
    if choice in ("auto", "tesseract") and _tesseract_path():
        return "tesseract"
    if choice in ("auto", "rapidocr") and _rapidocr_available():
        return "rapidocr"
    return None


def unavailable_reason() -> str:
    """One line explaining why OCR is unavailable, for tool output."""
    choice = get_config().ocr_backend
    if choice == "off":
        return "OCR is disabled on this server (OCR_BACKEND=off)."
    if choice not in VALID_OCR_BACKENDS:
        return f"OCR_BACKEND={choice!r} is not one of auto, tesseract, rapidocr, off."
    if choice == "tesseract":
        return "OCR_BACKEND=tesseract but the tesseract program was not found."
    if choice == "rapidocr":
        return "OCR_BACKEND=rapidocr but the rapidocr package is not installed."
    return (
        "No OCR engine is installed on this server (install tesseract, or "
        'pip install "canvas-mcp[ocr]").'
    )


def _ocr_tesseract(image: Image) -> str:
    cmd = _tesseract_path()
    if cmd is None:
        raise OcrUnavailableError(unavailable_reason())
    config = get_config()
    # Private directory, removed even when tesseract fails or times out.
    with tempfile.TemporaryDirectory(prefix="canvas-mcp-ocr-") as tmp:
        src = os.path.join(tmp, "page.png")
        image.save(src, format="PNG")
        # A minimal environment: tesseract needs no server settings or secrets.
        env = {
            name: os.environ[name]
            for name in ("PATH", "TESSDATA_PREFIX", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP")
            if name in os.environ
        }
        # Keep tesseract to one OpenMP thread per page on a shared box.
        env["OMP_THREAD_LIMIT"] = "1"
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
                [cmd, src, "stdout", "-l", config.ocr_language, "--psm", "3"],
                capture_output=True,
                timeout=config.ocr_timeout_sec,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OcrFailedError(
                f"tesseract timed out after {config.ocr_timeout_sec}s"
            ) from exc
        except OSError as exc:
            raise OcrFailedError(f"tesseract could not run: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()[:200]
        raise OcrFailedError(f"tesseract exited with {completed.returncode}: {detail}")
    return completed.stdout[:MAX_OCR_OUTPUT_BYTES].decode("utf-8", errors="replace")


def _rapidocr_get_engine() -> Any:
    global _rapidocr_engine
    with _rapidocr_lock:
        if _rapidocr_engine is None:
            # Optional extra: loaded by name so the core install never needs it.
            rapid_ocr = importlib.import_module("rapidocr").RapidOCR
            threads = get_config().ocr_threads
            _rapidocr_engine = rapid_ocr(params={
                "Global.log_level": "error",
                "EngineConfig.onnxruntime.intra_op_num_threads": threads,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            })
        return _rapidocr_engine


def _lines_from_boxes(boxes: Any, texts: Any) -> str:
    """Rebuild reading order: group boxes into rows by vertical overlap."""
    items: list[tuple[float, float, float, str]] = []
    for box, text in zip(boxes, texts, strict=False):
        if not text:
            continue
        ys = [float(point[1]) for point in box]
        xs = [float(point[0]) for point in box]
        top, bottom = min(ys), max(ys)
        items.append((top, bottom, min(xs), str(text)))
    items.sort(key=lambda item: (item[0], item[2]))

    rows: list[list[tuple[float, float, float, str]]] = []
    for item in items:
        if rows:
            row = rows[-1]
            row_top = min(i[0] for i in row)
            row_bottom = max(i[1] for i in row)
            height = max(1.0, row_bottom - row_top)
            center = (item[0] + item[1]) / 2
            if row_top - 0.25 * height <= center <= row_bottom + 0.25 * height:
                row.append(item)
                continue
        rows.append([item])
    return "\n".join(
        "  ".join(i[3] for i in sorted(row, key=lambda i: i[2])) for row in rows
    )


def _ocr_rapidocr(image: Image) -> str:
    if not _rapidocr_available():
        raise OcrUnavailableError(unavailable_reason())
    np = importlib.import_module("numpy")
    engine = _rapidocr_get_engine()
    rgb = image.convert("RGB")
    # RapidOCR expects BGR like OpenCV.
    array = np.asarray(rgb)[:, :, ::-1].copy()
    try:
        result = engine(array)
    except Exception as exc:  # onnxruntime errors are not a stable type
        raise OcrFailedError(f"rapidocr failed: {type(exc).__name__}") from exc
    texts = getattr(result, "txts", None)
    boxes = getattr(result, "boxes", None)
    if not texts or boxes is None:
        return ""
    return _lines_from_boxes(boxes, texts)


def ocr_image(image: Image) -> OcrText:
    """Recognize text in a PIL image with the configured backend.

    Raises OcrUnavailableError when no backend is available and OcrFailedError
    when the backend fails on this image.
    """
    backend = resolve_backend()
    if backend is None:
        raise OcrUnavailableError(unavailable_reason())
    if backend == "tesseract":
        text = _ocr_tesseract(image)
    else:
        text = _ocr_rapidocr(image)
    return OcrText(text=_clean(text), backend=backend)


def _clean(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    cleaned = "\n".join(lines).strip()
    while "\n\n\n" in cleaned:
        cleaned = cleaned.replace("\n\n\n", "\n\n")
    return cleaned
