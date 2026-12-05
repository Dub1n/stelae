"""Disposable real Herdr/OmO proof for tab identity and exact session resume."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

import pytest

from stelae_lib.config_overlays import config_home
from stelae_lib.omo_jobs import followup_presence, herdr, mailbox, retained_session
from test_omo_bundle_launch import job

ROOT = Path(__file__).resolve().parents[1]
TITLE = "Y · Review the fixtures"
T = TypeVar("T")


def eventually(read: Callable[[], T], expected: T) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if (value := read()) == expected:
            return
        time.sleep(0.05)
    pytest.fail(f"did not observe {expected!r}; last value: {value!r}")


def offline_worker(path: Path, binary: str) -> None:
    provider = Path(__file__).with_name("omo_followup_fixture_provider.ts").resolve()
    path.write_text(f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
if "--" in args:
    split = args.index("--")
else:
    split = len(args)
args[split:split] = ["--provider", "stelae-fixture", "--model", "offline-model",
                     "--models", "offline-model", "--api-key", "fixture", "-e", {str(provider)!r}]
os.environ["STELAE_TEST_PROVIDER_REOPEN"] = "1"
os.execv({binary!r}, [{binary!r}, *args])
""", encoding="utf-8")
    path.chmod(0o700)


@pytest.mark.parametrize("mode", ["normal", "queue"])
def test_followup_reuses_renamed_tab_and_reopens_closed_exact_session(job, tmp_path, monkeypatch, mode):
    omo = os.environ.get("STELAE_TEST_OMO_BIN")
    executable = os.environ.get("STELAE_TEST_HERDR_BIN")
    if not omo or not executable:
        pytest.skip("set STELAE_TEST_OMO_BIN and STELAE_TEST_HERDR_BIN for disposable native resume")
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "herdr").symlink_to(executable)
    offline_worker(local_bin / "omo", omo)
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.delenv("HERDR_CONFIG_PATH", raising=False)
    monkeypatch.setenv("SHELL", "/bin/bash")
    monkeypatch.setenv("STELAE_OMO_EVENTS_ENABLED", "1")
    policy = config_home() / "omo-dispatch.json"
    policy.write_text(json.dumps({
        "herdr_session": "r", "profile_workspace": "oauth", "reopen_closed_tabs": True,
    }))
    policy.chmod(0o600)
    route = herdr.Route("OmO", "r")

    def call(operation: str, *, local: bool = False, **arguments):
        flags = ["--local-origin"] if local else []
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "omo_jobs.py"), *flags, "tool", operation],
            input=json.dumps({"workspace": job.workspace, **arguments}), text=True, capture_output=True,
            check=True, timeout=30,
        )
        return json.loads(completed.stdout)

    def read_status(operation: str, **arguments) -> str | None:
        value = call(operation, **arguments)
        # A read-only status check can race an SQLite write transaction
        # under the native hook; no action is retried here.
        if value == {"error": "local_operation_failed_do_not_redispatch"}:
            return None
        assert "status" in value, value
        return value["status"]

    def launch():
        with mailbox.mailbox(mailbox.workspace(job.workspace), read_only=True) as conn:
            return herdr.read_launch(conn, job)

    def live():
        with mailbox.mailbox(mailbox.workspace(job.workspace), read_only=True) as conn:
            return followup_presence.is_live(conn, herdr.read_launch(conn, job), job.workspace)

    def tabs(workspace_id: str) -> dict[str, str]:
        return {entry["tab_id"]: entry["label"] for entry in
                herdr._query(route, "tab", "list", "--workspace", workspace_id)["tabs"]}

    log_path = tmp_path / "herdr.log"
    with log_path.open("wb") as log, subprocess.Popen(
        [executable, "--session", route.session_name, "server"],
        cwd=tmp_path, start_new_session=True, stdout=log, stderr=log,
    ) as server:
        try:
            def herdr_ready() -> bool:
                assert server.poll() is None, log_path.read_text()
                return herdr._call(route, "workspace", "list").returncode == 0

            eventually(herdr_ready, True)
            submission = dict(request_id=job.request_id, title=TITLE, brief="Original disposable assignment.")
            remote = call("send", **submission)
            assert (remote["status"], remote["error"]) == ("queued", "workspace_subscription_required")
            assert call("send", local_origin=True, **submission) == {"error": "invalid_arguments"}
            brief = call("send", local=True, **submission)
            assert brief["status"] == "approved", brief
            assert brief["duplicate"] is True
            assert brief["title"] == TITLE
            eventually(lambda: read_status("result", title=TITLE), "complete")
            original = launch()
            assert tabs(original.workspace_id)[original.tab_id] == TITLE
            assert herdr._call(route, "tab", "rename", original.tab_id, "Renamed by operator").returncode == 0
            before = tabs(original.workspace_id)
            assert before[original.tab_id] == "Renamed by operator"
            first = call("followup", title=TITLE, message="First disposable follow-up.", retry_key="first")
            assert first["title"] == TITLE and "tab_reopened" not in first
            eventually(lambda: read_status("followup-result", title=TITLE, send_id=first["send_id"]), "complete")
            assert tabs(original.workspace_id) == before
            old_result = call("result", request_id=job.request_id)
            old_followup = call("followup-result", request_id=job.request_id, send_id=first["send_id"])
            assert herdr._call(route, "tab", "close", original.tab_id).returncode == 0
            eventually(live, False)
            assert call("followup", title=TITLE, message="Do not steer a closed session.", mode="steer",
                        expected_turn=123) == {"error": "not_steerable"}
            collision = herdr._create_pane(route, original.workspace_id, TITLE, str(tmp_path))
            assert call("followup", title=TITLE, message="Do not choose a tab by label.") == {
                "error": "followup_tab_still_open",
            }
            assert herdr._call(route, "tab", "close", collision.tab_id).returncode == 0
            second = call("followup", title=TITLE, message="Reopened disposable follow-up.", retry_key="second", mode=mode)
            assert second.get("tab_reopened") is True, second
            eventually(lambda: read_status("followup-result", title=TITLE, send_id=second["send_id"]), "complete")
            reopened = launch()
            assert reopened.session_id == original.session_id and reopened.token == original.token
            assert reopened.tab_id != original.tab_id and reopened.pane_id != original.pane_id
            remaining = {key: label for key, label in before.items() if key != original.tab_id}
            assert tabs(reopened.workspace_id) == remaining | {reopened.tab_id: TITLE}
            result = call("followup-result", title=TITLE, send_id=second["send_id"])
            assert result["turn_id"] > old_followup["turn_id"]
            assert result["output"] == "resumed with original history"
            assert call("followup", request_id=job.request_id, message="Reopened disposable follow-up.",
                        retry_key="second", mode=mode)["send_id"] == second["send_id"]
            assert call("result", request_id=job.request_id) == old_result
            assert call("followup-result", request_id=job.request_id, send_id=first["send_id"]) == old_followup
            target = mailbox.workspace(job.workspace)
            with mailbox.mailbox(target, read_only=True) as conn:
                saved = retained_session.retained_in(conn, job, reopened)
            assert saved is not None
            history = retained_session.transcript(target, reopened, saved).read_text(encoding="utf-8")
            assert history.count("Original disposable assignment.") == 1
            assert "First disposable follow-up." in history and "Reopened disposable follow-up." in history
        except (AssertionError, pytest.fail.Exception):
            try:
                pane_id = launch().pane_id
                if pane_id is not None:
                    print(herdr._call(route, "pane", "read", pane_id).stdout.decode(errors="replace")[-6000:])
            except (OSError, mailbox.Refusal):
                pass
            raise
        finally:
            server.terminate()
