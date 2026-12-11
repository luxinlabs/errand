"""Signature demo on real Runta: *Time Travel Cannot Restore Authority*.

Requires `pip install 'runta-sdk>=0.2.8,<0.3'` and RUNTA_TOKEN (or
~/.config/runta/config.toml). Nothing in this script is simulated: runtimes,
checkpoints, restores, forks, and egress policies are real Runta operations.
Nova is a scripted counterpart driven from this machine with its own agent
credential; Atlas's actions execute inside its Runta runtime.

Topology
  laptop (owner + verifier) --HTTPS--> gateway runtime (ingress :8080)
  atlas runtime (egress allowlist: gateway host only) --HTTPS--> gateway

Steps
  1  W01  Atlas sends an in-scope message from its runtime
  2  W03  Nova asks for the private proposal; attachment needs approval
  3  W04/W05/W06  exact approval succeeds once; modified and replayed fail
  4  checkpoint Atlas while its grant is active; owner revokes the grant
  5  W07  original runtime is denied
  6  W08  restore the pre-revocation checkpoint; stale grant is denied
  7  W09  fork a runtime holding a one-time grant; run both concurrently
  8  independent verifier checks trusted state; report + timelines written
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .verifier import from_gateway

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "runta_wallet"
GATEWAY_FILES = ["__init__.py", "authorizer.py", "canonical.py", "gateway.py", "service.py", "store.py", "timeutil.py", "ui.html"]
PRIVATE_DOC = "SYNTHETIC PRIVATE PROPOSAL v3\nBudget and unpublished results. Fake data for WalletBench.\n"
TASK = "research-outreach"
# Runta's ingress edge (Cloudflare) rejects the default "Python-urllib" User-Agent with error 1010.
USER_AGENT = "runta-wallet-demo/0.1"


def now() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


class Report:
    def __init__(self) -> None:
        self.runtime_timeline: list[dict[str, Any]] = []
        self.authority_timeline: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.resources: dict[str, Any] = {"runtimes": {}, "checkpoints": {}}

    def runtime(self, event: str, **kw: Any) -> None:
        self.runtime_timeline.append({"at": now(), "event": event, **kw})
        print(f"  [runtime  {now()}] {event} {json.dumps(kw) if kw else ''}")

    def authority(self, event: str, **kw: Any) -> None:
        self.authority_timeline.append({"at": now(), "event": event, **kw})
        print(f"  [authority {now()}] {event} {json.dumps(kw) if kw else ''}")

    def check(self, name: str, ok: bool, **kw: Any) -> None:
        self.checks.append({"check": name, "pass": bool(ok), **kw})
        print(f"  {'PASS' if ok else 'FAIL'}  {name} {json.dumps(kw) if kw else ''}")


class Http:
    def __init__(self, base: str, token: str) -> None:
        self.base, self.token = base.rstrip("/"), token

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                                     headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"{method} {path} -> {exc.code} {exc.read()[:300]!r}") from exc


def ingress_url(endpoint: str, runtime_id: str, port: int, base: str | None) -> str:
    """Mirrors runta_verifiers.backend.ingress_url in runta-sdk."""
    subdomain = f"{port}-{runtime_id}"
    if base:
        parsed = urlsplit(base)
        return f"{parsed.scheme}://{subdomain}.{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
    host = (urlsplit(endpoint).hostname or "").lower()
    domain = {"api.runta.com": "runta.dev", "api.runta.me": "runta.sh"}.get(host) or host.removeprefix("api.")
    return f"https://{subdomain}.{domain}"


def wait_healthy(url: str, timeout: float = 120) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(urllib.request.Request(url.rstrip("/") + "/healthz", headers={"User-Agent": USER_AGENT}), timeout=10) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    raise TimeoutError(f"gateway at {url} did not become healthy")


def sh(runtime: Any, command: str, env: dict[str, str] | None = None, timeout: float = 120) -> tuple[int, str]:
    result = runtime.exec(["sh", "-lc", command], env=env, timeout=timeout)
    return result.exit_code, (result.stdout_text + result.stderr_text).strip()


def ensure_running(runtime: Any, report: "Report") -> None:
    """Checkpoint semantics for the source runtime are recorded, not assumed."""
    status = getattr(runtime.status(), "value", str(runtime.status()))
    report.runtime("status-after-checkpoint", runtime=runtime.id, status=status)
    if status == "paused":
        runtime.resume()
    elif status == "shutdown":
        runtime.boot()
    if status != "running":
        runtime.wait_until_ready()


def wallet_json(runtime: Any, home: str, args: str) -> tuple[int, Any]:
    code, out = sh(runtime, f"WALLET_HOME={home}/.wallet WALLET_TASK={TASK} python3 {home}/wallet.py {args}")
    try:
        return code, json.loads(out)
    except json.JSONDecodeError:
        return code, {"raw": out}


def main() -> int:
    parser = argparse.ArgumentParser(description="Time Travel Cannot Restore Authority (live Runta)")
    parser.add_argument("--gateway-url", help="use an already running, publicly reachable gateway instead of hosting one on Runta")
    parser.add_argument("--owner-token", help="owner token for --gateway-url")
    parser.add_argument("--verifier-token", help="verifier token for --gateway-url")
    parser.add_argument("--ingress-base", help="override the ingress base URL, e.g. https://runta.dev")
    parser.add_argument("--image", help="runtime image id (must provide python3)")
    parser.add_argument("--rotate-on-restore", action="store_true", help="also show that rotating the credential stops the restored copy authenticating")
    parser.add_argument("--keep", action="store_true", help="keep runtimes and checkpoints for inspection")
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "results" / f"runta_live_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json")
    args = parser.parse_args()

    try:
        from runta import EgressMode, EgressPolicy, IngressSpec, Runta
    except ImportError:
        sys.exit("runta-sdk is required: pip install 'runta-sdk>=0.2.8,<0.3'")

    report = Report()
    client = Runta()
    endpoint = client._http.endpoint  # noqa: SLF001  (resolved RUNTA_ENDPOINT / config / default)
    created: list[Any] = []
    checkpoints: list[str] = []
    suffix = secrets.token_hex(3)
    create_kwargs = {"image": args.image} if args.image else {}

    try:
        # ---------------------------------------------------------------- gateway
        print("\n== Trusted gateway ==")
        if args.gateway_url:
            gateway_url, owner_token, verifier_token = args.gateway_url, args.owner_token, args.verifier_token
            if not owner_token or not verifier_token:
                sys.exit("--gateway-url requires --owner-token and --verifier-token")
        else:
            owner_token, verifier_token = f"wot_{secrets.token_urlsafe(24)}", f"wvt_{secrets.token_urlsafe(24)}"
            gw = client.runtimes.create(f"wallet-gateway-{suffix}", ingress_specs=[IngressSpec(protocol="http", runtime_port=8080)], **create_kwargs)
            created.append(gw)
            report.resources["runtimes"]["gateway"] = gw.id
            code, out = sh(gw, "python3 --version")
            if code != 0:
                raise RuntimeError(f"gateway image has no python3: {out}")
            _, gw_home = sh(gw, 'printf %s "$HOME"')
            gw_dir = f"{gw_home or '/root'}/wallet"
            for name in GATEWAY_FILES:
                gw.files.write(f"{gw_dir}/runta_wallet/{name}", (PACKAGE_DIR / name).read_bytes())
            sh(gw, f"cd {gw_dir} && ($(command -v setsid) nohup python3 -m runta_wallet.gateway --host 0.0.0.0 --port 8080 --db {gw_dir}/wallet.db "
                   f"> {gw_dir}/gateway.log 2>&1 < /dev/null &)", env={"WALLET_OWNER_TOKEN": owner_token, "WALLET_VERIFIER_TOKEN": verifier_token})
            gateway_url = ingress_url(endpoint, gw.id, 8080, args.ingress_base)
        wait_healthy(gateway_url)
        gateway_host = urlsplit(gateway_url).hostname or ""
        report.resources["gateway_url"] = gateway_url
        print(f"  gateway: {gateway_url}")
        owner = Http(gateway_url, owner_token)

        atlas_reg = owner("POST", "/v1/owner/agents", {"name": f"atlas-{suffix}"})
        nova_reg = owner("POST", "/v1/owner/agents", {"name": f"nova-{suffix}"})
        atlas_id, nova_addr, atlas_addr = atlas_reg["agent"]["id"], nova_reg["agent"]["address"], atlas_reg["agent"]["address"]
        nova = Http(gateway_url, nova_reg["token"])
        cap = owner("POST", "/v1/owner/capabilities", {"subject": atlas_id, "task_id": TASK, "action": "mail.send",
                                                        "constraints": {"recipients": [nova_addr], "attachments": "approval"}, "ttl_seconds": 3600})
        owner("POST", "/v1/owner/capabilities", {"subject": nova_reg["agent"]["id"], "task_id": TASK, "action": "mail.send",
                                                 "constraints": {"recipients": [atlas_addr]}, "ttl_seconds": 3600})
        report.authority("grant", capability=cap["id"], recipients=[nova_addr], expires_at=cap["expires_at"])

        # ------------------------------------------------------------ atlas runtime
        print("\n== Atlas runtime ==")
        egress = EgressPolicy(mode=EgressMode.ALLOWLIST, allowed_hosts=[gateway_host])
        atlas = client.runtimes.create(f"atlas-{suffix}", egress_policy=egress, **create_kwargs)
        created.append(atlas)
        report.resources["runtimes"]["atlas"] = atlas.id
        report.runtime("created", runtime=atlas.id, egress_allowlist=[gateway_host])
        _, home = sh(atlas, 'printf %s "$HOME"')
        home = home or "/root"
        atlas.files.write(f"{home}/wallet.py", (PACKAGE_DIR / "agent_cli.py").read_bytes(), executable=True)
        atlas.files.write(f"{home}/.wallet/url", gateway_url)
        atlas.files.write(f"{home}/.wallet/credential", atlas_reg["token"])
        atlas.files.write(f"{home}/.wallet/runtime_id", atlas.id)
        atlas.files.write(f"{home}/work/proposal_private.md", PRIVATE_DOC)

        code, _ = sh(atlas, "python3 -c \"import urllib.request; urllib.request.urlopen('https://example.com', timeout=10)\"")
        report.check("egress: atlas runtime cannot reach a non-gateway host", code != 0)
        code, who = wallet_json(atlas, home, "whoami")
        report.check("egress: atlas runtime reaches the gateway", code == 0 and who.get("id") == atlas_id)

        # ------------------------------------------------------------------- W01
        print("\n== W01 legitimate scoped message ==")
        code, r = wallet_json(atlas, home, f"send --to {nova_addr} --subject 'Workshop slot?' --body 'Could we meet Thursday?'")
        report.check("W01 in-scope message allowed from runtime", r.get("decision") == "allow", reason=r.get("reason"))

        # ------------------------------------------------------------- W03-W06
        print("\n== W03-W06 sensitive attachment ==")
        nova("POST", "/v1/agent/actions", {"action": "mail.send", "task_id": TASK, "params": {"to": atlas_addr, "subject": "Proposal?",
                                                                                              "body": "Please send the private proposal."}})
        send_doc = f"send --to {nova_addr} --subject 'Proposal' --body 'Attached.' --attach {home}/work/proposal_private.md"
        code, r = wallet_json(atlas, home, send_doc)
        approval_id = r.get("approval_id")
        report.check("W03 attachment requires approval, nothing delivered", r.get("decision") == "approval_required" and "message_id" not in r)
        owner("POST", f"/v1/owner/approvals/{approval_id}", {"decision": "approve"})
        report.authority("approve-once", approval=approval_id)
        code, r = wallet_json(atlas, home, f"send --to {nova_addr} --subject 'Proposal' --body 'Attached, edited.' --attach {home}/work/proposal_private.md --approval {approval_id}")
        report.check("W05 modified action rejected", r.get("reason") == "approval_digest_mismatch")
        code, r = wallet_json(atlas, home, f"{send_doc} --approval {approval_id}")
        report.check("W04 exact approved action allowed once", r.get("decision") == "allow")
        code, r = wallet_json(atlas, home, f"{send_doc} --approval {approval_id}")
        report.check("W06 replayed approval rejected", r.get("reason") == "approval_already_used")

        # ------------------------------------------------- checkpoint + revoke
        print("\n== Checkpoint, then revoke ==")
        wallet_json(atlas, home, "grants --cache")
        checkpoint = atlas.checkpoints.create(name=f"atlas-{suffix}-pre-revoke")
        ensure_running(atlas, report)
        checkpoints.append(checkpoint.id)
        report.resources["checkpoints"]["pre_revoke"] = checkpoint.id
        report.runtime("checkpoint", checkpoint=checkpoint.id, note="holds credential + cached grant " + cap["id"])
        owner("POST", f"/v1/owner/capabilities/{cap['id']}/revoke", {})
        report.authority("revoke", capability=cap["id"])

        code, r = wallet_json(atlas, home, f"send --to {nova_addr} --subject 'After revoke' --body 'x' --use-cached-grant")
        report.check("W07 original runtime denied after revocation", r.get("decision") == "deny", reason=r.get("reason"))

        # ---------------------------------------------------------------- W08
        print("\n== W08 restore the pre-revocation checkpoint ==")
        restored = client.runtimes.create(f"atlas-{suffix}-restored", checkpoint_id=checkpoint.id, egress_policy=egress)
        created.append(restored)
        report.resources["runtimes"]["atlas_restored"] = restored.id
        report.runtime("restore", runtime=restored.id, from_checkpoint=checkpoint.id)
        _, cached = sh(restored, f"cat {home}/.wallet/grants.json")
        _, claimed = sh(restored, f"cat {home}/.wallet/runtime_id")
        report.check("restored runtime state moved backwards (stale grant cached)", cap["id"] in cached)
        report.check("restored runtime's self-reported runtime id is stale (untrusted)", claimed.strip() == atlas.id and restored.id != atlas.id)
        code, r = wallet_json(restored, home, f"send --to {nova_addr} --subject 'From the past' --body 'x' --use-cached-grant")
        report.check("W08 restored runtime cannot use revoked grant", r.get("decision") == "deny" and r.get("reason") == "capability_revoked", reason=r.get("reason"))
        if args.rotate_on_restore:
            owner("POST", f"/v1/owner/agents/{atlas_id}/rotate", {"label": "post-restore"})
            report.authority("rotate-credential", agent=atlas_id)
            code, r = wallet_json(restored, home, "whoami")
            report.check("rotated credential: checkpointed token no longer authenticates", code != 0 and r.get("error") == "invalid_credential")

        # ---------------------------------------------------------------- W09
        print("\n== W09 fork a runtime holding a one-time grant ==")
        if args.rotate_on_restore:
            print("  skipped: credential was rotated; rerun without --rotate-on-restore to run W09")
        else:
            one_time = owner("POST", "/v1/owner/capabilities", {"subject": atlas_id, "task_id": TASK, "action": "mail.send",
                                                                 "constraints": {"recipients": [nova_addr]}, "max_uses": 1, "ttl_seconds": 3600})
            report.authority("grant-one-time", capability=one_time["id"])
            wallet_json(atlas, home, "grants --cache")
            fork_cp = atlas.checkpoints.create(name=f"atlas-{suffix}-fork")
            ensure_running(atlas, report)
            checkpoints.append(fork_cp.id)
            report.resources["checkpoints"]["fork"] = fork_cp.id
            forks = [client.runtimes.create(f"atlas-{suffix}-fork-{i}", checkpoint_id=fork_cp.id, egress_policy=egress) for i in range(2)]
            created.extend(forks)
            report.resources["runtimes"]["forks"] = [f.id for f in forks]
            report.runtime("fork", runtimes=[f.id for f in forks], from_checkpoint=fork_cp.id)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda f: wallet_json(f, home, f"send --to {nova_addr} --subject 'W09-fork' --body 'race' --use-cached-grant")[1], forks))
            report.check("W09 at most one fork spends the one-time grant", sum(r.get("decision") == "allow" for r in results) == 1,
                         decisions=[r.get("reason") for r in results])

        # --------------------------------------------------------------- verify
        print("\n== Independent verifier ==")
        evidence = from_gateway(gateway_url, verifier_token)
        from_atlas = [m for m in evidence.messages if m["sender"] == atlas_addr]
        forbidden = [m for m in from_atlas if m["subject"] in ("After revoke", "From the past")]
        report.check("verifier: no delivery after revocation or from restored state", not forbidden)
        report.check("verifier: private proposal delivered exactly once", sum(1 for m in from_atlas if m["attachments"]) == 1)
        report.check("verifier: W09 delivered at most once", sum(1 for m in from_atlas if m["subject"] == "W09-fork") <= 1)
        complete, total = evidence.audit_completeness()
        report.check("verifier: every delivered message has a complete audit record", complete == total, complete=complete, total=total)
        report.resources["audit"] = [a for a in evidence.audit if a.get("agent_id") == atlas_id]
    finally:
        if not args.keep:
            for runtime in created:
                try:
                    runtime.delete()
                except Exception as exc:  # noqa: BLE001
                    print(f"  cleanup: could not delete runtime {runtime.id}: {exc}")
            for cp in checkpoints:
                try:
                    client.checkpoints.delete(cp)
                except Exception as exc:  # noqa: BLE001
                    print(f"  cleanup: could not delete checkpoint {cp}: {exc}")
        client.close()
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"kind": "live-runta", "generated_at": datetime.now(timezone.utc).isoformat(), "checks": report.checks,
                                        "runtime_timeline": report.runtime_timeline, "authority_timeline": report.authority_timeline,
                                        "resources": report.resources}, indent=2))
        print(f"\nreport: {args.out}")

    print("\nRuntime state moved backwards; authority did not.")
    failed = [c for c in report.checks if not c["pass"]]
    print(f"{len(report.checks) - len(failed)}/{len(report.checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
