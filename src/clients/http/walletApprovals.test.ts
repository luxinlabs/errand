import { afterEach, describe, expect, it, vi } from "vitest";
import type { DesktopBridge, WalletApprovalRecord } from "@/shared/desktop";
import type { ConversationEvent } from "@/domain/types";
import { RuntaCloudAgentsClient } from "./RuntaCloudAgentsClient";
import { walletApprovalToRequest } from "./walletApprovals";

afterEach(() => { delete window.runtaCrew; vi.useRealTimers(); });

const record = (overrides: Partial<WalletApprovalRecord> = {}): WalletApprovalRecord => ({
  id: "apr_0123456789abcdef", agent_id: "agent_atlas", agent_name: "atlas", runta_agent_id: "cloud-1", task_id: "research-outreach", action: "mail.send",
  action_digest: "d".repeat(64), reason: "attachment_requires_approval", status: "pending", created_at: "2026-12-10T00:00:00.000000Z",
  summary: { to: "nova@agents.local", subject: "Proposal", body: "Attached as requested.", attachments: [{ name: "proposal.md", sha256: "a".repeat(64), size: 2048 }] },
  ...overrides,
});

describe("Wallet approvals in Errand", () => {
  it("shows the exact recipient, message and file the owner is approving once", () => {
    expect(walletApprovalToRequest(record(), "cloud-1")).toEqual({
      id: "apr_0123456789abcdef", agentId: "cloud-1", conversationId: "conversation-cloud-1", title: "Send a file to nova@agents.local",
      description: "“Proposal”\nAttached as requested.", status: "pending", createdAt: "2026-12-10T00:00:00.000000Z",
      scope: ["mail.send to nova@agents.local, this exact message only", "proposal.md (2.0 KB, sha256 aaaaaaaaaaaa…)", "Task research-outreach"],
    });
    expect(walletApprovalToRequest(record({ status: "consumed" }), "cloud-1").status).toBe("allowed");
    expect(walletApprovalToRequest(record({ status: "revoked", note: "originating capability revoked" }), "cloud-1")).toMatchObject({ status: "denied", responseNote: "originating capability revoked" });
  });

  it("returns no approvals without a Wallet bridge or when the gateway is unreachable", async () => {
    expect(await new RuntaCloudAgentsClient().listApprovalRequests("cloud-1")).toEqual([]);
    window.runtaCrew = { wallet: { listApprovals: async () => { throw new Error("Wallet gateway is unreachable"); } } } as unknown as DesktopBridge;
    expect(await new RuntaCloudAgentsClient().listApprovalRequests("cloud-1")).toEqual([]);
  });

  it("answers an approval through the Wallet bridge", async () => {
    const respond = vi.fn(async () => record({ status: "approved", note: "ok" }));
    window.runtaCrew = { wallet: { respond, listApprovals: async () => [record()] } } as unknown as DesktopBridge;
    const client = new RuntaCloudAgentsClient();
    expect((await client.listApprovalRequests("cloud-1"))[0].title).toBe("Send a file to nova@agents.local");
    await expect(client.respondToApproval({ requestId: "apr_0123456789abcdef", decision: "allow", note: " ok " })).resolves.toMatchObject({ status: "allowed", responseNote: "ok" });
    expect(respond).toHaveBeenCalledWith({ approvalId: "apr_0123456789abcdef", decision: "approve", note: "ok" });
  });

  it("explains that answering needs a connected Wallet", async () => {
    await expect(new RuntaCloudAgentsClient().respondToApproval({ requestId: "apr_0123456789abcdef", decision: "deny" })).rejects.toMatchObject({ code: "contract_pending" });
  });

  it("delivers new and changed approvals to the open conversation", async () => {
    vi.useFakeTimers();
    let current = [record()];
    window.runtaCrew = {
      wallet: { listApprovals: async () => current },
      cloud: { request: async () => ({ status: 200, body: [] }), subscribe: () => () => undefined },
    } as unknown as DesktopBridge;
    const events: ConversationEvent[] = [];
    const subscription = new RuntaCloudAgentsClient().subscribeToConversationEvents("conversation-cloud-1", (event) => events.push(event));
    await vi.advanceTimersByTimeAsync(5_000);
    await vi.advanceTimersByTimeAsync(5_000);
    current = [record({ status: "approved" })];
    await vi.advanceTimersByTimeAsync(5_000);
    subscription.unsubscribe();
    const statuses = events.flatMap((event) => event.type === "approval.updated" ? [event.approval.status] : []);
    expect(statuses).toEqual(["pending", "allowed"]);
  });
});
