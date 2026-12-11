import { describe, expect, it, vi } from "vitest";
import { normalizeWalletUrl, validateDecision, WalletBroker, type WalletConnection } from "./wallet";

const record = (overrides: Record<string, unknown> = {}) => ({
  id: "apr_0123456789abcdef", agent_id: "agent_atlas", agent_name: "atlas", runta_agent_id: "cloud-1", task_id: "research-outreach", action: "mail.send",
  action_digest: "d".repeat(64), summary: { to: "nova@agents.local", subject: "Proposal", body: "Attached.", attachments: [] }, reason: "attachment_requires_approval",
  status: "pending", created_at: "2026-12-10T00:00:00.000000Z", ...overrides,
});
const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function broker(fetch: (url: string, init: RequestInit) => Promise<Response>, initial?: WalletConnection) {
  let stored = initial;
  const save = vi.fn((value: WalletConnection | undefined) => { stored = value; });
  return { broker: new WalletBroker(fetch, () => stored, save), save, stored: () => stored };
}

describe("Wallet gateway URL", () => {
  it("requires HTTPS except on loopback and strips trailing slashes", () => {
    expect(normalizeWalletUrl("https://wallet.example.com/base/")).toBe("https://wallet.example.com/base");
    expect(normalizeWalletUrl("http://127.0.0.1:8787")).toBe("http://127.0.0.1:8787");
    expect(() => normalizeWalletUrl("http://wallet.example.com")).toThrow(/HTTPS/);
    expect(() => normalizeWalletUrl("https://user:pw@wallet.example.com")).toThrow(/credentials/);
    expect(() => normalizeWalletUrl("file:///etc/passwd")).toThrow();
  });
});

describe("approval decisions", () => {
  it("accepts only well-formed approval ids and decisions", () => {
    expect(validateDecision({ approvalId: "apr_0123456789abcdef", decision: "approve", note: "  ok " })).toEqual({ approvalId: "apr_0123456789abcdef", decision: "approve", note: "ok" });
    expect(() => validateDecision({ approvalId: "../owner/capabilities", decision: "approve" })).toThrow(/Approval ID/);
    expect(() => validateDecision({ approvalId: "apr_0123456789abcdef", decision: "allow" })).toThrow(/decision/);
  });
});

describe("WalletBroker", () => {
  it("probes the gateway before saving the owner token and never returns it", async () => {
    const fetch = vi.fn(async () => json(200, []));
    const { broker: subject, stored } = broker(fetch);
    const status = await subject.configure({ url: "https://wallet.example.com/", ownerToken: "wot_owner_token_123456" });
    expect(status).toEqual({ configured: true, url: "https://wallet.example.com" });
    expect(JSON.stringify(status)).not.toContain("wot_");
    expect(stored()).toEqual({ url: "https://wallet.example.com", ownerToken: "wot_owner_token_123456" });
    expect(fetch).toHaveBeenCalledWith("https://wallet.example.com/v1/owner/approvals?status=pending", expect.objectContaining({ method: "GET", redirect: "error", headers: expect.objectContaining({ authorization: "Bearer wot_owner_token_123456" }) }));
  });

  it("does not save a rejected token", async () => {
    const { broker: subject, save } = broker(async () => json(403, { error: "forbidden" }));
    await expect(subject.configure({ url: "https://wallet.example.com", ownerToken: "wot_wrong_token_1234567" })).rejects.toThrow("Wallet owner token was rejected");
    expect(save).not.toHaveBeenCalled();
  });

  it("returns no approvals when not connected and filters records to the requested agent", async () => {
    expect(await broker(async () => json(500, {})).broker.listApprovals("cloud-1")).toEqual([]);
    const fetch = vi.fn(async () => json(200, [record(), record({ id: "apr_ffffffffffffffff", runta_agent_id: "cloud-2" }), { id: "malformed" }]));
    const { broker: subject } = broker(fetch, { url: "https://wallet.example.com", ownerToken: "wot_owner_token_123456" });
    const approvals = await subject.listApprovals("cloud-1");
    expect(approvals.map((approval) => approval.id)).toEqual(["apr_0123456789abcdef"]);
    expect(fetch).toHaveBeenCalledWith("https://wallet.example.com/v1/owner/approvals?runta_agent_id=cloud-1", expect.anything());
    await expect(subject.listApprovals("cloud-1&status=x")).rejects.toThrow(/Agent ID/);
  });

  it("posts the owner decision and surfaces gateway errors", async () => {
    const fetch = vi.fn(async (_url: string, init: RequestInit) => init.method === "POST" ? json(200, record({ status: "approved" })) : json(200, []));
    const { broker: subject } = broker(fetch, { url: "https://wallet.example.com", ownerToken: "wot_owner_token_123456" });
    await expect(subject.respond({ approvalId: "apr_0123456789abcdef", decision: "approve" })).resolves.toMatchObject({ status: "approved" });
    expect(fetch).toHaveBeenLastCalledWith("https://wallet.example.com/v1/owner/approvals/apr_0123456789abcdef", expect.objectContaining({ method: "POST", body: JSON.stringify({ decision: "approve" }) }));
    const failing = broker(async () => json(409, { error: "approval_not_pending", message: "approval is revoked" }), { url: "https://wallet.example.com", ownerToken: "wot_owner_token_123456" });
    await expect(failing.broker.respond({ approvalId: "apr_0123456789abcdef", decision: "approve" })).rejects.toThrow("Wallet: approval is revoked");
  });
});
