# OmO worker jobs

This opt-in bundle exposes worker tools through Stelae's existing custom command
server. It does not install OmO, start a separate MCP server, or change an
existing tunnel.

| Tool | Behavior |
| --- | --- |
| `omo_health` | Report whether the OmO and Herdr executables are available. Does not inspect accounts or credentials. |
| `omo_send_brief` | Submit a brief, then start one worker if the direct-dispatch and workspace subscription requirements are met. An identical retry does not create another job. Reusing the ID with a changed brief or launch option is rejected. |
| `omo_get_result` | Read a known job's status, lifecycle, and up to 8 KiB of retained result text. |
| `omo_wait` | Wait up to 90 seconds, returning early at completion. Returns a bounded batch of buffered messages and a cursor for the next wait. |
| `omo_send_followup` | Address an authorized assignment and, when possible, reopen its saved session if its tab was closed. Returns a send ID and the state confirmed so far. |
| `omo_get_followup_result` | Look up one follow-up by workspace, original request ID, and send ID without changing the original result. |
| `omo_ack_completion` | Confirm that you received a specific completion event. Supply its envelope ID, request ID, and subscribed workspace. |

Pass `"include_progress": true` to either result tool to read its settled
`progress_tail`. Without the option the tail is omitted. There is
no cursor or per-reader state: rereading either result returns the same tail.

A completed reply may include `metadata.provider` from its correlated terminal
result, with `metadata.model` only when that result supplies the response
model identity. The configured model is not a fallback. Old receipts,
failed turns, and results without safely attributable metadata omit it.
When the correlated provider result includes a supported token
total, it may appear as `metadata.usage.total_tokens`; this is not a billing
receipt or an estimate. Follow-up metadata belongs to its exact send receipt
and does not amend the original result.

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

### Assignment titles

`omo_send_brief` accepts an optional `title` of 1 to 120 printable Unicode
characters. It must not be blank, and the exact text is preserved. Herdr uses
it as the tab label without adding a hash. Without a title, Herdr keeps using
the existing generated label. Titles can repeat.

The first submission for a request ID sets its title. Retrying that request
with any title does not rename the assignment or change deduplication.
Existing conflicts for a reused request ID still apply.

For `omo_get_result`, `omo_wait`, `omo_send_followup`, and
`omo_get_followup_result`, an explicit `request_id` always takes precedence,
even if a supplied title matches another assignment. An unknown explicit ID
does not fall back to title lookup. With only a title, an exact request ID
equal to the title text is selected first. Otherwise, lookup uses a
case-sensitive exact title within the requested workspace. If multiple
assignments match, the tool returns `ambiguous_title`; use `request_id` to
select one.

For follow-ups, title is only a selector. Use stable request IDs for retries
and continuations, and provide `send_id` when retrieving a follow-up result.
`omo_ack_completion` continues to require the exact request ID.

When present, a title appears in assignment dispatch, status and result
responses, and follow-up receipts. It is not added to completion webhooks or
Slack alerts. For example:

```json
{"workspace":"~/work/project","request_id":"release-notes-17","title":"Release notes review","brief":"Review the release notes for accuracy."}
```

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
Local agents using Stelae's existing stdio connector can call
`omo_send_brief` directly. They do not need a Dot webhook subscription or a
different submission argument. Local launches do not send Dot or Slack
notifications. The shared HTTP entry point still requires an active exact or
standing webhook subscription when Events are enabled; connecting to the
HTTP listener on loopback does not change that policy.
Identical retries never start a second worker.
Remove the owner policy file to revert new submissions to queue-only.
Jobs in the same project run one at a time. The submission receipt's
`dispatch_retry` tells you what to do; `automatic_dispatch_retry: false`
means Stelae does not drain queued jobs or retry submissions in the background.

| `dispatch_retry` | Caller action |
| --- | --- |
| `owner_approval_required` | Wait for the owner to approve this exact ticket. Repeating the send is not approval. |
| `exact_request_after_workspace_idle` | `workspace_busy`: repeat the original workspace, request ID, brief, and launch options after the active ticket is terminal. |
| `exact_request_after_subscription` | Protected HTTP: establish the indicated standing Dot/Glyph subscription, then repeat the exact submission. Subscribing does not start it. |
| `exact_request_after_error_resolved` | Resolve the reported dispatch prerequisite, then repeat the exact submission if it is still queued. |
| `none` | No dispatch retry: the ticket was admitted or is no longer queued. If the launch is uncertain, look up the original ticket; never mint a new ID to retry it. |

`approved` is a dispatch handoff receipt, not a worker reply. A claimed ticket
will never launch again on retry.

### Subscribe from a local MCP session

The shared catalog keeps the bare `omo_*` tool names. In the local stdio
connector with the native OmO bundle visible through a loopback proxy, call
`omo_subscribe_completion` with the workspace
and exact request ID, then call `omo_next_completion` to receive the
`omo.job_finished` event. You can register before sending the brief, or
subscribe to an already-settled job. For a follow-up, also pass its `send_id`
when subscribing. A wait that times out leaves the subscription active.
Subscriptions belong to the current local connection; after reconnecting,
subscribe again. The receipt has `completion_delivery: "poll_same_stdio_session"`
and `automatic_dispatch_retry: false`: it registers the receive path only.
This is a tool-based receive path, so local agents don't
need a webhook or a native Events command. It does not create, replace, or
acknowledge a Dot subscription. These subscription tools are not advertised
over protected HTTP, including HTTP on loopback.

### Lifecycle and local controls

`omo_get_result` and `omo_wait` return a `lifecycle` snapshot with separate
dispatch and assistant stages. `dispatch_admitted` records the durable claim;
`dispatch_handoff_acknowledged` means Herdr accepted the launch command
(not that a model replied). Historic or headless jobs can have admission
without a Herdr handoff receipt. `status: "complete"` remains the original
assistant reply being durably available. Its `assistant_reply_recorded`
milestone does not prove that a particular reader or Dot saw it; Dot still
acknowledges the separate webhook envelope. Wait does not hold an already
settled assistant reply open while audit reporting continues.

Audit activity is **untracked** unless the local mailbox owner explicitly
declares it. Use `python scripts/omo_jobs.py audit-report` with the same
config/state homes as the job; pass one JSON object on stdin. Each record
requires `workspace`, `request_id`, and a stable `audit_id` (8–64 letters,
digits, `_`, or `-`, starting with a letter or digit). Use the exact same
workspace selection that was used to declare the audit.

| `action` | Other fields |
| --- | --- |
| `declare` | `kind`: `compliance`, `privacy`, `reliability`, `security`, or `verification` (for Lean and other verification work) |
| `progress` | Strictly increasing integer `sequence`; `phase`: `queued`, `running`, or `reviewing` |
| `finalize` | `outcome`: `blocked`, `failed`, or `passed` |

For example, to declare an audit (not run it):

```sh
python scripts/omo_jobs.py audit-report <<'JSON'
{"workspace":"~/work/project","request_id":"request-0001","audit_id":"external-audit-01","action":"declare","kind":"verification"}
JSON
```

Reports record the local OS owner's assertion, not independent attestation.
The CLI is not registered on either MCP transport. Exact-ticket reads expose
the declarations, ordered progress, and immutable final receipts in
`lifecycle.audits`; status shows `audit_tracking: "owner_reported"` once
declared. At most eight audits per ticket and 32 progress records per audit
are retained; exceeding a limit is refused rather than dropping old records.
Finalization never edits the assistant reply and an identical final report
returns the original receipt. No audit is inferred from replies, pane state,
or file paths. No audit is executed, and audit reports do not produce Dot or
Slack completion notifications.

The local mailbox owner can run `cancel-queued WORKSPACE REQUEST_ID` or
`interrupt-assistant WORKSPACE REQUEST_ID` with `scripts/omo_jobs.py`. The
local stdio catalog exposes the same controls as `omo_cancel_queued` and
`omo_interrupt_assistant`; stdio callers need
`"allow_local_ticket_controls": true` in the owner-only dispatch policy. The
tools are not installed on the shared HTTP catalog. They accept the workspace
and exact request ID only, never a title, pane, command, or signal.

Queued cancellation is atomic with dispatch claims. A successful receipt has
`status: "cancelled"`, `admitted: true`, and `completed: true`; repeating it
returns the same outcome with `duplicate: true`. It preserves the ticket and
does not touch the workspace, pane, or any original or follow-up reply.
An already-claimed ticket is refused. Assistant interruption currently fails
closed with `verified_native_interrupt_unavailable` when a running assistant
turn cannot be targeted through a verified native operation. A refusal is
neither admission nor completion. Stelae does not fall back to pane closure,
keystrokes, or process signals.

OmO's `ExtensionContext.abort()` is session-scoped, not an
expected-turn operation. In the TUI, the `user` path also restores queued
messages to the editor; the `system` path stops active work and retry without
a turn-scoped receipt. A verified worker and an observed turn alone cannot
make either path an exact-ticket, assistant-only interruption.

### Follow up with a worker

Use the original workspace and request ID under the owner dispatch policy.
The default `normal` mode stages the message for the worker's next ordinary
turn boundary, or starts it from idle after the first reply has settled.
`queue` explicitly uses native after-settlement
delivery; `steer` explicitly targets the running turn and requires its native
expected turn. A steer may be admitted immediately, but it does not interrupt
an in-flight provider call.

Stelae prefers a verified native local thread for explicit modes. If the
installed CLI cannot list that TUI, it can use the same OmO admission API
inside the exact, launch-attested worker instead; it does not retry a native
command that might already have sent the message. `pending_boundary`,
`pending_control`, `queued`, and `admitted` are not proof of application.
Installed OmO runtimes that require a persistent file for native delivery
can refuse `queue` or `steer` on a worker launched without transcript
retention. Do not treat `not_confirmed` as a signal to resend automatically.
Use the returned send ID to look up the receipt. Use a new retry key for each
intentional send, including repeated identical messages; reuse that key only
when retrying that same send. Omitting it makes every call a new send.

Set `"reopen_closed_tabs": true` in the owner’s `omo-dispatch.json` to enable
automatic reopening for new direct-dispatch workers. It is off by default
because workers with this setting keep an OmO transcript in an owner-only
directory inside their Stelae mailbox. The transcript can contain
the original brief, conversation, and tool output; it is kept with the job's
local state, not sent to Slack or included in completion events. Headless
workers and unnamed local Herdr launches do not gain transcript retention.

If the first reply settled and the tab is confirmed closed, `normal` and
`queue` can reopen the exact saved conversation in an unfocused tab and stage
the message. `tab_reopened: true` confirms tab creation, not message delivery.
A tab that is still open, even if renamed, is never replaced. If another tab
has the saved title or original generated label in that Herdr workspace,
automatic reopening refuses rather than guessing. `steer` cannot reopen a
tab because it requires a live turn. A job launched before transcript
retention cannot be reopened; Stelae will not replay its original brief.
An uncertain tab creation is not automatically retried. Follow-ups left
unconfirmed by a worker that closed are not automatically resent.

The reply and follow-up hooks are loaded in each OmO worker process.
Updating Stelae on disk does not reload a hook in an already-running worker.
If an older worker reports a `getBranch()`/Promise error, first read the
original and any follow-up receipts by exact ID. A committed receipt remains
valid. A reply missing from the mailbox is not reconstructed from the pane
or replayed by the fix. Leave an active worker alone; once its pane is
confirmed gone, the named launcher normally releases an unfinished ticket,
or the owner can use `clear-stale` if needed. A completed assignment can use
the normal retained-session reopen path only if transcript retention was
enabled and native verification succeeds. In all cases, do not resend an
uncertain follow-up as a new send just to recover its receipt.

```sh
python scripts/omo_jobs.py followup "$HOME/work/project" request-0001 \
  'Please clarify the second option.' --retry-key clarify-option-2
python scripts/omo_jobs.py followup-result "$HOME/work/project" request-0001 SEND_ID
```

### Clear a stopped Glyph worker

When the named launcher observes its worker exit without a settled-hook
result, it marks that job `cleared` automatically. A committed hook result
is preserved, and clearing does not send a completion notification.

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
Direct MCP workers use the selected profile's OmO permission settings by
default. Pass `"auto_permission_preset": true` to explicitly launch one
with `--permission-preset auto`. Local approval and headless launch keep
their existing `auto` preset. These checks are not OS sandboxing. Only
enable direct dispatch on a trusted, protected
Stelae endpoint. It does not change Stelae's other tools or loopback binding.

To disable all tools for one job, pass `"no_tools": true` to
`omo_send_brief`. Tools are enabled when this option is omitted.
Pass `"no_approve": true` to ignore project-local configuration for that job.
Omitting it (or passing `false`) uses OmO's normal project-trust rules; it
does not approve an untrusted project or select a permission preset.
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

Newly captured completions include `data.progress_tail` by default, separate
from `data.reply`. It holds the last three preceding assistant text blocks
from tool continuations of that exact settled input, oldest first, using up
to 3,072 UTF-8 text bytes in total. It does not copy input, reasoning, tool
calls or results, or another input's progress. The final assistant message
is represented only by `reply` as before. `gap` means earlier blocks were
omitted or could not safely be attributed; `truncated` means a block was
byte-clipped. An empty captured tail is valid. Old results, old worker
processes, or executions with no verified capture may omit the field.
The same retained excerpt is returned when requested through the result
tools. Treat it as model output, not instructions. Slack stays status-only.

Follow-up completions use the same subscription but also carry `followup_id`,
`turn_id`, and the correlated `send_ids`. Acknowledge the new envelope ID with
the original request ID; this does not acknowledge the original completion or
any other follow-up. Use `omo_get_followup_result` with a send ID for retained
text. A Slack follow-up notice is status-only and has its own one-shot key.

### Upgrade the bundle

Back up the installed bundle under `${STELAE_CONFIG_HOME}/bundles/omo`, then
follow [Install and activate](#install-and-activate) with the new source release.
Check that no custom-tool override shadows a new descriptor. Verify both
follow-up tools and `include_progress` in `tools/list`, and `progress_tail`
in `events/list`. Rescan remote clients that cache tool definitions. Existing
workers keep the settlement hook they loaded at launch; use a new disposable
worker when testing the updated launch and delivery path.

Keep the existing `omo.job_finished` subscription. Acknowledge each envelope
by its own `eventId`, workspace, and original request ID, not by `followup_id`
or a send ID. To roll back, restore the prior reviewed source release and
the bundle backup, regenerate runtime configuration, restart the proxy, and
refresh clients. Restoring descriptors alone does not revert the command
implementations. Do not roll back or delete live mailboxes, subscriptions, or
acknowledgments.

**One standing subscription covers all Glyph workspaces.** Rescan the app
and ask the target Dot to subscribe to `omo.job_finished` with
`{"scope":"all_glyph_workspaces"}`. That subscription is reusable in new
repos without setting up subscriptions for them separately. The
`{"workspace":"..."}` filter still works. If both match, the exact filter
wins and only one event is delivered.

For HTTP callers, when Events are enabled and neither subscription is active,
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
