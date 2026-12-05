// Loaded only by the approved job's explicit -e argument.
import { Buffer } from "node:buffer";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { StringDecoder } from "node:string_decoder";
import { terminalMetadata, type AssistantEvidence, type AssistantMetadata } from "./assistant_metadata.ts";
import { registerFollowup } from "./followup_hook.ts";
import { ProgressTail } from "./progress.ts";

export type Branch = readonly unknown[];
export type Context = {
  readonly sessionManager: { getSessionId(): string; getBranch(): Branch | PromiseLike<Branch> };
  cwd?: string;
  agentDir?: string;
  isIdle(): boolean;
  engineTurnsHeld?(): boolean;
};
export type Event = {
  readonly reason?: string;
  readonly preview?: boolean;
  readonly trigger?: string;
  readonly prompt?: string;
  readonly text?: string;
  readonly inputId?: string;
  readonly disposition?: string;
  readonly fallbackExhausted?: unknown;
  readonly turnIndex?: number;
  readonly outcome?: string;
  readonly assistantMessageEvent?: { readonly type: string; readonly content?: string };
  readonly message?: AssistantEvidence & {
    readonly customType?: string;
    readonly details?: unknown;
    readonly content?: readonly { readonly type: string; readonly text?: string }[];
  };
};
export type Draft = { type: "custom_message"; customType: string; content: string; display: boolean;
  details: { stelae_send_id: string } };
type HookResult = void | { entries: Draft[]; continue: true };
export type API = {
  on(name: string, handler: (event: Event, ctx: Context) => HookResult | Promise<HookResult>): void;
  sendMessage(message: Omit<Draft, "type">, options: { triggerTurn: true }): void;
  session?: {
    admissionGate(): { turn_epoch?: number; can_admit?: boolean };
    admitExternalMessage(input: { delivery_id: string; text: string; deliverAs: "steer" | "followUp";
      expected_turn_id?: number }): { kind: string };
  };
};
type Phase = "bind" | "progress" | "rejected" | "settled";

class JobEventError extends Error {}

export function bounded(text: string): { readonly text: string; readonly clipped: boolean } {
  const bytes = Buffer.from(text);
  return { text: new StringDecoder("utf8").write(bytes.subarray(0, 8192)), clipped: bytes.length > 8192 };
}

export default function stelaeSettled(pi: API): void {
  const {
    STELAE_OMO_PYTHON: python, STELAE_OMO_SCRIPT: script, STELAE_OMO_TARGET: target,
    STELAE_OMO_REQUEST: request, STELAE_OMO_TOKEN: token, STELAE_OMO_PROMPT_HASH: promptHash,
    HERDR_PANE_ID: pane,
  } = process.env;
  if (!python || !script || !target || !request || !token || !promptHash || !pane ||
      !python.startsWith("/") || !script.startsWith("/") || !target.startsWith("/")) {
    throw new JobEventError("OmO job environment is incomplete");
  }
  const matchesPrompt = (text: string) => createHash("sha256").update(text).digest("hex") === promptHash;
  let session: string | undefined;
  let inputSeen = false;
  let armed = false;
  let finished = false;
  let disabled = false;
  let initialTurn: number | undefined;
  let activeTurn: number | undefined;
  let nextToolTurn: number | undefined;
  let inputId: string | undefined;
  const progress = new ProgressTail();
  let terminalProgress: ProgressTail | undefined;
  let executionMetadata: AssistantMetadata | undefined;
  let metadataAttributable = true;
  let progressAttributable = true;
  let outcome = { text: "", clipped: false, failed: true };
  const activeSession = (ctx: Context) => !finished && !disabled && session !== undefined &&
    ctx.sessionManager.getSessionId() === session;
  const emit = (phase: Phase, text = "", failed = false, clipped = false) => {
    const event = { phase, token, pane_id: pane, session_id: session, input_id: inputId,
      initial_turn: initialTurn, text, failed, clipped,
      progress_tail: phase === "settled" ? terminalProgress ?? progress : undefined,
      metadata: phase === "settled" && !failed ? executionMetadata : undefined };
    const result = spawnSync(python, ["-E", script, "event", target, request], {
      env: process.env, input: JSON.stringify(event), timeout: 8000, stdio: ["pipe", "ignore", "ignore"],
    });
    if (result.error || result.status !== 0) {
      disabled = true;
      throw new JobEventError("OmO job event was not committed");
    }
  };
  pi.on("session_start", (event, ctx) => {
    if (event.reason !== "startup" || session !== undefined) disabled = true;
    else session = ctx.sessionManager.getSessionId();
  });
  pi.on("session_shutdown", () => { disabled = true; });
  pi.on("input", (event, ctx) => {
    if (!activeSession(ctx)) return;
    if (initialTurn !== undefined) {
      // A new user input is not a continuation of the approved startup input.
      activeTurn = nextToolTurn = undefined;
      return;
    }
    if (inputSeen || armed || !matchesPrompt(event.text ?? "")) {
      disabled = true;
      return;
    }
    inputSeen = true;
    inputId = event.inputId;
  });
  pi.on("input_disposition", (event, ctx) => {
    if (!activeSession(ctx) || !inputId || event.inputId !== inputId ||
        initialTurn !== undefined || event.disposition !== "rejected") return;
    finished = true;
    emit("rejected", "", true);
  });
  pi.on("before_agent_start", (event, ctx) => {
    if (!activeSession(ctx) || event.preview) return;
    if (initialTurn !== undefined) {
      activeTurn = nextToolTurn = undefined;
      return;
    }
    if (armed || event.trigger !== "prompt" || !matchesPrompt(event.prompt ?? "")) {
      disabled = true;
      return;
    }
    armed = true;
  });
  pi.on("turn_start", (event, ctx) => {
    const turn = event.turnIndex;
    if (!activeSession(ctx) || !armed || turn === undefined || !Number.isSafeInteger(turn) || turn < 0) return;
    if (initialTurn === undefined) {
      initialTurn = turn;
      activeTurn = turn;
      emit("bind");
    } else if (nextToolTurn === turn) {
      activeTurn = turn;
      nextToolTurn = undefined;
    }
  });
  pi.on("message_update", (event, ctx) => {
    const update = event.assistantMessageEvent;
    if (activeSession(ctx) && activeTurn !== undefined &&
        event.message?.role === "assistant" && update?.type === "text_end" && update.content) {
      emit("progress", bounded(update.content).text);
    }
  });
  pi.on("message_start", (event, ctx) => {
    if (activeSession(ctx) && !terminalProgress && event.message?.role === "custom" &&
        ["session_control_delivery", "stelae-followup"].includes(event.message.customType ?? "")) {
      metadataAttributable = false;
    }
  });
  const onTurnEnd = (event: Event, ctx: Context) => {
    if (!activeSession(ctx) || activeTurn === undefined ||
        event.turnIndex !== activeTurn || event.message?.role !== "assistant") return;
    const turn = activeTurn;
    activeTurn = undefined;
    if (event.message.stopReason === "toolUse") {
      if (progressAttributable) progress.append(event.message.content ?? []);
      nextToolTurn = turn + 1;
      return;
    }
    const content = bounded((event.message.content ?? [])
      .filter((item) => item.type === "text").map((item) => item.text ?? "").join("\n"));
    outcome = { ...content, failed: !["stop", "length"].includes(event.message.stopReason ?? "") ||
      !content.text.trim() };
    terminalProgress = progress;
    executionMetadata = metadataAttributable && progressAttributable && !outcome.failed
      ? terminalMetadata(event.message) : undefined;
  };
  pi.on("agent_settled", (event, ctx) => {
    if (!activeSession(ctx) || initialTurn === undefined) return;
    finished = true;
    emit("settled", outcome.text, outcome.failed || Boolean(event.fallbackExhausted), outcome.clipped);
  });
  registerFollowup(pi, {
    python, script, target, request, token, pane,
    active: (ctx) => !disabled && initialTurn !== undefined && ctx.sessionManager.getSessionId() === session,
    originalFinished: () => finished,
    followupObserved: () => {
      if (!finished && !terminalProgress) {
        progressAttributable = false;
        progress.gap = true;
      }
    },
    bounded,
  });
  // Observe delivery boundaries before attributing assistant blocks to the original input.
  pi.on("turn_end", onTurnEnd);
}
