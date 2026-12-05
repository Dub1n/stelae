// Runs only inside the exact approved job; normal delivery uses a boundary draft, never native auto.
import { spawnSync } from "node:child_process";
import { watchFile, unwatchFile } from "node:fs";
import { join } from "node:path";
import type { API, Branch, Context, Draft } from "./settled.ts";
import { ProgressTail } from "./progress.ts";
import { terminalMetadata, type AssistantMetadata } from "./assistant_metadata.ts";

const kind = "stelae-followup";
type Input = { send_id: string; message: string; mode?: string; expected_turn?: number };
type WorkerCall = (ctx: Context, action: string, data?: Record<string, unknown>) => {
  pending?: Partial<Input> | null; applied?: boolean; settled?: boolean;
} | undefined;
type NativeObservation = { turn_id: number; text: string; failed: boolean; clipped: boolean;
  progress_tail: ProgressTail; metadata?: AssistantMetadata };
type BoundaryTurn = { id: number; latest: number; sendId: string; applied: boolean };
type BoundaryReceipt = { turn: BoundaryTurn; result: NativeObservation; retries: number };
type Setup = {
  python: string; script: string; target: string; request: string; token: string; pane: string;
  active(ctx: Context): boolean;
  originalFinished(): boolean;
  followupObserved?(): void;
  bounded(text: string): { text: string; clipped: boolean };
  resume?: { sessionId: string; turnHighWater: number };
};

function hasInput(branch: Branch, id: string): boolean {
  return branch.some((entry) => {
    if (!entry || typeof entry !== "object") return false;
    const value = entry as Partial<Draft>;
    return value.type === "custom_message" && value.customType === kind && value.details?.stelae_send_id === id;
  });
}

function draft(input: Input): Draft {
  return { type: "custom_message", customType: kind, content: input.message, display: true,
    details: { stelae_send_id: input.send_id } };
}

function nativeIds(branch: Branch): string[] {
  return branch.flatMap((entry) => {
    if (typeof entry !== "object" || entry === null) return [];
    const value = entry as { type?: string; customType?: string; details?: { delivery_id?: unknown } };
    const id = value.details?.delivery_id;
    return value.type === "custom_message" && value.customType === "session_control_delivery" &&
      typeof id === "string" ? [id] : [];
  });
}

export function registerFollowup(pi: API, setup: Setup, workerCall?: WorkerCall): void {
  const { python, script, target, request, token, pane } = setup;
  const database = join(target, "mailbox.sqlite");
  let waiting: Input | undefined;
  let running: BoundaryTurn | undefined;
  let pendingBoundary: BoundaryReceipt | undefined;
  let context: Context | undefined;
  let watching = false;
  // The engine's turnIndex resets on every agent_start; this counter belongs to the launch.
  let turnSequence: number | undefined;
  let startupSession: string | undefined;
  let disabled = false;
  let stopped = false;
  let branchReads = 0;
  let wakeDeferred = false;
  let activeTurn: number | undefined;
  const seenNative = new Set<string>();
  const pendingNative = new Map<string, NativeObservation>();
  let nativeTurn: { id: number; deliveries: Map<string, boolean> } | undefined;
  let progress = new ProgressTail();
  let idleWake: ReturnType<typeof setTimeout> | undefined;
  const active = (ctx: Context) => {
    if (stopped) return false;
    if (setup.resume) {
      if (disabled || startupSession === undefined) return false;
      if (ctx.sessionManager.getSessionId() !== startupSession) {
        disabled = true;
        return false;
      }
    }
    return setup.active(ctx);
  };
  const readBranch = async (ctx: Context): Promise<Branch> => {
    branchReads += 1;
    try {
      return await ctx.sessionManager.getBranch();
    } finally {
      branchReads -= 1;
      if (!branchReads && wakeDeferred && !stopped) {
        wakeDeferred = false;
        scheduleWake();
      }
    }
  };
  const startWatching = (ctx: Context, branch: Branch) => {
    if (watching) return;
    for (const id of nativeIds(branch)) seenNative.add(id);
    if (ctx.cwd && ctx.agentDir) call(ctx, "ready", { worker_pid: process.pid, cwd: ctx.cwd, agent_dir: ctx.agentDir });
    watchFile(database, { interval: 500, persistent: false }, wake);
    watching = true;
  };
  const call: WorkerCall = workerCall ?? ((ctx, action, data = {}) => {
    const response = spawnSync(python, ["-E", script, "followup-worker", target, request], {
      env: process.env, input: JSON.stringify({ action, token, pane_id: pane,
        session_id: ctx.sessionManager.getSessionId(), ...data }),
      encoding: "utf8", timeout: 3000, maxBuffer: 16_384, stdio: ["pipe", "pipe", "ignore"],
    });
    if (response.error || response.status !== 0) return undefined;
    try { return JSON.parse(response.stdout); } catch { return undefined; }
  });
  const claim = (ctx: Context): Input | undefined => {
    if (waiting || running || pendingBoundary || !active(ctx) || ctx.engineTurnsHeld?.()) return undefined;
    const pending = call(ctx, "claim_boundary")?.pending;
    if (typeof pending?.send_id === "string" && typeof pending.message === "string") {
      return { send_id: pending.send_id, message: pending.message };
    }
    return undefined;
  };
  const collectNative = (branch: Branch, id: number, beforeGeneration: boolean) => {
    let added = false;
    for (const delivery of nativeIds(branch)) {
      if (seenNative.has(delivery)) continue;
      seenNative.add(delivery);
      nativeTurn ??= { id, deliveries: new Map() };
      nativeTurn.deliveries.set(delivery, beforeGeneration);
      added = true;
    }
    if (added) setup.followupObserved?.();
    return added;
  };
  const flushNative = (ctx: Context) => {
    if (!active(ctx)) return;
    for (const [delivery_id, result] of pendingNative) {
      if (call(ctx, "native_settled", { delivery_id, ...result })?.settled === true) {
        pendingNative.delete(delivery_id);
      }
    }
  };
  const flushBoundary = (ctx: Context) => {
    const boundary = pendingBoundary;
    if (!boundary || !active(ctx)) return;
    const { turn, result } = boundary;
    if (!turn.applied) {
      const applied = call(ctx, "applied", { send_id: turn.sendId, turn_id: turn.id })?.applied;
      if (applied === false) {
        pendingBoundary = undefined;
        return;
      }
      turn.applied = applied === true;
    }
    if ((turn.applied && call(ctx, "settled", { ...result, send_id: turn.sendId }) !== undefined) ||
        ++boundary.retries >= 6) {
      pendingBoundary = undefined;
    } else {
      scheduleWake(250);
    }
  };
  const drainControl = (ctx: Context) => {
    const engine = pi.session;
    if (!active(ctx) || !engine || typeof engine.admitExternalMessage !== "function" ||
        typeof engine.admissionGate !== "function") return;
    const input = call(ctx, "claim_control")?.pending;
    if (typeof input?.send_id !== "string" || typeof input.message !== "string") return;
    let status = "not_confirmed";
    try {
      const steer = input.mode === "steer";
      const gate = engine.admissionGate();
      if (steer && input.expected_turn !== gate.turn_epoch) status = "turn_conflict";
      else if (steer && (ctx.isIdle() || ctx.engineTurnsHeld?.())) status = "not_steerable";
      else if (gate.can_admit === false) status = "held_draft";
      else if (steer || input.mode === "queue") {
        const outcome = engine.admitExternalMessage({
          delivery_id: input.send_id, text: input.message, deliverAs: steer ? "steer" : "followUp",
          ...(steer ? { expected_turn_id: input.expected_turn } : {}),
        }).kind;
        if (["started", "steered", "already_admitted"].includes(outcome)) status = "admitted";
        else if (["queued", "held_draft", "turn_conflict"].includes(outcome)) status = outcome;
      }
    } catch { /* A private receipt may report uncertainty, never application. */ }
    call(ctx, "control_outcome", { send_id: input.send_id, status });
  };
  const wake = () => {
    const ctx = context;
    if (!ctx) return;
    if (branchReads) {
      wakeDeferred = true;
      return;
    }
    // Native send receipts can arrive after a very fast reply. Keep observations in
    // memory and retry on mailbox changes instead of matching by text or time.
    flushBoundary(ctx);
    flushNative(ctx);
    drainControl(ctx);
    if (!setup.originalFinished() || !ctx.isIdle()) return;
    const input = claim(ctx);
    if (input) {
      waiting = input;
      const { type: _type, ...message } = draft(input);
      pi.sendMessage(message, { triggerTurn: true });
    }
  };
  const scheduleWake = (delay = 50) => {
    if (idleWake) clearTimeout(idleWake);
    idleWake = setTimeout(wake, delay);
    idleWake.unref();
  };
  pi.on("session_start", async (event, ctx) => {
    context = ctx;
    if (!setup.resume) return;
    if (event.reason !== "startup" || ctx.sessionManager.getSessionId() !== setup.resume.sessionId) {
      disabled = true;
      return;
    }
    startupSession = setup.resume.sessionId;
    turnSequence = setup.resume.turnHighWater;
    const branch = await readBranch(ctx);
    if (!active(ctx)) return;
    startWatching(ctx, branch);
    scheduleWake();
  });
  pi.on("session_shutdown", () => {
    if (context && active(context)) call(context, "shutdown");
    stopped = true;
    context = undefined;
    if (idleWake) clearTimeout(idleWake);
    if (watching) unwatchFile(database, wake);
  });
  pi.on("turn_start", async (event, ctx) => {
    const id = event.turnIndex;
    if (!active(ctx) || id === undefined || !Number.isSafeInteger(id) || id < 0) return;
    activeTurn = id;
    turnSequence = turnSequence === undefined ? id : turnSequence + 1;
    const sequence = turnSequence;
    context = ctx;
    const branch = await readBranch(ctx);
    if (!active(ctx) || activeTurn !== id || turnSequence !== sequence) return;
    startWatching(ctx, branch);
    if (waiting && hasInput(branch, waiting.send_id)) {
      const applied = call(ctx, "applied", { send_id: waiting.send_id, turn_id: sequence })?.applied;
      if (applied !== false) {
        running = { id: sequence, latest: id, sendId: waiting.send_id, applied: applied === true };
        progress = new ProgressTail();
        setup.followupObserved?.();
      }
      waiting = undefined;
    } else if (running) {
      running.latest = id;
    }
    if (collectNative(branch, running?.id ?? sequence, true)) {
      const gap = progress.gap || progress.blocks.length > 0;
      progress = new ProgressTail();
      progress.gap = gap;
    }
  });
  pi.on("turn_end", async (event, ctx) => {
    if (!active(ctx) || activeTurn === undefined || activeTurn !== event.turnIndex ||
        event.message?.role !== "assistant") return;
    const sequence = turnSequence;
    const branch = await readBranch(ctx);
    if (!active(ctx) || activeTurn !== event.turnIndex || turnSequence !== sequence) return;
    activeTurn = undefined;
    const stop = event.message.stopReason;
    if (sequence !== undefined && collectNative(branch, running?.id ?? sequence, false)) {
      // A delivery first observed after generation began cannot own that generation's text.
      progress = new ProgressTail();
      progress.gap = true;
    } else if (stop === "toolUse" && (running || nativeTurn)) {
      progress.append(event.message.content ?? []);
    }
    if (stop !== "toolUse" && (running || nativeTurn)) {
      const runningId = running?.id;
      const result = setup.bounded((event.message.content ?? [])
        .filter((part) => part.type === "text").map((part) => part.text ?? "").join("\n"));
      const failed = !["stop", "length"].includes(stop ?? "");
      const metadata = result.text.trim() ? terminalMetadata(event.message) : undefined;
      if (running && running.latest === event.turnIndex) {
        pendingBoundary = { turn: running, result: { turn_id: running.id, ...result, failed, progress_tail: progress,
          ...(metadata ? { metadata } : {}) },
          retries: 0 };
        running = undefined;
        flushBoundary(ctx);
      }
      if (nativeTurn) {
        const nativeProgress = nativeTurn.id === runningId || runningId === undefined
          ? progress : Object.assign(new ProgressTail(), { gap: true });
        for (const [id, observedBeforeGeneration] of nativeTurn.deliveries) {
          if (pendingNative.size >= 16) pendingNative.delete(pendingNative.keys().next().value!);
          pendingNative.set(id, { turn_id: nativeTurn.id, ...result, failed, progress_tail: nativeProgress,
            ...(metadata && observedBeforeGeneration ? { metadata } : {}) });
        }
        nativeTurn = undefined;
        flushNative(ctx);
      }
      progress = new ProgressTail();
    }
    // Do not insert after the original answer but before its settlement. The idle wake will
    // start that send after the original result and outbox have been committed.
    if (event.outcome !== "completed" || (stop !== "toolUse" && !setup.originalFinished())) return;
    const input = claim(ctx);
    if (input) {
      waiting = input;
      return { entries: [draft(input)], continue: true };
    }
  });
  pi.on("agent_settled", (_event, ctx) => {
    if (!active(ctx)) return;
    activeTurn = undefined;
    progress = new ProgressTail();
    context = ctx;
    scheduleWake();
  });
}
