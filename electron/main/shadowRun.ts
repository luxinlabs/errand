import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import { delimiter, resolve } from "node:path";
import type { IpcMain, WebContents } from "electron";
import type { ShadowRunEvent, ShadowRunList } from "../../src/shared/desktop";

// Shadow Run is a separate CLI (github.com/luxinlabs/shadow-run) that forks the
// agent's Runta runtime, rehearses a prompt there, and delivers only approved
// effects. Errand drives it as a child process and relays its JSON-lines events.

const RUNTIME_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const REHEARSAL_ID = /^rh_[0-9a-f]{12}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const MAX_PROMPT = 64 * 1024;

export function shadowRunBinary(env: Readonly<Record<string, string | undefined>>, appPath: string): string {
  const configured = env.ERRAND_SHADOW_RUN_BIN?.trim();
  if (configured) return configured;
  const sibling = resolve(appPath, "..", "shadow-run", "bin", "shadow-run");
  return existsSync(sibling) ? sibling : "shadow-run";
}

export function shadowRunArgs(command: "rehearse" | "approve" | "reject" | "list", input: unknown): string[] {
  const value = (input ?? {}) as Record<string, unknown>;
  if (command === "list") {
    if (typeof value.runtimeId !== "string" || !RUNTIME_ID.test(value.runtimeId)) throw new Error("Runtime ID is invalid");
    return ["list", "--runtime", value.runtimeId, "--json"];
  }
  if (command === "rehearse") {
    if (typeof value.runtimeId !== "string" || !RUNTIME_ID.test(value.runtimeId)) throw new Error("Runtime ID is invalid");
    if (typeof value.prompt !== "string" || !value.prompt.trim() || value.prompt.length > MAX_PROMPT) throw new Error("Prompt is empty or too long");
    return ["rehearse", "--runtime", value.runtimeId, "--jsonl"];
  }
  if (typeof value.rehearsalId !== "string" || !REHEARSAL_ID.test(value.rehearsalId)) throw new Error("Rehearsal ID is invalid");
  if (command === "approve") {
    if (typeof value.digest !== "string" || !DIGEST.test(value.digest)) throw new Error("Digest is invalid");
    return ["approve", value.rehearsalId, "--digest", value.digest, "--jsonl"];
  }
  return ["reject", value.rehearsalId, "--jsonl"];
}

export function parseShadowRunLine(line: string): ShadowRunEvent | undefined {
  if (!line.trim()) return;
  try {
    const value = JSON.parse(line) as { type?: unknown };
    return value && typeof value === "object" && typeof value.type === "string" ? value as ShadowRunEvent : undefined;
  } catch { return; }
}

export function parseShadowRunList(stdout: string): ShadowRunList {
  const value = JSON.parse(stdout) as Partial<ShadowRunList>;
  if (!value || !Array.isArray(value.rehearsals) || !Array.isArray(value.delivered_hosts)) throw new Error("Shadow Run returned an unexpected list");
  return { rehearsals: value.rehearsals, delivered_hosts: value.delivered_hosts.filter((host): host is string => typeof host === "string") };
}

// GUI apps on macOS start with a minimal PATH; the CLI needs python3 and runta.
const childEnv = () => ({ ...process.env, PATH: [process.env.PATH, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"].filter(Boolean).join(delimiter) });

export function registerShadowRun(ipcMain: IpcMain, appPath: string) {
  // Reads Shadow Run's local store (no Runta calls), so it is quick and safe to poll.
  const list = (input: unknown) => new Promise<ShadowRunList>((resolveList, reject) => {
    const args = shadowRunArgs("list", input);
    const child = spawn(shadowRunBinary(process.env, appPath), args, { env: childEnv(), stdio: ["ignore", "pipe", "pipe"] });
    let stdout = ""; let stderr = "";
    const timer = setTimeout(() => child.kill("SIGTERM"), 20_000);
    child.stdout.setEncoding("utf8"); child.stdout.on("data", (chunk: string) => { stdout += chunk; });
    child.stderr.setEncoding("utf8"); child.stderr.on("data", (chunk: string) => { stderr = `${stderr}${chunk}`.slice(-2000); });
    child.on("error", (error) => { clearTimeout(timer); reject(new Error(`Shadow Run could not start: ${error.message}`)); });
    child.on("close", (code) => {
      clearTimeout(timer);
      if (code !== 0) { reject(new Error(stderr.trim().split("\n").at(-1) || `Shadow Run exited with code ${code}`)); return; }
      try { resolveList(parseShadowRunList(stdout)); } catch (error) { reject(error); }
    });
  });

  const start = (sender: WebContents, command: "rehearse" | "approve" | "reject", input: unknown) => {
    const args = shadowRunArgs(command, input);
    const jobId = randomUUID();
    const send = (event: ShadowRunEvent) => { if (!sender.isDestroyed()) sender.send("shadow:event", { jobId, event }); };
    const child = spawn(shadowRunBinary(process.env, appPath), args, { env: childEnv(), stdio: ["pipe", "pipe", "pipe"] });
    let buffer = ""; let stderr = "";
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk: string) => {
      buffer += chunk;
      const lines = buffer.split("\n"); buffer = lines.pop() ?? "";
      for (const line of lines) { const event = parseShadowRunLine(line); if (event) send(event); }
    });
    child.stderr.setEncoding("utf8");
    child.stderr.on("data", (chunk: string) => { stderr = `${stderr}${chunk}`.slice(-4000); });
    child.on("error", (error) => send({ type: "error", message: `Shadow Run could not start: ${error.message}. Set ERRAND_SHADOW_RUN_BIN to the shadow-run CLI.` }));
    child.on("close", (code) => {
      const event = parseShadowRunLine(buffer); if (event) send(event);
      if (code !== 0 && stderr.trim()) send({ type: "warning", message: stderr.trim().split("\n").slice(-3).join("\n") });
      send({ type: "exit", code });
    });
    child.stdin.end(command === "rehearse" ? String((input as { prompt: string }).prompt) : "");
    if (!sender.isDestroyed()) sender.once("destroyed", () => { if (child.exitCode === null) child.kill("SIGTERM"); });
    return { jobId };
  };
  ipcMain.handle("shadow:rehearse", (event, input: unknown) => start(event.sender, "rehearse", input));
  ipcMain.handle("shadow:approve", (event, input: unknown) => start(event.sender, "approve", input));
  ipcMain.handle("shadow:reject", (event, input: unknown) => start(event.sender, "reject", input));
  ipcMain.handle("shadow:list", (_event, input: unknown) => list(input));
}
