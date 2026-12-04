"""Offline launch, Herdr identity, native hook, and Slack fixtures."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from argparse import Namespace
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


def submit(ticket, no_tools=False, no_approve=False, inherit_profile_mcp=False):
    mailbox.submit(mailbox.Brief(**ticket.model_dump(), brief="Discuss the fixture result",
                                 no_tools=no_tools, no_approve=no_approve,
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
            row = {"tab_id": "tab-0", "label": command[command.index("--label") + 1]}
            self.tabs.append(row)
            result = {"tab": row, "root_pane": {"pane_id": "pane-0"}}
        elif command[:2] == ["tab", "list"]:
            result = {"tabs": self.tabs}
        elif command[:2] == ["pane", "list"]:
            result = {"panes": [{"tab_id": "tab-0", "pane_id": "pane-0"}]}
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
    return result


@pytest.mark.parametrize("direct,no_tools", [(True, False), (False, True)])
@pytest.mark.parametrize("no_approve", [False, True])
def test_launch_creates_no_focus_workspace_and_consumes_one_exact_pane(
    job, tmp_path, monkeypatch, direct, no_tools, no_approve,
):
    fake = HerdrFixture()
    approved, fingerprint = submit(job, no_tools, no_approve)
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
    assert output.argv[output.argv.index("--permission-preset") + 1] == "auto"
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
    target = mailbox.workspace(job.workspace)
    in_pane(monkeypatch)
    monkeypatch.chdir(tmp_path)
    herdr.start(target, job, mailbox.workspace("oauth"))
    assert dispatch_submit(retry) == {
        "status": "queued", "request_id": retry.request_id, "duplicate": False, "error": "workspace_busy",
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
    assert emit("settled", text="result token=xoxb-not-for-slack") == {"emitted": True, "relay": "sent"}
    assert emit("settled", text="ignore duplicate") == {"emitted": False}
    result = wait(mailbox.Wait(**job.model_dump(), timeout_seconds=0))
    assert result["output"] == "result [redacted]"
    assert [m["text"] for m in result["messages"]] == ["preliminary"]
    assert sent == [{"channel": channel, "text": f"OMO_JOB_FINISHED {job.request_id} complete",
                     "parse": "none", "unfurl_links": False, "unfurl_media": False}]


@pytest.mark.parametrize("exit_code,status", [(0, "complete"), (9, "failed")])
@pytest.mark.parametrize("no_approve", [False, True])
def test_headless_terminal_review_settles_by_exit(job, tmp_path, monkeypatch, exit_code, status, no_approve):
    submit(job, no_approve=no_approve)
    fake = tmp_path / "runner"
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
if os.getcwd() != {job.workspace!r} or "OPENAI_API_KEY" in os.environ:
    sys.exit(7)
assert sys.stdin.read() == "Discuss the fixture result"
assert ("--no-approve" in sys.argv) == {no_approve!r} and "--approve" not in sys.argv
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
extension({{ on: (name, run) => handlers.set(name, run) }});
const ctx = {{ sessionManager: {{ getSessionId: () => "real-session" }} }};
const fire = (name, event) => handlers.get(name)(event, ctx);
const assistant = (text, stopReason="stop") => ({{role:"assistant",stopReason,content:[{{type:"text",text}}]}});
fire("session_start", {{reason:"startup"}});
fire("input", {{text:{json.dumps(output.argv[-1])},inputId:"first"}});
fire("before_agent_start", {{prompt:{json.dumps(output.argv[-1])},trigger:"prompt"}});
fire("turn_start", {{turnIndex:0}});
const toolTurn = {json.dumps(tool_turn)};
fire("turn_end", {{turnIndex:0,message:assistant(toolTurn === "stop" ? "approved result" : "preliminary",toolTurn)}});
if (toolTurn === "toolUse") {{
  fire("turn_start", {{turnIndex:1}});
  fire("turn_end", {{turnIndex:1,message:assistant("approved result")}});
}}
fire("turn_start", {{turnIndex:2}});
fire("turn_end", {{turnIndex:2,message:assistant("unrelated later turn")}});
fire("agent_settled", {{}});
""")
    checked = subprocess.run([shutil.which("bun"), str(hook)], cwd=tmp_path, env=output.env,
                             capture_output=True, text=True, timeout=15, check=False)
    assert checked.returncode == 0, checked.stderr
    assert mailbox.result(job)["output"] == "approved result"
