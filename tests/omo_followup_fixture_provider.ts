// No sockets or account credentials: the native runtime asks this in-process provider for replies.
import { fauxAssistantMessage, fauxProvider, fauxToolCall } from "@earendil-works/pi-ai";
import { existsSync, writeFileSync } from "node:fs";

export default function fixtureProvider(pi: {
  registerProvider: (provider: ReturnType<typeof fauxProvider>["provider"]) => void;
  session?: { admissionGate(): { turn_epoch: number } };
  on(name: string, fn: (event: unknown, ctx: { sessionManager: { getSessionId(): string } }) => void): void;
  registerTool(tool: {
    name: string; label: string; description: string; parameters: object;
    execute(): Promise<{ content: { type: "text"; text: string }[]; details: null }>;
  }): void;
}): void {
  const faux = fauxProvider({ provider: "stelae-fixture", models: [{ id: "offline-model" }] });
  const gate = process.env.STELAE_TEST_PROVIDER_GATE;
  const identity = process.env.STELAE_TEST_PROVIDER_ID;
  const toolGate = process.env.STELAE_TEST_PROVIDER_TOOL_GATE;
  const progress = process.env.STELAE_TEST_PROVIDER_PROGRESS;
  if (process.env.STELAE_TEST_PROVIDER_REOPEN === "1") {
    const response: Extract<Parameters<typeof faux.setResponses>[0][number], Function> = (context) => {
      const messages = JSON.stringify(context.messages);
      if (messages.includes("Reopened disposable follow-up.")) {
        return fauxAssistantMessage(messages.includes("Original disposable assignment.") &&
          messages.includes("First disposable follow-up.") ? "resumed with original history" : "history missing");
      }
      return fauxAssistantMessage("disposable reply");
    };
    faux.setResponses(Array.from({ length: 64 }, () => response));
    pi.registerProvider(faux.provider);
    return;
  }
  if (identity) {
    pi.on("session_start", (_event, ctx) => writeFileSync(identity, ctx.sessionManager.getSessionId()));
  }
  if (gate) {
    pi.on("turn_start", () => {
      if (!existsSync(`${gate}.epoch`)) writeFileSync(`${gate}.epoch`, String(pi.session?.admissionGate().turn_epoch));
    });
  }
  if (toolGate || progress) {
    pi.registerTool({
      name: "stelae_fixture_tool", label: "Offline fixture", description: "Returns a local fixture string.",
      parameters: { type: "object", properties: {}, additionalProperties: false },
      execute: async () => ({ content: [{ type: "text", text: "fixture tool result" }], details: null }),
    });
  }
  if (progress) {
    faux.setResponses([
      fauxAssistantMessage([{ type: "text", text: "FIRST_PROGRESS_ONLY" }, fauxToolCall("stelae_fixture_tool", {})],
        { stopReason: "toolUse" }),
      fauxAssistantMessage("original disposable reply"),
      fauxAssistantMessage([{ type: "text", text: "SECOND_PROGRESS_ONLY" }, fauxToolCall("stelae_fixture_tool", {})],
        { stopReason: "toolUse" }),
      fauxAssistantMessage("follow-up disposable reply"),
    ]);
    pi.registerProvider(faux.provider);
    return;
  }
  if (toolGate) {
    faux.setResponses([
      fauxAssistantMessage("original disposable reply"),
      async () => {
        writeFileSync(`${toolGate}.busy`, "");
        await waitForFile(toolGate);
        return fauxAssistantMessage(fauxToolCall("stelae_fixture_tool", {}), { stopReason: "toolUse" });
      },
      (context) => {
        if (!JSON.stringify(context.messages).includes("fixture follow-up")) {
          throw new Error("the normal input missed the tool boundary");
        }
        return fauxAssistantMessage("follow-up disposable reply");
      },
    ]);
    pi.registerProvider(faux.provider);
    return;
  }
  faux.setResponses([
    async () => {
      if (gate) {
        await waitForFile(gate);
      }
      return fauxAssistantMessage("original disposable reply");
    },
    fauxAssistantMessage("follow-up disposable reply"),
  ]);
  pi.registerProvider(faux.provider);
}

async function waitForFile(path: string): Promise<void> {
  const deadline = Date.now() + 20_000;
  while (!existsSync(path) && Date.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 25));
  if (!existsSync(path)) throw new Error("fixture provider gate was not released");
}
