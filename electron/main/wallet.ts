import type { WalletApprovalDecision, WalletApprovalRecord, WalletConnectionStatus } from "../../src/shared/desktop";

/**
 * Broker for the Permission Wallet gateway. It holds the owner token, exposes
 * only the approval operations Errand needs, and never returns the token.
 */
export interface WalletConnection { url: string; ownerToken: string }
type Fetch = (url: string, init: RequestInit) => Promise<Response>;

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);
const RUNTA_AGENT_ID = /^[A-Za-z0-9_-]{1,128}$/;
const APPROVAL_ID = /^apr_[0-9a-f]{16}$/;
const APPROVAL_STATUSES = new Set(["pending", "approved", "denied", "consumed", "expired", "revoked"]);
const REQUEST_TIMEOUT_MS = 10_000;

export function normalizeWalletUrl(value: unknown): string {
  if (typeof value !== "string" || !value.trim()) throw new Error("Wallet gateway URL is required");
  let url: URL;
  try { url = new URL(value.trim()); } catch { throw new Error("Wallet gateway URL is invalid"); }
  const secure = url.protocol === "https:" || (url.protocol === "http:" && LOOPBACK_HOSTS.has(url.hostname));
  if (!secure) throw new Error("Wallet gateway must use HTTPS (HTTP is allowed only on this computer)");
  if (url.username || url.password || url.search || url.hash) throw new Error("Wallet gateway URL must not include credentials, a query or a fragment");
  return `${url.origin}${url.pathname.replace(/\/+$/, "")}`;
}

export function validateOwnerToken(value: unknown): string {
  const token = typeof value === "string" ? value.trim() : "";
  if (token.length < 16 || token.length > 512 || !/^[\x21-\x7e]+$/.test(token)) throw new Error("Wallet owner token is invalid");
  return token;
}

export function parseWalletConnection(value: unknown): WalletConnection {
  const input = value && typeof value === "object" ? value as { url?: unknown; ownerToken?: unknown } : {};
  return { url: normalizeWalletUrl(input.url), ownerToken: validateOwnerToken(input.ownerToken) };
}

export function validateDecision(value: unknown): WalletApprovalDecision {
  const input = value && typeof value === "object" ? value as { approvalId?: unknown; decision?: unknown; note?: unknown } : {};
  if (typeof input.approvalId !== "string" || !APPROVAL_ID.test(input.approvalId)) throw new Error("Approval ID is invalid");
  if (input.decision !== "approve" && input.decision !== "deny") throw new Error("Approval decision is invalid");
  if (input.note !== undefined && (typeof input.note !== "string" || input.note.length > 1000)) throw new Error("Approval note is invalid");
  const note = typeof input.note === "string" && input.note.trim() ? input.note.trim() : undefined;
  return { approvalId: input.approvalId, decision: input.decision, ...(note ? { note } : {}) };
}

export function isApprovalRecord(value: unknown): value is WalletApprovalRecord {
  if (!value || typeof value !== "object") return false;
  const record = value as Partial<WalletApprovalRecord>;
  const summary = record.summary;
  return typeof record.id === "string" && typeof record.agent_id === "string" && typeof record.action === "string" && typeof record.action_digest === "string"
    && typeof record.created_at === "string" && typeof record.status === "string" && APPROVAL_STATUSES.has(record.status)
    && !!summary && typeof summary.to === "string" && typeof summary.subject === "string" && typeof summary.body === "string" && Array.isArray(summary.attachments);
}

export class WalletBroker {
  constructor(private readonly fetch: Fetch, private readonly load: () => WalletConnection | undefined, private readonly save: (connection: WalletConnection | undefined) => void) {}

  status(): WalletConnectionStatus {
    const connection = this.load();
    return connection ? { configured: true, url: connection.url } : { configured: false };
  }

  async configure(input: unknown): Promise<WalletConnectionStatus> {
    if (input === null) { this.save(undefined); return { configured: false }; }
    const connection = parseWalletConnection(input);
    const probe = await this.call(connection, "GET", "/v1/owner/approvals?status=pending");
    if (!Array.isArray(probe)) throw new Error("This address is not a Permission Wallet gateway");
    this.save(connection);
    return { configured: true, url: connection.url };
  }

  async listApprovals(runtaAgentId: unknown): Promise<WalletApprovalRecord[]> {
    if (typeof runtaAgentId !== "string" || !RUNTA_AGENT_ID.test(runtaAgentId)) throw new Error("Agent ID is invalid");
    const connection = this.load();
    if (!connection) return [];
    const body = await this.call(connection, "GET", `/v1/owner/approvals?runta_agent_id=${encodeURIComponent(runtaAgentId)}`);
    if (!Array.isArray(body)) throw new Error("Wallet gateway returned an unexpected response");
    return body.filter(isApprovalRecord).filter((record) => record.runta_agent_id === runtaAgentId);
  }

  async respond(input: unknown): Promise<WalletApprovalRecord> {
    const decision = validateDecision(input);
    const connection = this.load();
    if (!connection) throw new Error("Connect a Permission Wallet in Settings first");
    const body = await this.call(connection, "POST", `/v1/owner/approvals/${decision.approvalId}`, { decision: decision.decision, ...(decision.note ? { note: decision.note } : {}) });
    if (!isApprovalRecord(body)) throw new Error("Wallet gateway returned an unexpected response");
    return body;
  }

  private async call(connection: WalletConnection, method: "GET" | "POST", path: string, body?: unknown): Promise<unknown> {
    let response: Response;
    try {
      response = await this.fetch(`${connection.url}${path}`, {
        method, redirect: "error", signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
        headers: { authorization: `Bearer ${connection.ownerToken}`, ...(body === undefined ? {} : { "content-type": "application/json" }) },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch { throw new Error("Wallet gateway is unreachable"); }
    const payload: unknown = await response.json().catch(() => undefined);
    if (response.status === 403) throw new Error("Wallet owner token was rejected");
    if (!response.ok) {
      const message = payload && typeof payload === "object" && typeof (payload as { message?: unknown }).message === "string" ? (payload as { message: string }).message : undefined;
      throw new Error(message ? `Wallet: ${message.slice(0, 200)}` : `Wallet request failed (${response.status})`);
    }
    return payload;
  }
}
