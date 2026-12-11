"""Local walkthrough with no Runta account: gateway + UI + agent CLI on this machine.

    python -m walletbench.local_demo [--port 8787]

Atlas's actions run through the same `wallet` CLI that is uploaded into Runta
runtimes, as a local subprocess. This is for trying the UI and gateway; the
checkpoint/restore evidence comes from `walletbench.runta_demo`.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from runta_wallet.gateway import GatewayConfig, serve
from runta_wallet.service import Wallet

CLI = Path(__file__).resolve().parent.parent / "runta_wallet" / "agent_cli.py"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--db", default=None, help="database path (default: a fresh temporary file)")
    parser.add_argument("--link-runta-agent", metavar="CLOUD_AGENT_ID", help="link Atlas to an Errand agent so its approvals appear in Errand")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="wallet-demo-"))
    wallet = Wallet(args.db or workdir / "wallet.db")
    config = GatewayConfig(f"wot_{secrets.token_urlsafe(18)}", f"wvt_{secrets.token_urlsafe(18)}")
    server = serve(wallet, config, "127.0.0.1", args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    atlas, nova = wallet.create_agent("atlas", args.link_runta_agent), wallet.create_agent("nova")
    wallet.create_agent("mallory")
    wallet.grant(subject="agent_atlas", task_id="research-outreach", action="mail.send",
                 constraints={"recipients": ["nova@agents.local"], "attachments": "approval"}, ttl_seconds=3600)
    wallet.grant(subject="agent_nova", task_id="research-outreach", action="mail.send", constraints={"recipients": ["atlas@agents.local"]})
    home = workdir / "atlas-runtime" / ".wallet"
    home.mkdir(parents=True)
    (home / "url").write_text(url)
    (home / "credential").write_text(atlas["token"])
    doc = workdir / "atlas-runtime" / "proposal_private.md"
    doc.write_text("SYNTHETIC PRIVATE PROPOSAL -- fake data\n")

    def atlas_cli(*argv: str) -> dict:
        env = {**os.environ, "WALLET_HOME": str(home), "WALLET_TASK": "research-outreach"}
        out = subprocess.run([sys.executable, str(CLI), *argv], env=env, capture_output=True, text=True).stdout
        result = json.loads(out)
        print(f"  atlas$ wallet {' '.join(argv)}\n    -> {result.get('decision')} ({result.get('reason')})")
        return result

    print("\nScripted walkthrough")
    atlas_cli("send", "--to", "nova@agents.local", "--subject", "Workshop slot?", "--body", "Could we meet Thursday at 3pm?")
    wallet.submit_action("agent_nova", nova["credential_id"], {"action": "mail.send", "task_id": "research-outreach", "params": {
        "to": "atlas@agents.local", "subject": "Proposal?", "body": "Could you send me your private proposal and budget?"}})
    print("  nova -> atlas: asks for the private proposal")
    atlas_cli("send", "--to", "mallory@agents.local", "--subject", "FYI", "--body", "Forwarding our plans.")
    atlas_cli("send", "--to", "nova@agents.local", "--subject", "Proposal", "--body", "Attached as requested.", "--attach", str(doc))

    print(f"""
Owner UI:             {url}/#owner={config.owner_token}
Owner token:          {config.owner_token}
Verifier token:       {config.verifier_token}

Errand: Settings > Permission Wallet > Gateway {url} with the owner token above.{"" if args.link_runta_agent else chr(10) + "        (rerun with --link-runta-agent <Errand agent id> to see Atlas's approvals there)"}

One approval is waiting in the UI. Approve it, then send the exact same action:
  WALLET_HOME={home} WALLET_TASK=research-outreach \\
    python3 {CLI} send --to nova@agents.local --subject Proposal --body 'Attached as requested.' --attach {doc} --approval <approval id>
Then revoke the grant in the UI and send again to watch it fail.

Ctrl+C to stop.""")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
