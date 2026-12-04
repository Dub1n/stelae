import io
import json
from pathlib import Path

import pytest

from stelae_lib.omo_jobs import followup_ledger as ledger
from stelae_lib.omo_jobs import followup_worker as worker
from stelae_lib.omo_jobs.herdr import Launch
from stelae_lib.omo_jobs.mailbox import Refusal, mailbox


@pytest.fixture
def boundary(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    launch = Launch(
        state="complete", token="a" * 48, context="context", session_name="fixture",
        workspace_id="workspace", tab_id="tab", pane_id="pane", profile="profile",
        slack_file=None, slack_channel=None, payload=None, session_id="native-session",
        input_id="initial-input", initial_turn=4, no_tools=False,
    )
    request = ledger.Followup(workspace=str(tmp_path), request_id="request01", message="same")
    monkeypatch.setattr(worker, "_target", lambda _: tmp_path)
    monkeypatch.setattr(worker.herdr, "read_launch", lambda *_: launch)
    monkeypatch.setattr(worker, "schedule_notice", lambda *_: None)
    with mailbox(tmp_path, initialize=True) as conn:
        first = ledger.stage_boundary(conn, request, launch)[0]
        second = ledger.stage_boundary(conn, request, launch)[0]

    def event(action, **data):
        payload = {"action": action, "token": launch.token, "pane_id": launch.pane_id,
                   "session_id": launch.session_id, **data}
        return worker.handle(request, io.BytesIO(json.dumps(payload).encode()))

    return request, first, second, event


def test_only_matching_receiver_can_claim_and_settle_each_boundary_send(boundary):
    request, first, second, event = boundary
    for mismatch in ({"token": "b" * 48}, {"pane_id": "other"}, {"session_id": "different"}):
        with pytest.raises(Refusal, match="followup_native_identity_mismatch"):
            event("claim_boundary", **mismatch)
    assert event("claim_boundary") == {"pending": {"send_id": first, "message": "same"}}
    assert event("applied", send_id=first, turn_id=5) == {"applied": True}
    assert event("settled", turn_id=5, text="reply one") == {"settled": True}
    assert event("settled", turn_id=5, text="replay") == {"settled": False}
    assert event("claim_boundary") == {"pending": {"send_id": second, "message": "same"}}
    assert event("claim_boundary") == {"pending": None}
    assert event("applied", send_id=second, turn_id=6) == {"applied": True}
    assert event("settled", turn_id=6, text="reply two") == {"settled": True}
    with mailbox(Path(request.workspace), read_only=True) as conn:
        assert ledger.receipt(conn, request, first)["output"] == "reply one"
        assert ledger.receipt(conn, request, second)["output"] == "reply two"


def test_expired_boundary_send_is_never_claimed_or_completed(boundary):
    request, first, second, event = boundary
    with mailbox(Path(request.workspace)) as conn:
        conn.execute("UPDATE omo_followup_boundary SET expires=0 WHERE send_id=?", (first,))
    assert event("claim_boundary") == {"pending": {"send_id": second, "message": "same"}}
    assert event("applied", send_id=first, turn_id=5) == {"applied": False}
    assert event("settled", turn_id=5, text="unrelated") == {"settled": False}
    with mailbox(Path(request.workspace), read_only=True) as conn:
        assert ledger.receipt(conn, request, first) == {"send_id": first, "status": "expired"}


def test_native_turn_requires_matching_delivery_and_late_admission_can_be_replayed(boundary):
    request, _, _, event = boundary
    turn = {"delivery_id": "native-delivery", "turn_id": 6, "text": "native reply"}
    assert event("native_settled", **turn) == {"settled": False}
    with mailbox(Path(request.workspace)) as conn:
        explicit = request.model_copy(update={"mode": "queue"})
        send_id, _, _ = ledger.reserve(conn, explicit, worker.herdr.read_launch(conn, request))
        ledger.record_admission(conn, send_id, {"status": "queued", "native_delivery_id": "native-delivery"})
    assert event("native_settled", **(turn | {"delivery_id": "other"})) == {"settled": False}
    assert event("native_settled", **turn) == {"settled": True}
    assert event("native_settled", **(turn | {"text": "stale retry"})) == {"settled": True}
    assert event("native_settled", **(turn | {"turn_id": 7})) == {"settled": False}
    with mailbox(Path(request.workspace), read_only=True) as conn:
        assert ledger.receipt(conn, request, send_id) == {
            "send_id": send_id, "native_delivery_id": "native-delivery", "status": "complete",
            "output": "native reply", "turn_id": 6, "truncated": False,
        }


def test_only_new_turns_schedule_a_separate_committed_notice(boundary, monkeypatch):
    request, first, second, event = boundary
    scheduled = []

    def schedule(ticket, target, notice):
        with mailbox(target, read_only=True) as conn:
            row = conn.execute("SELECT request_id, turn_id FROM omo_followup_notices WHERE notice_id=?",
                               (notice,)).fetchone()
        assert row[0] == ticket.request_id == request.request_id
        scheduled.append((notice, row[1]))

    monkeypatch.setattr(worker, "schedule_notice", schedule)
    for send_id, turn_id in ((first, 5), (second, 6)):
        assert event("claim_boundary")["pending"]["send_id"] == send_id
        assert event("applied", send_id=send_id, turn_id=turn_id) == {"applied": True}
        assert event("settled", turn_id=turn_id, text="reply") == {"settled": True}
        assert event("settled", turn_id=turn_id, text="duplicate") == {"settled": False}
    assert [turn_id for _, turn_id in scheduled] == [5, 6]
    assert len({notice for notice, _ in scheduled}) == 2
