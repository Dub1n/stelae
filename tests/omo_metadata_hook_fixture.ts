import settled, { type API, type Context, type Event } from "../stelae_lib/omo_jobs/settled.ts";

const handlers = new Map<string, Parameters<API["on"]>[1][]>();
settled({
  on: (name, handler) => { handlers.set(name, [...(handlers.get(name) ?? []), handler]); },
  sendMessage: () => { throw new Error("fixture must not admit input"); },
});
const ctx: Context = {
  isIdle: () => false,
  sessionManager: { getSessionId: () => "fixture-session", getBranch: async () => [] },
};
const fire = async (type: string, event: Event = {}) => {
  for (const run of handlers.get(type) ?? []) await run(event, ctx);
};
const assistant = (text: string, responseModel: string, stopReason = "stop") => ({
  role: "assistant", provider: "fixture-provider", stopReason, responseModel,
  content: [{ type: "text", text }],
});
await fire("session_start", { reason: "startup" });
await fire("input", { text: "fixture only", inputId: "fixture-input" });
await fire("before_agent_start", { prompt: "fixture only", trigger: "prompt" });
await fire("turn_start", { turnIndex: 2 });
await fire("turn_end", { turnIndex: 2, message: assistant("thinking aloud", "tool-model", "toolUse") });
await fire("turn_start", { turnIndex: 3 });
if (Bun.argv[2] === "combined") {
  await fire("message_start", { message: {
    role: "custom", customType: "session_control_delivery", details: { delivery_id: "separate-delivery" },
  } });
}
await fire("turn_end", { turnIndex: 3, message: assistant("original answer", "terminal-model") });
await fire("turn_start", { turnIndex: 4 });
await fire("turn_end", { turnIndex: 4, message: assistant("later answer", "unrelated-model") });
await fire("agent_settled");
await fire("session_shutdown");
