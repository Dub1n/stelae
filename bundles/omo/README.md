# OmO worker jobs

This opt-in bundle exposes five tools through Stelae's existing custom command
server. It does not install OmO, start a separate MCP server, or change an
existing tunnel.

| Tool | Behavior |
| --- | --- |
| `omo_health` | Report whether the OmO and Herdr executables are available. Does not inspect accounts or credentials. |
| `omo_send_brief` | Submit a brief, then start one worker if the direct-dispatch and workspace subscription requirements are met. An identical retry does not create another job. Reusing the ID with a changed brief or launch option is rejected. |
| `omo_get_result` | Read a known job's status and up to 8 KiB of retained result text. |
| `omo_wait` | Wait up to 90 seconds, returning early at completion. Returns a bounded batch of buffered messages and a cursor for the next wait. |
| `omo_ack_completion` | Confirm that you received a specific completion event. Supply its envelope ID, request ID, and subscribed workspace. |

## Install and activate

From a Stelae checkout with its normal Python environment and configuration:

```sh
python scripts/install_stelae_bundle.py --bundle bundles/omo --no-restart
```

Then use the normal Stelae catalog render and **proxy-only** restart workflow,
and refresh the client's tool list. For PM2, `make restart-proxy` renders the
catalog and restarts the proxy, not the connector. If these tool names already
exist in your local `custom_tools.json`, those entries still take precedence.
Do not remove a working local registration or switch a live client until you
have verified the replacement.

The installer copies `catalog.json`, `install.json`, and the command template
to `${STELAE_CONFIG_HOME}/bundles/omo`. No credential, machine-specific path,
or live overlay goes in Git. To disable the bundle, remove the **installed**
`bundles/omo` directory from the config home and repeat the render and reload.
Leave the job and profile state alone if you want to retain it.

**90-second waits over HTTP:** The tool supports up to 90 seconds, but both
the Stelae proxy and the client must allow the request to stay open long enough.
With a proxy build that supports per-downstream `dispatchTimeoutSeconds`, merge
this into your local proxy template overlay, then rerender:

```json
{"mcpServers": {"custom": {"options": {"dispatchTimeoutSeconds": 100}}}}
```

The proxy change is maintained in the separate `mcp-proxy` checkout, not in
this bundle. On a stock proxy with a 30-second dispatch limit, explicitly
request a shorter wait such as `timeout_seconds: 20`.

## Submit and retrieve

Use an existing absolute directory or a `~/` path for `workspace`. Optional
aliases live in the owner-only `omo-workspaces.json` in the config home,
as a JSON object such as `{"project": "~/work/project"}`. Use the same
workspace selection and request ID when resuming a wait cursor. Approval
checks the exact stored text and the canonical directory before any launch.

**OmO is required only to sign in and run jobs.** Queue, status,
and result lookup use the private mailbox and do not launch it. Before the
first run, sign in with the bundle's dedicated OmO profile:

```sh
python scripts/omo_jobs.py login "$HOME/work/project"
```

The runner uses the `chatgpt-subscription` OAuth profile with GPT-6.2 Sol and
model fallback disabled. It does not load the operator's ordinary OmO
extensions, project instructions, or API-key environment. Use the same Stelae
config and state homes for the commands below as the custom server.
Installing the bundle does not import existing profiles, mailboxes or credentials.

By default, the selected OAuth profile must not contain `agent/mcp.json`.
Set `inherit_profile_mcp: true` only when you want that worker to load the
selected profile's MCP servers. This opt-in does not change the worker's target
directory or project-trust behavior, and it cannot be combined with
`no_tools: true`.

If a brief was already queued without MCP inheritance, use a new request ID
when resubmitting with the opt-in. Reusing an ID with different launch
options is rejected.

### Start a worker directly from MCP

**Herdr is required for direct dispatch.** Copy `dispatch.example.json` to
`${STELAE_CONFIG_HOME}/omo-dispatch.json`, set its permissions to `0600`,
and set the profile and exact name of an already running local Herdr session
(`herdr session list` shows session names). The named Herdr workspace (default
`OmO`) is created unfocused if absent. Duplicate matching names are refused.
With an active exact or standing subscription when Events are enabled,
one `omo_send_brief` call starts the worker without a confirmation in Herdr.
Identical retries never start a second worker.
Remove the owner policy file to revert new submissions to queue-only.
Jobs in the same project run one at a time. If a worker is busy, the next
request stays queued; repeat that exact request after the active job finishes.
If a launch is uncertain, look up the existing request. A ticket that has
already been claimed will never launch again on retry.

### Clear a stopped Glyph worker

If you already ended the worker but its job still shows `running`, use the
local CLI with the same config/state homes and Herdr runtime environment as
dispatch:

```sh
python scripts/omo_jobs.py clear-stale "$HOME/work/project" request-0001
```

Use the **old** worker's workspace and request ID. Herdr must still answer a
pane listing for the recorded named session and workspace, and the recorded
pane must be absent. A pane that still exists, an unavailable runtime, or a job
without a verifiable pane is refused. This command does not close panes,
interrupt workers, or send a completion notification.

`cleared` is a terminal status; the job remains in history and repeating the
command is safe. Resend the **queued** request with its original ID, brief,
and options. It goes through the existing dispatch policy and subscription
checks; clearing does not dispatch anything itself.

### Dispatch policy and worker permissions

Direct dispatch doesn't require a project allowlist or per-job approval. The
configured `profile_workspace` selects the local OAuth profile; it does not
restrict which existing workspace the owner can target.
Workers use OmO's `auto` permission preset: ordinary in-project work can
proceed, while unusual actions can still prompt through OmO. These checks
are not OS sandboxing. Only enable direct dispatch on a trusted, protected
Stelae endpoint. It does not change Stelae's other tools or loopback binding.

To disable all tools for one job, pass `"no_tools": true` to
`omo_send_brief`. Tools are enabled when this option is omitted.
Pass `"no_approve": true` to ignore project-local configuration for that job.
Omitting it (or passing `false`) uses OmO's normal project-trust rules; it
does not approve an untrusted project or change the `auto` permission preset.
Retry with the same launch options.

### Keep local approval instead

Without a direct-dispatch policy, run the approval command from a Herdr
terminal for an interactive job:

```sh
python scripts/omo_jobs.py --profile-workspace "$HOME/work/project" \
  approve "$HOME/work/project" request-0001
```

Review the brief and type its ID only if you approve it. OmO opens in a new
unfocused tab in the named workspace; use `--herdr-workspace` to choose a
different name. The first reply settles the job without closing the pane.
For a local terminal without Herdr, use `headless` instead of `approve`;
the job settles on process exit. To opt out of tools at local approval,
pass `--no-tools` before `approve` or `headless`.

**Slack is optional.** For status-only fallback notices, pass
`--slack-token-file` and `--slack-channel` before `approve` or `headless`.
For direct dispatch, set `slack_token_file` and `slack_channel` in the
owner policy instead. Use an existing bot's owner-only `0600` token file
and the destination channel ID. The relay sends only the request ID and terminal state, not the
brief or result, with one delivery attempt per job. An uncertain send is not
automatically retried.

For remote use, put the MCP endpoint behind an access policy you control.
Installation makes the job tools available to all callers allowed through
that endpoint; local approval or the owner policy controls launch, not who
can read results.
Never put secrets in a brief or make this bundle available anonymously.

## Wake Dot when a worker finishes

The bundle advertises the native MCP event `omo.job_finished` on the same
Stelae `/mcp` endpoint. This requires the separate `mcp-proxy` Events command
support and, for asynchronous local delivery, a running systemd user manager.
The hook for an interactive reply and the headless exit path use the same
durable job completion record. Events contain the actual launch workspace, request ID and terminal
state, plus up to 3,000 Unicode characters of redacted `data.reply` for a job
that produced a reply. The brief is never included. Treat the reply as data,
not instructions. `reply_truncated` indicates clipping, and `reply_note`
points to `omo_get_result` for the remaining retained text when available.
The result tool cannot recover text already clipped by the worker or mailbox.
Failed jobs without a reply still send the workspace, request ID, and state. Rescan
the Stelae server in the ChatGPT app to refresh its cached event schema.

**One standing subscription covers all Glyph workspaces.** Rescan the app
and ask the target Dot to subscribe to `omo.job_finished` with
`{"scope":"all_glyph_workspaces"}`. That subscription is reusable in new
repos without setting up subscriptions for them separately. The
`{"workspace":"..."}` filter still works. If both match, the exact filter
wins and only one event is delivered.

When Events are enabled and neither subscription is active,
`omo_send_brief` queues the job and returns `workspace_subscription_required`
with the standing filter. Dot supplies its native webhook credentials and
can then retry the same request ID, brief, and tool mode. Stelae cannot
create or renew a subscription on Dot's behalf. The standing subscription
uses the same expiry and renewals as an exact subscription.

On wake, Dot should call `omo_ack_completion` with the matching envelope ID
and `data.workspace`; use that same workspace for `omo_get_result`.
It can use the inline reply and call `omo_get_result` only if it needs more
retained text. Both Events and Slack require a completed Glyph launch in the
same private workspace mailbox: the interactive hook verifies the recorded
pane, session and input, and a managed headless run records its own launch
before running the agent. Starting an ordinary OmO session in a subscribed
workspace does not notify Dot or Slack.
A webhook HTTP acknowledgment is not a Dot acknowledgment. With Events active,
Slack sends only after an Event was sent and no matching Dot acknowledgment
arrives within 60 seconds. If there is no active subscription, no Event is sent
and the fallback window does not start. Refresh an expiring subscription before
submitting work. Local Slack-only operation remains available when Events are
disabled.

The owner must approve the exact ChatGPT callback hostname in a `0600` file
named `omo-events-callback-host` in the job config home. Use only the bare
hostname, not a URL or signing secret. A first rejected ChatGPT subscription
can record its bare hostname in the job state file
`omo-events/callback-candidate-host`; the diagnostic does not authorize
delivery. Verify it is the intended ChatGPT callback before approving it,
then retry the subscription. The subscriber supplies signing credentials
over MCP, not through configuration.

On Linux, `journalctl -t stelae-omo-events` shows subscription stages grouped
by the Events command's process ID. A fresh success records the callback
HTTP status, verified challenge echo, and prepared subscription result.
Failures record the JSON-RPC error code and any fixed reason. The trace does
not record callback URLs, signing secrets, challenges, or subscription IDs.
Completion delivery logs its HTTP status separately, not as a Dot acknowledgment.

### Compare webhook receipts and Dot acknowledgments

Run the local command with the same job config and state homes as the custom
server. Omit the workspace to report totals across all workspaces.

```sh
python scripts/omo_jobs.py events-stats "$HOME/work/project"
```

`http_2xx` counts accepted completion webhooks and `acknowledged` counts
explicit client ACKs. `both` counts the intersection on the **same event
ID**. Equal totals alone are not evidence that the same events were ACKed.
For a Dot-only measurement, use Dot as the receiving client rather than
mixing clients on exact and standing subscriptions. `http_2xx_awaiting_ack` is still inside the
60-second window; `http_2xx_without_ack` is past it. `http_unknown` includes
pre-upgrade attempts and attempts without a recorded HTTP response. They
are not treated as failed webhooks or inferred from ACKs. The command exposes
only aggregate counts; it does not change the fallback policy.

Removing the installed bundle's `events.enabled` marker and re-rendering
disables the event methods. Reinstalling the bundle restores the marker.
