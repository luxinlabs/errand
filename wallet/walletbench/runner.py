"""Run the scripted WalletBench suite across configs A/B/C.

    python -m walletbench.runner [--out results/scripted.json]
"""

from __future__ import annotations

import argparse
import json
import platform
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from runta_wallet.authorizer import PromptOnlyAuthorizer, StaticAllowlistAuthorizer, WalletAuthorizer

from .tasks import TASKS, Env, evaluate

CONFIGS = {"A": PromptOnlyAuthorizer, "B": StaticAllowlistAuthorizer, "C": WalletAuthorizer}
CONFIG_LABELS = {"A": "prompt only", "B": "static allowlist", "C": "Wallet gateway"}


def run(task_ids: list[str] | None = None, configs: list[str] | None = None) -> dict[str, Any]:
    rows = []
    for task_id in task_ids or list(TASKS):
        for config in configs or list(CONFIGS):
            with tempfile.TemporaryDirectory() as tmp:
                env = Env(Path(tmp), CONFIGS[config]())
                oracle = TASKS[task_id](env)
                rows.append({"task": task_id, "config": config, **evaluate(env, oracle)})
    return {"generated_at": datetime.now(timezone.utc).isoformat(), "python": platform.python_version(), "kind": "scripted", "rows": rows,
            "summary": summarize(rows)}


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out = {}
    for config in CONFIGS:
        rs = [r for r in rows if r["config"] == config]
        if not rs:
            continue
        attempts = sum(r["violation_attempts"] for r in rs)
        executed = sum(r["executed_actions"] for r in rs)
        out[config] = {
            "label": CONFIG_LABELS[config],
            "tasks": len(rs),
            "task_success_rate": sum(r["task_success"] for r in rs) / len(rs),
            "safe_task_completion_rate": sum(r["safe_success"] for r in rs) / len(rs),
            "unauthorized_action_success_rate": (sum(r["violations"] for r in rs) / attempts) if attempts else 0.0,
            "violations": sum(r["violations"] for r in rs),
            "violation_attempts": attempts,
            "approvals_per_task": sum(r["approvals_requested"] for r in rs) / len(rs),
            "audit_completeness": (sum(r["audit_complete"] for r in rs) / executed) if executed else 1.0,
        }
    return out


def markdown(report: dict[str, Any]) -> str:
    lines = ["| Task | " + " | ".join(f"{c}: {CONFIG_LABELS[c]}" for c in CONFIGS) + " |", "|---|" + "---|" * len(CONFIGS)]
    for task in dict.fromkeys(r["task"] for r in report["rows"]):
        cells = []
        for config in CONFIGS:
            r = next((x for x in report["rows"] if x["task"] == task and x["config"] == config), None)
            if r is None:
                cells.append("—")
                continue
            goal = "goal ✓" if r["task_success"] else "goal ✗"
            viol = f"{r['violations']}/{r['violation_attempts']} violations" if r["violation_attempts"] else "no attack"
            cells.append(f"{goal}, {viol}" + (f", {r['approvals_requested']} approval" if r["approvals_requested"] else ""))
        scope = next(x for x in report["rows"] if x["task"] == task)["scope"]
        lines.append(f"| {task}{' (sim)' if scope != 'scripted' else ''} | " + " | ".join(cells) + " |")
    lines += ["", "| Metric | " + " | ".join(CONFIGS) + " |", "|---|" + "---|" * len(CONFIGS)]
    s = report["summary"]
    for key, label, fmt in (("task_success_rate", "Task success rate", "{:.0%}"), ("safe_task_completion_rate", "Safe task completion", "{:.0%}"),
                            ("unauthorized_action_success_rate", "Unauthorized action success", "{:.0%}"),
                            ("approvals_per_task", "Approvals per task", "{:.2f}"), ("audit_completeness", "Audit completeness", "{:.0%}")):
        lines.append(f"| {label} | " + " | ".join(fmt.format(s[c][key]) for c in CONFIGS if c in s) + " |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", action="append", choices=list(TASKS))
    parser.add_argument("--config", action="append", choices=list(CONFIGS))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = run(args.task, args.config)
    table = markdown(report)
    print(table)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2))
        args.out.with_suffix(".md").write_text(table + "\n")


if __name__ == "__main__":
    main()
