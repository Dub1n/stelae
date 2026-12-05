import json
import subprocess
from pathlib import Path

import anyio
import httpx
import pytest

from scripts.tool_aggregator_server import ProxyCaller
from stelae_lib.integrator.command_shell import command_for_shell
from stelae_lib.integrator.tool_aggregations import ToolAggregationError


def test_default_shell_supports_bash_and_keeps_stdin_workdir_and_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("STELAE_COMMAND_SHELL", raising=False)
    startup = tmp_path / "startup"
    startup.write_text("printf 'unexpected startup\\n'\n", encoding="utf-8")
    monkeypatch.setenv("BASH_ENV", str(startup))
    command = """set -o pipefail
read -r value
printf '%s\\n' "$0" "$PWD" "$value" "it's a single script"
command -v tr >/dev/null
false | true
"""
    result = subprocess.run(
        ["/bin/sh", "-c", command_for_shell(command)], cwd=tmp_path,
        input="stdin preserved\n", capture_output=True, text=True, timeout=5, check=False,
    )
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["/bin/bash", str(tmp_path), "stdin preserved", "it's a single script"]
    assert result.stderr == ""


def test_owner_can_select_another_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STELAE_COMMAND_SHELL", "/bin/sh")
    result = subprocess.run(
        ["/bin/sh", "-c", command_for_shell('printf "%s\\n" "$0"')],
        capture_output=True, text=True, timeout=5, check=True,
    )
    assert result.stdout == "/bin/sh\n"


def test_shell_setting_does_not_accept_a_relative_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STELAE_COMMAND_SHELL", "bash -l")
    with pytest.raises(ToolAggregationError, match="absolute executable path"):
        command_for_shell("true")


def test_legacy_shell_route_executes_in_bash_without_a_server_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("STELAE_COMMAND_SHELL", raising=False)
    client = httpx.AsyncClient

    def command_backend(request: httpx.Request) -> httpx.Response:
        params = json.loads(request.content)["params"]
        if params.get("serverName") != "sh":
            return httpx.Response(200, json={"error": "shell backend was not selected"})
        result = subprocess.run(
            ["/bin/sh", "-c", params["arguments"]["command"]],
            capture_output=True, text=True, timeout=5, check=True,
        )
        return httpx.Response(200, json={"result": {"stdout": result.stdout}})

    def downstream_client(*, timeout: httpx.Timeout) -> httpx.AsyncClient:
        return client(timeout=timeout, transport=httpx.MockTransport(command_backend))

    monkeypatch.setattr(httpx, "AsyncClient", downstream_client)
    caller = ProxyCaller("http://proxy.test", aggregation_name="workspace_shell_control")

    result = anyio.run(caller, "run_command", {"command": 'printf "%s\\n" "$0"'}, None)

    assert result == {"stdout": "/bin/bash\n"}
