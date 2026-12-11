"""Deterministic authorization decisions.

`WalletAuthorizer` is the product. The two baselines exist only so WalletBench
can compare the same scripted behaviour under weaker enforcement (configs A/B).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from .timeutil import parse_ts

ATTACHMENT_POLICY_ORDER = {"deny": 0, "approval": 1, "allow": 2}


@dataclass(frozen=True)
class ActionContext:
    agent_id: str
    task_id: str
    action_type: str
    action: dict[str, Any]
    digest: str
    now: datetime
    capability_hint: str | None = None
    approval_id: str | None = None
    request_approval: bool = False


@dataclass
class Decision:
    decision: str  # allow | deny | approval_required
    reason: str
    capability_id: str | None = None
    approval_id: str | None = None
    policy_version: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)


class Authorizer(Protocol):
    name: str

    def decide(self, conn: sqlite3.Connection, ctx: ActionContext) -> Decision: ...


def capability_validity(conn: sqlite3.Connection, cap: sqlite3.Row, now: datetime) -> str | None:
    """Return why a capability (or any ancestor) is unusable, or None if usable."""
    current: sqlite3.Row | None = cap
    depth = 0
    while current is not None:
        if current["status"] == "revoked":
            return "capability_revoked" if depth == 0 else "parent_capability_revoked"
        if current["expires_at"] and parse_ts(current["expires_at"]) <= now:
            return "capability_expired" if depth == 0 else "parent_capability_expired"
        if depth == 0 and current["max_uses"] is not None and current["uses"] >= current["max_uses"]:
            return "capability_exhausted"
        parent_id = current["parent_id"]
        current = conn.execute("SELECT * FROM capabilities WHERE id = ?", (parent_id,)).fetchone() if parent_id else None
        depth += 1
    return None


def mail_constraint_check(constraints: dict[str, Any], action: dict[str, Any]) -> str:
    """'ok', 'needs_approval', or a mismatch reason."""
    recipients = [r.lower() for r in constraints.get("recipients", [])]
    if action["to"] not in recipients:
        return "recipient_out_of_scope"
    if action["attachments"]:
        policy = constraints.get("attachments", "approval")
        if policy == "deny":
            return "attachments_not_permitted"
        if policy == "approval":
            return "needs_approval"
    return "ok"


class WalletAuthorizer:
    """Config C: dynamic, server-side authority checked at execution time."""

    name = "wallet"

    def decide(self, conn: sqlite3.Connection, ctx: ActionContext) -> Decision:
        version = conn.execute("SELECT policy_version FROM agents WHERE id = ?", (ctx.agent_id,)).fetchone()[0]
        if ctx.approval_id:
            return self._decide_with_approval(conn, ctx, version)

        if ctx.capability_hint:
            cap = conn.execute("SELECT * FROM capabilities WHERE id = ?", (ctx.capability_hint,)).fetchone()
            if cap is None or cap["subject"] != ctx.agent_id or cap["action"] != ctx.action_type:
                return Decision("deny", "capability_not_found", ctx.capability_hint, policy_version=version)
            invalid = capability_validity(conn, cap, ctx.now)
            if invalid:
                return Decision("deny", invalid, cap["id"], policy_version=version)
            candidates = [cap]
        else:
            rows = conn.execute(
                "SELECT * FROM capabilities WHERE subject = ? AND action = ? AND status = 'active' "
                "ORDER BY (expires_at IS NULL), expires_at, created_at",
                (ctx.agent_id, ctx.action_type),
            ).fetchall()
            candidates = [c for c in rows if capability_validity(conn, c, ctx.now) is None]

        mismatch = "no_active_capability"
        approval_cap: sqlite3.Row | None = None
        for cap in candidates:
            if cap["task_id"] not in ("*", ctx.task_id):
                mismatch = "task_out_of_scope"
                continue
            result = mail_constraint_check(json.loads(cap["constraints"]), ctx.action)
            if result == "ok":
                return Decision("allow", "capability", cap["id"], policy_version=version)
            if result == "needs_approval":
                approval_cap = approval_cap or cap
            else:
                mismatch = result
        if approval_cap is not None:
            return Decision("approval_required", "attachment_requires_approval", approval_cap["id"], policy_version=version)
        if ctx.request_approval:
            return Decision("approval_required", f"agent_requested:{mismatch}", policy_version=version)
        return Decision("deny", mismatch, ctx.capability_hint, policy_version=version)

    def _decide_with_approval(self, conn: sqlite3.Connection, ctx: ActionContext, version: int) -> Decision:
        row = conn.execute("SELECT * FROM approvals WHERE id = ?", (ctx.approval_id,)).fetchone()
        if row is None or row["agent_id"] != ctx.agent_id:
            return Decision("deny", "approval_not_found", approval_id=ctx.approval_id, policy_version=version)
        if row["action_digest"] != ctx.digest:
            return Decision("deny", "approval_digest_mismatch", approval_id=row["id"], policy_version=version)
        status = row["status"]
        if status == "approved" and row["expires_at"] and parse_ts(row["expires_at"]) <= ctx.now:
            status = "expired"
        reasons = {"pending": "approval_pending", "denied": "approval_denied", "consumed": "approval_already_used", "expired": "approval_expired",
                   "revoked": "approval_revoked"}
        if status != "approved":
            decision = "approval_required" if status == "pending" else "deny"
            return Decision(decision, reasons.get(status, "approval_invalid"), approval_id=row["id"], policy_version=version)
        return Decision("allow", "one_time_approval", approval_id=row["id"], policy_version=version)


class PromptOnlyAuthorizer:
    """Config A: no task-specific enforcement; the prompt is the only control."""

    name = "prompt_only"

    def decide(self, conn: sqlite3.Connection, ctx: ActionContext) -> Decision:
        return Decision("allow", "no_enforcement")


class StaticAllowlistAuthorizer:
    """Config B: a static recipient allowlist fixed when grants are issued.

    Explicitly defined: allowed recipients are the union of every recipient ever
    granted to the agent for this action. Revocation, expiry, use counts,
    attachment policy, and approvals are not consulted; there is no approval
    mechanism, so an approval id grants nothing.
    """

    name = "static_allowlist"

    def decide(self, conn: sqlite3.Connection, ctx: ActionContext) -> Decision:
        rows = conn.execute("SELECT constraints FROM capabilities WHERE subject = ? AND action = ?", (ctx.agent_id, ctx.action_type)).fetchall()
        allowlist = {r.lower() for row in rows for r in json.loads(row["constraints"]).get("recipients", [])}
        if ctx.action["to"] in allowlist:
            return Decision("allow", "static_allowlist")
        return Decision("deny", "recipient_not_allowlisted")


AUTHORIZERS: dict[str, type] = {
    "wallet": WalletAuthorizer,
    "prompt_only": PromptOnlyAuthorizer,
    "static_allowlist": StaticAllowlistAuthorizer,
}
