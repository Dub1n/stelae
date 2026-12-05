import hashlib
import io
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from stelae_lib.omo_jobs import completion, followup_ledger as ledger, followup_worker, herdr, mailbox, metadata
from stelae_lib.omo_jobs.launch_proof import HeadlessApproval, HeadlessLaunch
from stelae_lib.omo_jobs.runner_events import RunnerEvents

TOKEN = "a" * 48
INITIAL = {"pane_id": "fixture-pane", "session_id": "fixture-session"}
OBSERVED = {"provider": "provider-fixture", "model": "response-fixture"}
OTHER = {"provider": "different-provider", "model": "different-model"}


def wire(value: dict[str, object]) -> io.BytesIO:
    return io.BytesIO(json.dumps(value).encode())


@dataclass(frozen=True, slots=True)
class Queued:
    brief: mailbox.Brief
    target: Path

    @property
    def event_ticket(self) -> mailbox.Ticket:
        return mailbox.Ticket(workspace=str(self.target), request_id=self.brief.request_id)

    def original_event(self, phase: str, **values: object) -> completion.EventResult:
        payload = {"phase": phase, "token": TOKEN, **INITIAL, "input_id": "fixture-input", "initial_turn": 2}
        return completion.commit_event(self.event_ticket, wire(payload | values))

    def followup_event(self, action: str, **values: object) -> dict[str, object]:
        return followup_worker.handle(self.event_ticket, wire({"action": action, "token": TOKEN, **INITIAL, **values}))

    def original_metadata(self) -> metadata.WithMetadata:
        with mailbox.mailbox(self.target, read_only=True) as conn:
            return metadata.load_original(conn, self.brief.request_id)

    def new_send(self, delivery: str | None = None) -> str:
        with mailbox.mailbox(self.target) as conn:
            launch = herdr.read_launch(conn, self.event_ticket)
            request = ledger.Followup(workspace=self.brief.workspace, request_id=self.brief.request_id,
                                      message="identical input", mode="queue" if delivery else "normal")
            send_id, _, _ = ledger.reserve(conn, request, launch)
            if delivery is not None:
                ledger.record_admission(conn, send_id, {"status": "queued", "native_delivery_id": delivery})
            return send_id

    def followup_receipt(self, send_id: str) -> ledger.FollowupReceipt:
        with mailbox.mailbox(self.target, read_only=True) as conn:
            return ledger.receipt(conn, self.event_ticket, send_id)


@pytest.fixture
def queued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Queued:
    monkeypatch.setenv("STELAE_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("STELAE_STATE_HOME", str(tmp_path))
    job = mailbox.Brief(workspace="metadata-fixture", request_id="metadata-01", brief="fixture only")
    target = mailbox.workspace(job.workspace, enroll=True)
    with mailbox.mailbox(target, initialize=True):
        pass
    mailbox.submit(job)
    return Queued(job, target)


@pytest.fixture
def bound(queued: Queued) -> Queued:
    payload, fingerprint = mailbox.review(queued.brief)
    herdr._claim_launch(queued.target, herdr.Dispatch(
        queued.brief, payload, fingerprint, herdr.Route("fixture", "fixture"), queued.target, None, None,
        False, local_origin=True,
    ), TOKEN)
    with mailbox.mailbox(queued.target) as conn:
        conn.execute("UPDATE omo_launches SET state='started', pane_id=?", (INITIAL["pane_id"],))
    assert queued.original_event("bind") == {"emitted": True}
    return queued


def test_original_metadata_is_bound_and_cannot_be_replaced(bound: Queued) -> None:
    assert bound.original_metadata() == {}
    with pytest.raises(mailbox.Refusal, match="native_identity_mismatch"):
        bound.original_event("settled", initial_turn=3, text="foreign", metadata=OTHER)
    assert bound.original_event("settled", text="answer", metadata=OBSERVED)["emitted"]
    assert bound.original_event("settled", text="retry", metadata=OTHER) == {"emitted": False}
    assert bound.original_metadata() == {"metadata": OBSERVED}


@pytest.mark.parametrize("unsafe_value", [
    "sk-fixture-secret", "xoxb-fixture-secret", "https://example.invalid/endpoint",
    "bare\x1bcontrol", "overlong-" * 16,
])
def test_unsafe_identity_is_omitted_without_losing_original_output(bound: Queued, unsafe_value: str) -> None:
    bound.original_event("settled", text="answer token=xoxb-fixture-private",
                         metadata={**OBSERVED, "model": unsafe_value})
    result = mailbox.result(bound.brief)
    assert result["output"] == "answer [redacted]"
    assert bound.original_metadata() == {}


@pytest.mark.parametrize("generation", ["original", "combined"])
def test_original_hook_uses_the_correlated_terminal_assistant(bound: Queued, generation: str) -> None:
    bun = shutil.which("bun")
    if bun is None:
        pytest.skip("Bun is required for the offline extension fixture")
    state = bound.target.parent.parent
    fixture = Path(__file__).with_name("omo_metadata_hook_fixture.ts")
    result = subprocess.run([bun, str(fixture), generation], cwd=bound.target, env={
        "STELAE_CONFIG_HOME": str(state), "STELAE_STATE_HOME": str(state),
        "STELAE_OMO_PYTHON": sys.executable, "STELAE_OMO_SCRIPT": str(herdr.SCRIPT),
        "STELAE_OMO_TARGET": str(bound.target), "STELAE_OMO_REQUEST": bound.brief.request_id,
        "STELAE_OMO_TOKEN": TOKEN, "HERDR_PANE_ID": INITIAL["pane_id"],
        "STELAE_OMO_PROMPT_HASH": hashlib.sha256(bound.brief.brief.encode()).hexdigest(),
    }, capture_output=True, text=True, timeout=30, check=False)

    assert result.returncode == 0, result.stderr
    assert mailbox.result(bound.brief)["output"] == "original answer"
    assert bound.original_metadata() == ({} if generation == "combined" else {
        "metadata": {"provider": "fixture-provider", "model": "terminal-model"},
    })


def test_boundary_metadata_requires_the_send_bound_to_that_turn(bound: Queued) -> None:
    bound.original_event("settled", text="original", metadata=OBSERVED)
    first, sibling, future = (bound.new_send() for _ in range(3))
    for send_id, turn in ((first, 3), (sibling, 3), (future, 4)):
        assert bound.followup_event("applied", send_id=send_id, turn_id=turn) == {"applied": True}

    assert bound.followup_event("settled", send_id=first, turn_id=3, text="shared", metadata=OTHER) == {"settled": True}
    assert bound.followup_event("settled", send_id=first, turn_id=4, text="future", metadata=OBSERVED) == {"settled": True}
    assert bound.followup_receipt(first)["metadata"] == OTHER
    assert "metadata" not in bound.followup_receipt(sibling)
    assert "metadata" not in bound.followup_receipt(future)
    assert bound.original_metadata() == {"metadata": OBSERVED}


@pytest.mark.parametrize("native_text, expected", [("shared", {"metadata": OBSERVED}), ("other output", {})])
def test_native_delivery_metadata_cannot_be_borrowed_or_replaced(
    bound: Queued, native_text: str, expected: metadata.WithMetadata,
) -> None:
    bound.original_event("settled", text="original")
    first, native = bound.new_send(), bound.new_send("exact-delivery")
    bound.followup_event("applied", send_id=first, turn_id=3)
    bound.followup_event("settled", send_id=first, turn_id=3, text="shared", metadata=OTHER)
    unknown = bound.followup_event("native_settled", delivery_id="wrong-delivery", turn_id=3,
                                   text=native_text, metadata=OBSERVED)
    assert unknown == {"settled": False}
    assert bound.followup_event("native_settled", delivery_id="exact-delivery", turn_id=3,
                                text=native_text, metadata=OBSERVED) == {"settled": True}
    bound.followup_event("native_settled", delivery_id="exact-delivery", turn_id=3, text="shared", metadata=OTHER)
    assert bound.followup_receipt(native) == {
        "send_id": native, "native_delivery_id": "exact-delivery", "turn_id": 3,
        "status": "complete", "output": "shared", "truncated": False, **expected,
    }
    assert bound.followup_receipt(first)["metadata"] == OTHER


def assistant_line(**overrides: object) -> bytes:
    return wire({"type": "message_end", "message": {
        "role": "assistant", "provider": "chatgpt-subscription", "api": "openai-codex-responses",
        "model": "configured-request-label", "stopReason": "stop",
        "content": [{"type": "text", "text": "answer"}],
        "usage": {"totalTokens": 127, "cost": {"total": 0.02}}, **overrides,
    }}).getvalue() + b"\n"


@pytest.mark.parametrize("trailing", [b"", b"{broken\n", b'{"type":'])
def test_headless_uses_only_the_authoritative_terminal_message(queued: Queued, trailing: bytes) -> None:
    payload, fingerprint = mailbox.review(queued.brief)
    launch = HeadlessLaunch.claim(HeadlessApproval(queued.target, queued.brief, fingerprint, payload["cwd"], None))
    runner = RunnerEvents(lambda _: None)
    runner.feed(assistant_line(stopReason="toolUse", responseModel="not-the-final-response") + assistant_line() + trailing)
    launch.finish(runner.output, execution_metadata=runner.terminal_metadata)

    assert mailbox.result(queued.brief)["output"] == "answer"
    assert queued.original_metadata() == ({} if trailing else {
        "metadata": {"provider": "chatgpt-subscription", "usage": {"total_tokens": 127}},
    })
