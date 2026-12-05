"""Portable job-domain checks using private disposable profiles and fixture processes."""

from __future__ import annotations

import hashlib
import json
import os
import pty
import select
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from stelae_lib import config_overlays
from stelae_lib.omo_jobs import directories, mailbox as jobs, runtime, wait as events
from stelae_lib.omo_jobs.runner_events import LINE_BYTES, RunnerEvents

LINUX_PATH = "/usr/local/bin:/usr/bin:/bin"
REQUEST = "bundle-job-01"
BRIEF = "  Exact fixture brief.\nPreserve this whitespace.  "
REVIEW = """
import sys
from stelae_lib.omo_jobs.mailbox import Refusal, Ticket
from stelae_lib.omo_jobs.runtime import review_for_approval
try:
    review_for_approval(Ticket(workspace=sys.argv[1], request_id=sys.argv[2]))
except Refusal as exc:
    print(exc.code)
    sys.exit(2)
print("reviewed")
"""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STELAE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("STELAE_STATE_HOME", str(tmp_path / "config" / "state"))
    checkout = tmp_path / "work tree"
    checkout.mkdir(mode=0o700)
    yield checkout
    config_overlays.state_home.cache_clear()
    config_overlays.config_home.cache_clear()


def _brief(root: Path, request_id: str = REQUEST) -> jobs.Brief:
    return jobs.Brief(workspace=str(root), request_id=request_id, brief=BRIEF)


@pytest.fixture
def ticket(root: Path) -> jobs.Brief:
    item = _brief(root)
    jobs.submit(item)
    return item


def test_local_audit_reporting_is_independent_of_a_finished_assistant_reply(
    ticket: jobs.Brief, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for variable in ("STELAE_OMO_JOB_HOME", "STELAE_OMO_JOB_STATE_HOME"):
        monkeypatch.delenv(variable, raising=False)
    script = Path(__file__).resolve().parents[1] / "scripts/omo_jobs.py"
    exact = {"workspace": ticket.workspace, "request_id": ticket.request_id}

    def cli(*args: str, **payload: str | int) -> dict:
        result = subprocess.run(
            [sys.executable, "-E", str(script), *args],
            input=json.dumps(payload), text=True, capture_output=True, timeout=10,
        )
        return json.loads(result.stdout)

    jobs.claim(ticket)
    jobs.settle(ticket, b"The audit passed.")  # A reply's assertion is not an audit receipt.
    initial = cli("tool", "result", **exact)
    assert initial["status"] == "complete"
    assert initial["lifecycle"]["assistant_reply"] == "recorded"
    assert initial["lifecycle"]["audit_tracking"] == "untracked"

    declaration = {"action": "declare", "audit_id": "offline-audit-01", "kind": "verification"}
    assert cli("audit-report", **(exact | {"request_id": "unknown-01"}), **declaration) == {
        "error": "unknown_request",
    }
    assert cli("audit-report", **exact, **declaration)["status"] == "recorded"
    assert cli(
        "audit-report", **exact, audit_id="offline-audit-01", action="progress", sequence=1, phase="reviewing",
    )["status"] == "recorded"
    current = cli("tool", "wait", **exact, timeout_seconds=0)
    assert current["status"] == "complete"
    assert current["lifecycle"]["audits"][0]["progress"] == [{"phase": "reviewing", "sequence": 1}]
    assert "receipt" not in current["lifecycle"]["audits"][0]

    final = {"action": "finalize", "audit_id": "offline-audit-01", "outcome": "blocked"}
    receipt = cli("audit-report", **exact, **final)["receipt"]
    assert cli("audit-report", **exact, **(final | {"outcome": "passed"})) == {"error": "audit_receipt_immutable"}
    persisted = cli("tool", "result", **exact)
    assert persisted["status"] == initial["status"] and persisted["output"] == initial["output"]
    assert persisted["lifecycle"]["events"] == initial["lifecycle"]["events"]
    assert persisted["lifecycle"]["audits"][0]["receipt"] == receipt


@pytest.mark.parametrize("edits", [
    {"brief": " \n\t "}, {"brief": "x\0y"}, {"brief": "é" * 2049}, {"brief": "\ud800"},
    {"request_id": "bad-id"}, {"brief": 3}, {"argv": ["ignored"]}, {"model": "ignored"},
    {"no_tools": "true"}, {"no_tools": 1}, {"no_approve": "true"}, {"no_approve": 1},
])
def test_send_rejects_invalid_or_extra_fields(edits: dict[str, str | int | list[str]]) -> None:
    args = {"workspace": "/disposable", "request_id": REQUEST, "brief": BRIEF}
    with pytest.raises(ValidationError):
        jobs.MODELS["send"].model_validate(args | edits)


@pytest.mark.parametrize("timeout", [-1, 90.01, True, "1", float("inf"), float("nan")])
def test_wait_rejects_coerced_or_unbounded_timeouts(timeout: int | float | str) -> None:
    with pytest.raises(ValidationError):
        jobs.Wait.model_validate({"workspace": "/disposable", "request_id": REQUEST, "timeout_seconds": timeout})


@pytest.mark.parametrize("option", ["no_tools", "no_approve"])
def test_launch_option_changes_the_reviewed_fingerprint_only_when_true(root: Path, option: str) -> None:
    default = _brief(root)
    jobs.submit(default)
    assert jobs.submit(jobs.Brief.model_validate(default.model_dump(exclude_defaults=True) | {option: False}))["duplicate"]
    assert option not in jobs.review(default)[0]
    enabled = jobs.Brief.model_validate(default.model_dump() | {"request_id": "bundle-job-02", option: True})
    jobs.submit(enabled)
    assert jobs.review(enabled)[0].get(option) is True
    with pytest.raises(jobs.Refusal, match="request_conflict"):
        jobs.submit(_brief(root, enabled.request_id))


def test_canonical_and_private_aliases_share_one_ticket(root: Path) -> None:
    link = root.parent / "linked"
    link.symlink_to(root, target_is_directory=True)
    alias_file = config_overlays.config_home() / "omo-workspaces.json"
    alias_file.write_text(json.dumps({"review-tree": "~/linked"}), encoding="utf-8")
    alias_file.chmod(0o600)
    original = jobs.Brief(workspace="review-tree", request_id=REQUEST, brief=BRIEF)
    assert jobs.submit(original) == {"status": "queued", "request_id": REQUEST, "duplicate": False}
    assert jobs.submit(_brief(root))["duplicate"] is True
    with pytest.raises(jobs.Refusal, match="request_conflict"):
        jobs.submit(jobs.Brief(workspace=str(link), request_id=REQUEST, brief=BRIEF.strip()))
    assert jobs.review(original)[0] == {
        "kind": "brief", "brief": BRIEF, "cwd": str(root),
        "device": root.stat().st_dev, "inode": root.stat().st_ino,
    }
    alias_file.chmod(0o644)
    with pytest.raises(jobs.Refusal, match="unsafe_alias_config"):
        jobs.result(original)


def test_enrollment_rejects_traversal_and_preserves_legacy_review(root: Path) -> None:
    with pytest.raises(jobs.Refusal, match="invalid_directory"):
        jobs.workspace("../escape", enroll=True)
    target = jobs.workspace("scratch", enroll=True)
    ticket = jobs.Brief(workspace="scratch", request_id=REQUEST, brief=BRIEF)
    digest = hashlib.sha256(BRIEF.encode()).hexdigest()
    with jobs.mailbox(target, initialize=True) as conn:
        conn.execute("INSERT INTO jobs(request_id,fingerprint,brief,state) VALUES (?,?,?,'queued')",
                     (REQUEST, digest, BRIEF))
    assert jobs.submit(ticket)["duplicate"]
    assert jobs.review(ticket) == ({"kind": "brief", "brief": BRIEF, **directories.scope("scratch")}, digest)


def test_private_mailbox_refuses_exposed_files_and_symlinks(root: Path, ticket: jobs.Brief) -> None:
    profile = jobs.workspace(ticket.workspace)
    database = profile / "mailbox.sqlite"
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in (
        profile, profile / "workspace", profile / "home", profile / "agent",
    ))
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    database.chmod(0o644)
    with pytest.raises(jobs.Refusal, match="unsafe_local_state"):
        jobs.result(ticket)
    database.chmod(0o600)
    moved = database.rename(root / "private.sqlite")
    database.symlink_to(moved)
    with pytest.raises(jobs.Refusal, match="unsafe_local_state"):
        jobs.result(ticket)


def _pty_read(fd: int, marker: bytes) -> bytes:
    deadline = time.monotonic() + 5
    seen = b""
    while marker not in seen:
        remaining = deadline - time.monotonic()
        assert remaining > 0 and select.select([fd], [], [], remaining)[0]
        seen += os.read(fd, 8192)
        assert len(seen) < 32_768
    return seen


@pytest.mark.parametrize("mutation, outcome", [
    ("none", b"reviewed"), ("whitespace", b"not_approved"),
    ("directory", b"approval_mismatch"), ("fingerprint", b"approval_mismatch"),
])
def test_terminal_review_revalidates_exact_approval(root: Path, ticket: jobs.Brief, mutation: str, outcome: bytes) -> None:
    _, fingerprint = jobs.review(ticket)
    env = {key: os.environ[key] for key in ("HOME", "STELAE_CONFIG_HOME", "STELAE_STATE_HOME")}
    master, slave = pty.openpty()
    try:
        args = [sys.executable, "-B", "-c", REVIEW, str(root), REQUEST]
        with subprocess.Popen(args, env=env | {"PATH": LINUX_PATH}, stdin=slave, stdout=slave, stderr=slave) as proc:
            try:
                prompt = _pty_read(master, b"to approve this exact brief:")
                preview = json.loads(prompt.splitlines()[0])["approval_for_review"]
                assert preview["brief"] == BRIEF and preview["cwd"] == str(root)
                if mutation == "directory":
                    root.rename(root.with_name("previous workspace"))
                    root.mkdir(mode=0o700)
                if mutation == "fingerprint":
                    changed = json.dumps(dict(preview, brief="Different fixture."), sort_keys=True)
                    digest = hashlib.sha256(changed.encode()).hexdigest()
                    with jobs.mailbox(jobs.workspace(str(root))) as conn:
                        conn.execute("UPDATE authorizations SET payload=?", (changed,))
                        conn.execute("UPDATE jobs SET fingerprint=?,brief=?", (digest, "Different fixture."))
                confirmation = (" " if mutation == "whitespace" else "") + REQUEST + "\n"
                os.write(master, confirmation.encode())
                _pty_read(master, outcome)
                assert proc.wait(timeout=5) == (0 if mutation == "none" else 2)
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        os.close(master)
        os.close(slave)
    if mutation == "directory":
        with pytest.raises(jobs.Refusal, match="approval_mismatch"):
            jobs.claim(ticket, fingerprint)
    assert jobs.result(ticket)["status"] == "queued"


def test_terminal_review_refuses_piped_confirmation(root: Path, ticket: jobs.Brief) -> None:
    env = {key: os.environ[key] for key in ("HOME", "STELAE_CONFIG_HOME", "STELAE_STATE_HOME")}
    result = subprocess.run([sys.executable, "-B", "-c", REVIEW, str(root), REQUEST], input=f"{REQUEST}\n",
                            capture_output=True, text=True, env=env | {"PATH": LINUX_PATH}, timeout=5)
    assert (result.returncode, result.stdout.strip()) == (2, "local_terminal_required")
    assert jobs.result(ticket)["status"] == "queued"


def test_claim_requires_current_fingerprint_and_serializes_workspace(root: Path) -> None:
    first, second = _brief(root), _brief(root, "bundle-job-02")
    jobs.submit(first)
    jobs.submit(second)
    _, fingerprint = jobs.review(first)
    with pytest.raises(jobs.Refusal, match="not_queued"):
        jobs.claim(first, "stale")
    jobs.claim(first, fingerprint)
    with pytest.raises(jobs.Refusal, match="workspace_busy"):
        jobs.claim(second, jobs.review(second)[1])
    jobs.settle(first, ("x" + "é" * 5000).encode())
    assert jobs.result(first) == {
        "status": "complete", "request_id": REQUEST, "output": "x" + "é" * 4095, "truncated": True,
    }
    assert jobs.submit(first) == {"status": "complete", "request_id": REQUEST, "duplicate": True}
    jobs.claim(second)
    jobs.settle(second, None)
    assert jobs.result(second)["status"] == "failed"


def test_wait_evicts_and_pages_progress_with_job_scoped_cursor(root: Path, ticket: jobs.Brief) -> None:
    poll = jobs.Wait(workspace=str(root), request_id=REQUEST, timeout_seconds=0)
    assert events.wait(poll)["timed_out"]
    jobs.claim(ticket)
    for number in range(36):
        events.publish(ticket, "message", f"{number:02} token=fixture-only " + "é" * 700)
    page = events.wait(poll)
    assert [msg["sequence"] for msg in page["messages"]] == [5, 6, 7, 8]
    assert page["gap"] and page["has_more"] and all(msg["truncated"] for msg in page["messages"])
    assert page["messages"][0]["text"].startswith("04 [redacted] ")
    next_page = events.wait(jobs.Wait(workspace=str(root), request_id=REQUEST, timeout_seconds=0, cursor=page["cursor"]))
    assert [msg["sequence"] for msg in next_page["messages"]] == [9, 10, 11, 12]
    other = root.parent / "other"
    other.mkdir(mode=0o700)
    jobs.submit(_brief(other))
    with pytest.raises(jobs.Refusal, match="invalid_cursor"):
        events.wait(jobs.Wait(workspace=str(other), request_id=REQUEST, timeout_seconds=0, cursor=page["cursor"]))


def test_wait_keeps_polling_through_progress_until_attention(root: Path, ticket: jobs.Brief) -> None:
    jobs.claim(ticket)
    now = 0.0

    def time_step(seconds: float) -> None:
        nonlocal now
        now += seconds
        event = ("message", "working") if now == 0.05 else ("needs_input", "review a fixture")
        events.publish(ticket, *event)

    reply = events.wait(jobs.Wait(workspace=str(root), request_id=REQUEST, timeout_seconds=1),
                        clock=lambda: now, pause=time_step)
    assert now == 0.1 and not reply["timed_out"]
    assert reply["status"] == "needs_input"
    assert [msg["text"] for msg in reply["messages"]] == ["working", "review a fixture"]


def test_collect_projects_safe_text_with_utf8_truncation(ticket: jobs.Brief, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs.claim(ticket)
    progress: list[str] = []
    parser = RunnerEvents(progress.append)
    target = jobs.workspace(ticket.workspace)
    monkeypatch.setenv("FIXTURE_ENV_SECRET", "must-not-be-forwarded")
    payload = [
        {"type": "message_update", "message": {"role": "toolResult"},
         "assistantMessageEvent": {"type": "text_end", "content": "private tool content"}},
        {"type": "message_update", "assistantMessageEvent": {"type": "text_end", "content": "Progress token=sample"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
         "content": [{"type": "thinking", "thinking": "private"}, {"type": "text", "text": "€" * 3000}]}},
    ]
    stream = b"bad\n" + b"x" * (LINE_BYTES + 1) + b"\n" + b"".join(json.dumps(x).encode() + b"\n" for x in payload)
    command = ("import os, sys; assert 'FIXTURE_ENV_SECRET' not in os.environ; "
               "assert os.environ['HOME'] == sys.argv[1]; sys.stdout.buffer.write(sys.stdin.buffer.read())")
    with subprocess.Popen([sys.executable, "-c", command, str(target / "home")], cwd=target / "workspace",
                          env=runtime.profile_env(target), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          start_new_session=True) as proc:
        assert proc.stdin and proc.stdout
        # Feed through a real bounded child without filling both pipes simultaneously.
        proc.stdin.write(stream)
        proc.stdin.close()
        output = runtime.collect(proc, proc.stdout.fileno(), parser)
    jobs.settle(ticket, output)
    assert progress == ["Progress [redacted]"]
    assert jobs.result(ticket)["output"] == "€" * 2730
    assert jobs.result(ticket)["truncated"] is True


def test_collect_refuses_output_from_failed_child(root: Path) -> None:
    with subprocess.Popen([sys.executable, "-c", "print('untrusted output'); raise SystemExit(3)"], cwd=root,
                          env={"PATH": LINUX_PATH}, stdout=subprocess.PIPE, start_new_session=True) as proc:
        assert proc.stdout
        with pytest.raises(jobs.Refusal, match="omo_failed"):
            runtime.collect(proc, proc.stdout.fileno())
