import { bounded } from "./settled.ts";
import type { API, Context } from "./settled.ts";
import { registerFollowup } from "./followup_hook.ts";

class ResumeHookError extends Error {}

export default function stelaeResume(pi: API): void {
  const {
    STELAE_OMO_PYTHON: python, STELAE_OMO_SCRIPT: script, STELAE_OMO_TARGET: target,
    STELAE_OMO_REQUEST: request, STELAE_OMO_TOKEN: token, HERDR_PANE_ID: pane,
    STELAE_OMO_RESUME_SESSION: sessionId, STELAE_OMO_RESUME_TURN: highWaterText,
  } = process.env;
  const turnHighWater = Number(highWaterText);
  if (!python || !script || !target || !request || !token || !pane || !sessionId ||
      !python.startsWith("/") || !script.startsWith("/") || !target.startsWith("/") ||
      !highWaterText || !/^\d+$/.test(highWaterText) ||
      !Number.isSafeInteger(turnHighWater) || turnHighWater < 0 ||
      turnHighWater >= Number.MAX_SAFE_INTEGER) {
    throw new ResumeHookError("OmO resume environment is incomplete");
  }
  let started = false;
  let disabled = false;
  pi.on("session_start", (event, ctx) => {
    if (started || event.reason !== "startup" || ctx.sessionManager.getSessionId() !== sessionId) {
      disabled = true;
      return;
    }
    started = true;
  });
  const active = (ctx: Context) => !disabled && started &&
    ctx.sessionManager.getSessionId() === sessionId;
  registerFollowup(pi, {
    python, script, target, request, token, pane, active,
    originalFinished: () => true,
    bounded,
    resume: { sessionId, turnHighWater },
  });
}
