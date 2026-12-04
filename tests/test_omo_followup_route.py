import json
import subprocess
from pathlib import Path

import pytest

from stelae_lib.omo_jobs import followup_route as route
from stelae_lib.omo_jobs.followup_ledger import Followup
from stelae_lib.omo_jobs.herdr import Launch
from stelae_lib.omo_jobs.mailbox import Refusal


@pytest.fixture
def target(tmp_path):
    launch = Launch(
        state="complete", token="admitted-token", context="context", session_name="fixture",
        workspace_id="herdr-workspace", tab_id="tab1", pane_id="pane1", profile=str(tmp_path / "profile"),
        slack_file=None, slack_channel=None, payload=None, session_id="native-session-id",
        input_id="original-input", initial_turn=1, no_tools=False,
    )
    return route.Target(tmp_path / "mailbox", str(tmp_path / "workspace"), Path(launch.profile), launch)


def local_row(target, **changes):
    return {
        "thread": target.launch.session_id, "cwd": target.cwd, "surface": "tui",
        "status": "live", "state": "running", "turn_id": "12", **changes,
    }


def test_exact_native_address_uses_verified_pane_workspace_and_profile(monkeypatch, target):
    def pane_query(context, *args):
        assert context.session_name == "fixture"
        assert args == ("pane", "list", "--workspace", "herdr-workspace")
        return {"panes": [{"pane_id": "pane1", "tab_id": "tab1"}]}

    def command(args, **kwargs):
        assert args == ["/fixture/omo", "thread", "list", "--state", "running,idle", "--json"]
        assert kwargs["cwd"] == target.cwd
        assert kwargs["env"]["OMO_CODING_AGENT_DIR"] == str(target.profile / "agent")
        assert kwargs["env"]["HOME"] == str(target.profile / "home")
        response = {"kind": "ok", "threads": [local_row(target)]}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(response).encode())

    monkeypatch.setattr(route.herdr, "_query", pane_query)
    monkeypatch.setattr(route.herdr, "linux_binary", lambda name: "/fixture/omo")
    monkeypatch.setattr(route.subprocess, "run", command)
    assert route.verify_native(target) == ("here/native-session-id", 12)


@pytest.mark.parametrize("changes", [
    {"thread": "native-session-id-other"}, {"cwd": "/elsewhere"}, {"device": "remote"},
    {"state": "inactive"}, {"surface": "desktop"}, {"status": "resumable"},
])
def test_cannot_route_to_similar_or_unavailable_thread(target, changes):
    with pytest.raises(Refusal, match="followup_session_unavailable"):
        route._listed_thread(target, {"kind": "ok", "threads": [local_row(target, **changes)]})


def test_device_tag_requires_local_device_and_duplicate_live_rows_are_refused(target):
    row = local_row(target, device="device-id")
    listing = {"kind": "ok", "threads": [row], "devices": [{"device": "device-id", "this_device": True}]}
    assert route._listed_thread(target, listing) == ("here/native-session-id", 12)
    listing["threads"].append(row)
    with pytest.raises(Refusal, match="followup_session_unavailable"):
        route._listed_thread(target, listing)


def test_missing_or_reused_pane_does_not_query_native_thread(monkeypatch, target):
    monkeypatch.setattr(route.herdr, "_query", lambda *_: {"panes": [{"pane_id": "pane1", "tab_id": "different"}]})
    monkeypatch.setattr(route, "native_call", lambda *_: pytest.fail("native call on unverified pane"))
    with pytest.raises(Refusal, match="followup_session_unavailable"):
        route.verify_native(target)


@pytest.mark.parametrize(("options", "flags", "outcome", "status"), [
    ({"mode": "queue"}, ("--mode", "follow_up"), "queued", "queued"),
    ({"mode": "steer", "expected_turn": 12}, ("--mode", "steer", "--expected-turn", "12"), "steered", "admitted"),
])
def test_explicit_modes_pass_only_their_native_flags(monkeypatch, target, options, flags, outcome, status):
    address = "here/native-session-id"
    monkeypatch.setattr(route, "verify_native", lambda _: (address, 12))

    def native(_target, *args):
        assert args == ("send", "--json", *flags, "--idempotency-key", "stelae-abc", "--", address, "--literal")
        return {"kind": "ok", "thread": "native-session-id", "delivery_id": "native-1", "delivery": {"kind": outcome}}

    monkeypatch.setattr(route, "native_call", native)
    request = Followup(workspace=target.cwd, request_id="request01", message="--literal", **options)
    assert route.send_native(target, request, "abc") == {"status": status, "native_delivery_id": "native-1"}


def test_normal_never_calls_native_send_and_offline_race_never_reports_delivery(monkeypatch, target):
    request = Followup(workspace=target.cwd, request_id="request01", message="hello")
    monkeypatch.setattr(route, "native_call", lambda *_: pytest.fail("normal used native send"))
    with pytest.raises(Refusal, match="followup_normal_requires_boundary_transport"):
        route.send_native(target, request, "abc")
    monkeypatch.setattr(route, "verify_native", lambda _: ("here/native-session-id", None))
    monkeypatch.setattr(route, "native_call", lambda *_: {
        "kind": "ok", "thread": target.launch.session_id, "delivery_id": "native-1",
        "delivery": {"kind": "queued_offline"},
    })
    with pytest.raises(Refusal, match="followup_session_unavailable"):
        route.send_native(target, request.model_copy(update={"mode": "queue"}), "abc")
