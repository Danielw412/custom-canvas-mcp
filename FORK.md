# Fork notes: document, search and assignment-context tools + self-hosted deployment

This fork of [vishalsachdev/canvas-mcp](https://github.com/vishalsachdev/canvas-mcp)
(base: upstream `main` at `db45461`, v1.19.0) adds four read-only MCP tools, two
MCP resource templates, an opt-in single-operator HTTP mode, and a deployment kit
for one person's always-on Linux machine. Everything upstream is unchanged in
behavior; existing tools, the write-tool allowlist and the submission confirmation
flow are untouched.

Contents: [What changed](#what-changed) · [New tools](#new-tools) ·
[Tool schemas](#tool-schemas) · [MCP resources and client support](#mcp-resources-and-client-support) ·
[Single-operator HTTP mode](#single-operator-http-mode) · [Configuration](#configuration) ·
[Deployment](#deployment) · [Testing and verification](#testing-and-verification) ·
[Known limitations](#known-limitations) · [Rollback](#rollback)

## What changed

| Area | Files |
|---|---|
| Document engine: type sniffing, PDF/DOCX/PPTX/XLSX/text/HTML/image extraction with page structure, page ranges, output windows, PDF rendering, archive/image/size limits | `src/canvas_mcp/core/documents.py` |
| OCR backends (tesseract CLI or RapidOCR), auto-selected | `src/canvas_mcp/core/ocr.py` |
| Isolated, killable worker processes for all parsing/rendering/OCR | `src/canvas_mcp/core/doc_workers.py` |
| Canvas file access: per-call authorization, hardened download, per-credential cache | `src/canvas_mcp/core/canvas_files.py` |
| Link classifier for Canvas-authored HTML | `src/canvas_mcp/core/canvas_links.py` |
| Tools `extract_file_text`, `render_pdf_pages` and resources | `src/canvas_mcp/tools/documents.py`, `src/canvas_mcp/resources/resources.py` |
| Tool `search_all_courses` | `src/canvas_mcp/tools/search.py` |
| Tool `get_assignment_context` | `src/canvas_mcp/tools/assignment_context.py` |
| Registration (all roles), write-policy and untrusted-content registries | `server.py`, `tools/__init__.py`, `core/tool_policy.py`, `core/untrusted_content.py` |
| Single-operator HTTP mode, `Authorization: Bearer` access keys, duplicate-header refusal | `src/canvas_mcp/server.py`, `core/config.py` |
| Settings | `core/config.py`, `env.template` |
| Dependencies: pypdfium2, pillow, python-docx, python-pptx, openpyxl, defusedxml; optional extra `ocr` = rapidocr + onnxruntime | `pyproject.toml`, `uv.lock` |
| Deployment kit | `deploy/self-hosted/` |
| Docs | `tools/README.md`, `AGENTS.md`, `tools/TOOL_MANIFEST.json`, site facts (`README.md`, `docs/`) via `scripts/sync_site_facts.py` |
| Tests | `tests/core/test_documents.py`, `test_doc_workers.py`, `test_canvas_links.py`, `tests/tools/test_document_tools.py`, `test_search_all_courses.py`, `test_assignment_context.py`, `tests/security/test_operator_mode.py`, `tests/test_self_hosted_deploy.py`, fakes in `tests/tools/canvas_fakes.py` and `document_fixtures.py`; registry/count/guard updates in `tests/test_role_filtering.py`, `test_collection_get_guard.py`, `test_text_encoding_guard.py` |

Tool counts: student profile 51 → 55, educator 96 → 100, all 115 → 119
(manifest 128 → 132). All four tools are read-only and registered for every role.

## New tools

| Tool | What it does |
|---|---|
| `extract_file_text` | Text of a Canvas file by ID: PDF (`--- Page N ---`, printed page labels), DOCX (headings `#`, bullets, tables, Word page breaks), PPTX (`--- Slide N: title ---`, tables, speaker notes), XLSX (`--- Sheet N: name ---`, TSV values), TXT/CSV/MD/JSON, HTML, images. OCR for scanned pages and images (`ocr=auto|force|off`). `pages` ranges, `max_chars` (≤200,000) and `offset` windows, with exact continuation arguments. |
| `render_pdf_pages` | PDF pages (or an image file) as native MCP `ImageContent` blocks with a provenance notice; `pages`, `dpi` 36–300, `png`/`jpeg`, grayscale, optional resource links. |
| `search_all_courses` | One query across all active (optionally concluded) courses: assignments, pages (including pages reachable only via modules), modules and items, announcements, syllabi, discussions (opt-in) and attachment contents (text layer). Filters: courses, content types, date range. Ranked results with fenced excerpts, Canvas URLs, course names and IDs, plus a grouped **Coverage** report of anything not searched. |
| `get_assignment_context` | One call: instructions, all dates (section overrides, checkpoints, availability, lock), submission requirements, your submission state, rubric criteria/ratings, quiz settings or discussion prompt, module placement, extracted text of attached/linked files (OCR within budget), linked pages/assignments/quizzes/discussions, external links (listed, never fetched), the exact dates JSON, **Sources**, **Could not retrieve** and **Not included**. |

Design properties shared by all four:

- **No arbitrary file or URL access.** Inputs are Canvas IDs; links found in
  content are turned into typed Canvas API calls with the caller's token, never
  followed as URLs. Links to other sites are listed only.
- **Authorization on every read.** File metadata is fetched with the caller's
  token on every call and checked (lock state, download link) before any cached
  bytes or text are reused.
- **Hardened downloads.** Canvas-origin download link required; redirects
  followed by the server itself (at most 5, each hop HTTPS-only with no
  loopback/private/link-local/`localhost` target, redirect bodies never read,
  the Canvas token dropped when a hop leaves the Canvas origin), identity
  transfer encoding (a compressed reply is inflated by the server under the
  same cap: no decompression bomb, every gzip member read, a truncated stream
  is an error), byte caps (50 MB; search
  uses the lower of 20 MB and that limit), a time limit, and no signed URL in
  any output or error. Canvas links shown to
  clients never carry query strings (a `verifier=` would grant access).
- **Isolation.** Parsing, rendering and OCR run in a pool of `spawn`ed worker
  processes (default 2) with a per-job wall clock (180 s), an address-space cap
  (4 GB virtual), lower CPU priority, and secret-looking environment variables
  removed. A stuck or crashed worker is killed (with its children) and the pool
  rebuilt; callers get an error, not a hang. PDFium calls are serialized.
- **Limits against hostile files.** Zip entry count read from the EOCD record
  before parsing, total/ratio limits on OCR-free Office archives, entity-free XML
  parsing (python-docx/pptx, defusedxml for openpyxl), image pixel cap before
  decode, render pixel and byte budgets, and extraction caps enforced as text
  accumulates.
- **Untrusted content fencing.** File names, extracted text, excerpts, rubric
  text, labels and link text are fenced with the repository's
  `UNTRUSTED CANVAS CONTENT` markers; images are preceded by a notice.
- **Caching without an index.** In memory only, per credential (HMAC with a
  per-process key), bounded (64 MB) and short-lived (`CACHE_TTL` 300 s for
  search listings, `DOCUMENT_CACHE_TTL` 900 s for files and text), keyed by file
  version. Search re-reads your course list on every call (never cached, inside
  the search deadline): a revoked token gets an error, and cached course content
  is reused only for courses Canvas still lists for you.
- **Honest completeness.** Extraction carries a structured `incomplete` status
  (pages without text, OCR off/failed/skipped, the extraction limit). Search
  counts partly searched attachments and every course or category cut short by
  the time limit, including content read only to find linked files;
  `get_assignment_context` lists every omission under **Not included** and never
  says "read in full" next to a failure.
- **Canvas rate limits.** Courses read 4 at a time on top of the client's
  10-request limiter; 429 and 403 "Rate Limit Exceeded" retried with jittered
  backoff inside the search deadline; at most 40 attachments opened per search;
  partial results after 120 s with the gaps listed.

### Embedded Google Slides and Docs (`read_google_embed`, added 2026-12-03)

Teachers embed Google Slides decks (daily agendas, notes) and Google Docs in
Canvas pages as iframes after **Publish to the web**. Canvas stores only the
iframe, so the page tools showed its URL and none of its content. A Google
Workspace MCP server cannot help: the published link carries a publish ID
(`/d/e/2PACX-...`), not the Drive file ID, and Google does not reveal the file
ID on the published page.

`read_google_embed(url, slides=None, max_chars=20000, offset=0)` reads the
published page itself (public, no sign-in): each slide's text boxes, links
(Google's redirect wrappers removed) and image alt text as `--- Slide N ---`
sections, or a Doc's text and links. `get_page_content`, `get_page_details`
and `get_front_page` add a server note, outside the untrusted fence, when a
page embeds one. For a direct Google file link (`/d/<fileId>/edit`) the tool
fetches nothing and names the file ID and the Google Workspace MCP tool that
can read it.

This is a deliberate, narrow exception to "no URL access": only
`https://docs.google.com` is contacted, at a URL rebuilt from the validated
publish ID; no Canvas token, cookies or redirects; 30 MB cap; time limit;
linear-time parsing off the event loop; results cached per caller for
`CACHE_TTL` and fenced as untrusted content. Code: `core/google_embeds.py`,
`tools/google_embeds.py`; tests: `tests/tools/test_google_embeds.py`. Tool
counts: student 55 → 56, educator 100 → 101, all 119 → 120 (manifest 132 → 133).

## Tool schemas

Input schemas exactly as served (`tools/list`), generated from the live registry.

### `extract_file_text`

Annotations: `{"read_only_hint": true}` · meta: `{"anthropic/maxResultSizeChars": 500000}`

```json
{
  "additionalProperties": false,
  "properties": {
    "file_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        }
      ],
      "description": "Canvas file ID."
    },
    "course_identifier": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Optional course code or ID. Gives the course\ncontext the file belongs to; omit to read by file ID alone."
    },
    "pages": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Pages, slides or sheets to read, 1-based: \"3\", \"1-5\",\n\"2,4,7-9\", \"10-\" (to the end). Default: all."
    },
    "max_chars": {
      "default": 20000,
      "type": "integer",
      "description": "Characters to return (default 20000, max 200000)."
    },
    "offset": {
      "default": 0,
      "type": "integer",
      "description": "Character offset into the selected text, to continue a\ntruncated read (default 0)."
    },
    "ocr": {
      "default": "auto",
      "type": "string",
      "description": "\"auto\" (OCR pages with no text layer, default), \"force\" (OCR\nevery selected page) or \"off\"."
    }
  },
  "required": [
    "file_id"
  ],
  "type": "object"
}
```

### `render_pdf_pages`

Annotations: `{"read_only_hint": true}`

```json
{
  "additionalProperties": false,
  "properties": {
    "file_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        }
      ],
      "description": "Canvas file ID of a PDF or image."
    },
    "course_identifier": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Optional course code or ID for the file's course."
    },
    "pages": {
      "default": "1",
      "type": "string",
      "description": "1-based pages: \"1\", \"2-4\", \"1,3,5-6\", \"all\" (default \"1\")."
    },
    "dpi": {
      "default": 110,
      "type": "integer",
      "description": "Resolution, 36-300 (default 110; 150-200 for small print)."
    },
    "image_format": {
      "default": "png",
      "type": "string",
      "description": "\"png\" (default, sharp text) or \"jpeg\" (smaller)."
    },
    "grayscale": {
      "default": false,
      "type": "boolean",
      "description": "Render in grayscale (smaller; default False)."
    },
    "include_resource_links": {
      "default": false,
      "type": "boolean",
      "description": "Also add a resource link per page\n(canvas://file/{id}/page/{n}) for clients that read MCP\nresources (default False)."
    }
  },
  "required": [
    "file_id"
  ],
  "type": "object"
}
```

### `search_all_courses`

Annotations: `{"read_only_hint": true}` · meta: `{"anthropic/maxResultSizeChars": 500000}`

```json
{
  "additionalProperties": false,
  "properties": {
    "query": {
      "type": "string",
      "description": "Words to find, e.g. \"lab report rubric\" (word-start matching,\ncase-insensitive; the exact phrase ranks higher)."
    },
    "course_identifiers": {
      "anyOf": [
        {
          "items": {
            "type": "string"
          },
          "type": "array"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Limit to these courses (codes or IDs).\nDefault: all active courses."
    },
    "content_types": {
      "anyOf": [
        {
          "items": {
            "type": "string"
          },
          "type": "array"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Any of assignments, pages, modules, announcements,\nsyllabus, files, discussions. Default: all except discussions."
    },
    "start_date": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Only items dated on/after this (YYYY-MM-DD or ISO 8601).\nUses due date, post date or last update; undated items such as\nthe syllabus and modules are left out when a date is given."
    },
    "end_date": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Only items dated on/before this."
    },
    "include_concluded": {
      "default": false,
      "type": "boolean",
      "description": "Also search concluded (past) courses. Default False."
    },
    "search_file_contents": {
      "default": true,
      "type": "boolean",
      "description": "Open attachments and search inside them\n(default True). False matches file names only."
    },
    "max_results": {
      "default": 20,
      "type": "integer",
      "description": "Results to return, 1-50 (default 20)."
    }
  },
  "required": [
    "query"
  ],
  "type": "object"
}
```

### `get_assignment_context`

Annotations: `{"read_only_hint": true}` · meta: `{"anthropic/maxResultSizeChars": 500000}`

```json
{
  "additionalProperties": false,
  "properties": {
    "course_identifier": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        }
      ],
      "description": "Course code or Canvas ID."
    },
    "assignment_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        }
      ],
      "description": "Canvas assignment ID."
    },
    "include_attachment_text": {
      "default": true,
      "type": "boolean",
      "description": "Extract the text of linked files (default True)."
    },
    "max_attachment_chars": {
      "default": 8000,
      "type": "integer",
      "description": "Characters of text per attachment (default 8000)."
    },
    "max_total_chars": {
      "default": 60000,
      "type": "integer",
      "description": "Budget for attachment and linked-page text together\n(default 60000; the instructions themselves are always complete)."
    },
    "ocr": {
      "default": "auto",
      "type": "string",
      "description": "For attachments: \"auto\" (OCR scanned pages, up to 5 per file;\ndefault), \"force\", or \"off\"."
    }
  },
  "required": [
    "course_identifier",
    "assignment_id"
  ],
  "type": "object"
}
```


Output: each tool returns text (`render_pdf_pages` returns text plus image
blocks). Errors start with `Error:` and are flagged `isError` by the existing
result middleware.

## MCP resources and client support

| Resource template | MIME | Content |
|---|---|---|
| `canvas://file/{file_id}/text` | `text/plain` | Extracted text, first 100,000 characters, fenced |
| `canvas://file/{file_id}/page/{page}` | `image/png` | One PDF page at 110 dpi |

Findings that shaped the design:

- Tool results are the only surface every client supports, so each tool's
  primary payload is in the tool result. Resources are an addition for clients
  that browse or attach them (Claude Desktop, some IDE clients); ChatGPT and
  most agents never read resources on their own.
- `render_pdf_pages` returns MCP `ImageContent`. Claude (Desktop, Code, API)
  and Codex pass tool images to the model; clients that ignore image blocks
  still get the text block, and `extract_file_text` is the text path for them.
- `ResourceLink` content blocks (MCP 2025-06-18+) are opt-in
  (`include_resource_links=true`): an older client may reject an unknown
  content type and lose the whole result.
- Served over stateless streamable HTTP; verified with the classic `initialize`
  handshake (what ChatGPT, Claude and Codex use) at protocol `2025-11-25`.
- PNG pages above 4 MB are re-encoded as JPEG (several clients reject single
  images around 5 MB), and one call returns at most about 8 MB of images.

## Single-operator HTTP mode

Upstream HTTP mode requires `MCP_ACCESS_KEYS` plus a per-request
`X-Canvas-Token`, so every client must hold the Canvas token. For a server only
its owner uses, this fork adds an opt-in mode:

- `MCP_OPERATOR_ACCESS_KEYS` (one key per client) + `CANVAS_HTTP_OPERATOR_TOKEN_FILE`
  (0600 file, read once at startup). A request authenticated with an operator
  key and **no** `X-Canvas-Token` header acts with the operator's token. A
  supplied token (even blank) is never replaced. Ordinary `MCP_ACCESS_KEYS`
  still require their own `X-Canvas-Token`.
- Access keys may be sent as `X-MCP-Access-Key` or `Authorization: Bearer`;
  conflicting values, repeated credential headers and non-ASCII keys are refused
  (400/401), compared in constant time as bytes.
- Startup refuses: only one of the two settings, a token file readable by group
  or others, an empty or multi-token file, a key in both lists, Entra mode, or
  `CANVAS_API_TOKEN` set in HTTP mode (upstream guard, unchanged).
- Every holder of an operator key acts as the operator. Access is therefore
  bounded by the tailnet (your devices) and the OpenAI tunnel (your ChatGPT
  workspace); keep keys per client and revoke with `install.sh --revoke-key`.

## Configuration

New settings (all optional; defaults in parentheses), documented in `env.template`:
`DOCUMENT_MAX_FILE_MB` (50), `DOCUMENT_MAX_UNCOMPRESSED_MB` (250),
`DOCUMENT_CACHE_MB` (64; 0 off), `DOCUMENT_CACHE_TTL` (900), `DOCUMENT_WORKERS` (2),
`DOCUMENT_JOB_TIMEOUT_SEC` (180), `DOCUMENT_WORKER_MEMORY_MB` (4096),
`DOCUMENT_ISOLATION` (process), `OCR_BACKEND` (auto), `OCR_TESSERACT_CMD`,
`OCR_LANGUAGE` (eng), `OCR_MAX_PAGES` (10), `OCR_TIMEOUT_SEC` (60), `OCR_THREADS` (2),
`RENDER_MAX_PAGES` (10), `RENDER_MAX_LONG_EDGE` (2000), `SEARCH_MAX_CONCURRENCY` (4),
`SEARCH_MAX_FILES` (40), `SEARCH_TIMEOUT_SEC` (120), `MCP_OPERATOR_ACCESS_KEYS`,
`CANVAS_HTTP_OPERATOR_TOKEN_FILE`.

OCR: `uv sync --extra ocr` (or `pip install "canvas-mcp[ocr]"`) installs
RapidOCR with bundled models (no downloads at runtime). If the `tesseract`
program is installed it is preferred automatically.

## Deployment

Full guide: [deploy/self-hosted/README.md](deploy/self-hosted/README.md). As deployed on this machine:

| Item | Value |
|---|---|
| Checkout / environment | `~/projects/mcp-servers/canvas-mcp`, `.venv` from `uv.lock` with the `ocr` extra |
| Service | systemd user unit `canvas-mcp.service`: `canvas-mcp-server --transport streamable-http --host 127.0.0.1 --port 8800`, `Restart=always`, `MemoryMax=2G`, `ProtectSystem=strict`, `ProtectHome=read-only`, enabled for `default.target` (lingering on) |
| Settings | `~/.config/canvas-mcp/server.env` (0600): Canvas URL, operator keys, token file path, `CANVAS_ROLE=student`, `TIMEZONE=America/New_York`, read-only (no `ALLOWED_WRITE_TOOLS`) |
| Secrets | `~/.config/canvas-mcp/canvas-token` (0600), `keys/clients` and `keys/chatgpt-tunnel` (0600, directory 0700), `tunnel.env` (0600) |
| Tailnet | `tailscale serve --bg --https=8800 http://127.0.0.1:8800` → `https://<machine>.<tailnet>.ts.net:8800/mcp` (tailnet only; the host name is saved in `~/.config/canvas-mcp/tailnet-host`) |
| ChatGPT | `canvas-mcp-tunnel.service`: `tunnel-client run --profile canvas-mcp` (tunnel id in `~/.config/canvas-mcp/tunnel-id`, health `127.0.0.1:8083`), injecting the `chatgpt-tunnel` key |
| Exposure | Server bound to loopback; no Funnel or public port |

To finish ChatGPT: in ChatGPT (developer mode) add a custom connector of type
**Tunnel**, select the tunnel above, authentication **No authentication**.

## Testing and verification

Run on this machine (Linux, Python 3.13 venv from `uv.lock`), 2026-12-01.

**Automated (repository suite).** `pytest tests/`: 4978 passed, 30 skipped, 0 failed (about 9 min; 61 of them for `read_google_embed`). Baseline
before any change: 4634 passed, 30 skipped. `ruff check src tests` and `mypy src/`: clean. `read_google_embed` was also run against a live published deck (69 slides).
`mypy src`: clean (70 files). `scripts/sync_site_facts.py --check`: current.

265 new tests:

| File | Tests | Covers |
|---|---:|---|
| `tests/core/test_documents.py` | 81 | type sniffing (magic bytes over uploader type, legacy Office refusal), page-range grammar and windows, PDF pages/labels/selection, OCR auto/force/off/budget/unavailable (fake backend) plus one real-engine OCR run, DOCX headings/bullets/tables/page breaks, PPTX slides/tables/notes, XLSX sheets/values, text encodings, HTML, image pixel cap, zip ratio/size/entry limits, rendering (dpi, long edge, page and byte budgets, PNG→JPEG fallback), structured incomplete status (OCR off on a scan, extraction limit stops instead of returning empty pages), truncation flagged exactly where text is dropped (DOCX cut at a space, HTML cut in a comment, long XLSX cells, PPTX slides; not for text exactly at the limit), UTF-8 prefixes not misread as cp1252, DOCX pages after a cut reported as cut (not as past the end), DOCX page count after a cut kept as a lower bound, tables and text before a break held to the cap, open ranges past the end, a page clipped just before an inline page break stays the last page, line breaks and separators within the cap, huge page numbers after a cut never invent a page count, range syntax validated without a document size |
| `tests/core/test_doc_workers.py` | 9 | secrets removed in workers, real job in a spawned worker, exception propagation, overrun killed and pool recovered, crash recovered, busy limit, cancelled caller keeps slot and deadline, one crash fails every job on the pool (incl. queued) with `WorkerError`, idempotent pool retirement |
| `tests/core/test_canvas_links.py` | 7 | classification of Canvas file/page/assignment/quiz/discussion/module links (incl. API and preview forms), external/other-scheme/port handling, anchor text, dedupe, bound, query stripping, malformed URLs, link-limit cut reported (not at exactly 200 or for repeats) |
| `tests/tools/test_document_tools.py` | 50 | request contracts (`/courses/{c}/files/{f}` vs `/files/{f}`), output and fencing, no signed URL leak, truncation/continuation, ID and argument validation with no requests, access denied/locked/oversized/stream-overrun, download boundaries (loopback, cleartext, storage redirect, loops, off-origin link, transport errors), cache reuse with reauthorization, fresh lock over warm cache, version change, per-credential isolation, cache off; render over a real MCP client (native `ImageContent`, decoded size, no base64 in text, resource links, image files, non-PDF, validation, page limit, fenced labels); resource templates (listing, text, PNG blob), compressed downloads decoded and bounded by the cap, unknown encodings refused, a per-use limit never raises the server limit, truncated gzip refused and never cached, every gzip member read, deflate with or without zlib header, redirect bodies never read, Canvas token not sent to the storage host, data after a deflate stream refused, gzip zero padding ignored |
| `tests/tools/test_search_all_courses.py` | 49 | every content type incl. module-linked pages and attachment text with page numbers, ranking, grouped coverage, fencing and no URL leaks, GET-only, course/type/date filters, concluded courses, file-content opt-out, validation, max results, throttle retry, attachment budget, time limit with partial results, per-credential listing cache, files-only search via links under a date filter, stalled category keeps others, slide titles, local-midnight bounds, unfinished link discovery and module items named under the time limit, a failing course named, course list re-read every search, revoked token and dropped course never served from cache, `CACHE_TTL` expiry, course discovery inside the deadline, fallback pages kept as they arrive, files-only page-discovery gaps, partly scanned attachments, titles-only decks, server download limit, fallback pages not held back by an unrelated stalled category, unreadable fallback pages reported with the real reason, module pages read as soon as found (a slow module cannot hold them back), failures reported even when a sibling stalls, no request outlives a failed course, an earlier slow module never holds back later inline pages, a malformed page record is a reported failure |
| `tests/tools/test_assignment_context.py` | 26 | every section, attachments read and failures listed, linked resources, external links never fetched, GET-only request contract, budgets, skipping attachment text, missing assignment, invalid IDs, quiz settings without questions, discussion prompt and attachments, no signed URLs (both paths), malformed links, failures and omissions both reported, rubric attached but not returned, "Not included" names every omission (attachment text off or truncated, scanned pages without OCR, unopened and unlisted external links, quiz questions) and stays "Nothing" only when all was read, unexpected module/quiz responses reported, a failure never paired with "read in full", links past the parser limit reported, linked assignment/quiz/discussion lookups reported as title and due date only |
| `tests/security/test_operator_mode.py` | 23 | operator key with/without own token, Bearer form, ordinary keys never borrow, wrong/conflicting/repeated/non-ASCII/non-Bearer credentials, blank token header, no token loaded; startup refusals (partial config, group-readable/missing/empty file, shared key, Entra, server token in HTTP mode) |
| `tests/test_self_hosted_deploy.py` | 20 | health check requires a real Canvas profile (a 401 reported as text fails), installer is valid bash, keys never on a command line, health failures and readiness timeout are fatal, tunnel env file checked, no secrets in unit files; tunnel env copied privately (refused when readable, no temp file left), wall-clock readiness deadline, port recovered from an older unit, an unusable requested tunnel fails the install, error text containing "User ID:" fails the Canvas check, saved port validated (text, binary, out of range, missing fall back to the unit's port), no readiness probe runs past its deadline, a symlinked tunnel env replaced by a private copy, check.py ignores bad port records, port records read byte-exactly (a NUL inside the digits or a second line falls back), millisecond readiness deadlines, a rejected replacement keeps the working tunnel env, check.py uses install.sh's port rules (unit fallback) |

Existing guards that the new code had to satisfy: tool annotations and write
policy coverage, untrusted-content registry (tools and resources), collection-GET
guard (literal single-object paths only), path-parameter sweep (smuggled IDs
never reach a request path), text-encoding guard, role counts, manifest equality.

**Live, read-only, against the real Canvas account** (13 active courses):

| Check | Result |
|---|---|
| `search_all_courses("lab report")` | 77 matches across 13 courses in ~24 s (cold): assignments, announcements, attachment text with page numbers (e.g. a DOCX lab handout, a 9-page PDF); coverage correctly reported 403 course file lists, a disabled Pages tab in most courses (pages then read via modules), and scanned or unsupported attachments |
| `get_assignment_context` (physics lab) | all sections; 2 attached PDFs extracted, OCR on scanned pages; module placement with previous/next items; exact dates JSON; sources |
| `get_assignment_context` (New Quizzes assignment) | external-tool submission, graded state and score, module placement |
| `extract_file_text` (9-page PDF, pages 1-2) | page markers, 1200-char window with correct continuation hints |
| `extract_file_text` (scanned 2-page PDF) | OCR (RapidOCR) on both pages; tables of numbers recovered |
| `render_pdf_pages` (page 1, 80–100 dpi) | native PNG image blocks; image inspected visually and matches the document |
| Resources | templates listed; `canvas://file/{id}/page/1` returned a PNG blob |

**Deployment** (systemd + tailnet + tunnel):

| Check | Result |
|---|---|
| Health over loopback and `https://<host>.ts.net:8800/mcp` (classic `initialize` handshake) | server `canvas-mcp`, protocol 2025-11-25, 51 tools (read-only student profile), 5 resource templates, Canvas reachable |
| All four tools end-to-end over the tailnet URL | search, assignment context, OCR extraction, rendering and resource reads all succeeded |
| No key / wrong key | HTTP 401 on loopback and tailnet |
| `systemctl --user restart canvas-mcp` | healthy again within seconds |
| `kill -9` of the server process | restarted by systemd (`NRestarts=1`) in ~5 s, healthy |
| Boot persistence | both units enabled, lingering on, `tailscale serve` config persistent |
| ChatGPT tunnel | `tunnel-client` authenticated to the server with its own key, `/readyz` = ready; connecting a ChatGPT workspace is a manual step in ChatGPT |
| Services under hardening (`ProtectSystem=strict`, `ProtectHome=read-only`, `MemoryMax=2G`) | OCR and rendering work |
| Rerun of `install.sh` after the final fixes | exit 0: service ready, Canvas returned the profile, tailnet URL healthy, tunnel `/readyz` ready; port remembered (0600 `port` file); tunnel key kept only in the private `tunnel.env` copy; a group/world-readable tunnel env file is refused |

Reviewed in five rounds by an independent agent (design, implementation, two
final passes, one of them cut short by a usage limit and rerun, and a re-check
of the final fixes); every blocker, important and minor finding was fixed with
a regression test that fails without the fix, except worker credential
isolation (see Known limitations).


## Known limitations

- **claude.ai / Claude Desktop custom connectors and ChatGPT without the tunnel
  cannot reach a tailnet URL** (they connect from the vendors' clouds). Claude
  Code, Codex, IDE clients and Claude Desktop through `mcp-remote` work on
  tailnet devices; ChatGPT works through the OpenAI tunnel. A public endpoint
  would need OAuth and was deliberately not added.
- **Single-operator keys carry the operator's Canvas authority.** Anyone with a
  key (or access to the tunnel's ChatGPT workspace) reads Canvas as you. The
  server is read-only by default.
- **Workers share the server's OS user.** Environment secrets are removed in
  workers, but a compromised parser could still read files the service user
  can read (including the 0600 token file). Stronger isolation needs a separate
  UID or container.
- **Embedded Google content depends on Google's published-page format.** If
  Google changes it, `read_google_embed` reports that no slides were found
  rather than returning partial text. Text drawn inside slide images is not
  read, and published Google Sheets are not supported.
- **Attachment search is text-layer only** (no OCR, for cost); scanned files are
  counted under Coverage and can be read with `extract_file_text`. At most 40
  attachments are opened per search (name matches and files linked from matching
  items first), each at most 20 MB.
- **Students often cannot list course files or pages.** At this school file lists
  return 403 and the Pages tab is disabled; search falls back to files linked
  from content and pages linked from modules (60 per course), and reports it.
- **DOCX page numbers** come from page breaks saved in the file (Word's last
  layout), so they can differ slightly from a printout. Headers, footers,
  footnotes, comments and embedded images in DOCX/PPTX are not extracted.
- **Legacy .doc/.ppt/.xls** files are refused with an explanation.
- **XLSX** shows values cached in the file; formulas never calculated appear empty.
- **OCR quality** depends on scan quality; handwriting is unreliable. RapidOCR
  takes about 5–10 s per page on this machine.
- **Quiz questions** are never read (`get_assignment_context` reports settings only).
- **Search listings can trail Canvas by up to `CACHE_TTL` (5 min).** Your course
  list is checked on every search, but within a course an item that was
  unpublished or locked in the last few minutes can still match until its
  listing expires. Files are always re-authorized before their text is used.
- **New Quizzes / LTI assignments** expose only what Canvas returns about the
  external tool.
- **Not implemented by request:** `sync_course_index`, `resolve_embedded_content`.
- Full-machine reboot was not performed during verification (it would interrupt
  other services); boot persistence rests on the enabled units, lingering, and
  `tailscale serve --bg` persistence, all verified.

## Rollback

Code:

```bash
cd ~/projects/mcp-servers/canvas-mcp
git log --oneline -3                      # find the fork commit(s)
git revert <commit>                       # or: git reset --hard db45461 (upstream base) on a branch
uv sync --frozen --extra ocr              # back to the matching dependencies
systemctl --user restart canvas-mcp
```

The new tools are additive: reverting removes them and the single-operator
mode. With the mode removed, the deployed `server.env` (operator keys, no
`MCP_ACCESS_KEYS`) would make HTTP startup refuse; either stop the service or
switch clients to `MCP_ACCESS_KEYS` + `X-Canvas-Token`.

Deployment: see [deploy/self-hosted/README.md#rollback](deploy/self-hosted/README.md#rollback)
(disable units, `tailscale serve --https=8800 off`, remove the tunnel profile,
delete `~/.config/canvas-mcp` and revoke the Canvas token in Canvas).
