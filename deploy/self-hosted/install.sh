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
# 1-65535, ASCII digits only (no locale-dependent ranges).
valid_port() {
  case "$1" in '' | *[!0123456789]*) return 1 ;; esac
  ((${#1} <= 5 && 10#$1 >= 1 && 10#$1 <= 65535))
}
# The port is remembered, so a plain rerun never moves the service back to 8800.
# A missing or unreadable record falls back to the installed unit's port.
# Read byte-exactly: the file must be just the digits (and a newline).
saved_port="$(python3 -c 'import re, sys
try:
    m = re.fullmatch(rb"([0-9]{1,5})\n?", open(sys.argv[1], "rb").read(16))
except OSError:
    m = None
print(m.group(1).decode() if m else "")' "$CONFIG/port")"
valid_port "$saved_port" || saved_port=""
if [[ -z "$saved_port" && -f "$UNITS/canvas-mcp.service" ]]; then
  saved_port="$(sed -n 's/.*--port \([0-9][0-9]*\).*/\1/p' "$UNITS/canvas-mcp.service" | head -n 1)"
  valid_port "$saved_port" || saved_port=""
fi
PORT="${CANVAS_MCP_PORT:-${saved_port:-8800}}"
valid_port "$PORT" || { echo "CANVAS_MCP_PORT must be a port number (1-65535)" >&2; exit 2; }
PORT=$((10#$PORT))
[[ -z "$saved_port" ]] || saved_port=$((10#$saved_port))
TUNNEL_CLIENT="${TUNNEL_CLIENT:-/usr/local/bin/tunnel-client}"
TUNNEL_ENV_FILE="$CONFIG/tunnel.env"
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
  local file="$1" name="${2:-$1}"
  [[ "$(stat -L -c %u -- "$file")" == "$(id -u)" ]] || { echo "!! $name must be owned by $(id -un)" >&2; exit 1; }
  if (( (8#$(stat -L -c %a -- "$file") & 8#077) != 0 )); then
    echo "!! $name is readable by other users; run: chmod 600 '$name'" >&2
    exit 1
  fi
}

# Copy a secret file into this installer's private directory. It is opened
# once and checked through that descriptor, so the file checked is the file
# copied, and a later swap of the original cannot reach the service.
import_secret_file() {
  local src dest="$2" tmp
  src="$(realpath -e -- "$1" 2>/dev/null)" || { echo "!! $1 not found" >&2; exit 1; }
  if [[ ! -L "$dest" && "$src" == "$(realpath -m -- "$dest")" ]]; then
    require_private "$src"
    return
  fi
  exec 3<"$src"
  require_private /dev/fd/3 "$src"
  tmp="$(mktemp "$dest.XXXXXX")"
  cat <&3 >"$tmp"
  exec 3<&-
  chmod 600 "$tmp"
  # Only now is the old file (or a symlink, which would keep the service
  # reading outside this directory) replaced, in one rename.
  mv -fT -- "$tmp" "$dest"
}

# Milliseconds since the epoch (bash 5 EPOCHREALTIME; any decimal separator).
now_ms() {
  local t="${EPOCHREALTIME/[.,]/}"
  echo $((10#$t / 1000))
}
# "1.234" for 1234 ms, for timeout(1) and sleep(1).
as_seconds() { printf '%d.%03d' $(($1 / 1000)) $(($1 % 1000)); }

# Retry a probe until it succeeds or a wall-clock deadline passes. No probe or
# pause runs past the deadline (a probe is also capped at 10 s).
wait_until() {
  local deadline=$(($(now_ms) + $1 * 1000)) left
  shift
  while :; do
    left=$((deadline - $(now_ms)))
    ((left > 0)) || return 1
    timeout "$(as_seconds $((left < 10000 ? left : 10000)))" "$@" >/dev/null 2>&1 && return 0
    left=$((deadline - $(now_ms)))
    ((left > 0)) || return 1
    sleep "$(as_seconds $((left < 1000 ? left : 1000)))"
  done
}

# True once no tailnet route is left on port $1.
retire_route() {
  local out
  out="$(tailscale serve --https="$1" off 2>&1)" && return 0
  [[ "$out" == *"does not exist"* ]]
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
# A route on an old port is removed below; until that succeeds it stays listed.
if [[ -n "$saved_port" && "$saved_port" != "$PORT" ]]; then
  echo "$saved_port" >> "$CONFIG/retired-ports"
fi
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

if ! wait_until 30 "$REPO/.venv/bin/python" "$HERE/check.py" --url "http://127.0.0.1:$PORT/mcp"; then
  echo "!! canvas-mcp did not answer on 127.0.0.1:$PORT within 30 s; see: journalctl --user -u canvas-mcp -n 50" >&2
  exit 1
fi

# --- tailnet ---------------------------------------------------------------
if command -v tailscale >/dev/null 2>&1; then
  tailscale serve --bg --https="$PORT" "http://127.0.0.1:$PORT" >/dev/null
  if [[ -s "$CONFIG/retired-ports" ]]; then
    pending=""
    for old in $(sort -un "$CONFIG/retired-ports"); do
      [[ "$old" == "$PORT" ]] && continue
      if retire_route "$old"; then
        say "Removed the old tailnet route on port $old"
      else
        echo "!! Could not remove the old tailnet route on port $old; will retry on the next run" >&2
        pending+="$old"$'\n'
      fi
    done
    printf '%s' "$pending" > "$CONFIG/retired-ports"
  fi
  host="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
  echo "$host" > "$CONFIG/tailnet-host"
  say "Published on the tailnet: https://$host:$PORT/mcp"
fi

# --- ChatGPT tunnel (optional) ---------------------------------------------
[[ -n "$tunnel_id" ]] && echo "$tunnel_id" > "$CONFIG/tunnel-id"
# The runtime key is kept in $TUNNEL_ENV_FILE (0600, this directory); the unit
# reads only that copy. Older installs saved a path to the file instead.
if [[ -n "$tunnel_env" ]]; then
  import_secret_file "$tunnel_env" "$TUNNEL_ENV_FILE"
elif [[ -L "$TUNNEL_ENV_FILE" ]]; then
  import_secret_file "$TUNNEL_ENV_FILE" "$TUNNEL_ENV_FILE"
elif [[ ! -s "$TUNNEL_ENV_FILE" && -s "$CONFIG/tunnel-env-path" ]]; then
  import_secret_file "$(cat "$CONFIG/tunnel-env-path")" "$TUNNEL_ENV_FILE"
fi
rm -f "$CONFIG/tunnel-env-path"
tunnel=0 tunnel_error=""
if [[ -s "$CONFIG/tunnel-id" && -s "$TUNNEL_ENV_FILE" ]]; then
  [[ -x "$TUNNEL_CLIENT" ]] || tunnel_error="tunnel-client not found at $TUNNEL_CLIENT (set TUNNEL_CLIENT)"
elif [[ -s "$CONFIG/tunnel-id" || -s "$TUNNEL_ENV_FILE" ]]; then
  tunnel_error="half configured: it needs both --tunnel-id and --tunnel-env"
fi
if [[ -s "$CONFIG/tunnel-id" && -s "$TUNNEL_ENV_FILE" && -z "$tunnel_error" ]]; then
  tunnel=1
  tunnel_id="$(cat "$CONFIG/tunnel-id")"
  require_private "$TUNNEL_ENV_FILE"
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
  sed -e "s|@REPO@|$REPO|g" -e "s|@TUNNEL_ENV@|$TUNNEL_ENV_FILE|g" -e "s|@TUNNEL_CLIENT@|$TUNNEL_CLIENT|g" \
    "$HERE/canvas-mcp-tunnel.service" > "$UNITS/canvas-mcp-tunnel.service"
  systemctl --user daemon-reload
  systemctl --user enable canvas-mcp-tunnel >/dev/null 2>&1
  systemctl --user restart canvas-mcp-tunnel
  say "ChatGPT tunnel service started (profile canvas-mcp, health http://$TUNNEL_HEALTH/readyz)"
elif [[ -z "$tunnel_error" ]]; then
  echo "    ChatGPT tunnel not configured (needs --tunnel-id and --tunnel-env; see README)."
fi

say "Health"
status=0
"$REPO/.venv/bin/python" "$HERE/check.py" --url "http://127.0.0.1:$PORT/mcp" --canvas || status=1
if [[ -s "$CONFIG/tailnet-host" ]]; then
  "$REPO/.venv/bin/python" "$HERE/check.py" --url "https://$(cat "$CONFIG/tailnet-host"):$PORT/mcp" || status=1
fi
if [[ -n "$tunnel_error" ]]; then
  echo "FAIL ChatGPT tunnel: $tunnel_error"
  status=1
elif [[ $tunnel == 1 ]]; then
  if wait_until 30 "$REPO/.venv/bin/python" -c 'import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=3)' \
      "http://$TUNNEL_HEALTH/readyz"; then
    echo "ok   ChatGPT tunnel ready (http://$TUNNEL_HEALTH/readyz)"
  else
    echo "FAIL ChatGPT tunnel not ready after 30 s; see: journalctl --user -u canvas-mcp-tunnel -n 50"
    status=1
  fi
fi
echo "Client key for Claude Code / Codex: $KEYS/clients  (see deploy/self-hosted/README.md)"
exit $status
