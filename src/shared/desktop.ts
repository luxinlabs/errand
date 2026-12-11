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
export interface ShadowEffectSummary {
  method: string; url: string; host: string; headers: Array<[string, string]>;
  body: { content_type: string; bytes: number; sha256: string; text?: string; json?: unknown; binary?: boolean };
}
export interface ShadowRehearsal {
  id: string; runtime: string; prompt: string; status: string; digest: string; created_at: number;
  agent: { says: string; run_status?: string; error?: string | null; model?: string };
  summary: ShadowEffectSummary[];
  shadow: { runtime: string; checkpoint: string; passthrough: string[] };
  timings: Record<string, number>;
}
export interface ShadowDeliveryReceipt { method: string; url: string; status: number | null; reason?: string; error?: string; response_preview?: string }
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
