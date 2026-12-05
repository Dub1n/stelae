"""Portable local OmO approval, login, and policy-admitted launch."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, NoReturn, NotRequired, TypedDict

from stelae_lib.config_overlays import config_home, state_home

from . import completion, herdr, slack
from .directories import directory, profile
from .launch_proof import HeadlessApproval, HeadlessLaunch
from .mailbox import Approval, Refusal, Ticket, mailbox as open_mailbox, review, workspace
from .runner_events import RunnerEvents
from .runtime import collect, profile_env, review_for_approval
from .wait import publish

PROVIDER: Final = "chatgpt-subscription"
MODEL: Final = f"{PROVIDER}/gpt-6.2-sol"
HOOK: Final = Path(__file__).resolve().with_name("settled.ts")
AGENT_FLAGS: Final = (
    "--offline", "--no-session", "--no-extensions", "--no-skills",
    "--no-prompt-templates", "--no-themes", "--no-context-files",
    "--provider", PROVIDER, "--model", MODEL, "--models", MODEL, "--no-model-fallback",
)
_AUTH_BYTES: Final = 65_536


class LaunchResult(TypedDict):
    status: Literal["approved"]
    request_id: str
    consumer: Literal["herdr"]
    title: NotRequired[str]


class HeadlessResult(TypedDict):
    status: slack.Terminal
    request_id: str
    relay: str
    title: NotRequired[str]
    error: NotRequired[str]


def _agent_flags(*, no_tools: bool, no_approve: bool, auto_permission_preset: bool = True) -> list[str]:
    flags = list(AGENT_FLAGS)
    if auto_permission_preset:
        flags.extend(("--permission-preset", "auto"))
    if no_tools:
        flags.append("--no-tools")
    if no_approve:
        flags.append("--no-approve")
    return flags


def _terminal() -> None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Refusal("local_terminal_required")


def _stelae_env() -> dict[str, str]:
    env = {"STELAE_CONFIG_HOME": str(config_home().resolve(strict=True)),
           "STELAE_STATE_HOME": str(state_home().resolve(strict=True))}
    if os.environ.get("STELAE_OMO_EVENTS_ENABLED") == "1":
        env["STELAE_OMO_EVENTS_ENABLED"] = "1"
    return env


def _agent_env(target: Path) -> dict[str, str]:
    return {**profile_env(target), "PATH": herdr.LINUX_PATH}


def _pane_command(ticket: Ticket, selection: str, action: Literal["run", "resume"], *,
                  retain_session: bool = False) -> str:
    binary = os.path.abspath(sys.executable)  # Keep the venv interpreter path, not its symlink target.
    env = {"PATH": herdr.LINUX_PATH, **_stelae_env()}
    assignments = [f"{key}={value}" for key, value in env.items()]
    flags = ["--retain-session"] if retain_session else []
    return shlex.join(["exec", "/usr/bin/env", *assignments, binary, "-E", str(herdr.SCRIPT),
                       "--profile-workspace", selection, *flags, action, ticket.workspace, ticket.request_id])


def _profile(selection: str | None, *, inherit_profile_mcp: bool = False) -> Path:
    if not selection:
        raise Refusal("omo_profile_required")
    target = workspace(selection)
    if os.path.lexists(target / "agent" / "mcp.json") and not inherit_profile_mcp:
        raise Refusal("omo_profile_contains_mcp_config")
    try:
        fd = os.open(target / "agent" / "auth.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > _AUTH_BYTES):
                raise Refusal("omo_subscription_profile_unsafe")
            raw = source.read(_AUTH_BYTES + 1)
        if len(raw) > _AUTH_BYTES:
            raise Refusal("omo_subscription_profile_unsafe")
        auth = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        raise Refusal("omo_subscription_profile_missing") from None
    if (not isinstance(auth, dict) or set(auth) != {PROVIDER}
            or not isinstance(auth[PROVIDER], dict) or auth[PROVIDER].get("type") != "oauth"):
        raise Refusal("omo_subscription_oauth_required")
    return target.resolve(strict=True)


def _login(selection: str) -> NoReturn:
    _terminal()
    binary = herdr.linux_binary("omo")
    selected = directory(selection)
    target = workspace(selection) if selected is None else profile(selected, create=True)
    if os.path.lexists(target / "agent" / "mcp.json"):
        raise Refusal("omo_profile_contains_mcp_config")
    env = _agent_env(target)
    env["TERM"] = os.environ.get("TERM", "xterm-256color")
    os.chdir(target / "workspace")
    os.execve(binary, [binary, *_agent_flags(no_tools=True, no_approve=True)], env)


def launch_approved(args: argparse.Namespace, ticket: Ticket, payload: Approval, fingerprint: str, *,
                    local_origin: bool = False) -> LaunchResult:
    """Use only after local review or the caller's explicitly configured owner policy.

    A named session selects noninteractive Herdr dispatch. Routing arguments come
    from the local operator or owner policy, not from the job request.
    """
    target = workspace(ticket.workspace).resolve(strict=True)
    if review(ticket) != (payload, fingerprint) or workspace(ticket.workspace).resolve(strict=True) != target:
        raise Refusal("approval_mismatch")
    route = herdr.Route(args.herdr_workspace, getattr(args, "herdr_session", None))
    if route.session_name is not None and not local_origin:
        from . import events, notification

        if notification.enabled() and not events.subscription_ready(target):
            raise Refusal("workspace_subscription_required")
    selection = args.profile_workspace
    inherit_profile_mcp = bool(payload.get("inherit_profile_mcp"))
    no_tools = bool(payload.get("no_tools") or getattr(args, "no_tools", False))
    if inherit_profile_mcp and no_tools:
        raise Refusal("inherit_profile_mcp_no_tools_conflict")
    subscription = _profile(selection, inherit_profile_mcp=inherit_profile_mcp)
    recipient = None if local_origin else slack.destination(args.slack_token_file, getattr(args, "slack_channel", None))
    command = _pane_command(ticket, selection, "run", retain_session=getattr(args, "retain_session", False))
    approved = herdr.Dispatch(ticket, payload, fingerprint, route, subscription,
                              str(recipient.path) if recipient else None,
                              recipient.channel if recipient else None,
                              no_tools, local_origin=local_origin)
    herdr.dispatch(target, approved, command)
    response = LaunchResult(status="approved", request_id=ticket.request_id, consumer="herdr")
    if (title := payload.get("title")) is not None:
        response["title"] = title
    return response


def _run_tui(args: argparse.Namespace, ticket: Ticket) -> NoReturn:
    _terminal()
    herdr.managed()
    binary = herdr.linux_binary("omo")
    target = workspace(ticket.workspace).resolve(strict=True)
    with open_mailbox(target, read_only=True) as conn:
        pending = herdr.read_launch(conn, ticket)
    if pending.payload is None:
        raise Refusal("herdr_identity_mismatch")
    inherit_profile_mcp = bool(pending.payload.get("inherit_profile_mcp"))
    if inherit_profile_mcp and (pending.no_tools or bool(pending.payload.get("no_tools"))):
        raise Refusal("inherit_profile_mcp_no_tools_conflict")
    subscription = _profile(args.profile_workspace, inherit_profile_mcp=inherit_profile_mcp)
    launch = herdr.start(target, ticket, subscription)
    if launch.payload is None:
        raise Refusal("herdr_identity_mismatch")
    prompt = launch.payload["brief"]
    env = {**_agent_env(subscription), **herdr.herdr_env(), **_stelae_env()}
    env.update(TERM=os.environ.get("TERM", "xterm-256color"),
               STELAE_OMO_PYTHON=os.path.abspath(sys.executable), STELAE_OMO_SCRIPT=str(herdr.SCRIPT),
               STELAE_OMO_TARGET=str(target), STELAE_OMO_REQUEST=ticket.request_id, STELAE_OMO_TOKEN=launch.token,
               STELAE_OMO_PROMPT_HASH=hashlib.sha256(prompt.encode()).hexdigest())
    flags = _agent_flags(
        no_tools=launch.no_tools,
        no_approve=bool(launch.payload.get("no_approve")),
        auto_permission_preset=launch.session_name is None or bool(launch.payload.get("auto_permission_preset")),
    )
    if launch.session_name is not None and getattr(args, "retain_session", False):
        from .retained_session import retain

        flags.remove("--no-session")
        flags.extend(("--session-dir", str(retain(target, ticket, launch))))
    argv = [binary, *flags, "-e", str(HOOK), "--", prompt]
    if launch.session_name is None:
        os.execve(binary, argv, env)
    status = _wait_for_worker(argv, env)
    herdr.record_worker_exit(target, ticket, launch)
    raise SystemExit(status if status >= 0 else 128 - status)


def _wait_for_worker(argv: list[str], env: dict[str, str]) -> int:
    """Keep the worker in the pane's foreground group and reap it on exit."""
    process: subprocess.Popen[bytes] | None = None
    pending: list[int] = []

    def forward(signum: int, _frame: object) -> None:
        if process is None:
            pending.append(signum)
        else:
            process.send_signal(signum)

    def foreground_interrupt(_signum: int, _frame: object) -> None:
        # Terminal SIGINT already goes to the worker in the same group.
        pass

    handlers = {signal.SIGINT: foreground_interrupt, signal.SIGHUP: forward, signal.SIGTERM: forward}
    previous = {sig: signal.signal(sig, handler) for sig, handler in handlers.items()}
    try:
        process = subprocess.Popen(argv, env=env)
        for signum in pending:
            process.send_signal(signum)
        return process.wait()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@dataclass(frozen=True, slots=True)
class HeadlessJob:
    ticket: Ticket
    payload: Approval
    target: Path
    subscription: Path
    no_tools: bool


def _collect_headless(binary: str, job: HeadlessJob, runner: RunnerEvents) -> bytes:
    flags = _agent_flags(no_tools=job.no_tools, no_approve=bool(job.payload.get("no_approve")))
    with herdr.approved_directory(job.payload) as cwd, tempfile.TemporaryFile() as stdin:
        stdin.write(job.payload["brief"].encode())
        stdin.seek(0)
        with subprocess.Popen(
            [binary, *flags, "--print", "--mode", "json", "-"],
            cwd=f"/proc/self/fd/{cwd}", pass_fds=(cwd,), env=_agent_env(job.subscription),
            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
        ) as process:
            if process.stdout is None:
                raise Refusal("omo_failed")
            return collect(process, process.stdout.fileno(), runner)


def _headless(args: argparse.Namespace, ticket: Ticket) -> HeadlessResult:
    target = workspace(ticket.workspace).resolve(strict=True)
    payload, fingerprint = review_for_approval(ticket)
    if workspace(ticket.workspace).resolve(strict=True) != target:
        raise Refusal("approval_mismatch")
    no_tools = bool(payload.get("no_tools") or getattr(args, "no_tools", False))
    inherit_profile_mcp = bool(payload.get("inherit_profile_mcp"))
    if inherit_profile_mcp and no_tools:
        raise Refusal("inherit_profile_mcp_no_tools_conflict")
    subscription = _profile(args.profile_workspace, inherit_profile_mcp=inherit_profile_mcp)
    recipient = slack.destination(args.slack_token_file, getattr(args, "slack_channel", None))
    binary = herdr.linux_binary("omo")
    launch = HeadlessLaunch.claim(HeadlessApproval(target, ticket, fingerprint, payload["cwd"], recipient))
    output = None
    runner = RunnerEvents(lambda text: publish(ticket, "message", text, target=target))
    error = "omo_empty_result"
    try:
        captured = _collect_headless(binary, HeadlessJob(ticket, payload, target, subscription, no_tools), runner)
        if captured.strip():
            output = captured
    except Refusal as refusal:
        error = refusal.code
    except (OSError, sqlite3.Error, subprocess.TimeoutExpired):
        error = "local_operation_failed"
    launch.finish(output, runner.progress_tail, execution_metadata=runner.terminal_metadata)
    status: slack.Terminal = "complete" if output is not None else "failed"
    from .notification import notify

    response = HeadlessResult(status=status, request_id=ticket.request_id,
                              relay=notify(ticket, target))
    if title := payload.get("title"):
        response["title"] = title
    if output is None:
        response["error"] = error
    return response


def run(args: argparse.Namespace) -> LaunchResult | HeadlessResult | completion.EventResult:
    operation = args.operation
    if args.slack_token_file is not None or getattr(args, "slack_channel", None) is not None:
        if operation not in {"approve", "headless"}:
            raise Refusal("slack_requires_local_approval")
    if operation == "login":
        _login(args.workspace)
    ticket = Ticket(workspace=args.workspace, request_id=args.request_id)
    match operation:
        case "approve":
            payload, fingerprint = review_for_approval(ticket)
            return launch_approved(args, ticket, payload, fingerprint)
        case "headless":
            return _headless(args, ticket)
        case "run":
            _run_tui(args, ticket)
        case "resume":
            from .reopen import run_resumed

            run_resumed(ticket, args.profile_workspace)
        case "event":
            return completion.commit_event(ticket, sys.stdin.buffer)
        case _:
            raise Refusal("invalid_arguments")
