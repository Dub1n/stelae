import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from stelae_lib.omo_jobs.followup_ledger import Followup, applied, receipt, reserve, settle
from stelae_lib.omo_jobs.herdr import Launch
from stelae_lib.omo_jobs.mailbox import Refusal


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        yield conn


@pytest.fixture
def launch():
    return Launch(
        state="complete", token="launch-token", context="context", session_name="fixture",
        workspace_id="workspace", tab_id="tab", pane_id="pane", profile="fixture-profile",
        slack_file=None, slack_channel=None, payload=None, session_id="native-session",
        input_id="original-input", initial_turn=7, no_tools=False,
    )


def followup(**options):
    return Followup(workspace="/fixture/workspace", request_id="request01", message="same text", **options)


def test_identical_sends_are_distinct_and_only_explicit_retries_dedupe(db, launch):
    request = followup()
    assert request.mode == "normal"
    first, _, _ = reserve(db, request, launch)
    second, _, _ = reserve(db, request, launch)
    assert first != second
    retry = followup(retry_key="client.retry")
    receipt = reserve(db, retry, launch)
    replacement = launch.model_copy(update={"token": "replacement", "session_id": "other"})
    assert reserve(db, retry, replacement) == (receipt[0], "reserved", True)
    with pytest.raises(Refusal, match="followup_retry_conflict"):
        reserve(db, retry.model_copy(update={"message": "changed"}), launch)


def test_only_steer_accepts_an_expected_turn():
    with pytest.raises(ValidationError):
        followup(mode="steer")
    with pytest.raises(ValidationError):
        followup(mode="queue", expected_turn=2)
    assert followup(mode="steer", expected_turn=0).expected_turn == 0


def test_turns_are_separate_and_do_not_reopen_the_original(db, launch):
    db.executescript("""
        CREATE TABLE jobs (request_id TEXT, output TEXT);
        INSERT INTO jobs VALUES ('request01', 'original result');
        CREATE TABLE acknowledgements (request_id TEXT, event_id TEXT);
        INSERT INTO acknowledgements VALUES ('request01', 'original event');
    """)
    request = followup(retry_key="first")
    first, _, _ = reserve(db, request, launch)
    second, _, _ = reserve(db, followup(), launch)
    assert not applied(db, request, launch, first, 7)
    assert not applied(db, request, launch.model_copy(update={"token": "wrong"}), first, 8)
    assert applied(db, request, launch, first, 8)
    assert settle(db, request, launch, 8, "first reply")
    assert receipt(db, request, first) == {
        "send_id": first, "status": "complete", "turn_id": 8, "output": "first reply", "truncated": False,
    }
    assert reserve(db, request, launch) == (first, "complete", True)
    assert not settle(db, request, launch, 8, "stale replay")
    assert not applied(db, request, launch, second, 8)
    assert applied(db, request, launch, second, 9)
    assert settle(db, request, launch, 9, "second reply")
    assert db.execute("SELECT turn_id, output FROM omo_followup_turns ORDER BY turn_id").fetchall() == [
        (8, "first reply"), (9, "second reply"),
    ]
    assert db.execute("SELECT output FROM jobs").fetchone() == ("original result",)
    assert db.execute("SELECT event_id FROM acknowledgements").fetchone() == ("original event",)


def test_receipt_does_not_cross_requests_or_create_state(db, launch):
    request = followup()
    with pytest.raises(Refusal, match="followup_not_found"):
        receipt(db, request, "missing")
    assert db.execute("SELECT name FROM sqlite_master").fetchall() == []
    send_id, _, _ = reserve(db, request, launch)
    assert receipt(db, request, send_id) == {"send_id": send_id, "status": "reserved"}
    with pytest.raises(Refusal, match="followup_not_found"):
        receipt(db, request.model_copy(update={"request_id": "request02"}), send_id)


@pytest.mark.parametrize("changes", [{"state": "cleared"}, {"session_id": None}, {"initial_turn": None}])
def test_cannot_reserve_for_unbound_or_cleared_launch(db, launch, changes):
    with pytest.raises(Refusal, match="followup_session_unavailable"):
        reserve(db, followup(), launch.model_copy(update=changes))
