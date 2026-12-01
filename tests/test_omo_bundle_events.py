from __future__ import annotations

import base64
import hmac
import http.server
import ipaddress
import json
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict

import pytest

from stelae_lib.omo_jobs import event_ledger, events, launch_proof, mailbox, webhook
from stelae_lib.omo_jobs.directories import profile


class SignedCompletion(TypedDict):
    eventId: str
    data: events.CompletionData


def test_signed_webhook_carries_replies_and_pairs_only_same_event_acks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("OpenSSL is required to generate the loopback fixture's TLS certificate")
    host = "challenge-fixture.invalid"
    key = b"verification-fixture-key-value-1"
    cert, tls_key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", f"/CN={host}", "-addext", f"subjectAltName=DNS:{host}",
         "-keyout", str(tls_key), "-out", str(cert)],
        check=True, capture_output=True, timeout=10,
    )
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("STELAE_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("STELAE_STATE_HOME", str(state))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    allowlist = tmp_path / "omo-events-callback-host"
    allowlist.write_text(f"{host}\n", encoding="ascii")
    allowlist.chmod(0o600)
    target = profile(tmp_path, create=True)
    now = time.time() - 10
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(events, "time", clock)
    monkeypatch.setattr(event_ledger, "time", clock)
    signed_subscriptions: list[str] = []
    deliveries: list[SignedCompletion] = []

    class ChallengeEndpoint(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.loads(body)
            signed = f"{self.headers['webhook-id']}.{self.headers['webhook-timestamp']}.".encode() + body
            signature = "v1," + base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
            if (self.path != "/verify" or self.headers["Host"] != host
                    or not hmac.compare_digest(signature, self.headers["webhook-signature"])):
                self.send_error(400)
                return
            if payload.get("type") != "verification":
                if (payload.get("eventId") != self.headers["webhook-id"]
                        or self.headers["X-MCP-Subscription-Id"] not in signed_subscriptions):
                    self.send_error(400)
                    return
                deliveries.append(payload)
                self.send_response(410 if payload["data"]["state"] == "failed" else 204)
                self.end_headers()
                return
            signed_subscriptions.append(self.headers["X-MCP-Subscription-Id"])
            response = json.dumps({"challenge": payload["challenge"]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with http.server.HTTPServer(("127.0.0.1", 0), ChallengeEndpoint) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, tls_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        port = server.server_port

        class LoopbackSocket(socket.socket):
            def connect(self, address: tuple[str, int]) -> None:
                assert address == ("127.0.0.1", 443)
                super().connect(("127.0.0.1", port))

        # Only redirect the pinned test address. Exercise the shipped TLS, POST, and echo handling.
        monkeypatch.setattr(webhook, "_resolve", lambda _host: ipaddress.IPv4Address("127.0.0.1"))
        monkeypatch.setattr(webhook, "socket", SimpleNamespace(
            AF_INET=socket.AF_INET, AF_INET6=socket.AF_INET6, SOCK_STREAM=socket.SOCK_STREAM,
            socket=LoopbackSocket,
        ))
        verifier = threading.Thread(target=server.serve_forever, daemon=True)
        verifier.start()
        try:
            subscription = events.rpc("events/subscribe", {
                "name": "omo.job_finished", "arguments": {"workspace": str(tmp_path)},
                "delivery": {"mode": "webhook", "url": f"https://{host}/verify",
                             "secret": "whsec_" + base64.b64encode(key).decode("ascii")},
            })
            assert signed_subscriptions == [subscription["id"]]
            assert subscription["refreshBefore"]
            now = time.time() + 10
            replies = ["Résumé; password=sample-secret", "é" * 3000 + " and the rest", None, "🙂" * 2100]
            tickets = []
            for index, text in enumerate(replies):
                brief = mailbox.Brief(workspace=str(tmp_path), request_id=f"event-test-{index}", brief="Test reply.")
                mailbox.submit(brief)
                approved, fingerprint = mailbox.review(brief)
                launch = launch_proof.HeadlessLaunch.claim(
                    launch_proof.HeadlessApproval(target, brief, fingerprint, approved["cwd"], None),
                )
                launch.finish(None if text is None else text.encode())
                tickets.append(brief)
                status = "failed" if text is None else "complete"
                first = events.publish(brief, status, target=target)
                assert len(first) == 1
                assert events.publish(brief, status, target=target) == first
                assert len(deliveries) == index + 1
        finally:
            server.shutdown()
            verifier.join()

    short, long, failed, clipped = (entry["data"] for entry in deliveries)
    assert short == {"request_id": tickets[0].request_id, "state": "complete", "workspace": str(tmp_path),
                     "reply": "Résumé; [redacted]", "reply_truncated": False}
    assert long.get("reply") == "é" * 3000 and long.get("reply_truncated") is True
    assert "omo_get_result" in long.get("reply_note", "")
    assert mailbox.result(tickets[1]).get("output") == replies[1]
    assert failed == {"request_id": tickets[2].request_id, "state": "failed", "workspace": str(tmp_path)}
    assert clipped.get("reply") == "🙂" * 2048 and clipped.get("reply_truncated") is True
    assert "already truncated" in clipped.get("reply_note", "")
    assert not events.acknowledge(tickets[1], deliveries[0]["eventId"])["acknowledged"]
    for index in (0, 2, 3):
        token = deliveries[index]["eventId"]
        assert events.acknowledge(tickets[index], token)["acknowledged"]
        assert events.acknowledge(tickets[index], token)["acknowledged"]
    observed = events.delivery_statistics(str(tmp_path))
    assert observed == {
        "attempted": 4, "http_2xx": 3, "http_non_2xx": 1, "http_unknown": 0,
        "acknowledged": 3, "both": 2, "http_2xx_awaiting_ack": 1, "http_2xx_without_ack": 0,
        "ack_with_non_2xx": 1, "ack_with_unknown_http": 0,
    }
    other_workspace = tmp_path / "other-workspace"
    other_workspace.mkdir()
    profile(other_workspace, create=True)
    assert not any(events.delivery_statistics(str(other_workspace)).values())
    now += 60
    assert events.delivery_statistics() == observed | {"http_2xx_awaiting_ack": 0, "http_2xx_without_ack": 1}
    assert not events.acknowledge(tickets[1], deliveries[1]["eventId"])["acknowledged"]


def test_stats_upgrade_preserves_legacy_ack_without_inventing_http_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("STELAE_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("STELAE_STATE_HOME", str(state))
    private = state / "omo-events"
    private.mkdir(mode=0o700)
    database = private / "events.sqlite"
    database.touch(mode=0o600)
    with sqlite3.connect(database) as conn:
        conn.execute("""CREATE TABLE claims (
            scope TEXT NOT NULL, request_id TEXT NOT NULL, finished_at TEXT NOT NULL,
            event_id TEXT NOT NULL UNIQUE, claimed_at REAL NOT NULL, attempted_at REAL,
            acknowledged_at REAL, PRIMARY KEY (scope, request_id, finished_at))""")
        conn.execute("INSERT INTO claims VALUES('legacy','prior-job','recorded','legacy-event',10,11,12)")
    command = Path(__file__).resolve().parents[1] / "scripts/omo_jobs.py"
    result = subprocess.run(
        [sys.executable, str(command), "events-stats"], check=True, capture_output=True, text=True, timeout=5,
    )
    assert json.loads(result.stdout) == {
        "attempted": 1, "http_2xx": 0, "http_non_2xx": 0, "http_unknown": 1,
        "acknowledged": 1, "both": 0, "http_2xx_awaiting_ack": 0, "http_2xx_without_ack": 0,
        "ack_with_non_2xx": 0, "ack_with_unknown_http": 1,
    }
