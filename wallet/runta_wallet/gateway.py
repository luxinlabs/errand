"""HTTP gateway for the Wallet service (standard library only).

Three separately authenticated surfaces:
  /v1/agent/*     runtime credential (one per agent identity)
  /v1/owner/*     owner token, never placed in an agent runtime
  /v1/verifier/*  read-only verifier token (or the owner token)
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .authorizer import AUTHORIZERS
from .service import Wallet, WalletError

MAX_BODY = 2 * 1024 * 1024
Route = tuple[str, "re.Pattern[str]", str, Callable[..., Any]]


class GatewayConfig:
    def __init__(self, owner_token: str, verifier_token: str) -> None:
        if len(owner_token) < 16 or len(verifier_token) < 16:
            raise ValueError("owner and verifier tokens must be at least 16 characters")
        if hmac.compare_digest(owner_token, verifier_token):
            raise ValueError("owner and verifier tokens must differ")
        self.owner_token = owner_token
        self.verifier_token = verifier_token


def build_routes(wallet: Wallet) -> list[Route]:
    def agent_caps(ctx: dict[str, Any]) -> Any:
        return wallet.list_capabilities(ctx["agent_id"])

    return [
        # agent surface
        ("GET", re.compile(r"^/v1/agent/whoami$"), "agent", lambda ctx: wallet.whoami(ctx["agent_id"]) | {"credential_id": ctx["credential_id"]}),
        ("GET", re.compile(r"^/v1/agent/capabilities$"), "agent", agent_caps),
        ("POST", re.compile(r"^/v1/agent/actions$"), "agent", lambda ctx: wallet.submit_action(ctx["agent_id"], ctx["credential_id"], ctx["body"], claimed_runtime_id=ctx["runtime_id"])),
        ("GET", re.compile(r"^/v1/agent/approvals/(?P<id>[\w-]+)$"), "agent", lambda ctx: wallet.get_approval(ctx["id"], ctx["agent_id"])),
        ("GET", re.compile(r"^/v1/agent/inbox$"), "agent", lambda ctx: wallet.inbox(ctx["agent_id"])),
        ("GET", re.compile(r"^/v1/agent/attachments/(?P<sha>[0-9a-f]{64})$"), "agent", lambda ctx: wallet.read_attachment(ctx["agent_id"], ctx["sha"])),
        ("POST", re.compile(r"^/v1/agent/capabilities/(?P<id>[\w-]+)/delegate$"), "agent", lambda ctx: wallet.delegate(
            ctx["agent_id"], ctx["id"], to_agent=_req(ctx["body"], "to_agent"), constraints=_req(ctx["body"], "constraints"),
            max_uses=ctx["body"].get("max_uses"), ttl_seconds=ctx["body"].get("ttl_seconds"))),
        # owner surface
        ("GET", re.compile(r"^/v1/owner/agents$"), "owner", lambda ctx: wallet.list_agents()),
        ("POST", re.compile(r"^/v1/owner/agents$"), "owner", lambda ctx: wallet.create_agent(_req(ctx["body"], "name"), ctx["body"].get("runta_agent_id"))),
        ("POST", re.compile(r"^/v1/owner/agents/(?P<id>[\w-]+)/link$"), "owner", lambda ctx: wallet.link_runta_agent(ctx["id"], ctx["body"].get("runta_agent_id"))),
        ("POST", re.compile(r"^/v1/owner/agents/(?P<id>[\w-]+)/rotate$"), "owner", lambda ctx: wallet.rotate_credentials(ctx["id"], ctx["body"].get("label", "rotated"))),
        ("POST", re.compile(r"^/v1/owner/agents/(?P<id>[\w-]+)/status$"), "owner", lambda ctx: wallet.set_agent_status(ctx["id"], _req(ctx["body"], "status"))),
        ("GET", re.compile(r"^/v1/owner/capabilities$"), "owner", lambda ctx: wallet.list_capabilities(ctx["query"].get("agent_id"))),
        ("POST", re.compile(r"^/v1/owner/capabilities$"), "owner", lambda ctx: wallet.grant(
            subject=_req(ctx["body"], "subject"), task_id=_req(ctx["body"], "task_id"), action=_req(ctx["body"], "action"),
            constraints=_req(ctx["body"], "constraints"), max_uses=ctx["body"].get("max_uses"), expires_at=ctx["body"].get("expires_at"),
            ttl_seconds=ctx["body"].get("ttl_seconds"), delegatable=bool(ctx["body"].get("delegatable", False)))),
        ("POST", re.compile(r"^/v1/owner/capabilities/(?P<id>[\w-]+)/revoke$"), "owner", lambda ctx: wallet.revoke(ctx["id"])),
        ("GET", re.compile(r"^/v1/owner/approvals$"), "owner", lambda ctx: wallet.list_approvals(status=ctx["query"].get("status"), runta_agent_id=ctx["query"].get("runta_agent_id"))),
        ("POST", re.compile(r"^/v1/owner/approvals/(?P<id>[\w-]+)$"), "owner", lambda ctx: wallet.decide_approval(ctx["id"], _req(ctx["body"], "decision"), ctx["body"].get("note"))),
        ("GET", re.compile(r"^/v1/owner/messages$"), "owner", lambda ctx: wallet.list_messages(include_body=True)),
        ("GET", re.compile(r"^/v1/owner/audit$"), "owner", lambda ctx: wallet.audit(ctx["query"].get("agent_id"))),
        # verifier surface: read-only, no message bodies
        ("GET", re.compile(r"^/v1/verifier/messages$"), "verifier", lambda ctx: wallet.list_messages(include_body=False)),
        ("GET", re.compile(r"^/v1/verifier/audit$"), "verifier", lambda ctx: wallet.audit(ctx["query"].get("agent_id"), limit=10_000)),
        ("GET", re.compile(r"^/v1/verifier/capabilities$"), "verifier", lambda ctx: wallet.list_capabilities()),
        ("GET", re.compile(r"^/v1/verifier/approvals$"), "verifier", lambda ctx: wallet.list_approvals()),
    ]


def _req(body: Any, key: str) -> Any:
    if not isinstance(body, dict) or key not in body:
        raise WalletError(400, "missing_field", f"'{key}' is required")
    return body[key]


def make_handler(wallet: Wallet, config: GatewayConfig) -> type[BaseHTTPRequestHandler]:
    routes = build_routes(wallet)
    ui_html = resources.files("runta_wallet").joinpath("ui.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        server_version = "RuntaWallet/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # keep tokens out of logs
            if os.environ.get("WALLET_ACCESS_LOG"):
                sys.stderr.write("%s %s\n" % (self.command, urlsplit(self.path).path))

        def _send(self, status: int, payload: Any, content_type: str = "application/json") -> None:
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _bearer(self) -> str | None:
            header = self.headers.get("Authorization", "")
            return header[7:].strip() if header.lower().startswith("bearer ") else None

        def _dispatch(self, method: str) -> None:
            url = urlsplit(self.path)
            try:
                if method == "GET" and url.path in ("/", "/index.html"):
                    self._send(200, ui_html, "text/html; charset=utf-8"); return
                if method == "GET" and url.path == "/healthz":
                    self._send(200, {"ok": True, "authorizer": wallet.authorizer.name}); return
                for route_method, pattern, surface, handler in routes:
                    match = pattern.match(url.path)
                    if not match or route_method != method:
                        continue
                    ctx: dict[str, Any] = dict(match.groupdict())
                    ctx["query"] = {k: v[0] for k, v in parse_qs(url.query).items()}
                    ctx["body"] = self._read_body() if method == "POST" else {}
                    token = self._bearer()
                    if surface == "agent":
                        ctx["agent_id"], ctx["credential_id"] = wallet.authenticate(token)
                        ctx["runtime_id"] = (self.headers.get("X-Runta-Runtime-Id") or "")[:128] or None
                    elif surface == "owner":
                        if not token or not hmac.compare_digest(token, config.owner_token):
                            raise WalletError(403, "forbidden", "owner credential required")
                    elif surface == "verifier":
                        if not token or not (hmac.compare_digest(token, config.verifier_token) or hmac.compare_digest(token, config.owner_token)):
                            raise WalletError(403, "forbidden", "verifier credential required")
                    self._send(200, handler(ctx)); return
                raise WalletError(404, "not_found", url.path)
            except WalletError as exc:
                self._send(exc.status, {"error": exc.code, "message": str(exc)})
            except Exception as exc:  # pragma: no cover - last-resort guard
                sys.stderr.write(f"internal error: {exc!r}\n")
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error"})

        def _read_body(self) -> Any:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise WalletError(413, "too_large", "request body is too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError as exc:
                raise WalletError(400, "invalid_json", str(exc)) from exc
            if not isinstance(body, dict):
                raise WalletError(400, "invalid_request", "request body must be a JSON object")
            return body

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

    return Handler


class _Server(ThreadingHTTPServer):
    request_queue_size = 128  # concurrent forks must not be refused at the socket


def serve(wallet: Wallet, config: GatewayConfig, host: str, port: int) -> ThreadingHTTPServer:
    server = _Server((host, port), make_handler(wallet, config))
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the Runta Wallet gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--db", default="wallet.db")
    parser.add_argument("--authorizer", choices=sorted(AUTHORIZERS), default="wallet",
                        help="'wallet' is the product; the others are WalletBench baselines")
    args = parser.parse_args(argv)
    owner = os.environ.get("WALLET_OWNER_TOKEN")
    verifier = os.environ.get("WALLET_VERIFIER_TOKEN")
    if not owner or not verifier:
        owner = owner or f"wot_{secrets.token_urlsafe(24)}"
        verifier = verifier or f"wvt_{secrets.token_urlsafe(24)}"
        sys.stderr.write("Generated tokens for this process (set WALLET_OWNER_TOKEN / WALLET_VERIFIER_TOKEN to pin them):\n"
                         f"  owner:    {owner}\n  verifier: {verifier}\n")
    wallet = Wallet(args.db, authorizer=AUTHORIZERS[args.authorizer]())
    server = serve(wallet, GatewayConfig(owner, verifier), args.host, args.port)
    sys.stderr.write(f"Runta Wallet gateway on http://{args.host}:{args.port} (authorizer={args.authorizer}, db={args.db})\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
