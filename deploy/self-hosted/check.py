"""Health check for the self-hosted canvas-mcp server, over real MCP (streamable HTTP).

Usage (from the repository root):
  .venv/bin/python deploy/self-hosted/check.py [--url URL] [--key-file FILE] [--canvas]

Without --url it checks http://127.0.0.1:<port>/mcp, where <port> is
$CANVAS_MCP_PORT, else the port install.sh saved, else 8800. --canvas also makes one
read-only Canvas call (get_my_profile) and passes only if Canvas returned your
profile, proving the stored token works; the profile itself is never printed.
Exit code 0 means healthy.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from pathlib import Path


def profile_failure(text: str, is_error: bool) -> str | None:
    """Why a get_my_profile result is not a working Canvas connection, or None.

    The tool reports Canvas errors (a revoked token, a 401) as ordinary text,
    "Error fetching your profile: ...", so success requires an actual profile.
    """
    # The reply's fixed shape, from its first line: an error text that merely
    # contains "User ID: 42" further down does not pass.
    if not is_error and re.match(r"Your Canvas profile:\n\nUser ID: \d+\n", text):
        return None
    return text[:200] if text.startswith("Error") else f"no profile in the reply ({len(text)} chars)"


async def check(url: str, key: str, canvas: bool) -> int:
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    transport = StreamableHttpTransport(url, headers={"Authorization": f"Bearer {key}"})
    started = time.monotonic()
    # "legacy" is the classic initialize handshake that ChatGPT, Claude and
    # Codex use today; FastMCP's default would try the newer server/discover.
    async with Client(transport, timeout=60, mode="legacy") as client:
        tools = await client.list_tools()
        templates = await client.list_resource_templates()
        names = {tool.name for tool in tools}
        server = client.server_info.name if client.server_info else "?"
        print(f"ok   {url}")
        print(f"     server={server} protocol={client.protocol_version} "
              f"tools={len(tools)} resource_templates={len(templates)} "
              f"({time.monotonic() - started:.1f}s)")
        wanted = {
            "extract_file_text", "render_pdf_pages", "search_all_courses",
            "get_assignment_context", "read_google_embed",
        }
        missing = wanted - names
        if missing:
            print(f"FAIL new tools missing: {sorted(missing)}")
            return 1
        if canvas:
            result = await client.call_tool("get_my_profile", {}, raise_on_error=False)
            text = "".join(getattr(block, "text", "") for block in result.content)
            failure = profile_failure(text, result.is_error)
            if failure:
                print(f"FAIL Canvas check: {failure}")
                return 1
            print("ok   Canvas reachable: your profile was returned")
    return 0


def _port(data: bytes, pattern: bytes = rb"([0-9]{1,5})\n?") -> str:
    """A port from exactly ``pattern`` (default: install.sh's record format), else ""."""
    match = re.fullmatch(pattern, data[:64])
    return str(int(match.group(1))) if match and 1 <= int(match.group(1)) <= 65535 else ""


def _read(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(4096)
    except OSError:
        return b""


def default_port() -> str:
    """$CANVAS_MCP_PORT, else the port install.sh saved, else the unit's, else 8800
    (the same order and validation as install.sh)."""
    env = os.environ.get("CANVAS_MCP_PORT", "").encode("ascii", "replace")
    unit = _read(Path.home() / ".config/systemd/user/canvas-mcp.service")
    unit_port = re.search(rb"--port ([0-9]{1,5})\b", unit)
    return (
        _port(env, rb"([0-9]{1,5})")
        or _port(_read(Path.home() / ".config/canvas-mcp/port"))
        or (_port(unit_port.group(1), rb"([0-9]{1,5})") if unit_port else "")
        or "8800"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", help="default: http://127.0.0.1:<saved port>/mcp")
    parser.add_argument("--key-file", default=str(Path.home() / ".config/canvas-mcp/keys/clients"))
    parser.add_argument("--canvas", action="store_true", help="also make one read-only Canvas call")
    args = parser.parse_args()
    args.url = args.url or f"http://127.0.0.1:{default_port()}/mcp"  # only read when needed
    key = Path(args.key_file).read_text(encoding="utf-8").strip()
    try:
        return asyncio.run(check(args.url, key, args.canvas))
    except Exception as exc:  # report, never print headers or keys
        print(f"FAIL {args.url}: {type(exc).__name__}: {str(exc)[:200]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
