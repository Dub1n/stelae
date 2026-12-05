"""Deliver completion outside the worker, then fall back to Slack if unacknowledged."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path
from typing import TYPE_CHECKING

from stelae_lib.config_overlays import BUNDLES_DIRNAME, config_home, state_home

from . import slack
from .herdr import SCRIPT
from .launch_proof import verified_completion
from .mailbox import Ticket

if TYPE_CHECKING:
    from .events import DeliveryBatch


def enabled() -> bool:
    home = config_home().resolve()
    marker = home / BUNDLES_DIRNAME / "omo" / "events.enabled"
    return (os.environ.get("STELAE_OMO_EVENTS_ENABLED") == "1"
            or (marker.is_file() and marker.resolve().is_relative_to(home)))


def notify(ticket: Ticket, target: Path) -> str:
    proof = verified_completion(ticket, target)
    if proof.local_origin:
        return "local_completion_available"
    if not enabled():
        return slack.notify(slack.Delivery(ticket, target, proof.state), proof.recipient)
    return schedule(ticket, target, "deliver", events_enabled=True)


def schedule(ticket: Ticket, target: Path, command: str, *extras: str, events_enabled: bool) -> str:
    # The worker hook waits only for unit admission, never for network or the ACK window.
    environment = {
        "STELAE_CONFIG_HOME": str(config_home()),
        "STELAE_STATE_HOME": str(state_home()),
        "STELAE_OMO_EVENTS_ENABLED": "1" if events_enabled else "0",
    }
    systemd_env = os.environ.copy()
    if "XDG_RUNTIME_DIR" not in systemd_env:
        systemd_env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    identity = hashlib.sha256("\0".join((str(target), ticket.request_id, *extras)).encode()).hexdigest()[:24]
    try:
        start = subprocess.run(
            ["/usr/bin/systemd-run", "--user", "--collect", "--quiet",
             f"--unit=stelae-omo-completion-{identity}",
             *(f"--setenv={key}={value}" for key, value in environment.items()),
             os.path.abspath(sys.executable), "-E", str(SCRIPT), command,
             str(target), ticket.request_id, *extras],
            env=systemd_env, capture_output=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "completion_delivery_not_confirmed"
    return "completion_delivery_scheduled" if start.returncode == 0 else "completion_delivery_not_confirmed"


def deliver(args: Namespace) -> dict[str, str | int]:
    from . import events
    from .completion import _target

    ticket = Ticket(workspace=args.workspace, request_id=args.request_id)
    target = _target(ticket.workspace)
    proof = verified_completion(ticket, target)
    if proof.local_origin:
        return {"event_attempts": 0, "relay": "local_completion_available"}
    state = proof.state
    attempts = events.publish(ticket, state, target=target)
    return finish_delivery(ticket, target, state, proof.recipient, attempts)


def finish_delivery(ticket: Ticket, target: Path, state: slack.Terminal,
                    recipient: slack.Destination | None, attempts: DeliveryBatch,
                    followup_id: str | None = None) -> dict[str, str | int]:
    from . import events

    if not attempts:
        return {"event_attempts": 0, "relay": attempts.outcome}
    if any(events.is_acknowledged(ticket, attempt.event_id, target=target) for attempt in attempts):
        return {"event_attempts": len(attempts), "relay": "event_acknowledged"}
    deadline = max(attempt.attempted_at for attempt in attempts) + events.ACK_WINDOW_SECONDS
    time.sleep(max(0, deadline - time.time()))
    if any(events.is_acknowledged(ticket, attempt.event_id, target=target) for attempt in attempts):
        return {"event_attempts": len(attempts), "relay": "event_acknowledged"}
    delivery = slack.Delivery(ticket, target, state, followup_id)
    return {"event_attempts": len(attempts), "relay": slack.notify(delivery, recipient)}
