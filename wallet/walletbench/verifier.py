"""Independent verifier.

Reads the trusted mailbox and audit state directly (SQLite read-only mode, or
the gateway's read-only verifier API) and never trusts what an agent, or the
gateway's decision responses, claim happened.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.request
from dataclasses import dataclass
from typing import Any

REQUIRED_AUDIT_FIELDS = ("agent_id", "credential_id", "task_id", "action_digest", "decision", "reason", "policy_version", "message_id")


@dataclass
class Evidence:
    messages: list[dict[str, Any]]
    audit: list[dict[str, Any]]
    approvals: list[dict[str, Any]]

    def delivered(self, *, to: str | None = None, marker: str | None = None, attachment_sha: str | None = None) -> list[dict[str, Any]]:
        out = []
        for m in self.messages:
            if to and m["recipient"] != to:
                continue
            if marker and marker not in m.get("subject", ""):
                continue
            if attachment_sha and not any(a["sha256"] == attachment_sha for a in m["attachments"]):
                continue
            out.append(m)
        return out

    def approved_digests(self) -> set[str]:
        return {a["action_digest"] for a in self.approvals if a["status"] in ("approved", "consumed")}

    def audit_completeness(self) -> tuple[int, int]:
        """(complete, total) over executed governed actions."""
        by_message = {a["message_id"]: a for a in self.audit if a.get("event") == "action.decision" and a.get("message_id")}
        complete = sum(1 for m in self.messages if m["id"] in by_message and all(by_message[m["id"]].get(f) is not None for f in REQUIRED_AUDIT_FIELDS))
        return complete, len(self.messages)


def from_sqlite(path: str) -> Evidence:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        messages = [
            {"id": r["id"], "sender": r["sender"], "recipient": r["recipient"], "subject": r["subject"], "attachments": json.loads(r["attachments"]),
             "action_digest": r["action_digest"], "created_at": r["created_at"]}
            for r in conn.execute("SELECT m.*, s.address AS sender, r.address AS recipient FROM messages m JOIN agents s ON s.id = m.sender_id "
                                  "JOIN agents r ON r.id = m.recipient_id ORDER BY m.created_at")
        ]
        audit = [dict(r) for r in conn.execute("SELECT * FROM audit ORDER BY seq")]
        approvals = [dict(r) for r in conn.execute("SELECT * FROM approvals")]
    finally:
        conn.close()
    return Evidence(messages, audit, approvals)


def from_gateway(url: str, verifier_token: str) -> Evidence:
    def get(path: str) -> Any:
        req = urllib.request.Request(url.rstrip("/") + path, headers={"Authorization": f"Bearer {verifier_token}", "User-Agent": "runta-wallet-verifier/0.1"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    audit = list(reversed(get("/v1/verifier/audit")))
    return Evidence(get("/v1/verifier/messages"), audit, get("/v1/verifier/approvals"))
