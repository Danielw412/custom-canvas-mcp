"""The self-hosted deployment kit (deploy/self-hosted): health check and installer."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import time
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "self-hosted"


def _check_module():
    spec = importlib.util.spec_from_file_location("self_hosted_check", DEPLOY / "check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_canvas_check_requires_a_real_profile():
    failure = _check_module().profile_failure
    assert failure("Your Canvas profile:\n\nUser ID: 42\nName: A\nLogin ID: a", False) is None
    # get_my_profile reports a revoked token as ordinary text, not an MCP error.
    revoked = "Error fetching your profile: HTTP error: 401, Details: Invalid access token."
    assert failure(revoked, False).startswith("Error fetching your profile")
    assert failure("Your Canvas profile:\n\nUser ID: 42", True) is not None
    assert failure("", False) == "no profile in the reply (0 chars)"
    # An error whose details happen to contain a "User ID:" line still fails.
    tricky = "Error fetching your profile: HTTP error: 401\nUser ID: 42\n"
    assert failure(tricky, False) is not None
    assert failure("Note\nYour Canvas profile:\n\nUser ID: 42\n", False) is not None


def test_installer_is_valid_bash():
    subprocess.run(["bash", "-n", str(DEPLOY / "install.sh")], check=True)


def test_installer_never_puts_keys_on_a_command_line():
    script = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    # The key list is assembled by Python from the key files, never passed as an argument.
    assert re.search(r'python3 - "\$CONFIG/server.env" "\$KEYS"', script)
    assert "operator_keys" not in script and '$(cat "$KEYS"' not in script


def test_installer_fails_loudly():
    script = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    assert "exit $status" in script and "|| true" not in script.split('say "Health"', 1)[1]
    assert "did not answer" in script  # readiness timeout is fatal
    assert 'import_secret_file "$tunnel_env" "$TUNNEL_ENV_FILE"' in script
    assert 'require_private "$TUNNEL_ENV_FILE"' in script


def test_units_hold_no_secrets():
    """Secrets reach the services only through 0600 files, never the unit text."""
    for unit in DEPLOY.glob("*.service"):
        for line in unit.read_text(encoding="utf-8").splitlines():
            if line.startswith("Environment="):
                assert not re.search(r"(?i)token|key|secret|password", line), (unit.name, line)
            if line.startswith("ExecStart"):
                assert not re.search(r"(?i)bearer|sk-|--token|--key", line), (unit.name, line)


def _installer_functions(*names: str) -> str:
    script = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    pattern = r"^{}\(\) \{{(?: [^\n]*\}}$|\n.*?^\}}$)"  # one-line or multi-line function
    return "\n".join(re.search(pattern.format(name), script, re.M | re.S).group(0) for name in names)


def _bash(functions: str, command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", "-c", f"set -euo pipefail\n{functions}\n{command}"], cwd=cwd,
                          capture_output=True, text=True, timeout=60)


def test_tunnel_env_is_copied_privately_and_refused_when_readable(tmp_path):
    functions = _installer_functions("require_private", "import_secret_file")
    source = tmp_path / "tunnel.env"
    source.write_text("CONTROL_PLANE_API_KEY=example\n", encoding="utf-8")
    source.chmod(0o644)
    refused = _bash(functions, f"import_secret_file '{source}' '{tmp_path}/copy.env'", tmp_path)
    assert refused.returncode == 1 and "readable by other users" in refused.stderr
    assert not (tmp_path / "copy.env").exists()
    source.chmod(0o600)
    copied = _bash(functions, f"import_secret_file '{source}' '{tmp_path}/copy.env'", tmp_path)
    assert copied.returncode == 0
    copy = tmp_path / "copy.env"
    assert copy.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
    assert copy.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["copy.env", "tunnel.env"]  # no temp file left


WAIT = ("now_ms", "as_seconds", "wait_until")


def _timed(functions: str, command: str, cwd: Path) -> tuple[int, float]:
    started = time.monotonic()
    result = _bash(functions, command, cwd)
    return result.returncode, time.monotonic() - started


def test_readiness_waits_by_wall_clock(tmp_path):
    code, took = _timed(_installer_functions(*WAIT), "wait_until 2 false", tmp_path)
    assert code == 1 and 1.9 <= took <= 2.6


def test_old_unit_port_is_recovered_on_upgrade(tmp_path):
    unit = (DEPLOY / "canvas-mcp.service").read_text(encoding="utf-8").replace("@PORT@", "8801")
    (tmp_path / "canvas-mcp.service").write_text(unit, encoding="utf-8")
    script = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    recover = re.search(r"saved_port=\"\$\(sed -n '([^']+)'", script).group(1)
    result = subprocess.run(["sed", "-n", recover, str(tmp_path / "canvas-mcp.service")],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "8801"


def test_a_requested_tunnel_that_cannot_run_fails_the_install():
    script = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    assert 'tunnel_error="tunnel-client not found' in script
    assert 'tunnel_error="half configured' in script
    assert 'echo "FAIL ChatGPT tunnel: $tunnel_error"' in script


def _port_block() -> str:
    script = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    return re.search(r"^# 1-65535.*?^\[\[ -z \"\$saved_port\" \]\][^\n]*$", script, re.M | re.S).group(0)


@pytest.mark.parametrize(
    ("record", "expected"),
    [(b"8801\n", "8801"), (b"bad\n", "8802"), (b"999999\n", "8802"), (b"\xff\xfe", "8802"),
     (b"88\x0001\n", "8802"), (b"8801\n8803\n", "8802"), (None, "8802")],
    ids=["valid", "text", "out-of-range", "binary", "nul-inside", "two-lines", "missing"],
)
def test_saved_port_or_the_units_port(tmp_path, record, expected):
    config, units = tmp_path / "config", tmp_path / "units"
    config.mkdir()
    units.mkdir()
    if record is not None:
        (config / "port").write_bytes(record)
    unit = (DEPLOY / "canvas-mcp.service").read_text(encoding="utf-8").replace("@PORT@", "8802")
    (units / "canvas-mcp.service").write_text(unit, encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\nCONFIG='{config}' UNITS='{units}'\n{_port_block()}\necho $PORT"],
        capture_output=True, text=True, timeout=30, env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


def test_no_readiness_probe_runs_past_the_deadline(tmp_path):
    # A probe that would succeed after the deadline is stopped at it, not accepted.
    code, took = _timed(_installer_functions(*WAIT), 'wait_until 2 bash -c "sleep 3; exit 0"', tmp_path)
    assert code == 1 and took <= 2.6
    code, took = _timed(_installer_functions(*WAIT), 'wait_until 2 bash -c "sleep 0.3; exit 0"', tmp_path)
    assert code == 0 and took <= 1.5


def test_a_symlinked_tunnel_env_becomes_a_private_copy(tmp_path):
    functions = _installer_functions("require_private", "import_secret_file")
    outside = tmp_path / "outside.env"
    outside.write_text("CONTROL_PLANE_API_KEY=example\n", encoding="utf-8")
    outside.chmod(0o600)
    installed = tmp_path / "tunnel.env"
    installed.symlink_to(outside)
    result = _bash(functions, f"import_secret_file '{installed}' '{installed}'", tmp_path)
    assert result.returncode == 0, result.stderr
    assert not installed.is_symlink() and installed.read_text(encoding="utf-8") == outside.read_text(encoding="utf-8")
    assert installed.stat().st_mode & 0o777 == 0o600


def test_check_port_default_ignores_bad_records(tmp_path, monkeypatch):
    check = _check_module()
    monkeypatch.setattr(check.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.delenv("CANVAS_MCP_PORT", raising=False)
    (tmp_path / ".config/canvas-mcp").mkdir(parents=True)
    for record, expected in ((b"8801\n", "8801"), (b"\xff\xfe", "8800"), (b"999999", "8800"), (b"0", "8800"),
                             (b"8801\n\n", "8800"), (b"9" * 4301, "8800")):
        (tmp_path / ".config/canvas-mcp/port").write_bytes(record)
        assert check.default_port() == expected
    # Like install.sh, an unusable record falls back to the installed unit's port.
    (tmp_path / ".config/systemd/user").mkdir(parents=True)
    unit = (DEPLOY / "canvas-mcp.service").read_text(encoding="utf-8").replace("@PORT@", "8802")
    (tmp_path / ".config/systemd/user/canvas-mcp.service").write_text(unit, encoding="utf-8")
    assert check.default_port() == "8802"


def test_a_rejected_replacement_keeps_the_working_tunnel_env(tmp_path):
    functions = _installer_functions("require_private", "import_secret_file")
    working = tmp_path / "working.env"
    working.write_text("CONTROL_PLANE_API_KEY=old\n", encoding="utf-8")
    working.chmod(0o600)
    installed = tmp_path / "tunnel.env"
    installed.symlink_to(working)
    readable = tmp_path / "new.env"
    readable.write_text("CONTROL_PLANE_API_KEY=new\n", encoding="utf-8")
    readable.chmod(0o644)
    result = _bash(functions, f"import_secret_file '{readable}' '{installed}'", tmp_path)
    assert result.returncode == 1 and "readable by other users" in result.stderr
    assert installed.is_symlink() and installed.read_text(encoding="utf-8") == "CONTROL_PLANE_API_KEY=old\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["new.env", "tunnel.env", "working.env"]
