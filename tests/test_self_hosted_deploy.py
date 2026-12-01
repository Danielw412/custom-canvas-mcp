"""The self-hosted deployment kit (deploy/self-hosted): health check and installer."""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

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
    assert "require_private \"$tunnel_env\"" in script


def test_units_hold_no_secrets():
    """Secrets reach the services only through 0600 files, never the unit text."""
    for unit in DEPLOY.glob("*.service"):
        for line in unit.read_text(encoding="utf-8").splitlines():
            if line.startswith("Environment="):
                assert not re.search(r"(?i)token|key|secret|password", line), (unit.name, line)
            if line.startswith("ExecStart"):
                assert not re.search(r"(?i)bearer|sk-|--token|--key", line), (unit.name, line)
