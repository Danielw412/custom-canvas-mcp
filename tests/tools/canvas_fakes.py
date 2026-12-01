"""A small fake Canvas for the document, search and assignment-context tests.

``FakeCanvas.request`` stands in for ``make_canvas_request`` and
``FakeCanvas.paginated`` for ``fetch_all_paginated_results``: both answer from
``routes`` (endpoint -> response) and record every call, so tests can assert
the exact requests a tool made (and that it made no others). File downloads go
through a real ``httpx.AsyncClient`` on a ``MockTransport`` serving
``downloads`` (URL -> bytes, ``("redirect", location[, body])``, ``("encoded",
content_encoding, raw_bytes)``, a status code, or an exception). Request headers
are kept in ``download_headers`` and redirect bodies that were read in ``bodies_read``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

CANVAS = "https://canvas.example.test"
API = CANVAS + "/api/v1"


def http_error(status: int, detail: str = "") -> dict[str, str]:
    return {"error": f"HTTP error: {status}, Details: {detail or {'message': 'nope'}}"}


class _Body(httpx.AsyncByteStream):
    """A response body that arrives in chunks, as from a real connection."""

    def __init__(self, data: bytes, read_log: list[str] | None = None, url: str = "") -> None:
        self.data = data
        self.read_log = read_log
        self.url = url

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self.read_log is not None:
            self.read_log.append(self.url)
        for start in range(0, len(self.data), 65536):
            yield self.data[start:start + 65536]


class FakeCanvas:
    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.downloads: dict[str, Any] = {}
        self.download_log: list[str] = []
        self.download_headers: dict[str, dict[str, str]] = {}
        self.bodies_read: list[str] = []

    # -- files -------------------------------------------------------------
    def add_file(
        self,
        file_id: int,
        content: bytes,
        name: str,
        *,
        course_id: int | None = None,
        content_type: str = "application/octet-stream",
        updated_at: str = "2026-09-01T00:00:00Z",
        size: int | None = None,
        locked: bool = False,
    ) -> dict[str, Any]:
        url = f"{CANVAS}/files/{file_id}/download?download_frd=1&verifier=SIGNED{file_id}SECRET"
        record = {
            "id": file_id,
            "display_name": name,
            "filename": name,
            "content-type": content_type,
            "size": len(content) if size is None else size,
            "updated_at": updated_at,
            "url": "" if locked else url,
            "locked_for_user": locked,
        }
        if course_id is not None:
            self.routes[f"/courses/{course_id}/files/{file_id}"] = record
        self.routes[f"/files/{file_id}"] = record
        self.downloads[url] = content
        return record

    # -- request doubles ---------------------------------------------------
    def _answer(self, method: str, endpoint: str, params: dict[str, Any] | None) -> Any:
        self.calls.append((method, endpoint, params))
        response = self.routes.get(endpoint)
        if callable(response):
            response = response(params)
        if response is None:
            return http_error(404)
        return response

    async def request(self, method: str, endpoint: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return self._answer(method, endpoint, params)

    async def paginated(self, endpoint: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return self._answer("get", endpoint, params)

    def endpoints(self) -> list[str]:
        return [endpoint for _method, endpoint, _params in self.calls]

    # -- downloads ---------------------------------------------------------
    def _transport(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.download_log.append(url)
        self.download_headers[url] = {k.lower(): v for k, v in request.headers.items()}
        answer = self.downloads.get(url)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, tuple) and answer[0] == "encoded":
            _tag, encoding, raw = answer  # bytes exactly as sent, with this Content-Encoding
            return httpx.Response(200, headers={"Content-Encoding": encoding}, stream=_Body(raw))
        if isinstance(answer, tuple) and answer[0] == "redirect":
            if len(answer) == 3:  # a redirect that also carries a body
                return httpx.Response(302, headers={"Location": answer[1]},
                                      stream=_Body(answer[2], self.bodies_read, url))
            return httpx.Response(302, headers={"Location": answer[1]})
        if isinstance(answer, int):
            return httpx.Response(answer)
        if answer is None:
            return httpx.Response(404)
        return httpx.Response(200, headers={"Content-Length": str(len(answer))}, stream=_Body(answer))

    @asynccontextmanager
    async def download_client(self) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(self._transport),
            headers={"Authorization": "Bearer test-token"},
        ) as client:
            yield client
