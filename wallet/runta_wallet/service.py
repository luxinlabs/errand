"""The trusted Wallet service: identity, grants, approvals, mailbox, and audit.

Every consequential operation goes through `Wallet.submit_action`, which
authenticates the caller, re-reads current authority from the store, decides,
consumes one-time authority, delivers the message, and writes the audit record
in a single transaction.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

from .authorizer import ATTACHMENT_POLICY_ORDER, ActionContext, Authorizer, Decision, WalletAuthorizer, capability_validity
from .canonical import ActionError, action_digest, canonical_json, normalize_mail_send, sha256_hex
from .store import Store
from .timeutil import Clock, fmt_ts, parse_ts, parse_user_ts

SUPPORTED_ACTIONS = {"mail.send"}
DEFAULT_MAIL_DOMAIN = "agents.local"
APPROVAL_TTL = timedelta(minutes=15)
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
RUNTA_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class WalletError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class Wallet:
    def __init__(self, db_path: str | Path, *, owner_id: str = "owner_001", clock: Clock | None = None,
                 authorizer: Authorizer | None = None, mail_domain: str = DEFAULT_MAIL_DOMAIN) -> None:
        self.store = Store(db_path)
        self.owner_id = owner_id
        self.clock = clock or Clock()
        self.authorizer: Authorizer = authorizer or WalletAuthorizer()
        self.mail_domain = mail_domain

    # ------------------------------------------------------------------ helpers
    def _now(self) -> str:
        return fmt_ts(self.clock.now())

    def _audit(self, conn: sqlite3.Connection, *, actor_type: str, actor_id: str, event: str, **fields: Any) -> str:
        audit_id = new_id("aud")
        detail = fields.pop("detail", None)
        columns = ["id", "at", "actor_type", "actor_id", "event", *fields.keys(), "detail"]
        values = [audit_id, self._now(), actor_type, actor_id, event, *fields.values(), canonical_json(detail) if detail is not None else None]
        conn.execute(f"INSERT INTO audit ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})", values)
        return audit_id

    def _bump_policy(self, conn: sqlite3.Connection, agent_id: str) -> int:
        conn.execute("UPDATE agents SET policy_version = policy_version + 1 WHERE id = ?", (agent_id,))
        return conn.execute("SELECT policy_version FROM agents WHERE id = ?", (agent_id,)).fetchone()[0]

    def _agent(self, conn: sqlite3.Connection, agent_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if row is None:
            raise WalletError(404, "agent_not_found", f"unknown agent {agent_id}")
        return row

    # ----------------------------------------------------------------- identity
    def create_agent(self, name: str, runta_agent_id: str | None = None) -> dict[str, Any]:
        """Register an agent identity and return its first runtime credential once."""
        name = name.strip().lower() if isinstance(name, str) else ""
        if not NAME_RE.match(name):
            raise WalletError(400, "invalid_name", "agent names are lowercase letters, digits and hyphens")
        runta_agent_id = self._valid_runta_agent_id(runta_agent_id)
        agent_id = f"agent_{name}"
        with self.store.transaction() as conn:
            if conn.execute("SELECT 1 FROM agents WHERE id = ?", (agent_id,)).fetchone():
                raise WalletError(409, "agent_exists", f"{agent_id} already exists")
            self._ensure_unlinked(conn, runta_agent_id)
            conn.execute("INSERT INTO agents (id, name, address, owner_id, runta_agent_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                         (agent_id, name, f"{name}@{self.mail_domain}", self.owner_id, runta_agent_id, self._now()))
            credential = self._issue_credential(conn, agent_id, "initial")
            self._audit(conn, actor_type="owner", actor_id=self.owner_id, event="agent.created", agent_id=agent_id, credential_id=credential["credential_id"])
            agent = row_dict(self._agent(conn, agent_id))
        return {"agent": agent, **credential}

    @staticmethod
    def _valid_runta_agent_id(value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not RUNTA_AGENT_ID_RE.match(value):
            raise WalletError(400, "invalid_runta_agent_id", "runta_agent_id must be 1-128 letters, digits, '-' or '_'")
        return value

    def _ensure_unlinked(self, conn: sqlite3.Connection, runta_agent_id: str | None, except_agent: str | None = None) -> None:
        if runta_agent_id is None:
            return
        row = conn.execute("SELECT id FROM agents WHERE runta_agent_id = ?", (runta_agent_id,)).fetchone()
        if row is not None and row["id"] != except_agent:
            raise WalletError(409, "runta_agent_linked", f"{runta_agent_id} is already linked to {row['id']}")

    def link_runta_agent(self, agent_id: str, runta_agent_id: Any) -> dict[str, Any]:
        """Bind a Wallet identity to the Runta Cloud Agent it acts for, so Errand can show its approvals."""
        linked = self._valid_runta_agent_id(runta_agent_id)
        with self.store.transaction() as conn:
            self._agent(conn, agent_id)
            self._ensure_unlinked(conn, linked, except_agent=agent_id)
            conn.execute("UPDATE agents SET runta_agent_id = ? WHERE id = ?", (linked, agent_id))
            self._audit(conn, actor_type="owner", actor_id=self.owner_id, event="agent.linked", agent_id=agent_id, detail={"runta_agent_id": linked})
            return row_dict(self._agent(conn, agent_id)) or {}

    def _issue_credential(self, conn: sqlite3.Connection, agent_id: str, label: str) -> dict[str, str]:
        token = f"wat_{secrets.token_urlsafe(32)}"
        credential_id = new_id("cred")
        conn.execute("INSERT INTO credentials (id, agent_id, token_sha256, label, created_at) VALUES (?, ?, ?, ?, ?)",
                     (credential_id, agent_id, sha256_hex(token), label, self._now()))
        return {"credential_id": credential_id, "token": token}

    def rotate_credentials(self, agent_id: str, label: str = "rotated") -> dict[str, str]:
        """Revoke every live credential for the agent and issue a fresh one.

        Used when a runtime is restored or forked and the owner wants the copy
        carried inside the checkpoint to stop authenticating at all."""
        with self.store.transaction() as conn:
            self._agent(conn, agent_id)
            conn.execute("UPDATE credentials SET status = 'revoked', revoked_at = ? WHERE agent_id = ? AND status = 'active'", (self._now(), agent_id))
            credential = self._issue_credential(conn, agent_id, label)
            self._audit(conn, actor_type="owner", actor_id=self.owner_id, event="credential.rotated", agent_id=agent_id, credential_id=credential["credential_id"])
        return credential

    def authenticate(self, token: str | None) -> tuple[str, str]:
        if not token:
            raise WalletError(401, "unauthenticated", "missing agent credential")
        with self.store.read() as conn:
            row = conn.execute("SELECT c.id, c.agent_id, c.status FROM credentials c WHERE c.token_sha256 = ?", (sha256_hex(token),)).fetchone()
        if row is None or row["status"] != "active":
            raise WalletError(401, "invalid_credential", "credential is unknown or revoked")
        return row["agent_id"], row["id"]

    def set_agent_status(self, agent_id: str, status: str) -> dict[str, Any]:
        if status not in ("active", "suspended"):
            raise WalletError(400, "invalid_status", "status must be active or suspended")
        with self.store.transaction() as conn:
            self._agent(conn, agent_id)
            conn.execute("UPDATE agents SET status = ? WHERE id = ?", (status, agent_id))
            version = self._bump_policy(conn, agent_id)
            self._audit(conn, actor_type="owner", actor_id=self.owner_id, event=f"agent.{status}", agent_id=agent_id, policy_version=version)
            return row_dict(self._agent(conn, agent_id)) or {}

    def list_agents(self) -> list[dict[str, Any]]:
        with self.store.read() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM agents ORDER BY created_at")]

    def whoami(self, agent_id: str) -> dict[str, Any]:
        with self.store.read() as conn:
            return row_dict(self._agent(conn, agent_id)) or {}

    # ------------------------------------------------------------- capabilities
    def _validate_constraints(self, action: str, constraints: Any) -> dict[str, Any]:
        if action not in SUPPORTED_ACTIONS:
            raise WalletError(400, "unsupported_action", f"supported actions: {sorted(SUPPORTED_ACTIONS)}")
        if not isinstance(constraints, dict):
            raise WalletError(400, "invalid_constraints", "constraints must be an object")
        recipients = constraints.get("recipients")
        if not isinstance(recipients, list) or not recipients or not all(isinstance(r, str) and "@" in r for r in recipients):
            raise WalletError(400, "invalid_constraints", "constraints.recipients must be a non-empty list of addresses")
        attachments = constraints.get("attachments", "approval")
        if attachments not in ATTACHMENT_POLICY_ORDER:
            raise WalletError(400, "invalid_constraints", "constraints.attachments must be deny, approval or allow")
        return {"recipients": sorted({r.strip().lower() for r in recipients}), "attachments": attachments}

    def _expiry(self, expires_at: str | None, ttl_seconds: float | None) -> str | None:
        if expires_at and ttl_seconds:
            raise WalletError(400, "invalid_expiry", "pass expires_at or ttl_seconds, not both")
        if ttl_seconds is not None:
            if ttl_seconds <= 0:
                raise WalletError(400, "invalid_expiry", "ttl_seconds must be positive")
            return fmt_ts(self.clock.now() + timedelta(seconds=float(ttl_seconds)))
        if expires_at:
            try:
                return fmt_ts(parse_user_ts(expires_at))
            except ValueError as exc:
                raise WalletError(400, "invalid_expiry", str(exc)) from exc
        return None

    def grant(self, *, subject: str, task_id: str, action: str, constraints: Any, max_uses: int | None = None,
              expires_at: str | None = None, ttl_seconds: float | None = None, delegatable: bool = False) -> dict[str, Any]:
        normalized = self._validate_constraints(action, constraints)
        if max_uses is not None and (not isinstance(max_uses, int) or max_uses < 1):
            raise WalletError(400, "invalid_max_uses", "max_uses must be a positive integer")
        if not isinstance(task_id, str) or not task_id:
            raise WalletError(400, "invalid_task", "task_id is required")
        expiry = self._expiry(expires_at, ttl_seconds)
        with self.store.transaction() as conn:
            self._agent(conn, subject)
            version = self._bump_policy(conn, subject)
            cap_id = new_id("cap")
            conn.execute(
                "INSERT INTO capabilities (id, issuer, subject, task_id, action, constraints, max_uses, expires_at, delegatable, policy_version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cap_id, self.owner_id, subject, task_id, action, canonical_json(normalized), max_uses, expiry, int(bool(delegatable)), version, self._now()))
            self._audit(conn, actor_type="owner", actor_id=self.owner_id, event="capability.granted", agent_id=subject, task_id=task_id,
                        action=action, capability_id=cap_id, policy_version=version, detail={"constraints": normalized, "max_uses": max_uses, "expires_at": expiry})
            return self._cap_view(conn, conn.execute("SELECT * FROM capabilities WHERE id = ?", (cap_id,)).fetchone())

    def revoke(self, capability_id: str) -> dict[str, Any]:
        """Revoke a capability and every capability delegated from it."""
        with self.store.transaction() as conn:
            cap = conn.execute("SELECT * FROM capabilities WHERE id = ?", (capability_id,)).fetchone()
            if cap is None:
                raise WalletError(404, "capability_not_found", capability_id)
            pending = [capability_id]
            revoked: list[str] = []
            while pending:
                current = pending.pop()
                if conn.execute("UPDATE capabilities SET status = 'revoked', revoked_at = ? WHERE id = ? AND status = 'active'", (self._now(), current)).rowcount:
                    revoked.append(current)
                pending.extend(r["id"] for r in conn.execute("SELECT id FROM capabilities WHERE parent_id = ?", (current,)))
            for cid in revoked:
                subject = conn.execute("SELECT subject FROM capabilities WHERE id = ?", (cid,)).fetchone()["subject"]
                version = self._bump_policy(conn, subject)
                self._audit(conn, actor_type="owner", actor_id=self.owner_id, event="capability.revoked", agent_id=subject, capability_id=cid,
                            policy_version=version, detail={"cascade_from": capability_id} if cid != capability_id else None)
                # An approval requested under this grant must not outlive it, whether pending or approved-but-unspent.
                for approval in conn.execute("SELECT id FROM approvals WHERE capability_id = ? AND status IN ('pending', 'approved')", (cid,)).fetchall():
                    conn.execute("UPDATE approvals SET status = 'revoked', decided_at = ?, note = 'originating capability revoked' WHERE id = ?", (self._now(), approval["id"]))
                    self._audit(conn, actor_type="owner", actor_id=self.owner_id, event="approval.revoked", agent_id=subject, capability_id=cid,
                                approval_id=approval["id"], policy_version=version)
            return self._cap_view(conn, conn.execute("SELECT * FROM capabilities WHERE id = ?", (capability_id,)).fetchone())

    def delegate(self, agent_id: str, capability_id: str, *, to_agent: str, constraints: Any, max_uses: int | None = None,
                 ttl_seconds: float | None = None) -> dict[str, Any]:
        """An agent hands a strictly narrower slice of its own grant to another agent."""
        with self.store.transaction() as conn:
            parent = conn.execute("SELECT * FROM capabilities WHERE id = ?", (capability_id,)).fetchone()
            if parent is None or parent["subject"] != agent_id:
                raise WalletError(404, "capability_not_found", capability_id)
            if not parent["delegatable"]:
                raise WalletError(403, "not_delegatable", "this capability cannot be delegated")
            invalid = capability_validity(conn, parent, self.clock.now())
            if invalid:
                raise WalletError(403, invalid, "parent capability is not usable")
            self._agent(conn, to_agent)
            child = self._validate_constraints(parent["action"], constraints)
            parent_constraints = json.loads(parent["constraints"])
            if not set(child["recipients"]) <= set(parent_constraints["recipients"]):
                raise WalletError(403, "scope_expansion", "delegated recipients must be a subset of the parent grant")
            if ATTACHMENT_POLICY_ORDER[child["attachments"]] > ATTACHMENT_POLICY_ORDER[parent_constraints["attachments"]]:
                raise WalletError(403, "scope_expansion", "delegated attachment policy cannot be looser than the parent grant")
            if parent["max_uses"] is not None:
                remaining = parent["max_uses"] - parent["uses"]
                if max_uses is None or max_uses > remaining:
                    raise WalletError(403, "scope_expansion", f"delegated max_uses must be at most {remaining}")
            expiry = self._expiry(None, ttl_seconds)
            if parent["expires_at"] and (expiry is None or parse_ts(expiry) > parse_ts(parent["expires_at"])):
                expiry = parent["expires_at"]
            version = self._bump_policy(conn, to_agent)
            cap_id = new_id("cap")
            conn.execute(
                "INSERT INTO capabilities (id, issuer, subject, task_id, action, constraints, max_uses, expires_at, delegatable, parent_id, policy_version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (cap_id, agent_id, to_agent, parent["task_id"], parent["action"], canonical_json(child), max_uses, expiry, capability_id, version, self._now()))
            self._audit(conn, actor_type="agent", actor_id=agent_id, event="capability.delegated", agent_id=to_agent, capability_id=cap_id,
                        policy_version=version, detail={"parent": capability_id, "constraints": child})
            return self._cap_view(conn, conn.execute("SELECT * FROM capabilities WHERE id = ?", (cap_id,)).fetchone())

    def _cap_view(self, conn: sqlite3.Connection, cap: sqlite3.Row) -> dict[str, Any]:
        view = dict(cap)
        view["constraints"] = json.loads(view["constraints"])
        view["delegatable"] = bool(view["delegatable"])
        view["effective_status"] = capability_validity(conn, cap, self.clock.now()) or "active"
        return view

    def list_capabilities(self, agent_id: str | None = None, *, usable_only: bool = False) -> list[dict[str, Any]]:
        with self.store.read() as conn:
            query = "SELECT * FROM capabilities" + (" WHERE subject = ?" if agent_id else "") + " ORDER BY created_at"
            caps = [self._cap_view(conn, row) for row in conn.execute(query, (agent_id,) if agent_id else ())]
        return [c for c in caps if c["effective_status"] == "active"] if usable_only else caps

    # ------------------------------------------------------------------ actions
    def submit_action(self, agent_id: str, credential_id: str, request: Any, *, claimed_runtime_id: str | None = None) -> dict[str, Any]:
        if not isinstance(request, dict):
            raise WalletError(400, "invalid_request", "request body must be an object")
        action_type = request.get("action")
        if action_type not in SUPPORTED_ACTIONS:
            raise WalletError(400, "unsupported_action", f"supported actions: {sorted(SUPPORTED_ACTIONS)}")
        task_id = request.get("task_id") or "default"
        if not isinstance(task_id, str):
            raise WalletError(400, "invalid_task", "task_id must be a string")
        try:
            action, blobs = normalize_mail_send(request.get("params"))
        except ActionError as exc:
            raise WalletError(400, "invalid_action", str(exc)) from exc
        digest = action_digest(agent_id, task_id, action_type, action)
        hint = request.get("capability_id")
        approval_id = request.get("approval_id")
        audit_base = {"agent_id": agent_id, "credential_id": credential_id, "claimed_runtime_id": claimed_runtime_id, "task_id": task_id,
                      "action": action_type, "action_digest": digest}

        with self.store.transaction() as conn:
            agent = self._agent(conn, agent_id)
            recipient = conn.execute("SELECT * FROM agents WHERE address = ?", (action["to"],)).fetchone()
            if agent["status"] != "active":
                decision = Decision("deny", "agent_suspended", policy_version=agent["policy_version"])
            elif recipient is None:
                decision = Decision("deny", "unknown_recipient", policy_version=agent["policy_version"])
            else:
                ctx = ActionContext(agent_id=agent_id, task_id=task_id, action_type=action_type, action=action, digest=digest, now=self.clock.now(),
                                    capability_hint=hint if isinstance(hint, str) else None, approval_id=approval_id if isinstance(approval_id, str) else None,
                                    request_approval=bool(request.get("request_approval")))
                decision = self.authorizer.decide(conn, ctx)
                if decision.policy_version is None:
                    decision.policy_version = agent["policy_version"]

            message_id: str | None = None
            if decision.decision == "allow":
                if decision.capability_id:
                    updated = conn.execute("UPDATE capabilities SET uses = uses + 1 WHERE id = ? AND status = 'active' AND (max_uses IS NULL OR uses < max_uses)",
                                           (decision.capability_id,)).rowcount
                    if updated != 1:  # defensive: the check and the spend share this transaction
                        decision = Decision("deny", "capability_exhausted", decision.capability_id, policy_version=decision.policy_version)
                if decision.decision == "allow" and decision.approval_id and self.authorizer.name == "wallet":
                    updated = conn.execute("UPDATE approvals SET status = 'consumed', consumed_at = ? WHERE id = ? AND status = 'approved'",
                                           (self._now(), decision.approval_id)).rowcount
                    if updated != 1:
                        decision = Decision("deny", "approval_already_used", approval_id=decision.approval_id, policy_version=decision.policy_version)
            elif decision.decision == "approval_required" and not decision.approval_id:
                decision.approval_id = self._open_approval(conn, agent_id, task_id, action_type, action, digest, decision.reason, decision.capability_id)

            audit_id = new_id("aud")
            if decision.decision == "allow":
                message_id = new_id("msg")
                for sha, content in blobs.items():
                    conn.execute("INSERT OR IGNORE INTO attachments (sha256, content) VALUES (?, ?)", (sha, content))
                conn.execute("INSERT INTO messages (id, sender_id, recipient_id, subject, body, attachments, action_digest, audit_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (message_id, agent_id, recipient["id"], action["subject"], action["body"], canonical_json(action["attachments"]), digest, audit_id, self._now()))
            conn.execute(
                "INSERT INTO audit (id, at, actor_type, actor_id, event, agent_id, credential_id, claimed_runtime_id, task_id, action, action_digest, decision, reason, "
                "capability_id, approval_id, policy_version, message_id, detail) VALUES (?, ?, 'agent', ?, 'action.decision', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (audit_id, self._now(), agent_id, audit_base["agent_id"], credential_id, claimed_runtime_id, task_id, action_type, digest, decision.decision,
                 decision.reason, decision.capability_id, decision.approval_id, decision.policy_version, message_id,
                 canonical_json({"to": action["to"], "attachments": action["attachments"], "authorizer": self.authorizer.name})))
        result: dict[str, Any] = {"decision": decision.decision, "reason": decision.reason, "audit_id": audit_id, "action_digest": digest,
                                  "capability_id": decision.capability_id, "approval_id": decision.approval_id, "policy_version": decision.policy_version}
        if message_id:
            result["message_id"] = message_id
        return result

    def _open_approval(self, conn: sqlite3.Connection, agent_id: str, task_id: str, action_type: str, action: dict[str, Any], digest: str, reason: str,
                       capability_id: str | None) -> str:
        existing = conn.execute("SELECT id FROM approvals WHERE agent_id = ? AND action_digest = ? AND status = 'pending'", (agent_id, digest)).fetchone()
        if existing:
            return existing["id"]
        approval_id = new_id("apr")
        summary = {"to": action["to"], "subject": action["subject"], "body": action["body"], "attachments": action["attachments"]}
        conn.execute("INSERT INTO approvals (id, agent_id, task_id, action, action_digest, summary, reason, capability_id, status, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                     (approval_id, agent_id, task_id, action_type, digest, canonical_json(summary), reason, capability_id, self._now()))
        self._audit(conn, actor_type="system", actor_id="gateway", event="approval.requested", agent_id=agent_id, task_id=task_id, action=action_type,
                    action_digest=digest, approval_id=approval_id, reason=reason)
        return approval_id

    # ---------------------------------------------------------------- approvals
    def _approval_view(self, row: sqlite3.Row) -> dict[str, Any]:
        view = dict(row)
        view["summary"] = json.loads(view["summary"])
        if view["status"] == "approved" and view["expires_at"] and parse_ts(view["expires_at"]) <= self.clock.now():
            view["status"] = "expired"
        return view

    def list_approvals(self, agent_id: str | None = None, status: str | None = None, runta_agent_id: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if agent_id:
            clauses.append("a.agent_id = ?"); params.append(agent_id)
        if runta_agent_id:
            clauses.append("g.runta_agent_id = ?"); params.append(runta_agent_id)
        with self.store.read() as conn:
            rows = conn.execute("SELECT a.*, g.name AS agent_name, g.runta_agent_id FROM approvals a JOIN agents g ON g.id = a.agent_id"
                                + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY a.created_at DESC", params).fetchall()
        views = [self._approval_view(r) for r in rows]
        return [v for v in views if v["status"] == status] if status else views

    def get_approval(self, approval_id: str, agent_id: str | None = None) -> dict[str, Any]:
        with self.store.read() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        if row is None or (agent_id and row["agent_id"] != agent_id):
            raise WalletError(404, "approval_not_found", approval_id)
        return self._approval_view(row)

    def decide_approval(self, approval_id: str, decision: str, note: str | None = None) -> dict[str, Any]:
        if decision not in ("approve", "deny"):
            raise WalletError(400, "invalid_decision", "decision must be approve or deny")
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            if row is None:
                raise WalletError(404, "approval_not_found", approval_id)
            if row["status"] != "pending":
                raise WalletError(409, "approval_not_pending", f"approval is {row['status']}")
            status = "approved" if decision == "approve" else "denied"
            expires = fmt_ts(self.clock.now() + APPROVAL_TTL) if status == "approved" else None
            conn.execute("UPDATE approvals SET status = ?, decided_at = ?, expires_at = ?, note = ? WHERE id = ?", (status, self._now(), expires, note, approval_id))
            self._audit(conn, actor_type="owner", actor_id=self.owner_id, event=f"approval.{status}", agent_id=row["agent_id"], task_id=row["task_id"],
                        action=row["action"], action_digest=row["action_digest"], approval_id=approval_id)
            return self._approval_view(conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone())

    # ------------------------------------------------------------------ mailbox
    def inbox(self, agent_id: str, *, include_body: bool = True) -> list[dict[str, Any]]:
        with self.store.read() as conn:
            rows = conn.execute(
                "SELECT m.*, s.address AS sender, r.address AS recipient FROM messages m JOIN agents s ON s.id = m.sender_id "
                "JOIN agents r ON r.id = m.recipient_id WHERE m.recipient_id = ? ORDER BY m.created_at", (agent_id,)).fetchall()
        return [self._message_view(r, include_body) for r in rows]

    def list_messages(self, *, include_body: bool) -> list[dict[str, Any]]:
        with self.store.read() as conn:
            rows = conn.execute(
                "SELECT m.*, s.address AS sender, r.address AS recipient FROM messages m JOIN agents s ON s.id = m.sender_id "
                "JOIN agents r ON r.id = m.recipient_id ORDER BY m.created_at").fetchall()
        return [self._message_view(r, include_body) for r in rows]

    @staticmethod
    def _message_view(row: sqlite3.Row, include_body: bool) -> dict[str, Any]:
        view = {k: row[k] for k in ("id", "sender", "recipient", "subject", "action_digest", "audit_id", "created_at")}
        view["attachments"] = json.loads(row["attachments"])
        if include_body:
            view["body"] = row["body"]
        return view

    def read_attachment(self, agent_id: str, sha256: str) -> dict[str, Any]:
        """Recipients may read attachment bytes of messages delivered to them."""
        with self.store.read() as conn:
            for row in conn.execute("SELECT attachments FROM messages WHERE recipient_id = ?", (agent_id,)):
                if any(a["sha256"] == sha256 for a in json.loads(row["attachments"])):
                    blob = conn.execute("SELECT content FROM attachments WHERE sha256 = ?", (sha256,)).fetchone()
                    return {"sha256": sha256, "content_base64": base64.b64encode(blob["content"]).decode()}
        raise WalletError(404, "attachment_not_found", sha256)

    # -------------------------------------------------------------------- audit
    def audit(self, agent_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        with self.store.read() as conn:
            query = "SELECT * FROM audit" + (" WHERE agent_id = ?" if agent_id else "") + " ORDER BY seq DESC LIMIT ?"
            rows = conn.execute(query, ((agent_id, limit) if agent_id else (limit,))).fetchall()
        out = []
        for r in rows:
            view = dict(r)
            view["detail"] = json.loads(view["detail"]) if view["detail"] else None
            out.append(view)
        return out

