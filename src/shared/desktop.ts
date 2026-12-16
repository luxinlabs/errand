export type ThemePreference = "light" | "dark" | "system";
export type AppSettings = { endpoint: string; dashboardUrl?: string; theme: ThemePreference; notifications: boolean; modelProviderId?: string; systemPrompt?: string };
export interface SelectedAttachment { id: string; name: string; size: number; mediaType: string }
export interface AttachmentContent { name: string; mediaType: string; base64: string }
export interface DesktopNotification { title: string; body: string }
export interface CloudRequest { method: "GET" | "POST" | "PATCH" | "PUT" | "DELETE"; path: string; body?: unknown }
export interface CloudResponse { status: number; body?: unknown }
export interface CloudStreamEvent { event: string; id?: string; data?: unknown }
export interface DeviceAuthorizationStart { verificationUrl: string; userCode: string; expiresAt: string }
export type DeviceAuthorizationStatus = "idle" | "pending" | "authorized" | "denied" | "expired" | "error";

export type ShadowRunStep = "preflight" | "checkpoint" | "fork" | "fence" | "recorder" | "wake" | "rehearse" | "collect" | "cleanup" | "deliver";
export type ShadowRiskLevel = "high" | "medium" | "low";
/** A finding from Shadow Run's risk detectors (secrets, raw credentials, financial data, …). */
export interface ShadowRisk { level: ShadowRiskLevel; kind: string; label: string; where: string; evidence?: string }
export interface ShadowEffectSummary {
  method: string; url: string; host: string; headers: Array<[string, string]>;
  body: { content_type: string; bytes: number; sha256: string; text?: string; json?: unknown; binary?: boolean };
  risks?: ShadowRisk[];
}
/** Shadow Run's stored state, derived from its decision and delivery records. */
export type ShadowState = "awaiting_approval" | "delivering" | "delivered" | "rejected" | "failed";
export interface ShadowDeliveryReceipt { method: string; url: string; status: number | null; reason?: string; error?: string; response_preview?: string }
export interface ShadowRehearsal {
  id: string; runtime: string; prompt: string; status: string; digest: string; created_at: number;
  /** A rehearsal in a forked computer, or one exact request an agent proposed (no fork). */
  kind?: "rehearsal" | "proposal";
  agent: { says: string; run_status?: string; error?: string | null; model?: string };
  summary: ShadowEffectSummary[];
  shadow: { runtime: string; checkpoint: string; passthrough: string[] } | null;
  timings: Record<string, number>;
  /** Test scenario: files were staged only inside the shadow, so it is never offered for delivery here. */
  staged?: boolean;
  state?: ShadowState; risk?: ShadowRiskLevel | null; agent_risks?: ShadowRisk[]; receipts?: ShadowDeliveryReceipt[] | null;
}
export interface ShadowRunList { rehearsals: ShadowRehearsal[]; delivered_hosts: string[] }
export type ShadowRunEvent =
  | { type: "rehearsal_started"; id: string; runtime: string; shadow: string }
  | { type: "step"; step: ShadowRunStep; state: "running" | "done" | "failed"; seconds?: number; error?: string; at?: number }
  | { type: "agent_tool"; tool: string; subject: string; id?: string }
  | { type: "rehearsal"; rehearsal: ShadowRehearsal }
  | { type: "delivered"; id: string; digest: string; receipts: ShadowDeliveryReceipt[] }
  | { type: "rejected"; id: string }
  | { type: "kept"; resources: Record<string, string> }
  | { type: "warning"; message: string }
  | { type: "error"; message: string }
  | { type: "exit"; code: number | null };
export interface ShadowRunBridge {
  rehearse(input: { runtimeId: string; prompt: string }): Promise<{ jobId: string }>;
  approve(input: { rehearsalId: string; digest: string }): Promise<{ jobId: string }>;
  reject(input: { rehearsalId: string }): Promise<{ jobId: string }>;
  /** Rehearsals and proposals stored by Shadow Run that deliver from this runtime. */
  list(input: { runtimeId: string }): Promise<ShadowRunList>;
  onEvent(listener: (jobId: string, event: ShadowRunEvent) => void): () => void;
}

export interface DesktopBridge {
  shadowRun?: ShadowRunBridge;
  getVersion(): Promise<string>;
  openExternal(url: string): Promise<void>;
  settings: { get(): Promise<AppSettings>; set(settings: AppSettings): Promise<AppSettings> };
  credentials: { has(): Promise<boolean>; set(token: string | null): Promise<boolean> };
  auth?: { start(): Promise<DeviceAuthorizationStart>; status(): Promise<DeviceAuthorizationStatus>; logout(): Promise<boolean> };
  cloud?: { request(request: CloudRequest): Promise<CloudResponse>; subscribe(path: string, listener: (event: CloudStreamEvent) => void): () => void };
  attachments: { choose(): Promise<SelectedAttachment[]>; addImage(image: AttachmentContent): Promise<SelectedAttachment>; read(id: string): Promise<AttachmentContent> };
  notifications: { show(notification: DesktopNotification): Promise<boolean>; setBadge(count: number): Promise<void> };
  deepLinks: { onOpenAgent(listener: (agentId: string) => void): () => void };
}
