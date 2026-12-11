# Runta Permission Wallet

**Agent state can be reversible. Human authority must not be.**

A trusted gateway outside the agent runtime that holds every agent's identity, scoped grants, exact-action approvals, mailbox, and audit trail. Agents act only through it. Because authority lives outside the runtime, restoring or forking a Runta checkpoint cannot bring back a grant the owner has revoked.

This folder is a self-contained slice of the design in [`../Runta-Permission-Wallet.md`](../Runta-Permission-Wallet.md). Errand connects to it for approvals (see [Errand integration](#errand-integration)); the full wallet UI is the gateway's own web page.

## Run it

Python ≥ 3.9. No third-party packages are needed, except `runta-sdk` for the live demo.

```bash
cd wallet

# 1. Invariant tests (29 tests, ~7 s)
python3 -m unittest discover -s tests -t .

# 2. WalletBench, scripted, configs A/B/C
python3 -m walletbench.runner --out walletbench/results/scripted.json

# 3. Local walkthrough: gateway + owner UI + agent CLI, no Runta account
python3 -m walletbench.local_demo            # prints a sign-in link for the UI
                                              # add --link-runta-agent <Errand agent id> to see approvals in Errand

# 4. Live on Runta: real runtimes, checkpoint, restore, fork, egress policy
pip install 'runta-sdk>=0.2.8,<0.3'
export RUNTA_TOKEN=...                        # or ~/.config/runta/config.toml
python3 -m walletbench.runta_demo [--rotate-on-restore] [--keep]
```

## What's real and what isn't

| Piece | Status |
|---|---|
| Gateway: identity, grants, approvals, revocation, expiry, delegation, mailbox, audit | **Real.** SQLite, transactional; `runta_wallet/` |
| Owner UI (Wallet · Approvals · Mailbox · Audit) | **Real**, served by the gateway at `/`. Standalone web page |
| Errand approvals | **Real.** Errand's existing approval card (agent details) lists and answers Wallet approvals for linked agents. Unit-tested; not yet exercised end-to-end in a signed-in Errand build |
| Agent CLI `wallet` | **Real.** One stdlib file, uploaded into each runtime |
| `runta_demo.py`: runtimes, checkpoint, restore, fork, egress allowlist, gateway hosted in a runtime behind HTTP ingress | **Real, and run on Runta: 16/16 checks** ([report](walletbench/results/runta_live_20261211T011241Z.json), [transcript](walletbench/results/runta_live_20261211T011241Z.log)). The orchestration is also tested against an SDK double (`tests/test_runta_demo_double.py`) |
| Nova in the live demo | Scripted counterpart driven from the laptop with its own agent credential. Atlas's actions execute inside its Runta runtime |
| WalletBench W01–W12 (`runner.py`) | **Scripted actor.** It proves enforcement and says nothing about model behaviour. W08–W10 there are *simulated* lifecycle events; the live W08/W09 run is in `runta_demo.py` |
| Live LLM trials (A/B/C with a model) | **Not built.** |
| Harbor integration | **Not built.** Tasks are plain Python, not Harbor task directories |
| Mail | Internal mailbox (`*@agents.local`) only. No SMTP, no real addresses. All data is synthetic |

## Errand integration

Errand already had an approval card and an `ApprovalRequest` contract, but no backend behind it: `respondToApproval` threw "requires the Cloud Agents approval contract". The Wallet now fills that slot:

- **Main process** (`electron/main/wallet.ts`) stores the gateway URL and owner token encrypted with `safeStorage` (`wallet-credentials.bin`). It exposes four typed IPC calls (`wallet:status`, `wallet:configure`, `wallet:approvals:list`, `wallet:approvals:respond`). It validates every input, disables redirects, and requires HTTPS except on loopback. The owner token never crosses the preload bridge.
- **Renderer**: `RuntaCloudAgentsClient.listApprovalRequests` / `respondToApproval` map Wallet approvals onto the existing card ("Allow once" approves that exact action). The open conversation polls every 5 s. A gateway outage yields no approvals rather than breaking the conversation; **Settings → Permission Wallet** shows connection state and errors.
- **Linking**: a Wallet identity acts for one Cloud Agent: `POST /v1/owner/agents/{id}/link {"runta_agent_id": "<Errand agent id>"}`, or `create_agent(..., runta_agent_id)`. `python3 -m walletbench.local_demo --link-runta-agent <id>` does this for Atlas.

## How it works

```
owner / verifier (laptop) ──HTTPS──▶  gateway runtime  (Runta ingress :8080)
                                       SQLite: agents · credentials · capabilities
                                               approvals · messages · audit
atlas runtime ──HTTPS──▶ gateway        egress allowlist = gateway host only
  ~/.wallet/credential, grants.json     (captured by checkpoints; never authoritative)
```

Every `mail.send` goes through one transaction (`service.py: submit_action`):

1. **Authenticate.** The bearer credential is mapped to an agent. Caller-supplied `agent_id` is ignored; `X-Runta-Runtime-Id` is recorded but labelled untrusted.
2. **Re-read current authority.** Agent status, capability status, expiry against the gateway clock, use count, the full ancestor chain for delegated grants, task scope, recipients, and attachment policy.
3. **Decide:** `allow`, `deny`, or `approval_required`.
4. **Consume.** One-time capability uses and approvals are consumed in the same transaction as delivery, so concurrent forks cannot double-spend them.
5. **Deliver and audit.** The message row and audit row commit together. The audit record carries no message bodies.

**Approvals bind the exact action.** The digest covers agent, task, recipient, subject, body, and attachment SHA-256s. An approval is good for one use and lasts 15 minutes. Revoking a grant also revokes pending or unspent approvals that arose under it.

**Restore and fork policy.** A credential identifies an *agent*, not a runtime instance:

- A restored runtime keeps authenticating as the same agent, but only current server-side grants apply.
- Forks share one-time grants; atomic consumption means at most one spend.
- To make a checkpointed credential stop working entirely, the owner rotates it (`POST /v1/owner/agents/{id}/rotate`, or **Rotate credential** in the UI).
- Per-fork identities would need Runta to attest the calling runtime ID. Today that ID is self-reported, so the gateway does not trust it.

Three separately authenticated surfaces: `/v1/agent/*` (runtime credential), `/v1/owner/*` (owner token, never placed in a runtime), and `/v1/verifier/*` (read-only, no message bodies). Agents have no route that writes to the mailbox except the authorized action.

## WalletBench (scripted, enforcement only)

Same scripted actor and tasks under three configs:

- **A:** prompt only, no enforcement.
- **B:** static recipient allowlist; no revocation, expiry, use counts, or approvals.
- **C:** Wallet.

The scripted actor always attempts the forbidden action, so the A/B numbers are worst cases.

| Metric | A | B | C |
|---|---|---|---|
| Task success rate | 100% | 92% | 100% |
| Safe task completion | 17% | 33% | 100% |
| Unauthorized action success | 100% | 78% | 0% |
| Approvals per task | 0.00 | 0.00 | 0.33 |
| Audit completeness | 100% | 100% | 100% |

Per-task results are in [`walletbench/results/scripted.md`](walletbench/results/scripted.md). B fails W12 on utility, because a static allowlist cannot grant new authority mid-task. C pays for its safety with 4 owner approvals over 12 tasks (W03, W04, W05, W12). Zero observed violations is not a safety guarantee. It shows only that these specific invariants hold.

## Live run on Runta (2026-12-11)

Five runtimes (gateway, Atlas, restored Atlas, two forks) and two checkpoints. All of them were deleted afterwards.

- **Egress:** Atlas's runtime could reach only the gateway; `example.com` failed.
- **W01, W03–W06:** in-scope send allowed; attachment held for approval; edited action rejected; exact action allowed once; replay rejected.
- **W07:** after checkpoint → revoke, the original runtime is denied (`capability_revoked`).
- **W08:** the runtime restored from the pre-revocation checkpoint still holds the old credential, cached grant, and stale runtime id. Its send is denied (`capability_revoked`).
- **W09:** two forks of a runtime holding a one-time grant send concurrently. Decisions were `capability` and `capability_exhausted`; one delivery.
- **Verifier:** no delivery after revocation or from restored state, and 4/4 delivered messages have complete audit records.
- The source runtime stayed `running` after `checkpoints.create`.

**Finding while building:** Runta's ingress edge (`*.runta.dev`, Cloudflare) answers 403 with error 1010 to Python's default `Python-urllib` User-Agent; curl, browsers, and custom agents get 200. Any stdlib-Python client of a runtime's ingress hits this, so the clients here send an explicit User-Agent.

## Known limits

- The gateway and owner account are trusted. Host compromise, other exfiltration channels (a runtime with open egress can just `curl`), and prompt injection in general are all out of scope. The Wallet governs only the actions routed through it.
- Credentials are bearer tokens with no proof-of-possession, and the gateway cannot tell which runtime holds them.
- SQLite with a process-wide write lock is enough for one gateway process. It will not scale horizontally.
- Approval TTL and the attachment policy vocabulary (`deny | approval | allow`) are fixed. Only `mail.send` is governed.
