import { expect, test } from "bun:test";
import { terminalMetadata } from "../stelae_lib/omo_jobs/assistant_metadata.ts";

const terminal = {
  role: "assistant",
  stopReason: "stop",
  api: "openai-codex-responses",
  provider: "chatgpt-subscription",
  model: "configured-model",
};

test("projects only provider-attested model and terminal provider usage", () => {
  const usage = { totalTokens: 23, cost: { total: 2 } };
  expect(terminalMetadata({ ...terminal, responseModel: "observed-model", usage })).toEqual({
    provider: "chatgpt-subscription", model: "observed-model", usage: { total_tokens: 23 },
  });
});

test.each([[0], [-4], [2.5], ["23"], [NaN], [Number.MAX_SAFE_INTEGER + 1]])(
  "does not promote requested model or ambiguous usage %p",
  (totalTokens) => {
    expect(terminalMetadata({ ...terminal, usage: { totalTokens } })).toEqual({
      provider: "chatgpt-subscription",
    });
  },
);

test("does not trust metering from an unverified adapter", () => {
  expect(terminalMetadata({ ...terminal, api: "unknown-api", usage: { totalTokens: 23 } })).toEqual({
    provider: "chatgpt-subscription",
  });
});

test.each(["toolUse", "error", "aborted"])("does not report metadata for %s", (stopReason) => {
  expect(terminalMetadata({ ...terminal, stopReason, responseModel: "candidate" })).toBeUndefined();
});
