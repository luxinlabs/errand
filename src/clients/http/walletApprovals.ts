import type { ApprovalRequest } from "@/domain/types";
import type { WalletApprovalRecord } from "@/shared/desktop";

const MAX_DESCRIPTION = 600;

const approvalStatus = (status: WalletApprovalRecord["status"]): ApprovalRequest["status"] =>
  status === "pending" ? "pending" : status === "approved" || status === "consumed" ? "allowed" : "denied";

const formatSize = (bytes: number) => bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB`;

/** Presents a Wallet approval as Errand's approval card: the exact action the owner is approving, once. */
export function walletApprovalToRequest(record: WalletApprovalRecord, agentId: string): ApprovalRequest {
  const { to, subject, body, attachments } = record.summary;
  const title = attachments.length ? `Send ${attachments.length === 1 ? "a file" : `${attachments.length} files`} to ${to}` : `Send a message to ${to}`;
  const text = `${subject ? `“${subject}”\n` : ""}${body}`;
  return {
    id: record.id,
    agentId,
    conversationId: `conversation-${agentId}`,
    title,
    description: text.length > MAX_DESCRIPTION ? `${text.slice(0, MAX_DESCRIPTION)}…` : text,
    scope: [
      `${record.action} to ${to}, this exact message only`,
      ...attachments.map((file) => `${file.name} (${formatSize(file.size)}, sha256 ${file.sha256.slice(0, 12)}…)`),
      `Task ${record.task_id}`,
    ],
    status: approvalStatus(record.status),
    createdAt: record.created_at,
    ...(record.note ? { responseNote: record.note } : {}),
  };
}
