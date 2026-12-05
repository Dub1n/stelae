// Project only fields from the terminal AssistantMessage consumed by the receipt.
export type AssistantEvidence = {
  readonly role?: string;
  readonly stopReason?: string;
  readonly failureSource?: unknown;
  readonly provider?: unknown;
  readonly responseModel?: unknown;
  readonly api?: unknown;
  readonly usage?: { readonly totalTokens?: unknown };
};

export type AssistantMetadata = {
  readonly provider: string;
  readonly model?: string;
  readonly usage?: { readonly total_tokens: number };
};

function identifier(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= 128 &&
    /^[A-Za-z0-9]/.test(value) && !/[^A-Za-z0-9._-]/.test(value);
}

export function terminalMetadata(message: AssistantEvidence): AssistantMetadata | undefined {
  if (message.role !== "assistant" || (message.stopReason !== "stop" && message.stopReason !== "length") ||
      message.failureSource === "local") return undefined;
  const { provider, responseModel, api } = message;
  if (!identifier(provider) || (responseModel != null && !identifier(responseModel))) return undefined;
  // message.model is normally the adapter's requested model and is not response evidence.
  const identity = { provider, ...(responseModel == null ? {} : { model: responseModel }) };
  const total = message.usage?.totalTokens;
  // This adapter uses the provider's terminal total; zero is also its missing-usage sentinel.
  if (provider === "chatgpt-subscription" && api === "openai-codex-responses" &&
      typeof total === "number" && Number.isSafeInteger(total) && total > 0) {
    return { ...identity, usage: { total_tokens: total } };
  }
  return identity;
}
