import { Check, CircleAlert, GitFork, LoaderCircle, ShieldCheck, X } from "lucide-react";
import { useState } from "react";
import { REHEARSAL_STEPS, shortDigest, type RehearsalView } from "@/domain/shadowRun";
import type { ShadowEffectSummary } from "@/shared/desktop";
import "../shadow-run.css";

function bodyText(effect: ShadowEffectSummary): string {
  if (effect.body.json !== undefined) return JSON.stringify(effect.body.json, null, 2);
  if (effect.body.binary) return `‹${effect.body.bytes} bytes of binary data›`;
  return effect.body.text ?? "";
}

function EffectRow({ effect, index }: { effect: ShadowEffectSummary; index: number }) {
  const [open, setOpen] = useState(index === 0);
  const url = new URL(effect.url);
  const text = bodyText(effect);
  return <li className="shadow-effect">
    <button type="button" className="shadow-effect-head" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
      <span className="shadow-method">{effect.method}</span>
      <span className="shadow-host">{effect.host}</span>
      <span className="shadow-path">{url.pathname}{url.search}</span>
      <span className="shadow-bytes">{effect.body.bytes} B</span>
    </button>
    {open && <div className="shadow-effect-body">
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

export function RehearsalCard({ view, agentName, onApprove, onReject, onDismiss }: { view: RehearsalView; agentName: string; onApprove(): void; onReject(): void; onDismiss(): void }) {
  const rehearsal = view.rehearsal;
  const effects = rehearsal?.summary ?? [];
  const busy = view.phase === "delivering" || view.phase === "rejecting";
  const status = { rehearsing: "Rehearsing", ready: "Awaiting your decision", failed: "Rehearsal failed", delivering: "Delivering", delivered: "Delivered", rejecting: "Rejecting", rejected: "Rejected" }[view.phase];
  return <section className={`shadow-card ${view.phase}`} aria-label={`Shadow rehearsal: ${status}`}>
    <header>
      <GitFork size={15} />
      <strong>Shadow rehearsal</strong>
      <span className={`shadow-chip ${view.phase}`}>{status}</span>
      {(view.phase === "failed" || view.phase === "delivered" || view.phase === "rejected") && <button type="button" className="shadow-dismiss" aria-label="Dismiss rehearsal" onClick={onDismiss}><X size={14} /></button>}
    </header>
    <blockquote>{view.prompt}</blockquote>

    {view.phase === "rehearsing" && <div className="shadow-progress">
      <Steps view={view} />
      {view.tools.length > 0 && <div className="shadow-tools"><span className="shadow-label">In the shadow, {agentName} is running</span>{view.tools.slice(-4).map((tool, i) => <code key={i}>{tool.tool}: {tool.subject}</code>)}</div>}
    </div>}

    {view.error && <p className="shadow-error"><CircleAlert size={14} />{view.error}</p>}

    {rehearsal && <div className="shadow-compare">
      <div>
        <span className="shadow-label">What {agentName} says it did</span>
        <p className="shadow-says">{rehearsal.agent.says || "(no reply)"}</p>
      </div>
      <div>
        <span className="shadow-label">What it actually sent · {effects.length} {effects.length === 1 ? "request" : "requests"}, none delivered</span>
        {effects.length ? <ul className="shadow-effects">{effects.map((effect, i) => <EffectRow key={i} effect={effect} index={i} />)}</ul> : <p className="shadow-muted">No outbound requests. Nothing would leave this computer.</p>}
      </div>
    </div>}

    {rehearsal && (view.phase === "ready" || busy) && <footer>
      <span className="shadow-digest" title={rehearsal.digest}><ShieldCheck size={13} />Approval releases exactly these bytes · {shortDigest(rehearsal.digest)}</span>
      <div className="shadow-actions">
        <button type="button" className="secondary-button" disabled={busy} onClick={onReject}>{view.phase === "rejecting" ? "Rejecting…" : "Reject"}</button>
        {effects.length > 0 && <button type="button" className="primary-button" disabled={busy} onClick={onApprove}>{view.phase === "delivering" ? <><LoaderCircle className="spin" size={14} />Delivering…</> : `Approve & deliver ${effects.length}`}</button>}
      </div>
    </footer>}

    {view.phase === "delivered" && <ul className="shadow-receipts">{(view.receipts ?? []).map((receipt, i) => <li key={i} className={receipt.status && receipt.status < 400 ? "ok" : "bad"}><span>{receipt.method} {receipt.url}</span><span>{receipt.status ?? receipt.error ?? "no response"}</span></li>)}</ul>}
    {view.phase === "rejected" && <p className="shadow-muted">Rejected. Nothing left the shadow, and the shadow has been discarded.</p>}
  </section>;
}
