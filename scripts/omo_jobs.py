#!/usr/bin/env python3
"""Native Stelae command tools and local approval for the optional OmO bundle."""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stelae_lib.omo_jobs import mailbox as jobs
from stelae_lib.omo_jobs.dispatch_policy import load_dispatch_policy
from stelae_lib.omo_jobs.wait import wait


def submit(brief: jobs.Brief) -> dict[str, object]:
    policy = load_dispatch_policy()
    receipt = jobs.submit(brief)
    if policy is None or receipt["status"] != "queued":
        return receipt

    from stelae_lib.omo_jobs.operator import launch_approved

    try:
        payload, fingerprint = jobs.review(brief)
        launch = launch_approved(
            policy.launch_args(brief.workspace, brief.request_id), brief, payload, fingerprint,
        )
        return receipt | launch
    except jobs.Refusal as error:
        current = jobs.result(brief)
        if current["status"] != "queued" and error.code in {"not_queued", "approval_mismatch"}:
            return receipt | current
        return receipt | current | {"error": error.code}


def tool(operation: str) -> dict[str, object]:
    raw = sys.stdin.buffer.read(32_769)
    if len(raw) > 32_768:
        raise jobs.Refusal("invalid_arguments")
    args = jobs.MODELS[operation].model_validate_json(raw)
    match args:
        case jobs.Brief():
            return submit(args)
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
                "max_result_bytes": jobs.MAX_BYTES,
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
    parser.add_argument("--no-tools", action="store_true", help="Disable tools for this locally approved job")
    parser.add_argument("--slack-token-file", type=Path, help="Owner-only file, not the token itself")
    parser.add_argument("--slack-channel", help="Channel ID for status-only completion notices")
    commands = parser.add_subparsers(dest="operation", required=True)
    custom = commands.add_parser("tool", help="Handle one native command tool request from stdin")
    custom.add_argument("tool", choices=("health", "send", "result", "wait"))
    login = commands.add_parser("login", help="Open a private profile for OmO OAuth sign-in")
    login.add_argument("workspace")
    for name, help_text in {
        "approve": "Review and launch the approved brief in Herdr",
        "headless": "Review and run the approved brief without Herdr",
        "run": "Start a locally admitted Herdr job",
        "event": "Receive a correlated event from a running approved job",
        "clear-stale": "Clear an exact job only after its Herdr pane is confirmed gone",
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
    try:
        if args.operation == "tool":
            response = tool(args.tool)
        elif args.operation == "clear-stale":
            from stelae_lib.omo_jobs.herdr import clear_stale

            response = clear_stale(jobs.Ticket(workspace=args.workspace, request_id=args.request_id))
        else:
            from stelae_lib.omo_jobs.operator import run

            response = run(args)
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
