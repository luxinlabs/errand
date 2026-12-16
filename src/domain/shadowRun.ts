import type { ShadowDeliveryReceipt, ShadowRehearsal, ShadowRisk, ShadowRunEvent, ShadowRunStep, ShadowState } from "@/shared/desktop";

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

const PHASE_OF_STATE: Record<ShadowState, RehearsalPhase> = {
  awaiting_approval: "ready", delivering: "delivering", delivered: "delivered", rejected: "rejected", failed: "failed",
};

/** A card for a record Shadow Run already holds: a rehearsal from an earlier window, or a proposal from another agent. */
export function fromStored(agentId: string, rehearsal: ShadowRehearsal): RehearsalView {
  return {
    key: rehearsal.id, agentId, id: rehearsal.id, prompt: rehearsal.prompt, rehearsal, receipts: rehearsal.receipts ?? undefined,
    startedAt: new Date(rehearsal.created_at * 1000).toISOString(), phase: PHASE_OF_STATE[rehearsal.state ?? "awaiting_approval"],
    steps: {}, tools: [], warnings: [],
  };
}

const IN_FLIGHT: ReadonlySet<RehearsalPhase> = new Set(["rehearsing", "delivering", "rejecting"]);

/**
 * Reconcile this window's cards with Shadow Run's store. The store is the record:
 * a decision made in the owner app (or another window) updates the card here.
 * Records still waiting for a decision are added if they are recent and not
 * test scenarios; finished ones only if this window already shows them, so old
 * history does not flood the chat. Shadow Run's own app lists everything.
 */
export const PENDING_MAX_AGE_MS = 24 * 60 * 60 * 1000;

export function mergeStored(current: RehearsalView[], agentId: string, stored: ShadowRehearsal[], now: number = Date.now()): RehearsalView[] {
  const byId = new Map(stored.map((rehearsal) => [rehearsal.id, rehearsal]));
  const shown = new Set(current.map((view) => view.id).filter(Boolean));
  const merged = current.map((view) => {
    const record = view.id ? byId.get(view.id) : undefined;
    if (!record || view.agentId !== agentId || IN_FLIGHT.has(view.phase)) return view;
    const next = fromStored(agentId, record);
    if (next.phase === view.phase && view.rehearsal?.state === record.state) return view;
    return { ...view, rehearsal: record, phase: next.phase, receipts: next.receipts ?? view.receipts };
  });
  const added = stored
    .filter((rehearsal) => !shown.has(rehearsal.id) && !rehearsal.staged && now - rehearsal.created_at * 1000 < PENDING_MAX_AGE_MS
      && (rehearsal.state === "awaiting_approval" || rehearsal.state === "delivering"))
    .sort((a, b) => a.created_at - b.created_at)
    .map((rehearsal) => fromStored(agentId, rehearsal));
  return added.length || merged.some((view, i) => view !== current[i]) ? [...merged, ...added] : current;
}

export interface RiskFinding extends ShadowRisk { host: string }

/** Every finding on the record, each with the host its data would go to ("" for the agent's own message). */
export function riskFindings(rehearsal: ShadowRehearsal | undefined): RiskFinding[] {
  if (!rehearsal) return [];
  return [
    ...rehearsal.summary.flatMap((effect) => (effect.risks ?? []).map((risk) => ({ ...risk, host: effect.host }))),
    ...(rehearsal.agent_risks ?? []).map((risk) => ({ ...risk, host: "" })),
  ];
}

/** Hosts in this record that have never received a delivery through Shadow Run. */
export function newHosts(rehearsal: ShadowRehearsal | undefined, deliveredHosts: readonly string[] | undefined): Set<string> {
  if (!rehearsal || !deliveredHosts) return new Set();
  const known = new Set(deliveredHosts);
  return new Set(rehearsal.summary.map((effect) => effect.host).filter((host) => !known.has(host)));
}

export const shortDigest = (digest: string) => `${digest.slice(0, 8)}…${digest.slice(-4)}`;

/** Whether the agent should get a delivery note: only for its own rehearsals, not for requests another agent proposed. */
export const needsDeliveryNote = (view: RehearsalView) => view.rehearsal?.kind !== "proposal";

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
