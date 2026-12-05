import { expect, jest, test } from "bun:test";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { registerFollowup } from "../stelae_lib/omo_jobs/followup_hook.ts";
import { ProgressTail } from "../stelae_lib/omo_jobs/progress.ts";
import type { API, Context, Draft, Event } from "../stelae_lib/omo_jobs/settled.ts";

test("boundary claim waits for persisted marker and distinguishes reset turn indexes", async () => {
  const target = mkdtempSync(join(tmpdir(), "stelae-boundary-fixture-"));
  const handlers = new Map<string, Parameters<API["on"]>[1]>();
  const branch: unknown[] = [];
  const ctx: Context = {
    isIdle: () => false,
    sessionManager: { getSessionId: () => "session", getBranch: () => branch },
  };
  const events: unknown[] = [];
  const input = [
    { send_id: "first", message: "identical" },
    { send_id: "second", message: "identical" },
  ];
  let originalFinished = false;
  registerFollowup({
    on: (name, handler) => { handlers.set(name, handler); },
    sendMessage: () => { throw new Error("busy session must not call idle input"); },
  }, {
    python: "/fixture/python", script: "/fixture/script", target, request: "request-id",
    token: "fixture", pane: "fixture", active: () => true, originalFinished: () => originalFinished,
    bounded: (text) => ({ text, clipped: false }),
  }, (_ctx, action, data) => {
    if (action === "claim_boundary") return { pending: input.shift() };
    events.push([action, data]);
    return { applied: true };
  });
  const emit = (name: string, event: Event = {}) => handlers.get(name)?.(event, ctx);
  const end = (turnIndex: number, stopReason: string, text: string) => emit("turn_end", {
    turnIndex, outcome: "completed",
    message: { role: "assistant", stopReason, provider: "fixture-provider", responseModel: "fixture-actual",
      content: [{ type: "text", text }] },
  });
  const persist = (result: void | { entries: Draft[]; continue: true }) => {
    expect(result?.continue).toBe(true);
    branch.push(...(result?.entries ?? []));
  };
  try {
    await emit("turn_start", { turnIndex: 0 });
    expect(await end(0, "stop", "original reply")).toBeUndefined();
    originalFinished = true;
    await emit("turn_start", { turnIndex: 0 });
    persist(await end(0, "toolUse", "unrelated before the first send applied"));
    expect(events).toEqual([]);
    await emit("turn_start", { turnIndex: 1 });
    persist(await end(1, "stop", "first reply"));
    await emit("turn_start", { turnIndex: 0 });
    expect(await end(0, "stop", "second reply")).toBeUndefined();
    expect(events).toEqual([
      ["applied", { send_id: "first", turn_id: 2 }],
      ["settled", { send_id: "first", turn_id: 2, text: "first reply", clipped: false, failed: false,
        metadata: { provider: "fixture-provider", model: "fixture-actual" },
        progress_tail: { blocks: [], gap: false, truncated: false } }],
      ["applied", { send_id: "second", turn_id: 3 }],
      ["settled", { send_id: "second", turn_id: 3, text: "second reply", clipped: false, failed: false,
        metadata: { provider: "fixture-provider", model: "fixture-actual" },
        progress_tail: { blocks: [], gap: false, truncated: false } }],
    ]);
  } finally {
    emit("session_shutdown");
    rmSync(target, { recursive: true });
  }
});

test("the idle wake starts a send only after the original settles", async () => {
  const target = mkdtempSync(join(tmpdir(), "stelae-idle-fixture-"));
  const handlers = new Map<string, Parameters<API["on"]>[1]>();
  const ctx: Context = {
    isIdle: () => true,
    sessionManager: { getSessionId: () => "session", getBranch: () => [] },
  };
  let finished = false;
  let claims = 0;
  let sent: Omit<Draft, "type"> | undefined;
  registerFollowup({
    on: (name, handler) => { handlers.set(name, handler); },
    sendMessage: (message, options) => {
      expect(options.triggerTurn).toBe(true);
      sent = message;
    },
  }, {
    python: "/fixture/python", script: "/fixture/script", target, request: "request-id",
    token: "fixture", pane: "fixture", active: () => true, originalFinished: () => finished,
    bounded: (text) => ({ text, clipped: false }),
  }, () => {
    claims += 1;
    return { pending: { send_id: "idle-id", message: "after reply" } };
  });
  try {
    handlers.get("session_start")?.({}, ctx);
    handlers.get("agent_settled")?.({}, ctx);
    await Bun.sleep(80);
    expect(claims).toBe(0);
    finished = true;
    handlers.get("agent_settled")?.({}, ctx);
    await Bun.sleep(80);
    expect(claims).toBe(1);
    expect(sent).toEqual({
      customType: "stelae-followup", content: "after reply", display: true,
      details: { stelae_send_id: "idle-id" },
    });
  } finally {
    handlers.get("session_shutdown")?.({}, ctx);
    rmSync(target, { recursive: true });
  }
});

test("resume waits for an asynchronous branch before claiming and preserves the turn on retry", async () => {
  const target = mkdtempSync(join(tmpdir(), "stelae-resume-fixture-"));
  const handlers = new Map<string, Parameters<API["on"]>[1]>();
  const branch: unknown[] = [];
  const initialBranch = Promise.withResolvers<readonly unknown[]>();
  let firstRead = true;
  const ctx: Context = {
    cwd: "/fixture/cwd",
    agentDir: "/fixture/agent",
    isIdle: () => true,
    sessionManager: {
      getSessionId: () => "resumed-session",
      getBranch: () => {
        if (!firstRead) return Promise.resolve([...branch]);
        firstRead = false;
        return initialBranch.promise;
      },
    },
  };
  const events: Array<{ action: string; data?: Record<string, unknown> }> = [];
  let pending: { send_id: string; message: string } | undefined = {
    send_id: "resumed-send", message: "continue the saved assignment",
  };
  let sent: Omit<Draft, "type"> | undefined;
  let lostAppliedReply = false;
  jest.useFakeTimers();
  registerFollowup({
    on: (name, handler) => { handlers.set(name, handler); },
    sendMessage: (message, options) => {
      expect(options.triggerTurn).toBe(true);
      sent = message;
    },
  }, {
    python: "/fixture/python", script: "/fixture/script", target, request: "request-id",
    token: "fixture", pane: "fixture", active: () => true, originalFinished: () => true,
    bounded: (text) => ({ text, clipped: false }),
    resume: { sessionId: "resumed-session", turnHighWater: 41 },
  }, (_ctx, action, data) => {
    events.push({ action, data });
    if (action === "claim_boundary" && pending) {
      const claimed = pending;
      pending = undefined;
      return { pending: claimed };
    }
    if (action === "applied") {
      if (lostAppliedReply) return { applied: true };
      lostAppliedReply = true;
    }
    return action === "settled" ? { settled: true } : undefined;
  });
  const emit = (name: string, event: Event = {}) => handlers.get(name)?.(event, ctx);
  try {
    const startup = emit("session_start", { reason: "startup" });
    jest.advanceTimersByTime(50);
    expect(events).toEqual([]);
    expect(sent).toBeUndefined();
    initialBranch.resolve([{
      type: "custom_message", customType: "session_control_delivery", details: { delivery_id: "old-native" },
    }]);
    branch.push(...await initialBranch.promise);
    await startup;
    jest.advanceTimersByTime(50);
    expect(sent).toEqual({
      customType: "stelae-followup", content: "continue the saved assignment", display: true,
      details: { stelae_send_id: "resumed-send" },
    });
    branch.push({ type: "custom_message", customType: "stelae-followup", content: "continue the saved assignment",
      display: true,
      details: { stelae_send_id: "resumed-send" } } satisfies Draft);
    await emit("turn_start", { turnIndex: 0 });
    await emit("turn_end", { turnIndex: 0, outcome: "completed",
      message: { role: "assistant", stopReason: "stop", content: [{ type: "text", text: "resumed reply" }] } });
    expect(events.filter(({ action }) => ["ready", "applied", "settled"].includes(action))).toEqual([
      { action: "ready", data: { worker_pid: process.pid, cwd: "/fixture/cwd", agent_dir: "/fixture/agent" } },
      { action: "applied", data: { send_id: "resumed-send", turn_id: 42 } },
      { action: "applied", data: { send_id: "resumed-send", turn_id: 42 } },
      { action: "settled", data: { send_id: "resumed-send", turn_id: 42, text: "resumed reply", clipped: false, failed: false,
        progress_tail: { blocks: [], gap: false, truncated: false } } },
    ]);
    expect(events.some(({ action }) => action === "native_settled")).toBe(false);
  } finally {
    emit("session_shutdown");
    jest.useRealTimers();
    rmSync(target, { recursive: true });
  }
});

test("resume receiver stays disabled after its session identity changes", async () => {
  const target = mkdtempSync(join(tmpdir(), "stelae-resume-session-fixture-"));
  const handlers = new Map<string, Parameters<API["on"]>[1]>();
  const branch: unknown[] = [];
  let sessionId = "resumed-session";
  const ctx: Context = {
    cwd: "/fixture/cwd",
    agentDir: "/fixture/agent",
    isIdle: () => false,
    sessionManager: { getSessionId: () => sessionId, getBranch: () => branch },
  };
  const events: Array<{ action: string; data?: Record<string, unknown> }> = [];
  registerFollowup({
    on: (name, handler) => { handlers.set(name, handler); },
    sendMessage: () => { throw new Error("a changed session must not receive a follow-up"); },
  }, {
    python: "/fixture/python", script: "/fixture/script", target, request: "request-id",
    token: "fixture", pane: "fixture", active: () => true, originalFinished: () => true,
    bounded: (text) => ({ text, clipped: false }),
    resume: { sessionId: "resumed-session", turnHighWater: 8 },
  }, (_ctx, action, data) => {
    events.push({ action, data });
    return undefined;
  });
  const emit = (name: string, event: Event = {}) => handlers.get(name)?.(event, ctx);
  try {
    await emit("session_start", { reason: "startup" });
    sessionId = "different-session";
    await emit("turn_start", { turnIndex: 0 });
    sessionId = "resumed-session";
    await emit("turn_start", { turnIndex: 0 });
    expect(events).toEqual([
      { action: "ready", data: { worker_pid: process.pid, cwd: "/fixture/cwd", agent_dir: "/fixture/agent" } },
    ]);
  } finally {
    emit("session_shutdown");
    rmSync(target, { recursive: true });
  }
});

test("a fast native reply is reconciled after its receipt without using message text", async () => {
  const target = mkdtempSync(join(tmpdir(), "stelae-native-fixture-"));
  const handlers = new Map<string, Parameters<API["on"]>[1]>();
  const branch: unknown[] = [];
  const ctx: Context = {
    isIdle: () => false,
    sessionManager: { getSessionId: () => "session", getBranch: () => branch },
  };
  let receiptArrived = false;
  const observations: unknown[] = [];
  registerFollowup({
    on: (name, handler) => { handlers.set(name, handler); },
    sendMessage: () => { throw new Error("native receipt lookup must not send input"); },
  }, {
    python: "/fixture/python", script: "/fixture/script", target, request: "request-id",
    token: "fixture", pane: "fixture", active: () => true, originalFinished: () => true,
    bounded: (text) => ({ text, clipped: false }),
  }, (_ctx, action, data) => {
    if (action !== "native_settled") return undefined;
    observations.push(data);
    return { settled: receiptArrived };
  });
  const emit = (name: string, event: Event = {}) => handlers.get(name)?.(event, ctx);
  try {
    await emit("turn_start", { turnIndex: 0 });
    await emit("turn_start", { turnIndex: 0 });
    branch.push({ type: "custom_message", customType: "session_control_delivery",
      details: { delivery_id: "native-id" } });
    await emit("turn_end", { turnIndex: 0, outcome: "completed",
      message: { role: "assistant", stopReason: "stop", provider: "fixture-provider", responseModel: "fixture-actual",
        content: [{ type: "text", text: "reply" }] } });
    expect(observations).toHaveLength(1);
    receiptArrived = true;
    emit("agent_settled");
    await Bun.sleep(80);
    expect(observations).toEqual([
      { delivery_id: "native-id", turn_id: 1, text: "reply", clipped: false, failed: false,
        progress_tail: { blocks: [], gap: true, truncated: false } },
      { delivery_id: "native-id", turn_id: 1, text: "reply", clipped: false, failed: false,
        progress_tail: { blocks: [], gap: true, truncated: false } },
    ]);
    emit("agent_settled");
    await Bun.sleep(80);
    expect(observations).toHaveLength(2);
  } finally {
    emit("session_shutdown");
    rmSync(target, { recursive: true });
  }
});

test("progress is a bounded suffix of text blocks, not raw assistant content", () => {
  const tail = new ProgressTail();
  tail.append([
    ...["oldest", "older", "recent", "newest"].map((text) => ({ type: "text", text })),
    { type: "thinking", text: "PRIVATE_REASONING" },
    { type: "toolCall", text: "RAW_TOOL" },
  ]);
  expect(tail.blocks).toEqual(["older", "recent", "newest"]);
  expect(tail.gap).toBe(true);
  expect(tail.truncated).toBe(false);
  tail.append([{ type: "text", text: "a" + "😀".repeat(768) }]);
  expect(tail.blocks).toEqual(["a" + "😀".repeat(767)]);
  expect(tail.truncated).toBe(true);
});
