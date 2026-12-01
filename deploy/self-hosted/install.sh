#!/usr/bin/env bash
# Install or update the self-hosted, single-user canvas-mcp deployment:
#   - Python environment (uv, locked dependencies, "ocr" extra)
#   - ~/.config/canvas-mcp/ (0700): server.env, the Canvas token, per-client access keys
#   - systemd user service canvas-mcp (127.0.0.1:PORT, restarts automatically, starts at boot)
#   - tailnet publishing with `tailscale serve` (HTTPS, tailnet only, no Funnel)
#   - optional OpenAI Secure MCP Tunnel for ChatGPT (systemd user service canvas-mcp-tunnel)
#
# Safe to rerun: existing settings, keys and the token are never overwritten.
#
#   deploy/self-hosted/install.sh --canvas-url https://school.instructure.com   # first install
#   deploy/self-hosted/install.sh                                               # reapply
#   deploy/self-hosted/install.sh --update                                      # git pull --ff-only first
#   deploy/self-hosted/install.sh --tunnel-id tunnel_... --tunnel-env FILE      # add ChatGPT
#   deploy/self-hosted/install.sh --add-key laptop | --revoke-key laptop        # client keys
#   CANVAS_MCP_PORT=8801 deploy/self-hosted/install.sh                          # move the port (remembered)
#
# Exits non-zero if the service, Canvas, the tailnet URL or the tunnel fails its check.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
CONFIG="$HOME/.config/canvas-mcp"
KEYS="$CONFIG/keys"
UNITS="$HOME/.config/systemd/user"
# The port is remembered, so a plain rerun never moves the service back to 8800.
saved_port="$(cat "$CONFIG/port" 2>/dev/null || true)"
PORT="${CANVAS_MCP_PORT:-${saved_port:-8800}}"
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "CANVAS_MCP_PORT must be a number" >&2; exit 2; }
TUNNEL_CLIENT="${TUNNEL_CLIENT:-/usr/local/bin/tunnel-client}"
TUNNEL_PROFILE_DIR="$HOME/.config/tunnel-client"
TUNNEL_HEALTH="${CANVAS_MCP_TUNNEL_HEALTH:-127.0.0.1:8083}"
UV="${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}"

canvas_url="" tunnel_id="" tunnel_env="" update=0 add_key="" revoke_key=""
role="${CANVAS_ROLE:-student}" timezone="${TIMEZONE:-America/New_York}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --canvas-url) canvas_url="$2"; shift 2 ;;
    --tunnel-id) tunnel_id="$2"; shift 2 ;;
    --tunnel-env) tunnel_env="$2"; shift 2 ;;
    --role) role="$2"; shift 2 ;;
    --timezone) timezone="$2"; shift 2 ;;
    --update) update=1; shift ;;
    --add-key) add_key="$2"; shift 2 ;;
    --revoke-key) revoke_key="$2"; shift 2 ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

say() { printf '==> %s\n' "$*"; }
umask 077

# A secret file must be yours and unreadable by anyone else.
require_private() {
  local file="$1"
  [[ "$(stat -c %u -- "$file")" == "$(id -u)" ]] || { echo "!! $file must be owned by $(id -un)" >&2; exit 1; }
  if (( (8#$(stat -c %a -- "$file") & 8#077) != 0 )); then
    echo "!! $file is readable by other users; run: chmod 600 '$file'" >&2
    exit 1
  fi
}

# --- code and dependencies -------------------------------------------------
if [[ $update == 1 ]]; then
  say "Updating the checkout"
  git -C "$REPO" pull --ff-only
fi
[[ -x "$UV" ]] || { echo "uv not found (set UV=/path/to/uv)" >&2; exit 1; }
say "Installing locked dependencies (with OCR)"
# Same .venv as development (dev tools included), so tests and the service agree.
(cd "$REPO" && nice "$UV" sync --frozen --extra ocr -q)

# --- private configuration -------------------------------------------------
install -d -m 700 "$CONFIG" "$KEYS"
echo "$PORT" > "$CONFIG/port"
if [[ ! -s "$CONFIG/canvas-token" ]]; then
  cat >&2 <<EOF
!! Put your Canvas access token (Canvas > Account > Settings > New Access Token) in
   $CONFIG/canvas-token  (only the token, chmod 600), then rerun this script.
EOF
  exit 1
fi
chmod 600 "$CONFIG/canvas-token"

new_key() { "$REPO/.venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))'; }
if [[ -n "$revoke_key" ]]; then
  [[ "$revoke_key" =~ ^[a-z0-9-]+$ ]] || { echo "key names: a-z 0-9 -" >&2; exit 2; }
  rm -f "$KEYS/$revoke_key" && say "Revoked key '$revoke_key'"
fi
for name in clients chatgpt-tunnel ${add_key:+"$add_key"}; do
  [[ "$name" =~ ^[a-z0-9-]+$ ]] || { echo "key names: a-z 0-9 -" >&2; exit 2; }
  if [[ ! -s "$KEYS/$name" ]]; then
    new_key > "$KEYS/$name"
    say "Created access key '$name' ($KEYS/$name)"
  fi
done
chmod 600 "$KEYS"/*

if [[ ! -f "$CONFIG/server.env" ]]; then
  [[ -n "$canvas_url" ]] || { echo "First install needs --canvas-url https://<school>.instructure.com" >&2; exit 2; }
  api_url="${canvas_url%/}"
  [[ "$api_url" == */api/v1 ]] || api_url="$api_url/api/v1"
  sed -e "s|@CANVAS_API_URL@|$api_url|" -e "s|@CONFIG_DIR@|$CONFIG|" \
      -e "s|@CANVAS_ROLE@|$role|" -e "s|@TIMEZONE@|$timezone|" \
      -e "s|@OPERATOR_KEYS@|__KEYS__|" "$HERE/server.env.example" > "$CONFIG/server.env"
  say "Wrote $CONFIG/server.env"
fi
# The key list always mirrors $KEYS, so adding or revoking a key is one rerun.
# Python reads the key files itself: keys passed as arguments would be visible
# to every local user in the process list while this runs.
python3 - "$CONFIG/server.env" "$KEYS" <<'PY'
import os, re, sys, tempfile
from pathlib import Path
path, keys_dir = Path(sys.argv[1]), Path(sys.argv[2])
keys = []
for key_file in sorted(keys_dir.iterdir()):
    key = key_file.read_text(encoding="utf-8").strip() if key_file.is_file() else ""
    if key and key not in keys:
        keys.append(key)
if not keys:
    sys.exit(f"no access keys in {keys_dir}")
line = 'MCP_OPERATOR_ACCESS_KEYS="' + " ".join(keys) + '"'
text = path.read_text(encoding="utf-8")
text, n = re.subn(r'^MCP_OPERATOR_ACCESS_KEYS=.*$', lambda _: line, text, flags=re.M)
if not n:
    text += "\n" + line + "\n"
fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".server.env.")
with os.fdopen(fd, "w", encoding="utf-8") as out:
    out.write(text)
os.replace(tmp, path)
PY
chmod 600 "$CONFIG/server.env"

# --- service ---------------------------------------------------------------
mkdir -p "$UNITS"
sed -e "s|@REPO@|$REPO|g" -e "s|@PORT@|$PORT|g" "$HERE/canvas-mcp.service" > "$UNITS/canvas-mcp.service"
systemctl --user daemon-reload
systemctl --user enable canvas-mcp >/dev/null 2>&1
say "Restarting canvas-mcp"
systemctl --user restart canvas-mcp
loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes ||
  echo "!! Lingering is off: run 'loginctl enable-linger $USER' so the service starts at boot."

ready=0
for _ in $(seq 1 30); do
  "$REPO/.venv/bin/python" "$HERE/check.py" --url "http://127.0.0.1:$PORT/mcp" >/dev/null 2>&1 && { ready=1; break; }
  sleep 1
done
if [[ $ready != 1 ]]; then
  echo "!! canvas-mcp did not answer on 127.0.0.1:$PORT within 30 s; see: journalctl --user -u canvas-mcp -n 50" >&2
  exit 1
fi

# --- tailnet ---------------------------------------------------------------
if command -v tailscale >/dev/null 2>&1; then
  tailscale serve --bg --https="$PORT" "http://127.0.0.1:$PORT" >/dev/null
  if [[ -n "$saved_port" && "$saved_port" != "$PORT" ]]; then
    tailscale serve --https="$saved_port" off >/dev/null 2>&1 &&
      say "Removed the old tailnet route on port $saved_port" ||
      echo "!! Could not remove the old tailnet route on port $saved_port (tailscale serve status)" >&2
  fi
  host="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
  echo "$host" > "$CONFIG/tailnet-host"
  say "Published on the tailnet: https://$host:$PORT/mcp"
fi

# --- ChatGPT tunnel (optional) ---------------------------------------------
[[ -n "$tunnel_id" ]] && echo "$tunnel_id" > "$CONFIG/tunnel-id"
if [[ -n "$tunnel_env" ]]; then
  # Absolute, so the unit finds it; checked before it is ever used.
  tunnel_env="$(realpath -e -- "$tunnel_env" 2>/dev/null)" || { echo "tunnel env file not found" >&2; exit 1; }
  require_private "$tunnel_env"
  echo "$tunnel_env" > "$CONFIG/tunnel-env-path"
fi
tunnel=0
if [[ -s "$CONFIG/tunnel-id" && -s "$CONFIG/tunnel-env-path" && -x "$TUNNEL_CLIENT" ]]; then
  tunnel=1
  tunnel_id="$(cat "$CONFIG/tunnel-id")"
  tunnel_env="$(cat "$CONFIG/tunnel-env-path")"
  [[ -f "$tunnel_env" ]] || { echo "tunnel env file $tunnel_env not found" >&2; exit 1; }
  require_private "$tunnel_env"
  install -d -m 700 "$TUNNEL_PROFILE_DIR"
  profile="$TUNNEL_PROFILE_DIR/canvas-mcp.yaml"
  cat > "$profile" <<EOF
# Written by canvas-mcp deploy/self-hosted/install.sh (rerun it to regenerate).
config_version: 1
control_plane:
  base_url: "https://api.openai.com"
  tunnel_id: "$tunnel_id"
  api_key: "env:CONTROL_PLANE_API_KEY"
health:
  listen_addr: "$TUNNEL_HEALTH"
admin_ui:
  open_browser: false
log:
  level: info
  format: json
mcp:
  server_urls:
    - channel: main
      url: "http://127.0.0.1:$PORT/mcp"
  # The tunnel authenticates to canvas-mcp with its own operator key.
  extra_headers:
    X-MCP-Access-Key: "file:$KEYS/chatgpt-tunnel"
  discovery_extra_headers:
    X-MCP-Access-Key: "file:$KEYS/chatgpt-tunnel"
EOF
  chmod 600 "$profile"
  sed -e "s|@REPO@|$REPO|g" -e "s|@TUNNEL_ENV@|$tunnel_env|g" -e "s|@TUNNEL_CLIENT@|$TUNNEL_CLIENT|g" \
    "$HERE/canvas-mcp-tunnel.service" > "$UNITS/canvas-mcp-tunnel.service"
  systemctl --user daemon-reload
  systemctl --user enable canvas-mcp-tunnel >/dev/null 2>&1
  systemctl --user restart canvas-mcp-tunnel
  say "ChatGPT tunnel service started (profile canvas-mcp, health http://$TUNNEL_HEALTH/readyz)"
else
  echo "    ChatGPT tunnel not configured (needs --tunnel-id and --tunnel-env; see README)."
fi

say "Health"
status=0
"$REPO/.venv/bin/python" "$HERE/check.py" --url "http://127.0.0.1:$PORT/mcp" --canvas || status=1
if [[ -s "$CONFIG/tailnet-host" ]]; then
  "$REPO/.venv/bin/python" "$HERE/check.py" --url "https://$(cat "$CONFIG/tailnet-host"):$PORT/mcp" || status=1
fi
if [[ $tunnel == 1 ]]; then
  tunnel_ready=0
  for _ in $(seq 1 30); do
    "$REPO/.venv/bin/python" -c 'import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=3)' \
      "http://$TUNNEL_HEALTH/readyz" >/dev/null 2>&1 && { tunnel_ready=1; break; }
    sleep 1
  done
  if [[ $tunnel_ready == 1 ]]; then
    echo "ok   ChatGPT tunnel ready (http://$TUNNEL_HEALTH/readyz)"
  else
    echo "FAIL ChatGPT tunnel not ready after 30 s; see: journalctl --user -u canvas-mcp-tunnel -n 50"
    status=1
  fi
fi
echo "Client key for Claude Code / Codex: $KEYS/clients  (see deploy/self-hosted/README.md)"
exit $status
