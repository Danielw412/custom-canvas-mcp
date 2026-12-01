"""Read Canvas files by ID for the document tools.

Every read is authorized by Canvas with the caller's own token: the file's
metadata is fetched on each call (``GET /files/{id}`` or, when a course is
given, ``GET /courses/{course}/files/{id}``), and only then may cached bytes or
cached extracted text be reused. A file that has since been locked, hidden or
deleted is reported as unavailable even if a copy is cached.

The cache is in memory only, per credential (an HMAC of the token and API URL
under a per-process random key, so the digest is useless outside this
process), bounded in total size (``DOCUMENT_CACHE_MB``) and age
(``DOCUMENT_CACHE_TTL``), and keyed by the file's ``updated_at`` and size so an
edited file is never served stale.

Downloads reuse ``canvas_file_download_client`` (which drops the Canvas token
once a redirect leaves the Canvas origin) and add, for these tools only:
HTTPS-only hops, no redirects to loopback/private/link-local address literals
or ``localhost``, at most 5 redirects, a byte cap, and an overall time limit.
Signed download URLs never appear in tool output or error messages.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import secrets
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import httpx

from .client import canvas_file_download_client, is_canvas_origin, make_canvas_request
from .config import get_config
from .credentials import get_request_credentials, is_http_request_active
from .logging import log_warning
from .validation import coerce_canvas_id

MAX_REDIRECTS = 5
_PROCESS_KEY = secrets.token_bytes(32)


class FileAccessError(Exception):
    """A Canvas file could not be read; the message is safe to show."""


@dataclass(frozen=True)
class CanvasFile:
    """Canvas file metadata (names are uploader-controlled: fence on output)."""

    file_id: str
    course_id: str | None
    display_name: str
    content_type: str
    size: int
    updated_at: str
    html_url: str
    download_url: str | None = None
    locked_for_user: bool = False

    @property
    def extension(self) -> str:
        name = self.display_name or ""
        return name.rsplit(".", 1)[-1].lower() if "." in name else ""


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

class _BoundedCache:
    """LRU + TTL cache bounded by the summed size of its values."""

    def __init__(self) -> None:
        self._items: OrderedDict[tuple[Any, ...], tuple[float, int, Any]] = OrderedDict()
        self._bytes = 0

    def _limit(self) -> int:
        return int(get_config().document_cache_mb) * 1024 * 1024

    def get(self, key: tuple[Any, ...]) -> Any | None:
        entry = self._items.get(key)
        if entry is None:
            return None
        expires, size, value = entry
        if expires < time.monotonic():
            self._items.pop(key, None)
            self._bytes -= size
            return None
        self._items.move_to_end(key)
        return value

    def put(self, key: tuple[Any, ...], value: Any, size: int, ttl: float | None = None) -> None:
        limit = self._limit()
        # DOCUMENT_CACHE_TTL caps every entry (0 turns the cache off).
        ttl = get_config().document_cache_ttl if ttl is None else min(ttl, get_config().document_cache_ttl)
        if limit <= 0 or ttl <= 0 or size > limit // 2:
            return
        old = self._items.pop(key, None)
        if old is not None:
            self._bytes -= old[1]
        self._items[key] = (time.monotonic() + ttl, size, value)
        self._bytes += size
        while self._bytes > limit and self._items:
            _key, (_expires, old_size, _value) = self._items.popitem(last=False)
            self._bytes -= old_size

    def clear(self) -> None:
        self._items.clear()
        self._bytes = 0


_cache = _BoundedCache()


def clear_document_cache() -> None:
    """Drop every cached file and extraction (tests, credential rotation)."""
    _cache.clear()


def credential_scope() -> str | None:
    """A per-process digest of the active Canvas credential, or None.

    None (no caching) when an HTTP request carries no credential; such a
    request fails at the Canvas call anyway.
    """
    credentials = get_request_credentials()
    if credentials is not None:
        material = f"{credentials.api_url}\0{credentials.api_token}"
    elif is_http_request_active():
        return None
    else:
        config = get_config()
        material = f"{config.canvas_api_url}\0{config.canvas_api_token}"
    return hmac.new(_PROCESS_KEY, material.encode("utf-8"), hashlib.sha256).hexdigest()


def cache_get(kind: str, file: CanvasFile, *extra: Any) -> Any | None:
    scope = credential_scope()
    if scope is None:
        return None
    return _cache.get((kind, scope, file.course_id, file.file_id, file.updated_at, file.size, *extra))


def cache_put(kind: str, file: CanvasFile, value: Any, size: int, *extra: Any) -> None:
    scope = credential_scope()
    if scope is None:
        return
    _cache.put((kind, scope, file.course_id, file.file_id, file.updated_at, file.size, *extra), value, size)


def cache_get_scoped(key: tuple[Any, ...]) -> Any | None:
    """Cache lookup for non-file data (search listings), scoped to the caller."""
    scope = credential_scope()
    return None if scope is None else _cache.get(("scoped", scope, *key))


def cache_put_scoped(key: tuple[Any, ...], value: Any, size: int) -> None:
    """Cache course content for search, for ``CACHE_TTL`` (300 s by default).

    Course content has no cheap per-item authorization check, so it is kept
    only briefly; search re-reads the caller's course list on every call and
    reuses cached content only for courses that list still contains.
    """
    scope = credential_scope()
    if scope is not None:
        _cache.put(("scoped", scope, *key), value, size, ttl=get_config().cache_ttl)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------

def canvas_web_base() -> str:
    """Canvas web origin (the API URL without its /api/vN suffix)."""
    credentials = get_request_credentials()
    api_url = credentials.api_url if credentials else get_config().canvas_api_url
    base = api_url.rstrip("/")
    marker = base.rfind("/api/v")
    return base[:marker] if marker != -1 else base


def file_html_url(file_id: str, course_id: str | None) -> str:
    base = canvas_web_base()
    if course_id:
        return f"{base}/courses/{course_id}/files/{file_id}"
    return f"{base}/files/{file_id}"


def file_from_record(record: dict[str, Any], course_id: str | None) -> CanvasFile | None:
    """Build CanvasFile from a Canvas file object (list or single read)."""
    raw_id = record.get("id")
    if raw_id is None or isinstance(raw_id, bool):
        return None
    file_id = coerce_canvas_id(raw_id)
    if file_id is None:
        return None
    size = record.get("size")
    return CanvasFile(
        file_id=file_id,
        course_id=course_id,
        display_name=str(record.get("display_name") or record.get("filename") or f"file_{file_id}"),
        content_type=str(record.get("content-type") or record.get("content_type") or ""),
        size=int(size) if isinstance(size, int) and size >= 0 else 0,
        updated_at=str(record.get("updated_at") or record.get("modified_at") or ""),
        html_url=file_html_url(file_id, course_id),
        download_url=record.get("url") or None,
        locked_for_user=bool(record.get("locked_for_user")),
    )


def _status(error: Any) -> int | None:
    text = str(error)
    if text.startswith("HTTP error: "):
        try:
            return int(text[12:15])
        except ValueError:
            return None
    return None


def explain_canvas_error(error: Any, what: str) -> str:
    """Short, safe explanation of a failed Canvas read (no response bodies)."""
    status = _status(error)
    if status in (401, 403):
        if "rate limit" in str(error).lower():
            return f"{what}: Canvas rate limit reached; try again in a minute."
        return f"{what}: access denied by Canvas (HTTP {status}); it may be locked, unpublished, or not visible to you."
    if status == 404:
        return f"{what}: not found (HTTP 404)."
    if status is not None:
        return f"{what}: Canvas returned HTTP {status}."
    text = str(error)
    if "token required" in text.lower():
        return f"{what}: no Canvas credentials on this request."
    return f"{what}: the request to Canvas failed."


async def get_file(file_id: str | int, course_id: str | None = None) -> CanvasFile:
    """Fetch a file's metadata with the caller's token (authorization check).

    Raises FileAccessError with a user-facing reason.
    """
    numeric = coerce_canvas_id(file_id)
    if numeric is None:
        raise FileAccessError(f"file_id must be a numeric Canvas ID (got {str(file_id)[:40]!r}).")
    endpoint = f"/courses/{course_id}/files/{numeric}" if course_id else f"/files/{numeric}"
    response = await make_canvas_request("get", endpoint)
    if course_id and isinstance(response, dict) and str(response.get("error", "")).startswith("HTTP error: 404"):
        # A link in course content can point at a file that lives in another
        # context (a teacher's user files, another course). Canvas still
        # checks the caller's access on the context-free route.
        response = await make_canvas_request("get", f"/files/{numeric}")
        course_id = None
    if isinstance(response, dict) and "error" in response:
        raise FileAccessError(explain_canvas_error(response["error"], f"File {numeric}"))
    if not isinstance(response, dict):
        raise FileAccessError(f"File {numeric}: unexpected response from Canvas.")
    file = file_from_record(response, course_id)
    if file is None:
        raise FileAccessError(f"File {numeric}: unexpected response from Canvas.")
    return file


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------

def _blocked_host(host: str) -> bool:
    lowered = host.strip("[]").lower().rstrip(".")
    if lowered in ("localhost",) or lowered.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(lowered)
    except ValueError:
        return False
    return (
        address.is_loopback or address.is_private or address.is_link_local
        or address.is_reserved or address.is_multicast or address.is_unspecified
    )


async def _guard_hop(request: httpx.Request) -> None:
    url = request.url
    if url.scheme != "https" and not is_canvas_origin(url):
        raise FileAccessError("The file download was redirected to a non-HTTPS address; refused.")
    if _blocked_host(url.host or "") and not is_canvas_origin(url):
        raise FileAccessError("The file download was redirected to a private address; refused.")


def document_size_limit() -> int:
    """The server's largest file for document processing (DOCUMENT_MAX_FILE_MB), in bytes."""
    return int(get_config().document_max_file_mb * 1024 * 1024)


class _Inflater:
    """Inflate a gzip or deflate body within a byte budget.

    Only ``decompress(data, max_length)`` produces output, so no call returns
    more than one byte past the remaining budget. Every gzip member is read
    (zero padding after the last is ignored), "deflate" may be zlib-wrapped or
    raw, and a stream that ends early is an error, never a short file.
    """

    def __init__(self, encoding: str) -> None:
        self.gzip = encoding in ("gzip", "x-gzip")
        self.wbits = zlib.MAX_WBITS | 16 if self.gzip else zlib.MAX_WBITS
        self.decoder = zlib.decompressobj(self.wbits)
        self.started = False

    def feed(self, data: bytes, room: int) -> bytes:
        """Inflate ``data``. Returns more than ``room`` bytes only to signal overflow."""
        out = bytearray()
        while data:
            if self.decoder.eof:
                if not self.gzip:
                    # One deflate stream per body: anything after it is not part of the file.
                    raise zlib.error("data after the end of the deflate stream")
                if not data.strip(b"\0"):
                    return bytes(out)  # zero padding after the last gzip member
                self.decoder = zlib.decompressobj(self.wbits)  # the next gzip member
            try:
                out += self.decoder.decompress(data, room - len(out) + 1)
            except zlib.error:
                if self.started or self.gzip or self.wbits < 0:
                    raise
                # "deflate" sent without the zlib header (raw deflate).
                self.wbits = -zlib.MAX_WBITS
                self.decoder = zlib.decompressobj(self.wbits)
                continue
            self.started = True
            if len(out) > room:
                return bytes(out)
            data = self.decoder.unused_data if self.decoder.eof else self.decoder.unconsumed_tail
        return bytes(out)

    def finish(self) -> None:
        if not self.decoder.eof:
            raise FileAccessError("The download ended before its compressed data was complete.")


def _content_decoder(encoding: str) -> _Inflater | None:
    """A bounded decoder for a Content-Encoding, None for identity."""
    encoding = encoding.strip().lower()
    if encoding in ("", "identity"):
        return None
    if encoding in ("gzip", "x-gzip", "deflate"):
        return _Inflater(encoding)
    raise FileAccessError("The download used a compression this server does not accept; refused.")


async def download_file(file: CanvasFile, max_bytes: int | None = None) -> bytes:
    """Download a file's bytes (cached per credential). Raises FileAccessError."""
    config = get_config()
    # A caller's own limit can only lower the server's, never raise it.
    limit = document_size_limit() if max_bytes is None else min(max_bytes, document_size_limit())
    if file.size and file.size > limit:
        raise FileAccessError(
            f"The file is {file.size / 1048576:.1f} MB, above this server's "
            f"{limit / 1048576:.0f} MB limit for document processing."
        )
    # Authorization comes from the metadata Canvas just returned for this
    # caller, checked before any cache: a file locked or hidden since it was
    # cached must not be served from memory.
    download_url = file.download_url
    if file.locked_for_user or not download_url:
        raise FileAccessError(
            "Canvas did not provide a download link (the file is locked, not yet "
            "available, or you lack permission)."
        )
    if not is_canvas_origin(download_url):
        # Canvas always hands out a download link on its own origin; anything
        # else is not followed with the caller's session.
        raise FileAccessError("Canvas returned a download link outside the Canvas site; refused.")
    cached = cache_get("bytes", file)
    if cached is not None:
        if len(cached) > limit:
            raise FileAccessError(
                f"The file is larger than the {limit / 1048576:.0f} MB limit for this use."
            )
        return bytes(cached)

    buffer = bytearray()

    def take(chunk: bytes) -> None:
        if len(buffer) + len(chunk) > limit:
            raise FileAccessError(
                f"The file is larger than this server's {limit / 1048576:.0f} MB "
                "limit for document processing."
            )
        buffer.extend(chunk)

    async def read_body(response: httpx.Response) -> None:
        # identity was asked for. A server that compresses anyway is decoded
        # here, never by HTTPX, so the cap bounds the inflated size as well.
        decoder = _content_decoder(response.headers.get("content-encoding", ""))
        try:
            async for raw in response.aiter_raw(chunk_size=65536):
                take(raw if decoder is None else decoder.feed(raw, limit - len(buffer)))
            if decoder is not None:
                decoder.finish()
        except zlib.error as exc:
            raise FileAccessError("The download's compressed data was corrupt.") from exc

    async def fetch() -> None:
        async with canvas_file_download_client() as client:
            # Checked on every hop (HTTPS, no private addresses).
            client.event_hooks["request"].append(_guard_hop)
            request = client.build_request("GET", download_url, headers={"Accept-Encoding": "identity"})
            # Redirects are followed here, not by HTTPX: it would read each
            # redirect's whole body into memory, outside the byte cap.
            for _hop in range(MAX_REDIRECTS + 1):
                response = await client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.next_request is not None:
                        # HTTPX builds the next hop (and drops the Authorization
                        # header when it leaves the Canvas origin); the redirect's
                        # own body is never read.
                        request = response.next_request
                        continue
                    if not 200 <= response.status_code < 300:
                        raise FileAccessError(
                            f"Downloading the file failed (HTTP {response.status_code})."
                        )
                    await read_body(response)
                    return
                finally:
                    await response.aclose()
            raise FileAccessError("The file download redirected too many times.")

    try:
        await asyncio.wait_for(fetch(), timeout=max(30, config.api_timeout * 4))
    except FileAccessError:
        raise
    except TimeoutError as exc:
        raise FileAccessError("Downloading the file timed out.") from exc
    except httpx.TooManyRedirects as exc:
        raise FileAccessError("The file download redirected too many times.") from exc
    except PermissionError as exc:
        raise FileAccessError("No Canvas credentials on this request.") from exc
    except httpx.HTTPError as exc:
        # httpx messages include the signed URL; log and report the type only.
        log_warning("Canvas file download failed", error_type=type(exc).__name__)
        raise FileAccessError(f"Downloading the file failed ({type(exc).__name__}).") from exc

    data = bytes(buffer)
    cache_put("bytes", file, data, len(data))
    return data
