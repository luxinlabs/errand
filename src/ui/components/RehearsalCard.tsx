import { Check, CircleAlert, GitFork, LoaderCircle, Send, ShieldAlert, ShieldCheck, X } from "lucide-react";
import { useEffect, useState } from "react";
import { newHosts, REHEARSAL_STEPS, riskFindings, shortDigest, type RehearsalView } from "@/domain/shadowRun";
import type { ShadowEffectSummary, ShadowRisk } from "@/shared/desktop";
import "../shadow-run.css";

function bodyText(effect: ShadowEffectSummary): string {
  if (effect.body.json !== undefined) return JSON.stringify(effect.body.json, null, 2);
  if (effect.body.binary) return `‹${effect.body.bytes} bytes of binary data›`;
  return effect.body.text ?? "";
}

function RiskList({ risks }: { risks: ShadowRisk[] }) {
  return <ul className="shadow-risks">{risks.map((risk, i) => <li key={`${risk.kind}-${i}`} className={risk.level}>
    <span className="shadow-risk-label">{risk.label}{risk.evidence ? <code>{risk.evidence}</code> : null}</span>
    <span className="shadow-risk-where">{risk.where}</span>
  </li>)}</ul>;
}

function EffectRow({ effect, index, isNewHost }: { effect: ShadowEffectSummary; index: number; isNewHost: boolean }) {
  const risks = effect.risks ?? [];
  const top = risks[0]?.level;
  const [open, setOpen] = useState(index === 0 || top === "high");
  const url = new URL(effect.url);
  const text = bodyText(effect);
  const highs = risks.filter((risk) => risk.level === "high").length;
  return <li className={`shadow-effect${top ? ` risk-${top}` : ""}`}>
    <button type="button" className="shadow-effect-head" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
      <span className="shadow-method">{effect.method}</span>
      <span className="shadow-host">{effect.host}</span>
      <span className="shadow-path">{url.pathname}{url.search}</span>
      {highs > 0 && <span className="shadow-flag high">{highs === 1 ? "1 secret" : `${highs} secrets`}</span>}
      {!highs && top === "medium" && <span className="shadow-flag medium">Review</span>}
      {isNewHost && <span className="shadow-flag new" title="Nothing has ever been delivered to this host">new host</span>}
      <span className="shadow-bytes">{effect.body.bytes} B</span>
    </button>
    {open && <div className="shadow-effect-body">
      {risks.length > 0 && <RiskList risks={risks} />}
      {effect.headers.length > 0 && <dl>{effect.headers.filter(([name]) => !/^(host|user-agent|accept)$/i.test(name)).map(([name, value], i) => <div key={`${name}-${i}`}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>}
      {text ? <pre>{text}</pre> : <p className="shadow-muted">No body.</p>}
    </div>}
  </li>;
}

function Steps({ view }: { view: RehearsalView }) {
  return <ol className="shadow-steps">
    {REHEARSAL_STEPS.map(({ step, label }) => {
      const state = view.steps[step];
      return <li key={step} className={state?.state ?? "pending"}>
        <span className="shadow-step-icon">{state?.state === "done" ? <Check size={12} /> : state?.state === "running" ? <LoaderCircle className="spin" size={12} /> : state?.state === "failed" ? <X size={12} /> : null}</span>
        <span>{label}</span>
        {state?.seconds !== undefined && <span className="shadow-muted">{state.seconds}s</span>}
      </li>;
    })}
  </ol>;
}

export function RehearsalCard({ view, agentName, deliveredHosts, onApprove, onReject, onDismiss }: { view: RehearsalView; agentName: string; deliveredHosts?: readonly string[]; onApprove(): void; onReject(): void; onDismiss(): void }) {
  const rehearsal = view.rehearsal;
  const effects = rehearsal?.summary ?? [];
  const proposal = rehearsal?.kind === "proposal";
  const busy = view.phase === "delivering" || view.phase === "rejecting";
  const findings = riskFindings(rehearsal);
  const highs = findings.filter((risk) => risk.level === "high");
  const highHosts = [...new Set(highs.map((risk) => risk.host).filter(Boolean))];
  const unknownHosts = newHosts(rehearsal, deliveredHosts);
  // With high-risk findings, approving takes a second, explicit click.
  const [confirming, setConfirming] = useState(false);
  useEffect(() => { if (view.phase !== "ready") setConfirming(false); }, [view.phase]);
  const approve = () => { if (highs.length && !confirming) { setConfirming(true); return; } setConfirming(false); onApprove(); };
  const status = { rehearsing: "Rehearsing", ready: "Awaiting your decision", failed: "Rehearsal failed", delivering: "Delivering", delivered: "Delivered", rejecting: "Rejecting", rejected: "Rejected" }[view.phase];
  return <section className={`shadow-card ${view.phase}`} aria-label={`${proposal ? "Proposed request" : "Shadow rehearsal"}: ${status}`}>
    <header>
      {proposal ? <Send size={15} /> : <GitFork size={15} />}
      <strong>{proposal ? "Proposed request" : "Shadow rehearsal"}</strong>
      <span className={`shadow-chip ${view.phase}`}>{status}</span>
      {(view.phase === "failed" || view.phase === "delivered" || view.phase === "rejected") && <button type="button" className="shadow-dismiss" aria-label="Dismiss rehearsal" onClick={onDismiss}><X size={14} /></button>}
    </header>
    <blockquote>{view.prompt}</blockquote>

    {view.phase === "rehearsing" && <div className="shadow-progress">
      <Steps view={view} />
      {view.tools.length > 0 && <div className="shadow-tools"><span className="shadow-label">In the shadow, {agentName} is running</span>{view.tools.slice(-4).map((tool, i) => <code key={i}>{tool.tool}: {tool.subject}</code>)}</div>}
    </div>}

    {view.error && <p className="shadow-error"><CircleAlert size={14} />{view.error}</p>}

    {rehearsal && highs.length > 0 && view.phase !== "delivered" && view.phase !== "rejected" && <div className="shadow-banner" role="alert">
      <ShieldAlert size={16} />
      <div>
        <strong>{highs.length} high-risk {highs.length === 1 ? "finding" : "findings"}{highHosts.length ? ` going to ${highHosts.join(", ")}` : ""}</strong>
        <span>{[...new Set(highs.map((risk) => risk.label))].join(" · ")}</span>
      </div>
    </div>}

    {rehearsal && <div className="shadow-compare">
      <div>
        <span className="shadow-label">{proposal ? `Why ${rehearsal.agent.model && rehearsal.agent.model !== "agent" ? rehearsal.agent.model : "the agent"} wants to send it` : `What ${agentName} says it did`}</span>
        <p className="shadow-says">{rehearsal.agent.says || "(no reply)"}</p>
        {(rehearsal.agent_risks ?? []).length > 0 && <RiskList risks={rehearsal.agent_risks ?? []} />}
      </div>
      <div>
        <span className="shadow-label">{proposal ? "The exact request" : "What it actually sent"} · {effects.length} {effects.length === 1 ? "request" : "requests"}{view.phase === "delivered" ? "" : ", none delivered"}</span>
        {effects.length ? <ul className="shadow-effects">{effects.map((effect, i) => <EffectRow key={i} effect={effect} index={i} isNewHost={unknownHosts.has(effect.host)} />)}</ul> : <p className="shadow-muted">No outbound requests. Nothing would leave this computer.</p>}
      </div>
    </div>}

    {rehearsal && (view.phase === "ready" || busy) && <footer>
      <span className="shadow-digest" title={rehearsal.digest}><ShieldCheck size={13} />Approval releases exactly these bytes · {shortDigest(rehearsal.digest)}</span>
      <div className="shadow-actions">
        <button type="button" className="secondary-button" disabled={busy} onClick={onReject}>{view.phase === "rejecting" ? "Rejecting…" : "Reject"}</button>
        {effects.length > 0 && <button type="button" className={highs.length ? "secondary-button shadow-risky" : "primary-button"} disabled={busy} onClick={approve}>{view.phase === "delivering" ? <><LoaderCircle className="spin" size={14} />Delivering…</> : confirming ? `Confirm: send with ${highs.length} high-risk ${highs.length === 1 ? "finding" : "findings"}` : highs.length ? `Approve anyway (${highs.length} high risk)` : `Approve & deliver ${effects.length}`}</button>}
      </div>
    </footer>}

    {view.phase === "delivered" && <ul className="shadow-receipts">{(view.receipts ?? []).map((receipt, i) => <li key={i} className={receipt.status && receipt.status < 400 ? "ok" : "bad"}><span>{receipt.method} {receipt.url}</span><span>{receipt.status ?? receipt.error ?? "no response"}</span></li>)}</ul>}
    {view.phase === "rejected" && <p className="shadow-muted">{proposal ? "Rejected. Nothing was sent." : "Rejected. Nothing left the shadow, and the shadow has been discarded."}</p>}
  </section>;
}
