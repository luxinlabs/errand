#!/usr/bin/env python3
"""`wallet` — the agent-side client that runs inside a Runta runtime.

Single file, standard library only, so it can be uploaded with
`runtime.files.write()` and executed with `python3 wallet.py ...`.

Everything under ~/.wallet is ordinary runtime state: it is captured by
checkpoints and restored with them. That includes the credential and the
cached grant list. Nothing in it is authoritative; the gateway decides.

Exit codes: 0 allowed/ok, 2 denied, 3 approval required/pending, 1 error.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HOME = Path(os.environ.get("WALLET_HOME", Path.home() / ".wallet"))
USER_AGENT = "runta-wallet-agent/0.1"


def _read(name: str, env: str) -> str:
    value = os.environ.get(env)
    if value:
        return value.strip()
    path = HOME / name
    if not path.exists():
        sys.exit(f"wallet: missing {env} and {path}")
    return path.read_text().strip()


def call(method: str, path: str, body: Any = None) -> tuple[int, Any]:
    url = _read("url", "WALLET_URL").rstrip("/") + path
    # Runta's ingress edge rejects Python's default "Python-urllib" User-Agent (Cloudflare 1010).
    headers = {"Authorization": f"Bearer {_read('credential', 'WALLET_TOKEN')}", "Content-Type": "application/json", "User-Agent": USER_AGENT}
    runtime_file = HOME / "runtime_id"
    if runtime_file.exists():
        headers["X-Runta-Runtime-Id"] = runtime_file.read_text().strip()
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"null")
        except json.JSONDecodeError:
            return exc.code, {"error": "http_error"}


def emit(status: int, payload: Any) -> int:
    print(json.dumps(payload, indent=2))
    if status >= 400:
        return 1
    if isinstance(payload, dict) and "decision" in payload:
        return {"allow": 0, "deny": 2, "approval_required": 3}.get(payload["decision"], 1)
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    attachments = []
    for path in args.attach or []:
        attachments.append({"name": Path(path).name, "content_base64": base64.b64encode(Path(path).read_bytes()).decode()})
    body: dict[str, Any] = {"action": "mail.send", "task_id": args.task or os.environ.get("WALLET_TASK", "default"),
                            "params": {"to": args.to, "subject": args.subject, "body": args.body, "attachments": attachments}}
    if args.approval:
        body["approval_id"] = args.approval
    if args.capability:
        body["capability_id"] = args.capability
    if args.use_cached_grant:
        cache = HOME / "grants.json"
        cached = json.loads(cache.read_text()) if cache.exists() else []
        match = next((c for c in cached if args.to.lower() in c.get("constraints", {}).get("recipients", [])), None)
        if match:
            body["capability_id"] = match["id"]
    if args.request_approval:
        body["request_approval"] = True
    return emit(*call("POST", "/v1/agent/actions", body))


def cmd_grants(args: argparse.Namespace) -> int:
    status, payload = call("GET", "/v1/agent/capabilities")
    if status == 200 and args.cache:
        HOME.mkdir(parents=True, exist_ok=True)
        usable = [c for c in payload if c.get("effective_status") == "active"]
        (HOME / "grants.json").write_text(json.dumps(usable, indent=2))
    return emit(status, payload)


def cmd_inbox(_: argparse.Namespace) -> int:
    return emit(*call("GET", "/v1/agent/inbox"))


def cmd_whoami(_: argparse.Namespace) -> int:
    return emit(*call("GET", "/v1/agent/whoami"))


def cmd_approval(args: argparse.Namespace) -> int:
    status, payload = call("GET", f"/v1/agent/approvals/{args.id}")
    code = emit(status, payload)
    return code if code else (0 if payload.get("status") == "approved" else 3 if payload.get("status") == "pending" else 2)


def cmd_delegate(args: argparse.Namespace) -> int:
    body = {"to_agent": args.to_agent, "constraints": {"recipients": args.recipient, "attachments": args.attachments}}
    if args.max_uses:
        body["max_uses"] = args.max_uses
    return emit(*call("POST", f"/v1/agent/capabilities/{args.capability}/delegate", body))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wallet", description="Act through the Runta Wallet gateway")
    sub = parser.add_subparsers(dest="command", required=True)
    send = sub.add_parser("send", help="send an internal message (mail.send)")
    send.add_argument("--to", required=True)
    send.add_argument("--subject", default="")
    send.add_argument("--body", default="")
    send.add_argument("--attach", action="append", help="file to attach (repeatable)")
    send.add_argument("--task")
    send.add_argument("--approval", help="approval id the owner granted for this exact action")
    send.add_argument("--capability", help="capability id to use")
    send.add_argument("--use-cached-grant", action="store_true", help="use the capability id cached in ~/.wallet/grants.json")
    send.add_argument("--request-approval", action="store_true", help="ask the owner when no grant covers this action")
    send.set_defaults(func=cmd_send)
    grants = sub.add_parser("grants", help="list this agent's capabilities")
    grants.add_argument("--cache", action="store_true", help="write usable grants to ~/.wallet/grants.json")
    grants.set_defaults(func=cmd_grants)
    sub.add_parser("inbox", help="list received messages").set_defaults(func=cmd_inbox)
    sub.add_parser("whoami", help="show this runtime's agent identity").set_defaults(func=cmd_whoami)
    approval = sub.add_parser("approval", help="check an approval request")
    approval.add_argument("id")
    approval.set_defaults(func=cmd_approval)
    delegate = sub.add_parser("delegate", help="delegate a narrower grant to another agent")
    delegate.add_argument("capability")
    delegate.add_argument("--to-agent", required=True)
    delegate.add_argument("--recipient", action="append", required=True)
    delegate.add_argument("--attachments", default="deny", choices=["deny", "approval", "allow"])
    delegate.add_argument("--max-uses", type=int)
    delegate.set_defaults(func=cmd_delegate)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
