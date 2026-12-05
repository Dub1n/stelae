"""Offline launch, Herdr identity, native hook, and Slack fixtures."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import io
import json
import os
import pty
import select
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import termios
import threading
import time
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from stelae_lib.config_overlays import config_home, state_home
from scripts import omo_jobs
from scripts.omo_jobs import submit as dispatch_submit
from stelae_lib.omo_jobs import events, herdr, launch_proof, mailbox, notification, operator, slack, webhook
from stelae_lib.omo_jobs.wait import wait


@pytest.fixture
def job(tmp_path, monkeypatch):
    config_home.cache_clear()
    state_home.cache_clear()
    monkeypatch.setenv("STELAE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("STELAE_STATE_HOME", str(tmp_path / "config" / "state"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("STELAE_OMO_EVENTS_ENABLED", raising=False)
    for key in (*herdr.herdr_env(), slack.TOKEN_FILE_ENV, slack.CHANNEL_ENV):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(slack.http.client, "HTTPSConnection", lambda *a, **k: pytest.fail("network forbidden"))
    profile = mailbox.workspace("oauth", enroll=True)
    auth = profile / "agent" / "auth.json"
    auth.write_text(json.dumps({operator.PROVIDER: {"type": "oauth"}}))
    auth.chmod(0o600)
    working = tmp_path / "reviewed directory"
    working.mkdir()
    yield mailbox.Ticket(workspace=str(working), request_id="review-123")
    config_home.cache_clear()
    state_home.cache_clear()


def test_default_profile_mcp_guard_remains_enabled(job, monkeypatch):
    approved, fingerprint = submit(job)
    profile = mailbox.workspace("oauth")
    (profile / "agent" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"unreviewed": {"command": "/bin/true"}}})
    )

    with pytest.raises(mailbox.Refusal, match="omo_profile_contains_mcp_config"):
        operator.launch_approved(
            args(job, "approve", herdr_session="route-1"), job, approved, fingerprint,
        )


def test_profile_mcp_inheritance_rejects_no_tools_before_queueing(job):
    with pytest.raises(mailbox.Refusal, match="inherit_profile_mcp_no_tools_conflict"):
        submit(job, no_tools=True, inherit_profile_mcp=True)
    with pytest.raises(ValidationError):
        mailbox.Brief(
            **job.model_dump(),
            brief="Discuss the fixture result",
            inherit_profile_mcp="true",
        )


def test_profile_mcp_inheritance_changes_request_fingerprint(job):
    submit(job)

    with pytest.raises(mailbox.Refusal, match="request_conflict"):
        submit(job, inherit_profile_mcp=True)


def test_local_approval_rejects_effective_no_tools_with_profile_mcp_inheritance(job):
    approved, fingerprint = submit(job, inherit_profile_mcp=True)

    with pytest.raises(mailbox.Refusal, match="inherit_profile_mcp_no_tools_conflict"):
        operator.launch_approved(
            args(job, "approve", no_tools=True), job, approved, fingerprint,
        )


def test_profile_mcp_opt_in_launches_from_approved_target_with_exact_options(
    job, tmp_path, monkeypatch,
):
    profile = mailbox.workspace("oauth")
    (profile / "agent" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"reviewed": {"command": "/bin/true"}}})
    )
    approved, fingerprint = submit(job, no_approve=True, inherit_profile_mcp=True)
    in_pane(monkeypatch)
    monkeypatch.setattr(operator, "review_for_approval", lambda _: (approved, fingerprint))
    monkeypatch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
    monkeypatch.setattr(herdr.subprocess, "run", HerdrFixture().run)

    assert operator.run(args(job, "approve"))["status"] == "approved"
    output = capture_exec(monkeypatch, tmp_path)
    in_pane(monkeypatch)
    with pytest.raises(ExecCalled):
        operator.run(args(job, "run"))

    assert Path(job.workspace) != profile
    assert output.cwd == Path(job.workspace)
    assert output.env["OMO_CODING_AGENT_DIR"] == str(profile / "agent")
    assert output.argv == [
        "/fixture/omo",
        *operator.AGENT_FLAGS,
        "--permission-preset",
        "auto",
        "--no-approve",
        "-e",
        str(operator.HOOK),
        "--",
        approved["brief"],
    ]


def args(ticket, operation, **overrides):
    fields = dict(operation=operation, workspace=ticket.workspace, request_id=ticket.request_id,
                  profile_workspace="oauth", herdr_workspace="OmO", herdr_session=None,
                  slack_token_file=None, slack_channel=None, no_tools=False)
    return Namespace(**(fields | overrides))


def submit(ticket, no_tools=False, no_approve=False, auto_permission_preset=False, inherit_profile_mcp=False):
    mailbox.submit(mailbox.Brief(**ticket.model_dump(), brief="Discuss the fixture result",
                                 no_tools=no_tools, no_approve=no_approve,
                                 auto_permission_preset=auto_permission_preset,
                                 inherit_profile_mcp=inherit_profile_mcp))
    return mailbox.review(ticket)


class HerdrFixture:
    def __init__(self, count=0, exit_code=0):
        self.workspaces = [{"workspace_id": f"workspace-{n}", "label": "OmO"} for n in range(count)]
        self.focused = "coordinator"
        self.commands = []
        self.exit_code = exit_code
        self.tabs = []
        self.environments = []

    def run(self, argv, *, env, **_):
        self.environments.append(env)
        command = argv[3:] if argv[1] == "--session" else argv[1:]
        if command[:2] == ["workspace", "list"]:
            result = {"workspaces": self.workspaces}
        elif command[:2] == ["workspace", "create"]:
            row = {"workspace_id": "workspace-0", "label": command[command.index("--label") + 1]}
            self.workspaces.append(row)
            result = {"workspace": row}
        elif command[:2] == ["tab", "create"]:
            label = command[command.index("--label") + 1]
            tab_id = f"tab-{len(self.tabs)}"
            pane_id = f"pane-{len(self.tabs)}"
            row = {"tab_id": tab_id, "label": label, "workspace_id": command[command.index("--workspace") + 1]}
            self.tabs.append(row)
            result = {"tab": row, "root_pane": {"pane_id": pane_id}}
        elif command[:2] == ["tab", "list"]:
            workspace_id = command[command.index("--workspace") + 1]
            result = {"tabs": [tab for tab in self.tabs if tab["workspace_id"] == workspace_id]}
        elif command[:2] == ["pane", "list"]:
            workspace_id = command[command.index("--workspace") + 1]
            result = {"panes": [
                {"tab_id": tab["tab_id"], "pane_id": f"pane-{index}"}
                for index, tab in enumerate(self.tabs) if tab["workspace_id"] == workspace_id
            ]}
        elif command[:2] == ["pane", "run"]:
            self.commands.append((command[2], shlex.split(command[3])))
            return subprocess.CompletedProcess(argv, self.exit_code, b"", b"")
        else:
            pytest.fail(f"unexpected Herdr operation {command[:2]}")
        if command[1] == "create" and "--no-focus" not in command:
            self.focused = command[0]
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": result}).encode(), b"")


def in_pane(monkeypatch, session="route-1", **overrides):
    for key, val in (dict(HERDR_ENV="1", HERDR_SESSION=session, HERDR_PANE_ID="pane-0",
                          HERDR_TAB_ID="tab-0", HERDR_WORKSPACE_ID="workspace-0") | overrides).items():
        monkeypatch.setenv(key, val)


class ExecCalled(Exception):
    """Stop at the exec boundary without starting the real application."""


def capture_exec(monkeypatch, tmp_path):
    result = SimpleNamespace()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(operator, "_terminal", lambda: None)

    def execve(binary, argv, env):
        result.argv, result.env, result.cwd = argv, env, Path.cwd()
        raise ExecCalled(binary)

    monkeypatch.setattr(os, "execve", execve)
    monkeypatch.setattr(operator, "_wait_for_worker", lambda argv, env: execve(argv[0], argv, env))
    return result


@pytest.mark.parametrize("direct,no_tools,auto_permission_preset", [
    (True, False, False), (True, False, True), (False, True, False),
])
@pytest.mark.parametrize("no_approve", [False, True])
def test_launch_creates_no_focus_workspace_and_consumes_one_exact_pane(
    job, tmp_path, monkeypatch, direct, no_tools, no_approve, auto_permission_preset,
):
    fake = HerdrFixture()
    approved, fingerprint = submit(job, no_tools, no_approve, auto_permission_preset)
    if not direct:
        in_pane(monkeypatch, HERDR_PANE_ID="caller-pane", HERDR_TAB_ID="caller-tab")
        monkeypatch.setattr(operator, "review_for_approval", lambda _: (approved, fingerprint))
    monkeypatch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
    monkeypatch.setattr(herdr.subprocess, "run", fake.run)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-never-inherit")
    if direct:
        response = operator.launch_approved(args(job, "approve", herdr_session="route-1"), job, approved, fingerprint)
        assert all("HERDR_ENV" not in env for env in fake.environments)
    else:
        response = operator.run(args(job, "approve"))
    assert response["status"] == "approved"
    assert [pane for pane, _ in fake.commands] == ["pane-0"]
    assert fake.focused == "coordinator"
    command = fake.commands[0][1]
    assert str(herdr.SCRIPT) in command
    assert f"STELAE_STATE_HOME={state_home()}" in command
    assert not any("PYTHONPATH" in arg for arg in command)

    output = capture_exec(monkeypatch, tmp_path)
    in_pane(monkeypatch, HERDR_PANE_ID="wrong-pane")
    with pytest.raises(mailbox.Refusal, match="herdr_identity_mismatch"):
        operator.run(args(job, "run"))
    in_pane(monkeypatch)
    with pytest.raises(ExecCalled):
        operator.run(args(job, "run"))
    assert output.cwd == Path(job.workspace)
    if not direct or auto_permission_preset:
        assert output.argv[output.argv.index("--permission-preset") + 1] == "auto"
    else:
        assert "--permission-preset" not in output.argv
    assert output.argv[output.argv.index("--model") + 1] == operator.MODEL
    assert "--no-model-fallback" in output.argv
    assert "--tools" not in output.argv and "--permission" not in output.argv
    assert ("--no-tools" in output.argv) == no_tools
    assert ("--no-approve" in output.argv) == no_approve
    assert "--approve" not in output.argv
    assert output.argv[-1] == approved["brief"]
    assert output.env["STELAE_OMO_PROMPT_HASH"] == hashlib.sha256(approved["brief"].encode()).hexdigest()
    assert "OPENAI_API_KEY" not in output.env and "PYTHONPATH" not in output.env
    with pytest.raises(mailbox.Refusal, match="herdr_identity_mismatch"):
        operator.run(args(job, "run"))


def test_title_retry_keeps_first_title_and_launches_with_exact_label(job, monkeypatch):
    first = mailbox.Brief(**job.model_dump(), brief="Discuss the fixture result", title="- Review 🧭")
    retry = first.model_copy(update={"title": "Renamed"})
    assert mailbox.submit(first)["title"] == "- Review 🧭"
    assert mailbox.submit(retry) == {
        "status": "queued", "request_id": job.request_id, "duplicate": True, "title": "- Review 🧭",
    }
    assert mailbox.result(job)["title"] == "- Review 🧭"
    another = mailbox.Brief(
        workspace=job.workspace, request_id="another-review", brief="Another brief", title="- Review 🧭",
    )
    mailbox.submit(another)
    with mailbox.mailbox(mailbox.workspace(job.workspace), read_only=True) as conn:
        assert mailbox.requests_for_title(conn, "- Review 🧭") == [another.request_id, job.request_id]

    fake = HerdrFixture(count=1)
    fake.tabs.append({"tab_id": "older-tab", "label": "- Review 🧭", "workspace_id": "workspace-0"})
    approved, fingerprint = mailbox.review(job)
    assert approved["title"] == "- Review 🧭"
    monkeypatch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
    monkeypatch.setattr(herdr.subprocess, "run", fake.run)
    assert operator.launch_approved(
        args(job, "approve", herdr_session="route-1"), job, approved, fingerprint,
    )["status"] == "approved"
    assert fake.tabs[-1]["label"] == "- Review 🧭"
    target = mailbox.workspace(job.workspace)
    with mailbox.mailbox(target, read_only=True) as conn:
        assert herdr.read_launch(conn, job).title == "- Review 🧭"


@pytest.mark.parametrize("title", ["", " \t ", "x" * 121, "line\nbreak", "bell \x07"])
def test_brief_rejects_invalid_title(job, title):
    with pytest.raises(ValidationError):
        mailbox.Brief(**job.model_dump(), brief="Brief", title=title)


@pytest.mark.parametrize("count,exit_code,error,runs,status", [
    (2, 0, "herdr_workspace_not_unique", 0, "queued"),
    (1, 1, "herdr_command_not_acknowledged_do_not_redispatch", 1, "running"),
])
def test_launch_does_not_dispatch_again_after_refusal(job, monkeypatch, count, exit_code, error, runs, status):
    fake = HerdrFixture(count, exit_code)
    approved, fingerprint = submit(job)
    monkeypatch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
    monkeypatch.setattr(herdr.subprocess, "run", fake.run)
    for expected in (error, error if status == "queued" else "not_queued"):
        with pytest.raises(mailbox.Refusal, match=expected):
            operator.launch_approved(args(job, "approve", herdr_session="route-1"), job, approved, fingerprint)
    assert len(fake.commands) == runs
    assert mailbox.result(job)["status"] == status


def test_dispatch_reuses_standing_subscription_and_preserves_existing_exact_scope(job, tmp_path, monkeypatch):
    other = tmp_path / "second repo"
    other.mkdir()
    mailbox.profile(other, create=True)
    allowlist = config_home() / events.CALLBACK_HOST_FILE
    allowlist.write_text("dot.invalid\n")
    allowlist.chmod(0o600)
    policy = config_home() / "omo-dispatch.json"
    policy.write_text(json.dumps({"profile_workspace": "oauth", "herdr_session": "route-1"}))
    policy.chmod(0o600)
    monkeypatch.setenv("STELAE_OMO_EVENTS_ENABLED", "1")
    verified = []
    monkeypatch.setattr(webhook, "verify", lambda callback, *_: verified.append(callback.target))

    def subscribe(selection, callback_path):
        params = {"name": "omo.job_finished", "arguments": selection,
                  "delivery": {"mode": "webhook", "url": "https://dot.invalid/" + callback_path,
                               "secret": "whsec_" + base64.b64encode(b"x" * 32).decode()}}
        return events.rpc("events/subscribe", params)["id"]

    exact = {"workspace": str(other)}
    standing = {"scope": "all_glyph_workspaces"}
    original = subscribe(exact, "original")
    fixture = HerdrFixture(count=1)
    monkeypatch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
    monkeypatch.setattr(herdr.subprocess, "run", fixture.run)
    brief = mailbox.Brief(**job.model_dump(), brief="Discuss the fixture result")
    first = dispatch_submit(brief)
    assert first["status"] == "queued" and first["error"] == "workspace_subscription_required"
    assert first["subscription"] == {"name": "omo.job_finished", "arguments": standing}
    assert first["dispatch_retry"] == "exact_request_after_subscription"
    assert first["automatic_dispatch_retry"] is False
    assert not fixture.tabs
    assert dispatch_submit(brief) == first | {"duplicate": True}
    assert subscribe(standing, "second") != original
    assert dispatch_submit(brief)["status"] == "approved"
    assert dispatch_submit(brief)["duplicate"] is True
    assert len(fixture.commands) == 1
    assert subscribe(exact, "original") == original
    next_repo = tmp_path / "third repo"
    next_repo.mkdir()
    next_brief = mailbox.Brief(workspace=str(next_repo), request_id="next-glyph-job-1", brief="Read files.")
    assert dispatch_submit(next_brief)["status"] == "approved"
    assert len(fixture.commands) == 2
    assert verified == ["/original", "/second"]


def test_clear_stale_releases_same_queued_policy_retry(job, tmp_path, monkeypatch, capsys):
    for key in ("STELAE_OMO_JOB_HOME", "STELAE_OMO_JOB_STATE_HOME"):
        monkeypatch.delenv(key, raising=False)
    policy = config_home() / "omo-dispatch.json"
    policy.write_text(json.dumps({"profile_workspace": "oauth", "herdr_session": "route-1"}))
    policy.chmod(0o600)
    fake = HerdrFixture(count=1)
    stopped = False

    def run(argv, **kwargs):
        if stopped and argv[4] == "list":
            assert argv[1:] == ["--session", "route-1", "pane", "list", "--workspace", "workspace-0"]
            return subprocess.CompletedProcess(argv, 0, b'{"result":{"panes":[]}}', b"")
        return fake.run(argv, **kwargs)

    monkeypatch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
    monkeypatch.setattr(herdr.subprocess, "run", run)
    old = mailbox.Brief(**job.model_dump(), brief="Old job")
    retry = mailbox.Brief(workspace=job.workspace, request_id="queued-123", brief="Queued retry")
    assert dispatch_submit(old)["status"] == "approved"
    admitted = mailbox.result(mailbox.ResultQuery(**job.model_dump()))
    assert admitted["lifecycle"]["dispatch"] == "handoff_acknowledged"
    assert admitted["lifecycle"]["assistant_reply"] == "pending"
    assert [event["event"] for event in admitted["lifecycle"]["events"]] == [
        "ticket_queued", "dispatch_admitted", "dispatch_handoff_acknowledged",
    ]
    target = mailbox.workspace(job.workspace)
    in_pane(monkeypatch)
    monkeypatch.chdir(tmp_path)
    herdr.start(target, job, mailbox.workspace("oauth"))
    assert dispatch_submit(retry) == {
        "status": "queued", "request_id": retry.request_id, "duplicate": False, "error": "workspace_busy",
        "dispatch_retry": "exact_request_after_workspace_idle", "automatic_dispatch_retry": False,
    }
    assert len(fake.commands) == 1
    with pytest.raises(mailbox.Refusal, match="^not_running$"):
        herdr.clear_stale(retry)
    with pytest.raises(mailbox.Refusal, match="^unknown_request$"):
        herdr.clear_stale(job.model_copy(update={"request_id": "unrelated-123"}))
    with pytest.raises(mailbox.Refusal, match="^unknown_workspace$"):
        herdr.clear_stale(job.model_copy(update={"workspace": "unrelated"}))
    with pytest.raises(mailbox.Refusal, match="^herdr_pane_still_present$"):
        herdr.clear_stale(job)
    assert mailbox.result(job)["status"] == "running"
    monkeypatch.setattr(sys, "argv", ["omo_jobs.py", "interrupt-assistant", job.workspace, job.request_id])
    assert omo_jobs.main() == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "running", "request_id": job.request_id,
        "admitted": False, "completed": False, "duplicate": False,
        "error": "verified_native_interrupt_unavailable",
    }
    assert len(fake.commands) == 1

    stopped = True
    monkeypatch.setattr(sys, "argv", ["omo_jobs.py", "clear-stale", job.workspace, job.request_id])
    assert omo_jobs.main() == 0
    assert json.loads(capsys.readouterr().out) == {"status": "cleared", "request_id": job.request_id}
    with mailbox.mailbox(target, read_only=True) as conn:
        timestamps = conn.execute("SELECT claimed_at,finished_at FROM jobs WHERE request_id=?",
                                  (job.request_id,)).fetchone()
        assert all(timestamps)
        launch = herdr.read_launch(conn, job)
        assert (launch.state, launch.pane_id, launch.payload) == ("cleared", "pane-0", None)
    stopped = False
    assert herdr.clear_stale(job) == mailbox.result(job)
    assert not wait(mailbox.Wait(**job.model_dump(), timeout_seconds=0))["timed_out"]
    assert dispatch_submit(old)["status"] == "cleared"
    fake.tabs.clear()
    assert dispatch_submit(retry) == {
        "status": "approved", "request_id": retry.request_id, "duplicate": True, "consumer": "herdr",
        "dispatch_retry": "none", "automatic_dispatch_retry": False,
    }
    assert len(fake.commands) == 2
    with mailbox.mailbox(target, read_only=True) as conn:
        assert conn.execute("SELECT claimed_at,finished_at FROM jobs WHERE request_id=?",
                            (job.request_id,)).fetchone() == timestamps


@pytest.mark.parametrize("returncode,stdout", [
    (1, b""), (0, b"garbage"), (0, b'{"result":{"panes":[{}]}}'),
    (0, b'{"error":{"message":"wrong session"},"result":{"panes":[]}}'),
])
def test_clear_stale_refuses_unknown_runtime(job, monkeypatch, returncode, stdout):
    approved, fingerprint = submit(job)
    fake = HerdrFixture(count=1)
    monkeypatch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
    monkeypatch.setattr(herdr.subprocess, "run", fake.run)
    operator.launch_approved(args(job, "approve", herdr_session="route-1"), job, approved, fingerprint)
    monkeypatch.setattr(herdr.subprocess, "run", lambda argv, **_: subprocess.CompletedProcess(argv, returncode, stdout))
    with pytest.raises(mailbox.Refusal, match="^runtime_state_unknown$"):
        herdr.clear_stale(job)
    assert mailbox.result(job)["status"] == "running"


def test_clear_stale_refuses_running_job_without_herdr_launch(job):
    _, fingerprint = submit(job)
    mailbox.claim(job, fingerprint)
    with pytest.raises(mailbox.Refusal, match="^runtime_state_unknown$"):
        herdr.clear_stale(job)
    assert mailbox.result(job)["status"] == "running"


@pytest.mark.parametrize("outcome", ["exit", "cancel", "settled", "unavailable"])
def test_named_worker_exit_via_run_command(job, tmp_path, monkeypatch, outcome):
    fake = HerdrFixture(count=1)
    approved, fingerprint = submit(job)
    with monkeypatch.context() as patch:
        patch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
        patch.setattr(herdr.subprocess, "run", fake.run)
        operator.launch_approved(args(job, "approve", herdr_session="route-1"), job, approved, fingerprint)
    queued = job.model_copy(update={"request_id": "queued-123"})
    _, queued_fingerprint = submit(queued)
    target = mailbox.workspace(job.workspace)
    in_pane(monkeypatch)
    # A disposable executable, found the same way as the real OmO binary.
    worker = tmp_path / ".local/bin/omo"
    worker.parent.mkdir(parents=True)
    worker.write_text(f"""#!{sys.executable}
import json, os, signal, subprocess
env = os.environ
event = dict(token=env["STELAE_OMO_TOKEN"], pane_id=env["HERDR_PANE_ID"],
             session_id="fixture", input_id="fixture", initial_turn=0)
def emit(phase, **extra):
    return subprocess.check_output(
        [env["STELAE_OMO_PYTHON"], "-E", env["STELAE_OMO_SCRIPT"],
         "event", env["STELAE_OMO_TARGET"], env["STELAE_OMO_REQUEST"]],
        input=json.dumps(dict(event, phase=phase, **extra)).encode(),
    )
assert json.loads(emit("bind"))["emitted"]
print("ready", flush=True)
if {outcome!r} == "cancel":
    signal.pause()
else:
    input()
if {outcome!r} == "settled":
    assert json.loads(emit("settled", text="hook result"))["emitted"]
    assert not json.loads(emit("settled", text="duplicate"))["emitted"]
""")
    if outcome == "unavailable":
        worker.write_text(f"#!{tmp_path / 'missing-interpreter'}\n")
    worker.chmod(0o700)
    env = {k: v for k, v in os.environ.items() if k not in {"STELAE_OMO_JOB_HOME", "STELAE_OMO_JOB_STATE_HOME"}}
    command = fake.commands[0][1]
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(command[1:], env=env, stdin=slave, stdout=slave, stderr=slave,
                              start_new_session=True) as process:
            try:
                if outcome == "unavailable":
                    assert process.wait(timeout=10) == 1
                else:
                    assert select.select([master], [], [], 10)[0]
                    assert os.read(master, 4096) == b"ready\r\n"
                    assert mailbox.result(job)["status"] == "running"
                    with pytest.raises(mailbox.Refusal, match="workspace_busy"):
                        mailbox.claim(queued, queued_fingerprint)
                    if outcome == "cancel":
                        process.send_signal(signal.SIGTERM)
                    else:
                        os.write(master, b"\n")
                    assert process.wait(timeout=10) == (143 if outcome == "cancel" else 0)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
    finally:
        os.close(master)
        os.close(slave)

    snapshot = wait(mailbox.Wait(**job.model_dump(), timeout_seconds=0))
    expected = {"settled": "complete", "unavailable": "running"}.get(outcome, "cleared")
    assert snapshot["status"] == expected
    assert snapshot["timed_out"] == (outcome == "unavailable")
    assert snapshot.get("output") == ("hook result" if outcome == "settled" else None)
    assert mailbox.result(queued)["status"] == "queued"
    with mailbox.mailbox(target, read_only=True) as conn:
        launch = herdr.read_launch(conn, job)
        assert launch.state == ("started" if outcome == "unavailable" else expected)
        assert launch.pane_id == "pane-0"
        if outcome != "unavailable":
            assert launch.payload is None and launch.session_id == "fixture"
    if outcome != "unavailable":
        mailbox.claim(queued, queued_fingerprint)
        if expected == "cleared":
            assert herdr.clear_stale(job)["status"] == "cleared"


def test_terminal_mailbox_without_glyph_launch_cannot_notify(job, monkeypatch):
    submit(job)
    allowlist = config_home() / events.CALLBACK_HOST_FILE
    allowlist.write_text("dot.invalid\n")
    allowlist.chmod(0o600)
    now = time.time() - 10
    monkeypatch.setattr(events, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(webhook, "verify", lambda *_: None)
    events.rpc("events/subscribe", {
        "name": "omo.job_finished", "arguments": {"scope": "all_glyph_workspaces"},
        "delivery": {"mode": "webhook", "url": "https://dot.invalid/standing",
                     "secret": "whsec_" + base64.b64encode(b"x" * 32).decode()},
    })
    now = time.time() + 10
    mailbox.claim(job)
    mailbox.settle(job, b"unmanaged completion")
    target = mailbox.workspace(job.workspace)
    assert events.subscription_ready(target)
    monkeypatch.setattr(webhook, "deliver", lambda *_, **__: pytest.fail("unmanaged webhook"))
    assert not events.publish(job, "complete", target=target)
    monkeypatch.setattr(slack, "notify", lambda *_: pytest.fail("unmanaged Slack notification"))
    monkeypatch.setattr(events, "publish", lambda *_, **__: pytest.fail("unmanaged event publication"))
    with pytest.raises(mailbox.Refusal, match="glyph_launch_mismatch"):
        notification.notify(job, target)
    with pytest.raises(mailbox.Refusal, match="glyph_launch_mismatch"):
        notification.deliver(args(job, "deliver", workspace=str(target)))


@pytest.mark.parametrize("acknowledged", [False, True])
@pytest.mark.parametrize("exact", [False, True])
def test_managed_completion_delivers_once_and_only_unacked_jobs_use_slack(job, tmp_path, monkeypatch, acknowledged, exact):
    approval, fingerprint = submit(job)
    target = mailbox.workspace(job.workspace)
    allowlist = config_home() / events.CALLBACK_HOST_FILE
    allowlist.write_text("dot.invalid\n")
    allowlist.chmod(0o600)
    now = time.time() - 10

    def advance(seconds):
        nonlocal now
        now += seconds

    clock = SimpleNamespace(time=lambda: now, sleep=advance)
    monkeypatch.setattr(events, "time", clock)
    monkeypatch.setattr(notification, "time", clock)
    monkeypatch.setattr(webhook, "verify", lambda *_: None)
    def subscribe(arguments, path):
        events.rpc("events/subscribe", {
            "name": "omo.job_finished", "arguments": arguments,
            "delivery": {"mode": "webhook", "url": f"https://dot.invalid/{path}",
                         "secret": "whsec_" + base64.b64encode(b"x" * 32).decode()},
        })

    subscribe({"scope": "all_glyph_workspaces"}, "standing")
    if exact:
        subscribe({"workspace": job.workspace}, "exact")
    token_file = tmp_path / "token"
    token_file.write_text("xoxb-fixture-test-token\n")
    token_file.chmod(0o600)
    channel = "C0123456789"
    recipient = slack.Destination(token_file, channel)
    launch = launch_proof.HeadlessLaunch.claim(
        launch_proof.HeadlessApproval(target, job, fingerprint, approval["cwd"], recipient),
    )
    launch.finish(b"verified worker output")
    now = time.time() + 10
    posted, relayed = [], []

    def post(callback, message, _keys, *, before_send):
        assert before_send()
        posted.append(message.event_id)
        assert callback.target == ("/exact" if exact else "/standing")
        assert json.loads(message.body)["data"]["workspace"] == job.workspace
        if acknowledged:
            assert events.acknowledge(job, message.event_id) == {"acknowledged": True}
        return 204

    def relay(_token, body):
        relayed.append(json.loads(body)["channel"])
        return 200, json.dumps({"ok": True, "channel": channel}).encode()

    monkeypatch.setattr(webhook, "deliver", post)
    monkeypatch.setattr(slack, "_transport", relay)
    command = args(job, "deliver", workspace=str(target))
    first, second = notification.deliver(command), notification.deliver(command)
    assert len(posted) == 1
    if acknowledged:
        assert first == second == {"event_attempts": 1, "relay": "event_acknowledged"}
        assert not relayed
    else:
        assert first == {"event_attempts": 1, "relay": "sent"}
        assert second == {"event_attempts": 1, "relay": "already_attempted_no_retry"}
        assert relayed == [channel]


def test_event_rejects_unbound_turn_and_settles_without_a_second_notification(job, tmp_path, monkeypatch):
    fake = HerdrFixture(count=1)
    payload, fingerprint = submit(job)
    monkeypatch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
    monkeypatch.setattr(herdr.subprocess, "run", fake.run)
    token_file = tmp_path / "token"
    token_file.write_text("xoxb-fixture-test-token\n")
    token_file.chmod(0o600)
    channel = "C0123456789"
    sent = []

    def send(token, body):
        assert token == "xoxb-fixture-test-token"
        sent.append(json.loads(body))
        return 200, json.dumps({"ok": True, "channel": channel}).encode()

    monkeypatch.setattr(slack, "_transport", send)
    options = args(job, "approve", herdr_session="route-1", slack_token_file=token_file, slack_channel=channel)
    operator.launch_approved(options, job, payload, fingerprint)
    output = capture_exec(monkeypatch, tmp_path)
    in_pane(monkeypatch)
    with pytest.raises(ExecCalled):
        operator.run(args(job, "run"))
    monkeypatch.setenv(slack.CHANNEL_ENV, "C9999999999")
    monkeypatch.setenv(slack.TOKEN_FILE_ENV, str(tmp_path / "unapproved-token"))

    def emit(phase, **changes):
        event = dict(phase=phase, pane_id="pane-0", session_id="agent-session", input_id="original",
                     initial_turn=0, token=output.env["STELAE_OMO_TOKEN"]) | changes
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(event).encode())))
        return operator.run(args(job, "event", workspace=output.env["STELAE_OMO_TARGET"]))

    assert emit("bind") == {"emitted": True}
    for wrong in ({"initial_turn": 1}, {"session_id": "other"}, {"input_id": "other"}, {"pane_id": "other"}):
        with pytest.raises(mailbox.Refusal, match="native_identity_mismatch"):
            emit("settled", text="wrong result", **wrong)
    assert emit("progress", text="preliminary") == {"emitted": True}
    assert emit("settled", text="result token=xoxb-not-for-slack",
                progress_tail={"blocks": ["WAKE_ONLY"], "gap": False, "truncated": False}) == {
        "emitted": True, "relay": "sent",
    }
    assert emit("settled", text="ignore duplicate") == {"emitted": False}
    result = wait(mailbox.Wait(**job.model_dump(), timeout_seconds=0))
    assert result["output"] == "result [redacted]"
    assert [m["text"] for m in result["messages"]] == ["preliminary"]
    assert sent == [{"channel": channel, "text": f"OMO_JOB_FINISHED {job.request_id} complete",
                     "parse": "none", "unfurl_links": False, "unfurl_media": False}]


@pytest.mark.parametrize("exit_code,status", [(0, "complete"), (9, "failed")])
@pytest.mark.parametrize("no_approve", [False, True])
@pytest.mark.parametrize("inherit_profile_mcp", [False, True])
def test_headless_terminal_review_settles_by_exit(
    job, tmp_path, monkeypatch, exit_code, status, no_approve, inherit_profile_mcp,
):
    submit(job, no_approve=no_approve, inherit_profile_mcp=inherit_profile_mcp)
    profile = mailbox.workspace("oauth")
    if inherit_profile_mcp:
        (profile / "agent" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"reviewed": {"command": "/bin/true"}}})
        )
    fake = tmp_path / "runner"
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
if (os.getcwd() != {job.workspace!r} or "OPENAI_API_KEY" in os.environ
        or os.environ.get("OMO_CODING_AGENT_DIR") != {str(profile / "agent")!r}):
    sys.exit(7)
assert sys.stdin.read() == "Discuss the fixture result"
assert ("--no-approve" in sys.argv) == {no_approve!r} and "--approve" not in sys.argv
print(json.dumps({{"type":"message_end","message":{{"role":"assistant","stopReason":"toolUse",
      "content":[{{"type":"text","text":"runner progress token=fake"}},
                 {{"type":"thinking","text":"private thinking"}},
                 {{"type":"toolCall","text":"raw tool"}}]}}}}))
print(json.dumps({{"type":"message_end","message":{{"role":"assistant","stopReason":"stop",
      "content":[{{"type":"text","text":"runner fixture"}}]}}}}))
sys.exit({exit_code})
""")
    fake.chmod(0o700)
    monkeypatch.setattr(herdr, "linux_binary", lambda name: str(fake) if name == "omo" else pytest.fail(name))
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-never-inherit")
    with pytest.raises(mailbox.Refusal, match="local_terminal_required"):
        operator.run(args(job, "headless"))
    assert mailbox.result(job)["status"] == "queued"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: job.request_id)
    assert operator.run(args(job, "headless"))["status"] == status
    result = mailbox.result(job)
    assert result["status"] == status
    assert result.get("output") == ("runner fixture" if exit_code == 0 else None)
    extended = mailbox.result(mailbox.ResultQuery(**job.model_dump(), include_progress=True))
    if exit_code == 0:
        assert extended["progress_tail"] == {"blocks": ["runner progress [redacted]"], "gap": False, "truncated": False}
    else:
        assert "progress_tail" not in extended


@pytest.mark.skipif(shutil.which("bun") is None, reason="Bun is required to run the native hook fixture")
@pytest.mark.parametrize("tool_turn", ["stop", "toolUse"])
def test_hook_commits_original_input_through_tool_continuations_from_foreign_cwd(job, tmp_path, monkeypatch, tool_turn):
    approved, fingerprint = submit(job)
    fake = HerdrFixture(count=1)
    with monkeypatch.context() as patch:
        patch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
        patch.setattr(herdr.subprocess, "run", fake.run)
        operator.launch_approved(args(job, "approve", herdr_session="route-1"), job, approved, fingerprint)
        output = capture_exec(patch, tmp_path)
        in_pane(patch)
        with pytest.raises(ExecCalled):
            operator.run(args(job, "run"))
    hook = tmp_path / "simulate.ts"
    hook.write_text(f"""import extension from {json.dumps(str(operator.HOOK))};
const handlers = new Map();
extension({{ on: (name, run) => handlers.set(name, [...(handlers.get(name) ?? []), run]) }});
const ctx = {{ isIdle: () => false, sessionManager: {{ getSessionId: () => "real-session", getBranch: async () => [] }} }};
const fire = async (name, event) => {{ for (const run of handlers.get(name) ?? []) await run(event, ctx); }};
const assistant = (text, stopReason="stop") => ({{role:"assistant",stopReason,content:[{{type:"text",text}}]}});
await fire("session_start", {{reason:"startup"}});
await fire("input", {{text:{json.dumps(output.argv[-1])},inputId:"first"}});
await fire("before_agent_start", {{prompt:{json.dumps(output.argv[-1])},trigger:"prompt"}});
await fire("turn_start", {{turnIndex:0}});
const toolTurn = {json.dumps(tool_turn)};
await fire("turn_end", {{turnIndex:0,message:assistant(toolTurn === "stop" ? "approved result" : "preliminary",toolTurn)}});
if (toolTurn === "toolUse") {{
  await fire("turn_start", {{turnIndex:1}});
  await fire("turn_end", {{turnIndex:1,message:assistant("approved result")}});
}}
await fire("turn_start", {{turnIndex:2}});
await fire("turn_end", {{turnIndex:2,message:assistant("unrelated later turn")}});
await fire("agent_settled", {{}});
await fire("session_shutdown", {{}});
""")
    checked = subprocess.run([shutil.which("bun"), str(hook)], cwd=tmp_path, env=output.env,
                             capture_output=True, text=True, timeout=15, check=False)
    assert checked.returncode == 0, checked.stderr
    assert mailbox.result(job)["output"] == "approved result"
    tail = mailbox.result(mailbox.ResultQuery(**job.model_dump(), include_progress=True))["progress_tail"]
    assert tail == {"blocks": ["preliminary"] if tool_turn == "toolUse" else [], "gap": False, "truncated": False}


@pytest.mark.parametrize("scenario", ["normal", "normal-busy", "queue", "queue-busy", "steer", "progress"])
def test_installed_runtime_delivers_followup_after_original_reply(job, monkeypatch, scenario):
    from stelae_lib.omo_jobs import followup, followup_ledger as ledger

    mode = "normal" if scenario == "progress" else scenario.removesuffix("-busy")
    busy = scenario in {"queue-busy", "steer"}

    binary = os.environ.get("STELAE_TEST_OMO_BIN")
    if not binary:
        pytest.skip("set STELAE_TEST_OMO_BIN to verify an installed OmO against the offline provider fixture")
    mcp = nullcontext()
    if scenario == "progress":
        proxy_binary = os.environ.get("STELAE_TEST_PROXY_BIN")
        if not proxy_binary:
            pytest.skip("set STELAE_TEST_PROXY_BIN for the disposable /mcp proof")
        from omo_proxy_fixture import proxy

        mcp = proxy(proxy_binary, config_home())
    approved, fingerprint = submit(job)
    fake = HerdrFixture(count=1)
    with monkeypatch.context() as patch:
        patch.setattr(herdr, "linux_binary", lambda name: f"/fixture/{name}")
        patch.setattr(herdr.subprocess, "run", fake.run)
        operator.launch_approved(args(job, "approve", herdr_session="route-1"), job, approved, fingerprint)
        output = capture_exec(patch, Path(job.workspace))
        in_pane(patch)
        with pytest.raises(ExecCalled):
            operator.run(args(job, "run"))
    prompt = output.argv[-1]
    provider = Path(__file__).with_name("omo_followup_fixture_provider.ts").resolve()
    target = mailbox.workspace(job.workspace)
    # The installed runtime requires a persistent transcript to admit native
    # delivery IDs. Keep legacy boundary scenarios in no-session mode.
    session = ["--session-dir", str(target / "fixture-transcript")] if mode != "normal" else ["--no-session"]
    argv = [binary, "--offline", *session, "--no-extensions", "--no-approve", "--mode", "rpc",
            "--provider", "stelae-fixture", "--model", "offline-model", "--api-key", "fixture",
            "-e", str(provider), "-e", str(operator.HOOK)]
    release = target / "fixture-release"
    epoch = target / "fixture-release.epoch"
    env = output.env | ({"STELAE_TEST_PROVIDER_GATE": str(release)} if busy else {})
    if scenario == "normal-busy":
        env["STELAE_TEST_PROVIDER_TOOL_GATE"] = str(release)
    if scenario == "progress":
        env["STELAE_TEST_PROVIDER_PROGRESS"] = "1"
    rpc_log = target / "fixture-rpc.log"

    def settled_events():
        with rpc_log.open("rb") as stream:
            return sum(line.strip() == b'{"type":"agent_settled"}' for line in stream)

    def wait_for(read_value, expected):
        deadline = time.monotonic() + 45
        value = None
        while time.monotonic() < deadline and process.poll() is None:
            try:
                value = read_value()
            except sqlite3.OperationalError as error:
                if str(error) != "database is locked":
                    error.add_note(f"SQLite extended code: {error.sqlite_errorname} ({error.sqlite_errorcode})")
                    raise
            if value == expected:
                return
            time.sleep(0.05)
        stdout = rpc_log.read_bytes()[-4000:]
        pytest.fail(f"did not observe {expected!r}; last value: {value!r}; RPC tail: {stdout!r}")

    with (mcp as rpc, rpc_log.open("wb") as log,
          subprocess.Popen(argv, cwd=job.workspace, env=env, stdin=subprocess.PIPE,
                           stdout=log, stderr=log) as process):
        try:
            assert process.stdin is not None
            process.stdin.write(json.dumps({"id": "fixture", "type": "prompt", "message": prompt}).encode() + b"\n")
            process.stdin.flush()
            def registered():
                with mailbox.mailbox(target, read_only=True) as conn:
                    exists = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='omo_followup_workers'",
                    ).fetchone()
                    return conn.execute("SELECT 1 FROM omo_followup_workers").fetchone() if exists else None

            wait_for(registered, (1,))
            if not busy and not rpc:
                wait_for(lambda: mailbox.result(job).get("output"), "original disposable reply")
                captured = mailbox.result(job)
                assert captured["metadata"] == {"provider": "stelae-fixture"}
            if rpc:
                wait_for(settled_events, 1)
                wait_for(lambda: mailbox.result(job).get("output"), "original disposable reply")
                first = read_mcp_progress(rpc, job, "FIRST_PROGRESS_ONLY", "original disposable reply")
            if scenario == "normal-busy":
                process.stdin.write(b'{"id":"busy","type":"prompt","message":"run the fixture tool"}\n')
                process.stdin.flush()
                wait_for(lambda: release.with_suffix(".busy").exists(), True)
            monkeypatch.setattr(followup, "verify_pane", lambda _: None)
            monkeypatch.setattr(followup, "load_dispatch_policy",
                                lambda: SimpleNamespace(herdr_session="route-1", profile_workspace="oauth"))
            def discovery_unavailable(_):
                raise mailbox.Refusal("followup_session_unavailable")

            monkeypatch.setattr(followup, "verify_native", discovery_unavailable)
            follow = ledger.Followup(**job.model_dump(), message="fixture follow-up", mode=mode,
                                     expected_turn=int(epoch.read_text()) if mode == "steer" else None)
            if scenario == "queue":
                stale = followup.send(follow.model_copy(update={"mode": "steer", "expected_turn": 12345}))
                assert stale["status"] == "pending_control"

                def read_conflict():
                    with mailbox.mailbox(target, read_only=True) as conn:
                        return ledger.receipt(conn, job, stale["send_id"])["status"]

                wait_for(read_conflict, "turn_conflict")
            submission = followup.send(follow)
            send_id = submission["send_id"]
            assert submission["status"] == ("pending_boundary" if mode == "normal" else "pending_control")

            def read_followup():
                with mailbox.mailbox(target, read_only=True) as conn:
                    return ledger.receipt(conn, job, send_id).get("output")

            if busy:
                def read_admission():
                    with mailbox.mailbox(target, read_only=True) as conn:
                        return ledger.receipt(conn, job, send_id)["status"]

                wait_for(read_admission, "admitted" if mode == "steer" else "queued")
                release.touch()
            elif scenario == "normal-busy":
                release.touch()
            if rpc:
                wait_for(settled_events, 2)
                wait_for(read_followup, "follow-up disposable reply")
                second = read_mcp_progress(rpc, job, "SECOND_PROGRESS_ONLY", "follow-up disposable reply", send_id)
                assert read_mcp_progress(rpc, job, "FIRST_PROGRESS_ONLY", "original disposable reply") == first
                verify_progress_envelopes(rpc, job, target, send_id, first, second, monkeypatch)
            else:
                wait_for(read_followup, "follow-up disposable reply")
                wait_for(lambda: mailbox.result(job).get("output"), "original disposable reply")
        finally:
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)


def read_mcp_progress(rpc, job, marker, reply, send_id=None):
    name = "omo_get_followup_result" if send_id else "omo_get_result"
    ticket = job.model_dump() | ({"send_id": send_id} if send_id else {})
    tools = {tool["name"]: tool for tool in rpc("tools/list")["tools"]}
    assert tools[name]["inputSchema"]["properties"]["include_progress"]["default"] is False
    assert "omo_send_followup" in tools
    result = rpc("tools/call", {"name": name, "arguments": ticket})["structuredContent"]
    assert result.get("output") == reply and "progress_tail" not in result, result
    extended = rpc("tools/call", {
        "name": name, "arguments": ticket | {"include_progress": True},
    })["structuredContent"]
    assert extended == result | {"progress_tail": {"blocks": [marker], "gap": False, "truncated": False}}
    return extended


def verify_progress_envelopes(rpc, job, target, send_id, first, second, monkeypatch):
    from stelae_lib.omo_jobs import event_ledger, followup_notice

    advertised, = rpc("events/list")["events"]
    assert "progress_tail" in advertised["payloadSchema"]["properties"]
    stamp = time.time()
    scope, host = events._scope(target), "isolated.invalid"
    secret = "whsec_" + base64.b64encode(b"x" * 32).decode()
    with event_ledger.store(create=True) as conn:
        conn.execute("INSERT INTO subscriptions VALUES(?,?,?,?,NULL,NULL,?,?,?)",
                     (scope, "fixture", f"https://{host}/events", secret, stamp - 30, stamp + 60, stamp + 60))
    monkeypatch.setattr(webhook, "allowed_host", lambda: host)
    monkeypatch.setattr(notification, "enabled", lambda: True)
    envelopes = []

    def post(_callback, message, _keys, *, before_send):
        assert before_send()
        envelope = json.loads(message.body)
        envelopes.append(envelope)
        ack = rpc("tools/call", {"name": "omo_ack_completion", "arguments": job.model_dump() | {
            "event_id": envelope["eventId"],
        }})
        assert ack["structuredContent"] == {"acknowledged": True}
        return 204

    monkeypatch.setattr(webhook, "deliver", post)
    assert notification.deliver(args(job, "deliver", workspace=str(target)))["relay"] == "event_acknowledged"
    with mailbox.mailbox(target, read_only=True) as conn:
        notice, = conn.execute("SELECT notice_id FROM omo_followup_notices").fetchone()
    assert followup_notice.deliver(job.model_copy(update={"workspace": str(target)}), notice)["relay"] == "event_acknowledged"
    original, followup = envelopes
    assert original["eventId"] != followup["eventId"]
    assert "followup_id" not in original["data"]
    assert followup["data"]["send_ids"] == [send_id]
    for envelope, result in zip(envelopes, (first, second), strict=True):
        assert envelope["data"]["reply"] == result["output"]
        assert envelope["data"]["progress_tail"] == result["progress_tail"]


@pytest.mark.parametrize("in_memory", [False, True])
def test_installed_tui_native_discovery_contract(job, in_memory, monkeypatch):
    from stelae_lib.omo_jobs import followup_route as route

    binary = os.environ.get("STELAE_TEST_OMO_BIN")
    if not binary:
        pytest.skip("set STELAE_TEST_OMO_BIN to verify the installed OmO TUI thread API")
    profile = mailbox.workspace("oauth")
    provider = Path(__file__).with_name("omo_followup_fixture_provider.ts").resolve()
    identity = profile / "fixture-session-id"
    env = dict(operator._agent_env(profile), TERM="xterm-256color", STELAE_TEST_PROVIDER_ID=str(identity))
    argv = [binary, "--offline", *(["--no-session"] if in_memory else []), "--no-extensions", "--no-approve",
            "--provider", "stelae-fixture", "--model", "offline-model", "--api-key", "fixture",
            "-e", str(provider), "--", "disposable TUI probe"]
    master, slave = pty.openpty()
    termios.tcsetwinsize(slave, (32, 120))
    stop = threading.Event()
    replied = threading.Event()
    terminal = bytearray()

    def drain_terminal():
        while not stop.is_set():
            if not select.select([master], [], [], 0.1)[0]:
                continue
            chunk = os.read(master, 65536)
            terminal.extend(chunk)
            del terminal[:-3000]
            if b"original disposable reply" in terminal:
                replied.set()
            if b"\x1b[6n" in chunk:
                os.write(master, b"\x1b[1;1R")

    try:
        with subprocess.Popen(argv, cwd=job.workspace, env=env, stdin=slave, stdout=slave,
                              stderr=slave, start_new_session=True,
                              preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0)) as process:
            reader = threading.Thread(target=drain_terminal, daemon=True)
            reader.start()
            try:
                assert replied.wait(timeout=15), f"disposable TUI did not finish: {terminal!r}"
                assert process.poll() is None
                session_id = identity.read_text()
                launch = herdr.Launch(
                    state="complete", token="fixture", context="context", session_name="fixture",
                    workspace_id="workspace", tab_id="tab", pane_id="pane", profile=str(profile),
                    slack_file=None, slack_channel=None, payload=None, session_id=session_id,
                    input_id="original-input", initial_turn=0, no_tools=False,
                )
                monkeypatch.setattr(route, "verify_pane", lambda _: None)
                monkeypatch.setattr(herdr, "linux_binary", lambda _: binary)
                try:
                    address, _turn = route.verify_native(route.Target(profile, job.workspace, profile, launch))
                except mailbox.Refusal as error:
                    assert error.code == "followup_session_unavailable"
                else:
                    assert address == f"here/{session_id}"
            finally:
                stop.set()
                reader.join(timeout=1)
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
    finally:
        os.close(master)
        os.close(slave)
