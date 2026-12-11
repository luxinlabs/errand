import { useCallback, useEffect, useRef, useState } from "react";
import { applyShadowEvent, deliveryNote, newRehearsal, type RehearsalView } from "@/domain/shadowRun";
import type { Agent } from "@/domain/types";

/**
 * Rehearsals live only in this window: the trusted record (and the single-use
 * approval) is kept by the shadow-run CLI on this machine.
 */
export function useShadowRun({ onDelivered }: { onDelivered(agentId: string, note: string): Promise<void> }) {
  const [rehearsals, setRehearsals] = useState<RehearsalView[]>([]);
  const jobs = useRef(new Map<string, string>()); // jobId -> rehearsal key
  const onDeliveredRef = useRef(onDelivered); onDeliveredRef.current = onDelivered;
  const bridge = typeof window === "undefined" ? undefined : window.runtaCrew?.shadowRun;

  const update = useCallback((key: string, fn: (view: RehearsalView) => RehearsalView) => {
    setRehearsals((current) => current.map((view) => view.key === key ? fn(view) : view));
  }, []);

  useEffect(() => bridge?.onEvent((jobId, event) => {
    const key = jobs.current.get(jobId); if (!key) return;
    let delivered: RehearsalView | undefined;
    setRehearsals((current) => current.map((view) => {
      if (view.key !== key) return view;
      const next = applyShadowEvent(view, event);
      if (event.type === "delivered") delivered = next;
      return next;
    }));
    if (event.type === "exit") jobs.current.delete(jobId);
    if (event.type === "delivered") queueMicrotask(() => { if (delivered) void onDeliveredRef.current(delivered.agentId, deliveryNote(delivered)).catch(() => undefined); });
  }), [bridge]);

  const rehearse = useCallback(async (agent: Agent, prompt: string) => {
    const view = newRehearsal(agent.id, prompt);
    setRehearsals((current) => [...current, view]);
    if (!bridge) { update(view.key, (v) => ({ ...v, phase: "failed", error: "Shadow Run is only available in the Errand desktop app." })); return; }
    try {
      const { jobId } = await bridge.rehearse({ runtimeId: agent.computerId, prompt });
      jobs.current.set(jobId, view.key); update(view.key, (v) => ({ ...v, jobId }));
    } catch (reason) {
      update(view.key, (v) => ({ ...v, phase: "failed", error: reason instanceof Error ? reason.message : "Could not start the rehearsal" }));
    }
  }, [bridge, update]);

  const decide = useCallback(async (key: string, decision: "approve" | "reject") => {
    const view = rehearsals.find((item) => item.key === key);
    if (!bridge || !view?.rehearsal || view.phase !== "ready") return;
    update(key, (v) => ({ ...v, phase: decision === "approve" ? "delivering" : "rejecting", error: undefined }));
    try {
      const { jobId } = decision === "approve"
        ? await bridge.approve({ rehearsalId: view.rehearsal.id, digest: view.rehearsal.digest })
        : await bridge.reject({ rehearsalId: view.rehearsal.id });
      jobs.current.set(jobId, key);
    } catch (reason) {
      update(key, (v) => ({ ...v, phase: "ready", error: reason instanceof Error ? reason.message : "Could not record the decision" }));
    }
  }, [bridge, rehearsals, update]);

  const dismiss = useCallback((key: string) => setRehearsals((current) => current.filter((view) => view.key !== key)), []);

  return {
    rehearsals, available: Boolean(bridge), rehearse,
    approve: (key: string) => decide(key, "approve"), reject: (key: string) => decide(key, "reject"), dismiss,
  };
}
