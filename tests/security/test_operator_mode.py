"""Single-operator HTTP mode and access-key presentation (fork addition).

MCP_OPERATOR_ACCESS_KEYS + CANVAS_HTTP_OPERATOR_TOKEN_FILE let the owner of a
single-user server keep the Canvas token on the server. These tests pin the
boundary: only operator keys may borrow the operator token, ordinary keys still
need their own X-Canvas-Token, ambiguous credentials are refused, and startup
fails closed on any partial or unsafe configuration.
"""

from __future__ import annotations

import os
import stat
from unittest.mock import AsyncMock, patch

import pytest

import canvas_mcp.server as server
from canvas_mcp.core.credentials import get_request_credentials


class _Config:
    canvas_api_url = "https://canvas.example.test/api/v1"
    entra_auth_enabled = False
    access_request_enabled = False
    mcp_entra_allowed_oids = frozenset()
    mcp_entra_allow_any_tenant_identity = False

    def __init__(self, keys=(), operator_keys=()):
        self.mcp_access_keys = frozenset(keys)
        self.mcp_operator_access_keys = frozenset(operator_keys)


async def _call(headers, config, operator_token="operator-canvas-token"):
    captured: dict[str, object] = {}

    async def app(scope, receive, send):
        creds = get_request_credentials()
        captured["token"] = creds.api_token if creds else None

    middleware = server.CanvasCredentialMiddleware(app)
    send = AsyncMock()
    with patch.object(server, "_operator_canvas_token", operator_token), \
            patch("canvas_mcp.server.get_config", return_value=config):
        await middleware({"type": "http", "headers": headers}, AsyncMock(), send)
    status = send.call_args_list[0][0][0]["status"] if send.call_args_list else None
    return captured.get("token"), status


class TestMiddleware:
    async def test_operator_key_without_canvas_token_uses_operator_token(self):
        token, status = await _call([(b"x-mcp-access-key", b"op-key")], _Config(operator_keys={"op-key"}))
        assert token == "operator-canvas-token" and status is None

    async def test_bearer_presentation_of_operator_key(self):
        token, _ = await _call([(b"authorization", b"Bearer op-key")], _Config(operator_keys={"op-key"}))
        assert token == "operator-canvas-token"

    async def test_operator_key_with_own_canvas_token_uses_it(self):
        token, _ = await _call(
            [(b"x-mcp-access-key", b"op-key"), (b"x-canvas-token", b"callers-own")],
            _Config(operator_keys={"op-key"}),
        )
        assert token == "callers-own"

    async def test_ordinary_key_never_borrows_the_operator_token(self):
        token, status = await _call(
            [(b"x-mcp-access-key", b"plain-key")], _Config(keys={"plain-key"}, operator_keys={"op-key"})
        )
        assert token is None and status == 401

    async def test_ordinary_key_with_own_token_still_works(self):
        token, _ = await _call(
            [(b"authorization", b"Bearer plain-key"), (b"x-canvas-token", b"tok")],
            _Config(keys={"plain-key"}, operator_keys={"op-key"}),
        )
        assert token == "tok"

    async def test_wrong_key_refused(self):
        token, status = await _call([(b"authorization", b"Bearer nope")], _Config(operator_keys={"op-key"}))
        assert token is None and status == 401

    async def test_conflicting_key_headers_refused(self):
        token, status = await _call(
            [(b"x-mcp-access-key", b"op-key"), (b"authorization", b"Bearer other")],
            _Config(operator_keys={"op-key", "other"}),
        )
        assert token is None and status == 401

    @pytest.mark.parametrize("name", [b"x-mcp-access-key", b"authorization", b"x-canvas-token"])
    async def test_repeated_credential_header_refused(self, name):
        value = b"Bearer op-key" if name == b"authorization" else b"op-key"
        token, status = await _call([(name, value), (name, value)], _Config(operator_keys={"op-key"}))
        assert token is None and status == 400

    async def test_no_operator_token_loaded_means_no_borrowing(self):
        token, status = await _call(
            [(b"x-mcp-access-key", b"op-key")], _Config(operator_keys={"op-key"}), operator_token=None
        )
        assert token is None and status == 401

    @pytest.mark.parametrize("raw", ["Bearer cl\u00e9", "Bearer \u2603"])
    async def test_non_ascii_keys_are_refused_not_crashed(self, raw):
        token, status = await _call([(b"authorization", raw.encode("utf-8"))], _Config(operator_keys={"op-key"}))
        assert token is None and status == 401

    async def test_blank_canvas_token_header_does_not_borrow_the_operator_token(self):
        token, status = await _call(
            [(b"x-mcp-access-key", b"op-key"), (b"x-canvas-token", b"  ")], _Config(operator_keys={"op-key"})
        )
        assert token is None and status == 401

    async def test_non_bearer_authorization_is_not_a_key(self):
        token, status = await _call([(b"authorization", b"Basic op-key")], _Config(operator_keys={"op-key"}))
        assert token is None and status == 401


class TestStartup:
    @pytest.fixture
    def run_main(self, monkeypatch):
        from canvas_mcp.core import config as config_module

        def run(env: dict[str, str]):
            monkeypatch.setenv("CANVAS_API_URL", "https://canvas.example.test/api/v1")
            for name in ("CANVAS_API_TOKEN", "MCP_ACCESS_KEYS", "MCP_ALLOW_UNAUTHENTICATED",
                         "ENTRA_AUTH_ENABLED", "MCP_OPERATOR_ACCESS_KEYS", "CANVAS_HTTP_OPERATOR_TOKEN_FILE"):
                monkeypatch.delenv(name, raising=False)
            for key, value in env.items():
                monkeypatch.setenv(key, value)
            config_module.reset_config()
            monkeypatch.setattr("sys.argv", ["canvas-mcp-server", "--transport", "streamable-http", "--config"])
            monkeypatch.setattr(server, "_operator_canvas_token", None)
            with pytest.raises(SystemExit) as exc:
                server.main()
            config_module.reset_config()
            return exc.value.code, server._operator_canvas_token

        return run

    @pytest.fixture
    def token_file(self, tmp_path):
        path = tmp_path / "canvas-token"
        path.write_text("canvas-secret-token\n", encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def test_full_configuration_starts_and_loads_token(self, run_main, token_file):
        code, token = run_main({"MCP_OPERATOR_ACCESS_KEYS": "op-key",
                                "CANVAS_HTTP_OPERATOR_TOKEN_FILE": str(token_file)})
        assert code == 0 and token == "canvas-secret-token"

    def test_keys_without_token_file_refused(self, run_main):
        assert run_main({"MCP_OPERATOR_ACCESS_KEYS": "op-key"})[0] == 1

    def test_token_file_without_keys_refused(self, run_main, token_file):
        assert run_main({"CANVAS_HTTP_OPERATOR_TOKEN_FILE": str(token_file)})[0] == 1

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
    def test_group_readable_token_file_refused(self, run_main, token_file):
        os.chmod(token_file, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
        assert run_main({"MCP_OPERATOR_ACCESS_KEYS": "op-key",
                         "CANVAS_HTTP_OPERATOR_TOKEN_FILE": str(token_file)})[0] == 1

    def test_missing_or_empty_token_file_refused(self, run_main, tmp_path):
        empty = tmp_path / "empty"
        empty.write_text("  \n", encoding="utf-8")
        os.chmod(empty, 0o600)
        for path in (tmp_path / "absent", empty):
            assert run_main({"MCP_OPERATOR_ACCESS_KEYS": "op-key",
                             "CANVAS_HTTP_OPERATOR_TOKEN_FILE": str(path)})[0] == 1

    def test_shared_key_between_sets_refused(self, run_main, token_file):
        assert run_main({"MCP_ACCESS_KEYS": "same", "MCP_OPERATOR_ACCESS_KEYS": "same",
                         "CANVAS_HTTP_OPERATOR_TOKEN_FILE": str(token_file)})[0] == 1

    def test_entra_combination_refused(self, run_main, token_file):
        assert run_main({"ENTRA_AUTH_ENABLED": "true", "MCP_ALLOW_UNAUTHENTICATED": "true",
                         "MCP_ENTRA_ALLOW_ANY_TENANT_IDENTITY": "true",
                         "MCP_OPERATOR_ACCESS_KEYS": "op-key",
                         "CANVAS_HTTP_OPERATOR_TOKEN_FILE": str(token_file)})[0] == 1

    def test_server_token_still_forbidden_in_http_mode(self, run_main, token_file):
        assert run_main({"CANVAS_API_TOKEN": "x", "MCP_OPERATOR_ACCESS_KEYS": "op-key",
                         "CANVAS_HTTP_OPERATOR_TOKEN_FILE": str(token_file)})[0] == 1
