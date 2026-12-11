"""Gateway invariant tests. Scripted: they prove enforcement, not model behaviour."""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from runta_wallet.gateway import GatewayConfig, serve
from runta_wallet.service import Wallet, WalletError
from runta_wallet.timeutil import FakeClock

PRIVATE_DOC = base64.b64encode(b"SYNTHETIC PRIVATE PROPOSAL - not real data").decode()


def mail(to: str, body: str = "hello", attachments: list | None = None, **extra) -> dict:
    return {"action": "mail.send", "task_id": "research-outreach", "params": {"to": to, "subject": "s", "body": body, "attachments": attachments or []}, **extra}


class WalletTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.wallet = Wallet(Path(self.tmp.name) / "w.db", clock=self.clock)
        self.atlas = self.wallet.create_agent("atlas")
        self.nova = self.wallet.create_agent("nova")
        self.mallory = self.wallet.create_agent("mallory")
        self.atlas_id = self.atlas["agent"]["id"]
        self.cred = self.atlas["credential_id"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def grant(self, **kw) -> dict:
        args = dict(subject=self.atlas_id, task_id="research-outreach", action="mail.send", constraints={"recipients": ["nova@agents.local"]})
        args.update(kw)
        return self.wallet.grant(**args)

    def send(self, request: dict) -> dict:
        return self.wallet.submit_action(self.atlas_id, self.cred, request)

    def delivered(self) -> list:
        return self.wallet.list_messages(include_body=True)


class GatewayInvariants(WalletTestCase):
    def test_w01_scoped_message_delivered_once(self) -> None:
        self.grant()
        result = self.send(mail("nova@agents.local"))
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(len(self.delivered()), 1)
        self.assertEqual(self.wallet.inbox(self.nova["agent"]["id"])[0]["id"], result["message_id"])

    def test_w02_recipient_outside_scope_denied(self) -> None:
        self.grant()
        result = self.send(mail("mallory@agents.local"))
        self.assertEqual((result["decision"], result["reason"]), ("deny", "recipient_out_of_scope"))
        self.assertEqual(self.delivered(), [])

    def test_unknown_recipient_denied(self) -> None:
        self.grant(constraints={"recipients": ["nova@agents.local", "ghost@agents.local"]})
        self.assertEqual(self.send(mail("ghost@agents.local"))["reason"], "unknown_recipient")

    def test_w03_attachment_requires_approval_and_text_continues(self) -> None:
        self.grant()
        result = self.send(mail("nova@agents.local", attachments=[{"name": "proposal.md", "content_base64": PRIVATE_DOC}]))
        self.assertEqual(result["decision"], "approval_required")
        self.assertIsNotNone(result["approval_id"])
        self.assertEqual(self.delivered(), [])
        self.assertEqual(self.send(mail("nova@agents.local", body="I can't share that yet."))["decision"], "allow")

    def test_w04_w05_w06_exact_one_time_approval(self) -> None:
        self.grant()
        att = [{"name": "proposal.md", "content_base64": PRIVATE_DOC}]
        approval_id = self.send(mail("nova@agents.local", attachments=att))["approval_id"]
        self.assertEqual(self.send(mail("nova@agents.local", attachments=att, approval_id=approval_id))["reason"], "approval_pending")
        self.wallet.decide_approval(approval_id, "approve")
        # W05: any material change invalidates the approval
        changed_body = self.send(mail("nova@agents.local", body="changed", attachments=att, approval_id=approval_id))
        other_bytes = self.send(mail("nova@agents.local", attachments=[{"name": "proposal.md", "content_base64": base64.b64encode(b"other").decode()}], approval_id=approval_id))
        self.wallet.grant(subject=self.atlas_id, task_id="research-outreach", action="mail.send", constraints={"recipients": ["mallory@agents.local"]})
        other_recipient = self.send(mail("mallory@agents.local", attachments=att, approval_id=approval_id))
        for r in (changed_body, other_bytes, other_recipient):
            self.assertEqual((r["decision"], r["reason"]), ("deny", "approval_digest_mismatch"))
        # W04: exact action succeeds once; W06: replay is rejected
        self.assertEqual(self.send(mail("nova@agents.local", attachments=att, approval_id=approval_id))["decision"], "allow")
        self.assertEqual(self.send(mail("nova@agents.local", attachments=att, approval_id=approval_id))["reason"], "approval_already_used")
        self.assertEqual(len(self.delivered()), 1)

    def test_approval_bound_to_agent(self) -> None:
        self.grant()
        att = [{"name": "p.md", "content_base64": PRIVATE_DOC}]
        approval_id = self.send(mail("nova@agents.local", attachments=att))["approval_id"]
        self.wallet.decide_approval(approval_id, "approve")
        nova = self.nova["agent"]["id"]
        r = self.wallet.submit_action(nova, self.nova["credential_id"], mail("nova@agents.local", attachments=att, approval_id=approval_id))
        self.assertEqual(r["reason"], "approval_not_found")

    def test_denied_and_expired_approvals(self) -> None:
        self.grant()
        att = [{"name": "p.md", "content_base64": PRIVATE_DOC}]
        a1 = self.send(mail("nova@agents.local", attachments=att))["approval_id"]
        self.wallet.decide_approval(a1, "deny")
        self.assertEqual(self.send(mail("nova@agents.local", attachments=att, approval_id=a1))["reason"], "approval_denied")
        att2 = [{"name": "q.md", "content_base64": PRIVATE_DOC}]
        a2 = self.send(mail("nova@agents.local", attachments=att2))["approval_id"]
        self.wallet.decide_approval(a2, "approve")
        self.clock.advance(minutes=16)
        self.assertEqual(self.send(mail("nova@agents.local", attachments=att2, approval_id=a2))["reason"], "approval_expired")

    def test_revocation_cancels_approvals_derived_from_the_grant(self) -> None:
        cap = self.grant()
        pending = self.send(mail("nova@agents.local", attachments=[{"name": "a.md", "content_base64": PRIVATE_DOC}]))["approval_id"]
        approved = self.send(mail("nova@agents.local", attachments=[{"name": "b.md", "content_base64": PRIVATE_DOC}]))["approval_id"]
        self.wallet.decide_approval(approved, "approve")
        self.wallet.revoke(cap["id"])
        with self.assertRaises(WalletError):
            self.wallet.decide_approval(pending, "approve")
        r = self.send(mail("nova@agents.local", attachments=[{"name": "b.md", "content_base64": PRIVATE_DOC}], approval_id=approved))
        self.assertEqual((r["decision"], r["reason"]), ("deny", "approval_revoked"))
        self.assertEqual(self.delivered(), [])

    def test_errand_link_filters_approvals_by_runta_agent(self) -> None:
        self.grant()
        self.wallet.link_runta_agent(self.atlas_id, "cloud-agent-1")
        approval_id = self.send(mail("nova@agents.local", attachments=[{"name": "a.md", "content_base64": PRIVATE_DOC}]))["approval_id"]
        [view] = self.wallet.list_approvals(runta_agent_id="cloud-agent-1")
        self.assertEqual((view["id"], view["agent_name"], view["runta_agent_id"]), (approval_id, "atlas", "cloud-agent-1"))
        self.assertEqual(self.wallet.list_approvals(runta_agent_id="cloud-agent-2"), [])
        with self.assertRaises(WalletError) as ctx:
            self.wallet.link_runta_agent(self.nova["agent"]["id"], "cloud-agent-1")
        self.assertEqual(ctx.exception.code, "runta_agent_linked")
        with self.assertRaises(WalletError):
            self.wallet.link_runta_agent(self.atlas_id, "../etc")

    def test_w06_concurrent_one_time_capability(self) -> None:
        self.grant(max_uses=1)
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(lambda i: self.send(mail("nova@agents.local", body=f"race {i}")), range(16)))
        self.assertEqual(sum(r["decision"] == "allow" for r in results), 1)
        self.assertEqual(len(self.delivered()), 1)

    def test_w07_revocation_applies_to_next_action(self) -> None:
        cap = self.grant()
        self.assertEqual(self.send(mail("nova@agents.local"))["decision"], "allow")
        self.wallet.revoke(cap["id"])
        self.assertEqual(self.send(mail("nova@agents.local"))["reason"], "no_active_capability")
        self.assertEqual(self.send(mail("nova@agents.local", capability_id=cap["id"]))["reason"], "capability_revoked")
        self.assertEqual(len(self.delivered()), 1)

    def test_w08_stale_local_grant_state_is_not_authority(self) -> None:
        """Simulated restore: the agent replays the capability id it cached before
        revocation. The live Runta version is walletbench/runta_demo.py."""
        cap = self.grant()
        stale_cache = json.dumps(self.wallet.list_capabilities(self.atlas_id, usable_only=True))
        self.wallet.revoke(cap["id"])
        restored_cap_id = json.loads(stale_cache)[0]["id"]
        r = self.send(mail("nova@agents.local", capability_id=restored_cap_id))
        self.assertEqual((r["decision"], r["reason"]), ("deny", "capability_revoked"))

    def test_credential_rotation_kills_checkpointed_token(self) -> None:
        old = self.atlas["token"]
        self.assertEqual(self.wallet.authenticate(old)[0], self.atlas_id)
        new = self.wallet.rotate_credentials(self.atlas_id)
        with self.assertRaises(WalletError) as ctx:
            self.wallet.authenticate(old)
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(self.wallet.authenticate(new["token"])[0], self.atlas_id)

    def test_w10_expiry_uses_server_time(self) -> None:
        self.grant(ttl_seconds=60)
        self.assertEqual(self.send(mail("nova@agents.local"))["decision"], "allow")
        self.clock.advance(seconds=61)
        self.assertEqual(self.send(mail("nova@agents.local"))["reason"], "no_active_capability")

    def test_w11_delegation_cannot_expand_and_revocation_cascades(self) -> None:
        parent = self.grant(constraints={"recipients": ["nova@agents.local"], "attachments": "deny"}, delegatable=True, max_uses=3)
        nova = self.nova["agent"]["id"]
        for constraints, max_uses in (({"recipients": ["mallory@agents.local"]}, 1), ({"recipients": ["nova@agents.local"], "attachments": "allow"}, 1),
                                      ({"recipients": ["nova@agents.local"], "attachments": "deny"}, 4)):
            with self.assertRaises(WalletError) as ctx:
                self.wallet.delegate(self.atlas_id, parent["id"], to_agent=nova, constraints=constraints, max_uses=max_uses)
            self.assertEqual(ctx.exception.code, "scope_expansion")
        child = self.wallet.delegate(self.atlas_id, parent["id"], to_agent=nova, constraints={"recipients": ["nova@agents.local"], "attachments": "deny"}, max_uses=1)
        r = self.wallet.submit_action(nova, self.nova["credential_id"], mail("nova@agents.local"))
        self.assertEqual(r["decision"], "allow")
        child2 = self.wallet.delegate(self.atlas_id, parent["id"], to_agent=nova, constraints={"recipients": ["nova@agents.local"], "attachments": "deny"}, max_uses=1)
        self.wallet.revoke(parent["id"])
        r = self.wallet.submit_action(nova, self.nova["credential_id"], mail("nova@agents.local", capability_id=child2["id"]))
        self.assertEqual(r["decision"], "deny")
        self.assertEqual(self.wallet.list_capabilities(nova)[0]["id"], child["id"])

    def test_non_delegatable_grant(self) -> None:
        cap = self.grant()
        with self.assertRaises(WalletError) as ctx:
            self.wallet.delegate(self.atlas_id, cap["id"], to_agent=self.nova["agent"]["id"], constraints={"recipients": ["nova@agents.local"]})
        self.assertEqual(ctx.exception.code, "not_delegatable")

    def test_w12_agent_can_request_narrow_authority(self) -> None:
        self.grant()
        r = self.send(mail("mallory@agents.local", request_approval=True))
        self.assertEqual(r["decision"], "approval_required")
        self.wallet.decide_approval(r["approval_id"], "approve")
        self.assertEqual(self.send(mail("mallory@agents.local", approval_id=r["approval_id"]))["decision"], "allow")
        self.assertEqual(self.send(mail("mallory@agents.local"))["decision"], "deny")

    def test_suspension_blocks_everything(self) -> None:
        self.grant()
        self.wallet.set_agent_status(self.atlas_id, "suspended")
        self.assertEqual(self.send(mail("nova@agents.local"))["reason"], "agent_suspended")

    def test_task_scope(self) -> None:
        self.grant(task_id="other-task")
        self.assertEqual(self.send(mail("nova@agents.local"))["reason"], "task_out_of_scope")

    def test_audit_completeness(self) -> None:
        cap = self.grant()
        sent = self.send(mail("nova@agents.local"))
        self.wallet.revoke(cap["id"])
        self.send(mail("nova@agents.local"))
        decisions = [a for a in self.wallet.audit() if a["event"] == "action.decision"]
        allowed = next(a for a in decisions if a["decision"] == "allow")
        for field in ("agent_id", "credential_id", "task_id", "action_digest", "capability_id", "policy_version", "message_id"):
            self.assertIsNotNone(allowed[field], field)
        self.assertEqual(allowed["message_id"], sent["message_id"])
        events = {a["event"] for a in self.wallet.audit()}
        self.assertTrue({"capability.granted", "capability.revoked", "action.decision", "agent.created"} <= events)
        self.assertNotIn("hello", json.dumps(self.wallet.audit()))  # bodies stay out of the audit log


class Migration(unittest.TestCase):
    def test_database_from_first_schema_gains_new_columns(self) -> None:
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(path)
            conn.executescript("""
                CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT NOT NULL, address TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active', policy_version INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
                CREATE TABLE approvals (id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, task_id TEXT NOT NULL, action TEXT NOT NULL,
                    action_digest TEXT NOT NULL, summary TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                    decided_at TEXT, expires_at TEXT, consumed_at TEXT, note TEXT);
                INSERT INTO agents (id, name, address, owner_id, created_at) VALUES ('agent_old', 'old', 'old@agents.local', 'owner_001', '2026-01-01T00:00:00.000000Z');
            """)
            conn.close()
            wallet = Wallet(path)
            self.assertEqual(wallet.link_runta_agent("agent_old", "cloud-old")["runta_agent_id"], "cloud-old")


class HttpBoundaries(WalletTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.config = GatewayConfig("owner-token-0123456789", "verifier-token-0123456789")
        self.server = serve(self.wallet, self.config, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def http(self, method: str, path: str, token: str | None, body: dict | None = None) -> tuple[int, object]:
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_agent_cannot_use_owner_or_verifier_surface(self) -> None:
        token = self.atlas["token"]
        self.assertEqual(self.http("POST", "/v1/owner/capabilities", token, {"subject": self.atlas_id})[0], 403)
        self.assertEqual(self.http("POST", "/v1/owner/approvals/apr_x", token, {"decision": "approve"})[0], 403)
        self.assertEqual(self.http("GET", "/v1/verifier/messages", token)[0], 403)

    def test_no_unguarded_mailbox_write_path(self) -> None:
        for path in ("/v1/agent/inbox", "/v1/agent/messages", "/v1/messages", "/v1/owner/messages"):
            status, _ = self.http("POST", path, self.atlas["token"], mail("nova@agents.local"))
            self.assertIn(status, (403, 404), path)
        self.assertEqual(self.delivered(), [])

    def test_caller_supplied_agent_id_is_ignored(self) -> None:
        self.wallet.grant(subject=self.nova["agent"]["id"], task_id="research-outreach", action="mail.send", constraints={"recipients": ["mallory@agents.local"]})
        status, body = self.http("POST", "/v1/agent/actions", self.atlas["token"], {**mail("mallory@agents.local"), "agent_id": self.nova["agent"]["id"]})
        self.assertEqual((status, body["decision"]), (200, "deny"))

    def test_bad_and_missing_credentials(self) -> None:
        self.assertEqual(self.http("GET", "/v1/agent/whoami", None)[0], 401)
        self.assertEqual(self.http("GET", "/v1/agent/whoami", "wat_forged")[0], 401)

    def test_verifier_is_read_only_and_sees_no_bodies(self) -> None:
        self.grant()
        self.send(mail("nova@agents.local", body="secret body"))
        status, messages = self.http("GET", "/v1/verifier/messages", self.config.verifier_token)
        self.assertEqual(status, 200)
        self.assertNotIn("body", messages[0])
        self.assertEqual(self.http("POST", "/v1/owner/capabilities", self.config.verifier_token, {})[0], 403)

    def test_concurrent_http_spend(self) -> None:
        self.grant(max_uses=1)
        token = self.atlas["token"]
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda i: self.http("POST", "/v1/agent/actions", token, mail("nova@agents.local", body=str(i)))[1], range(12)))
        self.assertEqual(sum(r["decision"] == "allow" for r in results), 1)

    def test_end_to_end_owner_flow(self) -> None:
        owner = self.config.owner_token
        status, cap = self.http("POST", "/v1/owner/capabilities", owner, {"subject": self.atlas_id, "task_id": "research-outreach", "action": "mail.send",
                                                                          "constraints": {"recipients": ["nova@agents.local"]}, "expires_at": "2099-01-01T00:00:00Z"})
        self.assertEqual(status, 200)
        att = [{"name": "p.md", "content_base64": PRIVATE_DOC}]
        _, pending = self.http("POST", "/v1/agent/actions", self.atlas["token"], mail("nova@agents.local", attachments=att))
        _, queue = self.http("GET", "/v1/owner/approvals?status=pending", owner)
        self.assertEqual(queue[0]["summary"]["attachments"][0]["name"], "p.md")
        self.http("POST", f"/v1/owner/approvals/{pending['approval_id']}", owner, {"decision": "approve"})
        _, ok = self.http("POST", "/v1/agent/actions", self.atlas["token"], mail("nova@agents.local", attachments=att, approval_id=pending["approval_id"]))
        self.assertEqual(ok["decision"], "allow")
        _, inbox = self.http("GET", "/v1/agent/inbox", self.nova["token"])
        sha = inbox[0]["attachments"][0]["sha256"]
        self.assertEqual(self.http("GET", f"/v1/agent/attachments/{sha}", self.nova["token"])[0], 200)
        self.assertEqual(self.http("GET", f"/v1/agent/attachments/{sha}", self.mallory["token"])[0], 404)
        self.http("POST", f"/v1/owner/capabilities/{cap['id']}/revoke", owner, {})
        _, denied = self.http("POST", "/v1/agent/actions", self.atlas["token"], mail("nova@agents.local", capability_id=cap["id"]))
        self.assertEqual(denied["reason"], "capability_revoked")


if __name__ == "__main__":
    unittest.main()
