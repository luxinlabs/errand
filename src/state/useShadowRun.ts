import { useCallback, useEffect, useRef, useState } from "react";
import { applyShadowEvent, deliveryNote, mergeStored, needsDeliveryNote, newRehearsal, type RehearsalView } from "@/domain/shadowRun";
import type { Agent } from "@/domain/types";

const SYNC_MS = 5000;

/**
 * Rehearsal cards for this window. The trusted record (and the single-use
 * approval) is kept by the shadow-run CLI on this machine; the cards are synced
 * from it, so pending decisions survive a reload, proposals from other agents
 * appear here, and decisions made in Shadow Run's own app are reflected.
 */
export function useShadowRun({ agent, onDelivered }: { agent?: Agent; onDelivered(agentId: string, note: string): Promise<void> }) {
  const [rehearsals, setRehearsals] = useState<RehearsalView[]>([]);
  const [deliveredHosts, setDeliveredHosts] = useState<string[] | undefined>();
  const jobs = useRef(new Map<string, string>()); // jobId -> rehearsal key
  const latest = useRef(rehearsals); latest.current = rehearsals;
  const noted = useRef(new Set<string>()); // rehearsal ids the agent was already told about
  const onDeliveredRef = useRef(onDelivered); onDeliveredRef.current = onDelivered;
  const bridge = typeof window === "undefined" ? undefined : window.runtaCrew?.shadowRun;

  const update = useCallback((key: string, fn: (view: RehearsalView) => RehearsalView) => {
    setRehearsals((current) => current.map((view) => view.key === key ? fn(view) : view));
  }, []);

  const notify = useCallback((view: RehearsalView) => {
    if (!view.id || noted.current.has(view.id) || !needsDeliveryNote(view)) return;
    noted.current.add(view.id);
    void onDeliveredRef.current(view.agentId, deliveryNote(view)).catch(() => undefined);
  }, []);

  const agentId = agent?.id; const runtimeId = agent?.computerId;
  const sync = useCallback(async () => {
    if (!bridge?.list || !agentId || !runtimeId) return;
    let stored;
    try { stored = await bridge.list({ runtimeId }); } catch { return; } // the CLI may be missing; rehearse reports that itself
    setDeliveredHosts(stored.delivered_hosts);
    // Approved in Shadow Run's own app while this window showed it as waiting: tell the agent too.
    const before = new Map(latest.current.map((view) => [view.key, view.phase]));
    mergeStored(latest.current, agentId, stored.rehearsals)
      .filter((view) => view.phase === "delivered" && before.get(view.key) === "ready")
      .forEach(notify);
    setRehearsals((current) => mergeStored(current, agentId, stored.rehearsals));
  }, [bridge, agentId, runtimeId, notify]);

  useEffect(() => {
    if (!bridge?.list || !agentId) return;
    void sync();
    const timer = window.setInterval(() => void sync(), SYNC_MS);
    return () => window.clearInterval(timer);
  }, [bridge, agentId, sync]);

  useEffect(() => bridge?.onEvent((jobId, event) => {
    const key = jobs.current.get(jobId); if (!key) return;
    setRehearsals((current) => current.map((view) => view.key === key ? applyShadowEvent(view, event) : view));
    if (event.type === "delivered") {
      const view = latest.current.find((item) => item.key === key);
      if (view) notify(applyShadowEvent(view, event));
    }
    if (event.type === "exit") { jobs.current.delete(jobId); void sync(); }
  }), [bridge, notify, sync]);

  const rehearse = useCallback(async (target: Agent, prompt: string) => {
    const view = newRehearsal(target.id, prompt);
    setRehearsals((current) => [...current, view]);
    if (!bridge) { update(view.key, (v) => ({ ...v, phase: "failed", error: "Shadow Run is only available in the Errand desktop app." })); return; }
    try {
      const { jobId } = await bridge.rehearse({ runtimeId: target.computerId, prompt });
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
    rehearsals, deliveredHosts, available: Boolean(bridge), rehearse,
    approve: (key: string) => decide(key, "approve"), reject: (key: string) => decide(key, "reject"), dismiss,
  };
}
