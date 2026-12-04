from types import SimpleNamespace

import pytest

from stelae_lib.omo_jobs import followup
from stelae_lib.omo_jobs.followup_ledger import Followup
from stelae_lib.omo_jobs.followup_route import Target
from stelae_lib.omo_jobs.herdr import Launch
from stelae_lib.omo_jobs.mailbox import Refusal, mailbox


@pytest.fixture
def approved(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    launch = Launch(
        state="complete", token="admitted-token", context="context", session_name="fixture",
        workspace_id="herdr-workspace", tab_id="tab1", pane_id="pane1", profile=str(tmp_path),
        slack_file=None, slack_channel=None, payload=None, session_id="native-session-id",
        input_id="original-input", initial_turn=1, no_tools=False,
    )
    target = Target(tmp_path, str(tmp_path), tmp_path, launch)
    monkeypatch.setattr(followup, "target_for", lambda _: target)
    monkeypatch.setattr(followup, "workspace", lambda _: tmp_path)
    monkeypatch.setattr(followup.herdr, "read_launch", lambda *_: launch)
    monkeypatch.setattr(followup, "verify_pane", lambda _: None)
    monkeypatch.setattr(followup, "verify_native", lambda _: ("here/native-session-id", 12))
    monkeypatch.setattr(followup.presence, "require_live", lambda *_: None)
    monkeypatch.setattr(followup, "load_dispatch_policy",
                        lambda: SimpleNamespace(herdr_session="fixture", profile_workspace="fixture-profile"))
    with mailbox(tmp_path, initialize=True):
        pass
    return Followup(workspace=str(tmp_path), request_id="request01", message="identical")


def test_normal_is_staged_with_a_distinct_send_id_and_explicit_retry_is_replayed(monkeypatch, approved):
    monkeypatch.setattr(followup, "send_native", lambda *_: pytest.fail("normal used native send"))
    first = followup.send(approved)
    second = followup.send(approved)
    assert first["status"] == second["status"] == "pending_boundary"
    assert first["send_id"] != second["send_id"]
    retryable = approved.model_copy(update={"retry_key": "same-send"})
    original = followup.send(retryable)
    monkeypatch.setattr(followup, "target_for", lambda _: pytest.fail("a retry must not route to a worker again"))
    assert followup.send(retryable) == original | {"duplicate": True}


def test_explicit_native_admission_is_readable_and_not_reported_as_applied(monkeypatch, approved):
    monkeypatch.setattr(followup, "send_native", lambda *_, **_kw: {
        "status": "queued", "native_delivery_id": "delivery-1",
    })
    admission = followup.send(approved.model_copy(update={"mode": "queue"}))
    receipt = followup.result(followup.FollowupResult(
        workspace=approved.workspace, request_id=approved.request_id, send_id=admission["send_id"],
    ))
    assert receipt == {"send_id": admission["send_id"], "status": "queued", "native_delivery_id": "delivery-1"}


def test_native_discovery_miss_stages_an_explicit_control_send(monkeypatch, approved):
    def unavailable(_):
        raise Refusal("followup_session_unavailable")

    monkeypatch.setattr(followup, "verify_native", unavailable)
    monkeypatch.setattr(followup, "send_native", lambda *_, **_kw: pytest.fail("unverified native send"))
    request = approved.model_copy(update={"mode": "steer", "expected_turn": 12})
    submission = followup.send(request)
    assert submission["status"] == "pending_control"


def test_does_not_fall_back_after_a_native_send_was_attempted(monkeypatch, approved):
    def attempted(*_, **_kw):
        raise Refusal("followup_session_unavailable")

    monkeypatch.setattr(followup, "send_native", attempted)
    monkeypatch.setattr(followup.ledger, "stage_control", lambda *_: pytest.fail("native send was attempted"))
    submission = followup.send(approved.model_copy(update={"mode": "queue"}))
    assert submission["status"] == "not_confirmed"
    assert submission["error"] == "followup_session_unavailable"


def test_owner_policy_is_required_before_touching_a_worker(monkeypatch, approved):
    monkeypatch.setattr(followup, "load_dispatch_policy", lambda: None)
    monkeypatch.setattr(followup, "target_for", lambda _: pytest.fail("inspected a worker without policy"))
    with pytest.raises(Refusal, match="followup_owner_dispatch_required"):
        followup.send(approved)


def test_normal_does_not_stage_when_the_verified_worker_is_gone(monkeypatch, approved):
    def dead(*_):
        raise Refusal("followup_session_unavailable")

    monkeypatch.setattr(followup.presence, "require_live", dead)
    with pytest.raises(Refusal, match="followup_session_unavailable"):
        followup.send(approved)
    with mailbox(followup.workspace(approved.workspace), read_only=True) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='omo_followup_sends'").fetchone() is None
