#!/usr/bin/env python3
"""Native Stelae command tools and local approval for the optional OmO bundle."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stelae_lib.omo_jobs import mailbox as jobs
from stelae_lib.omo_jobs.dispatch_policy import load_dispatch_policy
from stelae_lib.omo_jobs.selector import exact_payload
from stelae_lib.omo_jobs.wait import wait


def _job_home() -> None:
    for source, destination in (
        ("STELAE_OMO_JOB_HOME", "STELAE_CONFIG_HOME"),
        ("STELAE_OMO_JOB_STATE_HOME", "STELAE_STATE_HOME"),
    ):
        if value := os.environ.get(source):
            os.environ[destination] = value


def submit(brief: jobs.Brief, *, local_origin: bool = False) -> dict[str, object]:
    policy = load_dispatch_policy()
    receipt = jobs.submit(brief)
    if receipt["status"] != "queued":
        return {**receipt, "dispatch_retry": "none", "automatic_dispatch_retry": False}
    if policy is None:
        return {**receipt, "dispatch_retry": "owner_approval_required",
                "automatic_dispatch_retry": False}

    from stelae_lib.omo_jobs.operator import launch_approved

    try:
        payload, fingerprint = jobs.review(brief)
        launch = launch_approved(
            policy.launch_args(brief.workspace, brief.request_id), brief, payload, fingerprint,
            local_origin=local_origin,
        )
        return {**receipt, **launch, "dispatch_retry": "none",
                "automatic_dispatch_retry": False}
    except jobs.Refusal as error:
        current = jobs.result(brief)
        if error.code == "workspace_subscription_required" and current["status"] == "queued":
            from stelae_lib.omo_jobs.events import ALL_GLYPH_WORKSPACES, EVENT_NAME

            return receipt | current | {
                "error": error.code,
                "subscription": {"name": EVENT_NAME, "arguments": {"scope": ALL_GLYPH_WORKSPACES}},
                "dispatch_retry": "exact_request_after_subscription",
                "automatic_dispatch_retry": False,
                "next_action": "Set up the standing Glyph subscription from this Dot once, then retry this exact brief and request ID.",
            }
        if current["status"] != "queued":
            response = {**receipt, **current, "dispatch_retry": "none",
                        "automatic_dispatch_retry": False}
            if current["status"] == "running" and error.code not in {"not_queued", "approval_mismatch"}:
                response["error"] = error.code
            return response
        return {**receipt, **current, "error": error.code, "automatic_dispatch_retry": False,
                "dispatch_retry": ("exact_request_after_workspace_idle" if error.code == "workspace_busy"
                                   else "exact_request_after_error_resolved")}


def tool(operation: str, *, local_origin: bool = False) -> dict[str, object]:
    raw = sys.stdin.buffer.read(32_769)
    if len(raw) > 32_768:
        raise jobs.Refusal("invalid_arguments")
    if operation == "ack":
        from stelae_lib.omo_jobs import events

        return events.ack_tool(raw)
    if operation in {"cancel-queued", "interrupt-assistant"}:
        if not local_origin:
            raise jobs.Refusal("local_stdio_required")
        from stelae_lib.omo_jobs.controls import control

        return dict(control(jobs.Ticket.model_validate_json(raw), operation, via_stdio=True))
    if operation in {"followup", "followup-result"}:
        from stelae_lib.omo_jobs import followup
        from stelae_lib.omo_jobs.followup_ledger import Followup

        if operation == "followup":
            return followup.send(Followup.model_validate(exact_payload(raw)))
        return dict(followup.result(followup.FollowupResult.model_validate(exact_payload(raw))))
    model = jobs.MODELS[operation]
    args = model.model_validate(exact_payload(raw)) if operation in {"result", "wait"} else model.model_validate_json(raw)
    match args:
        case jobs.Brief():
            return submit(args, local_origin=local_origin)
        case jobs.Wait():
            response = wait(args)
        case jobs.Ticket():
            response = jobs.result(args)
        case jobs.Empty():
            return {
                "status": "local",
                "omo_available": shutil.which("omo") is not None,
                "herdr_available": shutil.which("herdr") is not None,
                "approval": "coordinator",
                "max_brief_bytes": jobs.MAX_BYTES,
                "max_result_bytes": jobs.RESULT_BYTES,
            }
        case _:
            raise jobs.Refusal("invalid_arguments")
    if response.get("status") == "failed":
        response["error"] = "omo_run_failed"
    return response


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-workspace", help="Select an existing private OmO OAuth profile")
    parser.add_argument("--herdr-workspace", default="OmO", help="Exact Herdr workspace name; create it if absent")
    parser.add_argument("--herdr-session", help=argparse.SUPPRESS)
    parser.add_argument("--retain-session", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--local-origin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-tools", action="store_true", help="Disable tools for this locally approved job")
    parser.add_argument("--slack-token-file", type=Path, help="Owner-only file, not the token itself")
    parser.add_argument("--slack-channel", help="Channel ID for status-only completion notices")
    commands = parser.add_subparsers(dest="operation", required=True)
    custom = commands.add_parser("tool", help="Handle one native command tool request from stdin")
    custom.add_argument("tool", choices=("health", "send", "result", "wait", "ack", "followup", "followup-result",
                                         "cancel-queued", "interrupt-assistant"))
    commands.add_parser("audit-report", help="Record a local owner audit declaration, progress, or receipt from JSON stdin")
    follow = commands.add_parser("followup", help="Send to an exact approved job's live OmO session")
    follow.add_argument("workspace")
    follow.add_argument("request_id")
    follow.add_argument("message")
    follow.add_argument("--mode", choices=("normal", "queue", "steer"), default="normal")
    follow.add_argument("--expected-turn", type=int)
    follow.add_argument("--retry-key")
    follow_result = commands.add_parser("followup-result", help="Read a follow-up receipt by its send ID")
    follow_result.add_argument("workspace")
    follow_result.add_argument("request_id")
    follow_result.add_argument("send_id")
    follow_result.add_argument("--include-progress", action="store_true")
    commands.add_parser("events", help=argparse.SUPPRESS)
    stats = commands.add_parser("events-stats", help="Count webhook responses and explicit completion ACKs")
    stats.add_argument("workspace", nargs="?", help="Filter to one known workspace (default: all workspaces)")
    deliver = commands.add_parser("deliver", help=argparse.SUPPRESS)
    deliver.add_argument("workspace")
    deliver.add_argument("request_id")
    follow_delivery = commands.add_parser("deliver-followup", help=argparse.SUPPRESS)
    follow_delivery.add_argument("workspace")
    follow_delivery.add_argument("request_id")
    follow_delivery.add_argument("notice_id")
    login = commands.add_parser("login", help="Open a private profile for OmO OAuth sign-in")
    login.add_argument("workspace")
    for name, help_text in {
        "approve": "Review and launch the approved brief in Herdr",
        "headless": "Review and run the approved brief without Herdr",
        "run": "Start a locally admitted Herdr job",
        "resume": "Open the exact saved session in its admitted replacement Herdr pane",
        "event": "Receive a correlated event from a running approved job",
        "followup-worker": "Receive a private follow-up event from an approved job",
        "clear-stale": "Clear an exact job only after its Herdr pane is confirmed gone",
        "cancel-queued": "Cancel an exact queued ticket as the local mailbox owner",
        "interrupt-assistant": "Request interruption for an exact ticket; refuses without safe native targeting",
    }.items():
        command = commands.add_parser(name, help=help_text)
        command.add_argument("workspace")
        command.add_argument("request_id")
    args = parser.parse_args()
    if args.operation == "login":
        args.request_id = None
    return args


def main() -> int:
    args = parse_args()
    _job_home()
    try:
        if args.operation == "tool":
            response = tool(args.tool, local_origin=args.local_origin)
        elif args.operation == "audit-report":
            from stelae_lib.omo_jobs import audit

            raw = sys.stdin.buffer.read(8193)
            if len(raw) > 8192:
                raise jobs.Refusal("invalid_arguments")
            report = TypeAdapter(audit.AuditReport).validate_json(raw)
            with jobs.mailbox(jobs.workspace(report.workspace)) as conn:
                if not conn.execute("SELECT 1 FROM jobs WHERE request_id=?", (report.request_id,)).fetchone():
                    raise jobs.Refusal("unknown_request")
                recorded = audit.report(conn, report)
                response = {"status": "recorded", "request_id": report.request_id,
                            "action": report.action, "audit_id": report.audit_id}
                if isinstance(recorded, bool):
                    response["duplicate"] = not recorded
                if isinstance(recorded, dict):
                    response["receipt"] = recorded
        elif args.operation in {"followup", "followup-result"}:
            from stelae_lib.omo_jobs import followup
            from stelae_lib.omo_jobs.followup_ledger import Followup

            common = {"workspace": args.workspace, "request_id": args.request_id}
            if args.operation == "followup":
                response = followup.send(Followup(**common, message=args.message, mode=args.mode,
                                                  expected_turn=args.expected_turn, retry_key=args.retry_key))
            else:
                response = dict(followup.result(followup.FollowupResult(
                    **common, send_id=args.send_id, include_progress=args.include_progress,
                )))
        elif args.operation == "events":
            from stelae_lib.omo_jobs import events

            # JSON-RPC errors are valid IPC replies. The proxy discards stdout on process failure.
            print(json.dumps(events.rpc_input(sys.stdin.buffer.read(12_289)), ensure_ascii=True))
            return 0
        elif args.operation == "events-stats":
            from stelae_lib.omo_jobs import events

            response = dict(events.delivery_statistics(args.workspace))
        elif args.operation == "deliver":
            from stelae_lib.omo_jobs import notification

            response = notification.deliver(args)
        elif args.operation == "deliver-followup":
            from stelae_lib.omo_jobs import followup_notice

            response = followup_notice.deliver(jobs.Ticket(workspace=args.workspace, request_id=args.request_id),
                                               args.notice_id)
        elif args.operation == "clear-stale":
            from stelae_lib.omo_jobs.herdr import clear_stale

            response = clear_stale(jobs.Ticket(workspace=args.workspace, request_id=args.request_id))
        elif args.operation in {"cancel-queued", "interrupt-assistant"}:
            from stelae_lib.omo_jobs.controls import control

            response = control(jobs.Ticket(workspace=args.workspace, request_id=args.request_id),
                               args.operation, via_stdio=False)
        elif args.operation == "followup-worker":
            from stelae_lib.omo_jobs.followup_worker import handle

            response = handle(jobs.Ticket(workspace=args.workspace, request_id=args.request_id), sys.stdin.buffer)
        else:
            from stelae_lib.omo_jobs.operator import run

            response = run(args)
            if args.operation == "approve":
                response = {**response, "dispatch_retry": "none", "automatic_dispatch_retry": False}
    except jobs.Refusal as error:
        response = {"error": error.code}
    except ValidationError:
        response = {"error": "invalid_arguments"}
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.TimeoutExpired, EOFError):
        response = {"error": "local_operation_failed_do_not_redispatch"}
    print(json.dumps(response, ensure_ascii=True))
    return int(args.operation != "tool" and ("error" in response or response.get("status") == "failed"))


if __name__ == "__main__":
    raise SystemExit(main())
