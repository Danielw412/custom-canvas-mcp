# Self-hosted single-user deployment (Linux, systemd, Tailscale, ChatGPT tunnel)

This deploys canvas-mcp for **one person** on an always-on Linux machine and
makes it reachable by remote MCP clients:

| Client | Path | Authentication |
|---|---|---|
| Claude Code, Codex CLI/IDE, Cursor, VS Code, Claude Desktop (via `mcp-remote`) on any of your tailnet devices | `https://<machine>.<tailnet>.ts.net:8800/mcp` (`tailscale serve`, tailnet only) | `Authorization: Bearer <key>` (or `X-MCP-Access-Key`) |
| ChatGPT (and Codex through ChatGPT connectors) | OpenAI Secure MCP Tunnel (`tunnel-client`, outbound only) | the tunnel injects its own access key |

```
tailnet device ──HTTPS (ts.net cert)──> tailscale serve :8800 ──┐
ChatGPT ──> OpenAI ──(outbound tunnel)──> tunnel-client ────────┤
                                                                 ▼
                     canvas-mcp  127.0.0.1:8800/mcp  (systemd user service)
                     single-operator mode: access key ──> your Canvas token (0600 file)
```

Nothing listens on a public interface. The server binds to loopback only; no
Funnel, port forward or public tunnel is used. claude.ai / Claude Desktop
*custom connectors* run in Anthropic's cloud and cannot reach a tailnet address;
see "Known limitations" in [FORK.md](../../FORK.md).

## How authentication works

Upstream canvas-mcp's HTTP mode requires an access key (`MCP_ACCESS_KEYS`) **and**
a per-request `X-Canvas-Token`. That suits a shared server, but here it would
mean copying the Canvas token into every client. This fork adds an opt-in
**single-operator mode**:

- `MCP_OPERATOR_ACCESS_KEYS` lists keys that, when a request carries no
  `X-Canvas-Token`, act with the operator's Canvas token from
  `CANVAS_HTTP_OPERATOR_TOKEN_FILE` (0600, read once at startup). The Canvas
  token never leaves the server; clients hold only a revocable access key.
- One key per client (`~/.config/canvas-mcp/keys/<name>`): `clients` for your
  tailnet devices and `chatgpt-tunnel` for the tunnel, so either can be rotated
  alone.
- Keys can be sent as `Authorization: Bearer <key>` or `X-MCP-Access-Key: <key>`;
  conflicting or repeated credential headers are refused.
- Startup fails closed on a partial configuration, a group/world-readable token
  file, a key listed as both ordinary and operator, or a combination with Entra.
- The server is **read-only** unless you opt in (`ALLOWED_WRITE_TOOLS`), and
  submissions keep their preview-then-confirm step when enabled.

## Install

Prerequisites: `uv`, `tailscale` (logged in), systemd with lingering
(`loginctl enable-linger $USER`), and for ChatGPT `/usr/local/bin/tunnel-client`.

```bash
cd ~/projects/mcp-servers/canvas-mcp
install -d -m 700 ~/.config/canvas-mcp
# Canvas > Account > Settings > + New Access Token; store only the token:
printf '%s' 'PASTE_TOKEN' > ~/.config/canvas-mcp/canvas-token && chmod 600 ~/.config/canvas-mcp/canvas-token
deploy/self-hosted/install.sh --canvas-url https://<school>.instructure.com
```

The script installs locked dependencies (including the OCR extra), writes
`~/.config/canvas-mcp/server.env` (0600) and two access keys, installs and
starts `canvas-mcp.service`, publishes port 8800 with `tailscale serve`, and runs
the health check. Rerunning it never overwrites settings, keys or the token.

### ChatGPT

1. Create a tunnel at <https://platform.openai.com/settings/organization/tunnels>
   and a runtime API key with *Tunnels: Read + Use*.
2. Put the key in a private env file (created 0600; the key is typed at a hidden
   prompt, so it never reaches shell history or the process list):
   ```bash
   (umask 077; read -rsp 'Runtime API key: ' k; echo
    printf 'CONTROL_PLANE_API_KEY=%s\n' "$k" > ~/.config/canvas-mcp/tunnel.env)
   ```
   The installer refuses an env file that other users can read. A file given
   elsewhere is copied into `~/.config/canvas-mcp/tunnel.env`, and the service
   reads only that copy.
3. `deploy/self-hosted/install.sh --tunnel-id tunnel_... --tunnel-env ~/.config/canvas-mcp/tunnel.env`
4. In ChatGPT (developer mode) add a custom connector, choose **Tunnel**, pick the
   tunnel, and set authentication to **No authentication** (the tunnel is the
   access control; it injects the `chatgpt-tunnel` key into every request).

## Connect clients (any device on your tailnet)

Copy the key from `~/.config/canvas-mcp/keys/clients` (on the server) into the
client's own secret storage.

**Claude Code** (`.mcp.json`; Claude Code expands `${VAR}` in `url` and
`headers`, so the key stays in an environment variable such as `CANVAS_MCP_KEY`)
```json
{"mcpServers": {"canvas": {"type": "http",
  "url": "https://<machine>.<tailnet>.ts.net:8800/mcp",
  "headers": {"Authorization": "Bearer ${CANVAS_MCP_KEY}"}}}}
```
(`claude mcp add --header "Authorization: Bearer <key>"` also works, but puts
the key on a command line and in shell history.)

**Codex** (`~/.codex/config.toml`; keep the key in an environment variable)
```toml
[mcp_servers.canvas]
url = "https://<machine>.<tailnet>.ts.net:8800/mcp"
bearer_token_env_var = "CANVAS_MCP_KEY"
```

**Claude Desktop** (local bridge, since its custom connectors are cloud-side)
```json
{"mcpServers": {"canvas": {"command": "npx", "args": ["-y", "mcp-remote",
  "https://<machine>.<tailnet>.ts.net:8800/mcp", "--header", "Authorization:${CANVAS_MCP_AUTH}"],
  "env": {"CANVAS_MCP_AUTH": "Bearer <key>"}}}}
```

Other streamable-HTTP clients take the same URL and header.

## Operations

| What | How |
|---|---|
| Status / logs | `systemctl --user status canvas-mcp` · `journalctl --user -u canvas-mcp -f` |
| Restart | `systemctl --user restart canvas-mcp` |
| Health | `.venv/bin/python deploy/self-hosted/check.py --canvas` (add `--url https://<host>:8800/mcp` for the tailnet path) |
| Tunnel | `systemctl --user status canvas-mcp-tunnel` · `curl -s 127.0.0.1:8083/readyz` |
| Settings | `~/.config/canvas-mcp/server.env`, then restart |
| Rotate a client key | `install.sh --revoke-key clients` (a new one is created) · `--add-key laptop` for another client |
| Rotate the tunnel's runtime key | rewrite `~/.config/canvas-mcp/tunnel.env` (step 2 above), then `install.sh` |
| Update | `install.sh --update` (git pull --ff-only, uv sync, restart, health check) |
| Enable submissions | in server.env: `STUDENT_WRITE_TOOLS=submit_assignment` and `ALLOWED_WRITE_TOOLS=submit_assignment`, then restart |
| Change the port | `CANVAS_MCP_PORT=8801 install.sh` (remembered in `~/.config/canvas-mcp/port`; the old tailnet route is removed) |
| Unpublish from tailnet | `tailscale serve --https=8800 off` |

`install.sh` exits non-zero when the service does not start within 30 s,
Canvas does not return your profile (for example, a revoked token), the
tailnet URL fails, or a configured tunnel is missing its client, half
configured, or not ready within 30 s.

The service has `Restart=always`, `MemoryMax=2G` (covering the document worker
processes), and is enabled for `default.target`, so with lingering it starts at
boot. `tailscale serve --bg` configuration persists across reboots.

## Rollback

See [FORK.md](../../FORK.md#rollback) for code rollback. To remove the deployment:

```bash
systemctl --user disable --now canvas-mcp canvas-mcp-tunnel
rm ~/.config/systemd/user/canvas-mcp.service ~/.config/systemd/user/canvas-mcp-tunnel.service
systemctl --user daemon-reload
tailscale serve --https=8800 off
rm ~/.config/tunnel-client/canvas-mcp.yaml      # the tunnel itself is managed on platform.openai.com
# ~/.config/canvas-mcp holds the token and keys: delete it, and revoke the token in Canvas.
```
