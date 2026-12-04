import base64
import json
import time

from stelae_lib.omo_jobs import event_ledger, events, slack, webhook
from stelae_lib.omo_jobs.directories import profile
from stelae_lib.omo_jobs.mailbox import Ticket


def test_followup_claims_and_acks_do_not_replace_original(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("STELAE_STATE_HOME", str(state))
    monkeypatch.setenv("STELAE_CONFIG_HOME", str(tmp_path))
    target = profile(tmp_path, create=True)
    scope = events._scope(target)
    host = "followup-fixture.invalid"
    secret = "whsec_" + base64.b64encode(b"isolated-test-key-for-events-123").decode()
    stamp = time.time()
    with event_ledger.store(create=True) as conn:
        conn.execute("INSERT INTO subscriptions VALUES(?,?,?,?,NULL,NULL,?,?,?)",
                     (scope, "fixture", f"https://{host}/events", secret, stamp - 20, stamp + 60, stamp + 60))
    monkeypatch.setattr(webhook, "allowed_host", lambda: host)
    envelopes = []

    def post(_callback, message, _keys, *, before_send):
        assert before_send()
        envelopes.append(json.loads(message.body))
        return 204

    monkeypatch.setattr(webhook, "deliver", post)
    ticket = Ticket(workspace=str(tmp_path), request_id="request-original")
    original = events.CompletionData(request_id=ticket.request_id, state="complete")
    occurrence = stamp - 1
    first = events._post_claim(original, scope, "same-second", occurrence)[0]
    assert events.acknowledge(ticket, first.event_id) == {"acknowledged": True}
    for offset in (1, 2):
        data = events.CompletionData(request_id=ticket.request_id, state="complete",
                                     followup_id=f"followup-{offset}", turn_id=offset, send_ids=[str(offset)])
        receipt = events._post_claim(data, scope, "same-second", occurrence)
        assert events._post_claim(data, scope, "same-second", occurrence) == receipt
        assert not events.is_acknowledged(ticket, receipt[0].event_id, target=target)
        assert events.acknowledge(ticket, receipt[0].event_id) == {"acknowledged": True}
    assert len(envelopes) == 3
    assert len({envelope["eventId"] for envelope in envelopes}) == 3
    assert envelopes[0]["data"] == original
    assert events.is_acknowledged(ticket, first.event_id, target=target)


def test_slack_one_shot_key_does_not_share_original_or_other_turn(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    ticket = Ticket(workspace=str(tmp_path), request_id="request-original")
    recipient = slack.Destination(tmp_path / "unused-fixture-secret", "C123456789")
    monkeypatch.setattr(slack, "_credential", lambda _: "fixture")
    messages = []

    def post(_token, payload):
        body = json.loads(payload)
        messages.append(body["text"])
        return 200, json.dumps({"ok": True, "channel": body["channel"]}).encode()

    monkeypatch.setattr(slack, "_transport", post)
    assert slack.notify(slack.Delivery(ticket, tmp_path, "complete"), recipient) == "sent"
    for followup_id in ("followup-first", "followup-second"):
        notice = slack.Delivery(ticket, tmp_path, "complete", followup_id)
        assert slack.notify(notice, recipient) == "sent"
        assert slack.notify(notice, recipient) == "already_attempted_no_retry"
    assert messages == [
        "OMO_JOB_FINISHED request-original complete",
        "OMO_FOLLOWUP_FINISHED request-original followup-first complete",
        "OMO_FOLLOWUP_FINISHED request-original followup-second complete",
    ]
