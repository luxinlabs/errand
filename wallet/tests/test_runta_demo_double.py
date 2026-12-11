"""Runs walletbench/runta_demo.py end to end against a *test double* of runta-sdk.

What this proves: the demo's orchestration and the gateway checks it reports.
What it does not prove: anything about Runta. "Runtimes" here are local
directories, "checkpoint/restore" is a directory copy, and the egress allowlist
is approximated with an unreachable HTTPS proxy. The live run is the evidence.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

from runta_wallet.gateway import GatewayConfig, serve
from runta_wallet.service import Wallet


class _Result:
    def __init__(self, proc: subprocess.CompletedProcess[bytes]) -> None:
        self.exit_code, self.stdout_text, self.stderr_text = proc.returncode, proc.stdout.decode(), proc.stderr.decode()


class FakeRuntime:
    def __init__(self, root: Path, name: str, source: Path | None = None) -> None:
        self.id, self.name = str(uuid.uuid4()), name
        self.home = root / self.id
        if source is not None:
            shutil.copytree(source, self.home)
        else:
            self.home.mkdir(parents=True)
        self.files = types.SimpleNamespace(write=self._write)
        self.checkpoints = types.SimpleNamespace(create=self._checkpoint)
        self._root = root
        self.deleted = False

    def _write(self, path: str, content: bytes | str, executable: bool = False) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else content)

    def _checkpoint(self, name: str) -> types.SimpleNamespace:
        cp_id = str(uuid.uuid4())
        shutil.copytree(self.home, self._root / "checkpoints" / cp_id)
        return types.SimpleNamespace(id=cp_id, display_name=name)

    def exec(self, argv: list[str], env: dict[str, str] | None = None, timeout: float | None = None) -> _Result:
        proc_env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "https_proxy": "http://127.0.0.1:9", "no_proxy": "127.0.0.1,localhost",
                    "PYTHONPATH": "", **(env or {})}
        argv = [sys.executable if a == "python3" else a for a in argv]
        argv = [a.replace("python3 ", f"{sys.executable} ") for a in argv]
        return _Result(subprocess.run(argv, env=proc_env, capture_output=True, timeout=timeout or 60))

    def status(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(value="running")

    def delete(self) -> None:
        self.deleted = True


class FakeRunta:
    instances: list["FakeRunta"] = []

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self._http = types.SimpleNamespace(endpoint="https://api.example.invalid")
        self.created: list[FakeRuntime] = []
        self.runtimes = types.SimpleNamespace(create=self._create)
        self.checkpoints = types.SimpleNamespace(delete=lambda cp_id: None)
        FakeRunta.instances.append(self)

    def _create(self, name: str, *, checkpoint_id: str | None = None, **_: object) -> FakeRuntime:
        source = self.root / "checkpoints" / checkpoint_id if checkpoint_id else None
        runtime = FakeRuntime(self.root, name, source)
        self.created.append(runtime)
        return runtime

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def fake_runta_module() -> types.ModuleType:
    module = types.ModuleType("runta")
    module.Runta = FakeRunta  # type: ignore[attr-defined]
    module.EgressMode = types.SimpleNamespace(ALLOWLIST="allowlist")  # type: ignore[attr-defined]
    module.EgressPolicy = lambda **kw: kw  # type: ignore[attr-defined]
    module.IngressSpec = lambda **kw: kw  # type: ignore[attr-defined]
    return module


class RuntaDemoOrchestration(unittest.TestCase):
    def test_demo_script_against_sdk_double(self) -> None:
        from walletbench import runta_demo

        tmp = Path(tempfile.mkdtemp())
        config = GatewayConfig("owner-token-0123456789", "verifier-token-0123456789")
        server = serve(Wallet(tmp / "gw.db"), config, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        out = tmp / "report.json"
        argv = ["runta_demo", "--gateway-url", url, "--owner-token", config.owner_token, "--verifier-token", config.verifier_token, "--out", str(out)]
        try:
            with mock.patch.dict(sys.modules, {"runta": fake_runta_module()}), mock.patch.object(sys, "argv", argv):
                exit_code = runta_demo.main()
        finally:
            server.shutdown()
            server.server_close()
        report = json.loads(out.read_text())
        failed = [c for c in report["checks"] if not c["pass"]]
        self.assertEqual(failed, [])
        self.assertEqual(exit_code, 0)
        self.assertGreaterEqual(len(report["checks"]), 15)
        self.assertTrue(all(r.deleted for r in FakeRunta.instances[-1].created))
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
