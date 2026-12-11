import type { ShadowDeliveryReceipt, ShadowRehearsal, ShadowRunEvent, ShadowRunStep } from "@/shared/desktop";

export type RehearsalPhase = "rehearsing" | "ready" | "failed" | "delivering" | "delivered" | "rejecting" | "rejected";
export interface StepState { state: "running" | "done" | "failed"; seconds?: number; error?: string }
export interface RehearsalView {
  key: string; agentId: string; prompt: string; startedAt: string; phase: RehearsalPhase;
  jobId?: string; id?: string; steps: Partial<Record<ShadowRunStep, StepState>>;
  tools: Array<{ tool: string; subject: string }>; rehearsal?: ShadowRehearsal; receipts?: ShadowDeliveryReceipt[];
  error?: string; warnings: string[];
}

export const REHEARSAL_STEPS: Array<{ step: ShadowRunStep; label: string }> = [
  { step: "preflight", label: "Check the agent is idle" },
  { step: "checkpoint", label: "Freeze and checkpoint its computer" },
  { step: "fork", label: "Fork a shadow computer" },
  { step: "fence", label: "Fence the shadow's network" },
  { step: "recorder", label: "Start the effect recorder" },
  { step: "wake", label: "Wake the agent in the shadow" },
  { step: "rehearse", label: "Agent works in the shadow" },
  { step: "collect", label: "Collect recorded effects" },
  { step: "cleanup", label: "Discard the shadow" },
];

export function newRehearsal(agentId: string, prompt: string, key: string = crypto.randomUUID()): RehearsalView {
  return { key, agentId, prompt, startedAt: new Date().toISOString(), phase: "rehearsing", steps: {}, tools: [], warnings: [] };
}

export function applyShadowEvent(view: RehearsalView, event: ShadowRunEvent): RehearsalView {
  switch (event.type) {
    case "rehearsal_started": return { ...view, id: event.id };
    case "step": return { ...view, steps: { ...view.steps, [event.step]: { state: event.state, seconds: event.seconds, error: event.error } } };
    case "agent_tool": return { ...view, tools: [...view.tools, { tool: event.tool, subject: event.subject }].slice(-50) };
    case "rehearsal": {
      const ready = event.rehearsal.status === "ready";
      return { ...view, id: event.rehearsal.id, rehearsal: event.rehearsal, phase: ready ? "ready" : "failed", error: ready ? undefined : `The agent did not finish in the shadow (${event.rehearsal.agent.run_status ?? event.rehearsal.status}).` };
    }
    case "delivered": return { ...view, phase: "delivered", receipts: event.receipts };
    case "rejected": return { ...view, phase: "rejected" };
    case "warning": return { ...view, warnings: [...view.warnings, event.message] };
    case "error": return { ...view, error: event.message, phase: view.phase === "delivering" ? "ready" : view.phase === "rejecting" ? "ready" : "failed" };
    case "exit": {
      if (event.code === 0 || view.error) return view;
      const unfinished = view.phase === "rehearsing" || view.phase === "delivering" || view.phase === "rejecting";
      return unfinished ? { ...view, phase: view.phase === "rehearsing" ? "failed" : "ready", error: view.warnings.at(-1) ?? `Shadow Run exited with code ${event.code}` } : view;
    }
    default: return view;
  }
}

export const shortDigest = (digest: string) => `${digest.slice(0, 8)}…${digest.slice(-4)}`;

/** A record-only note for the real agent, so its history matches what was delivered. */
export function deliveryNote(view: RehearsalView): string {
  const receipts = view.receipts ?? [];
  const lines = receipts.map((receipt, index) => `${index + 1}. ${receipt.method} ${receipt.url} → ${receipt.status ?? receipt.error ?? "no response"}`);
  return [
    "[Shadow Run record — for your notes only, no action needed]",
    `The owner's request was rehearsed in a forked copy of this computer. The owner reviewed the exact outbound requests (digest ${view.rehearsal ? shortDigest(view.rehearsal.digest) : "n/a"}) and they were delivered once from this computer.`,
    receipts.length ? `Delivered:\n${lines.join("\n")}` : "Nothing needed to be delivered.",
    "Do not repeat these requests. Reply with one word: noted.",
  ].join("\n\n");
}
