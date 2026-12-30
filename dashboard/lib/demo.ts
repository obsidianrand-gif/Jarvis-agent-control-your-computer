import type {
  AuditEvent,
  Connector,
  ConnectorTool,
  InboxMessage,
  MemoryItem,
  RouterSettings,
  SchedulerRule,
  SecretStatus,
  ActiveTool,
} from "./types";

/** Clearly labeled, non-live examples used only when the FastAPI proxy is unavailable. */
export const DEMO_TOOLS: ActiveTool[] = [
  { name: "system.ping", risk: "LOW", enabled: true, server: "system", description: "Check whether the local agent is responsive." },
  { name: "system.get_time", risk: "LOW", enabled: true, server: "system", description: "Read the host clock." },
  { name: "system.set_volume", risk: "MEDIUM", enabled: true, server: "system", description: "Change the host volume; confirmation required." },
  { name: "home_assistant.light_turn_on", risk: "LOW", enabled: true, server: "home_assistant", description: "Turn on a declared smart light." },
  { name: "home_assistant.scene_apply", risk: "MEDIUM", enabled: true, server: "home_assistant", description: "Apply a declared home scene." },
  { name: "files.read_text", risk: "HIGH", enabled: false, server: "files", description: "Read a local text file; strong proof required." },
  { name: "jarvis.notification_hub.notify", risk: "MEDIUM", enabled: true, server: "jarvis.notification_hub", description: "Send a durable notification through an approved channel." },
  { name: "windows_agent.run_command", risk: "HIGH", enabled: false, server: "windows_agent", description: "Run a command on an authenticated companion device." },
];

export const DEMO_MESSAGES: InboxMessage[] = [
  { id: 1041, channel: "whatsapp", direction: "inbound", source: "whatsapp", status: "READ", created_at: "2026-12-30T09:12:00+00:00", group_id: "wa-dinner", recipient: "+91 ••••• 4821", body: "Are we still on for dinner at 8?" },
  { id: 1042, channel: "telegram", direction: "outbound", source: "provider", status: "DELIVERED", created_at: "2026-12-30T09:14:00+00:00", group_id: "tg-summary", recipient: "@jarvis_owner", body: "Your weekly summary is ready. Everything is running locally." },
  { id: 1043, channel: "sms", direction: "alert", source: "outbox", status: "RETRY_SCHEDULED", created_at: "2026-12-30T09:16:00+00:00", group_id: "sms-backup", recipient: "+91 ••••• 9034", body: "Backup reminder: review the encrypted vault before Friday." },
  { id: 1044, channel: "email", direction: "outbound", source: "provider", status: "DELIVERED", created_at: "2026-12-30T08:45:00+00:00", group_id: "email-digest", recipient: "owner@example.com", body: "JARVIS weekly digest · 3 automations ran, 1 needs your review." },
  { id: 1045, channel: "jarvis", direction: "alert", source: "policy", status: "PENDING", created_at: "2026-12-30T09:18:00+00:00", group_id: "jarvis-review", recipient: "Control panel", body: "A HIGH-risk file action is waiting for explicit confirmation and verified proof." },
  { id: 1046, channel: "whatsapp", direction: "outbound", source: "provider", status: "DELIVERED", created_at: "2026-12-30T09:20:00+00:00", group_id: "wa-dinner", recipient: "+91 ••••• 4821", body: "Yes — 8 PM works. I’ll send the address shortly." },
  { id: 1047, channel: "telegram", direction: "inbound", source: "telegram", status: "READ", created_at: "2026-12-30T09:22:00+00:00", group_id: "tg-summary", recipient: "@jarvis_owner", body: "Thanks, Jarvis. Keep everything on this device." },
];

export const DEMO_MEMORIES: MemoryItem[] = [
  { id: "mem-001", text: "Prefers local-first processing for personal notes.", kind: "semantic", user_id: "local", created_at: 1767014400 },
  { id: "mem-002", text: "Dinner is planned for 8 PM.", kind: "semantic", session_id: "dashboard-demo", created_at: 1767015000 },
  { id: "mem-003", text: "The encrypted vault should be reviewed on Friday.", kind: "reminder", session_id: "dashboard-demo", created_at: 1767015600 },
  { id: "mem-004", text: "Uses a smart light in the living room.", kind: "fact", user_id: "local", created_at: 1767016200 },
];

export const DEMO_RULES: SchedulerRule[] = [
  { id: "rule-battery", rule_type: "battery_low", enabled: true, config: { threshold: 20 }, notification: { text: "Battery is low. Connect your charger." }, created_at: "2026-12-28T10:00:00+00:00" },
  { id: "rule-offline", rule_type: "phone_offline", enabled: true, config: { device_id: "pixel-local" }, notification: { text: "Companion phone is offline." }, created_at: "2026-12-29T10:00:00+00:00" },
  { id: "rule-calendar", rule_type: "calendar", enabled: false, config: { calendar: "personal" }, notification: { text: "Calendar event starting soon." }, created_at: "2026-12-30T10:00:00+00:00" },
];

export const DEMO_AUDIT: AuditEvent[] = [
  { seq: 128, ts: "2026-12-30T09:18:00+00:00", event_type: "CONFIRMATION_REQUESTED", tool_ref: "files.read_text", risk: "HIGH", decision: "CONFIRM_REQUIRED", result_status: "PENDING", hash: "a1".repeat(32), session_id: "demo-session" },
  { seq: 127, ts: "2026-12-30T09:14:00+00:00", event_type: "NOTIFICATION_SENT", tool_ref: "jarvis.notification_hub.notify", risk: "MEDIUM", decision: "ALLOW", result_status: "DELIVERED", hash: "b2".repeat(32), session_id: "demo-session" },
  { seq: 126, ts: "2026-12-30T09:12:00+00:00", event_type: "MEMORY_READ", tool_ref: "memory.search", risk: "LOW", decision: "ALLOW", result_status: "COMPLETED", hash: "c3".repeat(32), session_id: "demo-session" },
  { seq: 125, ts: "2026-12-30T09:08:00+00:00", event_type: "KILL_SWITCH_CHECK", tool_ref: "system.policy_status", risk: "LOW", decision: "ALLOW", result_status: "COMPLETED", hash: "d4".repeat(32), session_id: "demo-session" },
];

export const DEMO_SECRETS: SecretStatus[] = [
  { name: "Cloud planner API key", configured: false, value: null },
  { name: "Device API token", configured: true, value: "••••••••" },
  { name: "Scheduler encryption key", configured: true, value: "••••••••" },
  { name: "SMTP password", configured: false, value: null },
  { name: "Telegram bot token", configured: true, value: "••••••••" },
  { name: "Vault encryption key", configured: true, value: "••••••••" },
];

export const DEMO_ROUTER: RouterSettings = {
  cloud_enabled: false,
  privacy_mode: true,
  fast_model: "gemma3:4b",
  reasoning_model: "qwen2.5:7b",
  cloud_model: "",
  cloud_provider: "",
  cloud_consent_required: true,
  cloud_api_key_configured: false,
};

const demoTool = (name: string, description: string, risk: ConnectorTool["risk"] = "MEDIUM"): ConnectorTool => ({
  id: name,
  name,
  description,
  risk,
  consent: risk === "LOW" ? "auto" : "confirm",
  enabled: true,
});

export const DEMO_CONNECTORS: Connector[] = [
  {
    id: "connector-openapi-demo",
    name: "Home Assistant API",
    url: "https://home.example.com/api/openapi.json",
    kind: "openapi",
    enabled: true,
    risk: "MEDIUM",
    consent: "confirm",
    authConfigured: true,
    created_at: "2026-12-29T10:00:00+00:00",
    tools: [demoTool("get_entity_state", "Read a declared entity state.", "LOW"), demoTool("scene_apply", "Apply a declared scene.", "MEDIUM")],
  },
  {
    id: "connector-mcp-demo",
    name: "Local filesystem MCP",
    url: "https://mcp.example.com/tools",
    kind: "mcp",
    enabled: false,
    risk: "HIGH",
    consent: "confirm",
    authConfigured: false,
    created_at: "2026-12-30T08:00:00+00:00",
    tools: [demoTool("list_files", "List files in an allowed directory.", "HIGH"), demoTool("read_text", "Read a text file.", "HIGH")],
  },
];

export function demoPreview(url: string, kind: "openapi" | "mcp"): ConnectorTool[] {
  let host = "connector";
  try { host = new URL(url).hostname.replace(/^www\./, ""); } catch { /* validated by the form */ }
  if (kind === "openapi") {
    return [
      { ...demoTool("list_items", `List resources exposed by ${host}.`, "LOW"), method: "GET", path: "/items" },
      { ...demoTool("get_item", `Read one resource from ${host}.`, "LOW"), method: "GET", path: "/items/{id}" },
      { ...demoTool("update_item", `Update a resource on ${host}.`, "HIGH"), method: "PATCH", path: "/items/{id}" },
      { ...demoTool("delete_item", `Delete a resource from ${host}.`, "HIGH"), method: "DELETE", path: "/items/{id}" },
    ];
  }
  return [
    { ...demoTool("search", `Search the MCP server at ${host}.`, "LOW") },
    { ...demoTool("read", `Read data from ${host}.`, "MEDIUM") },
    { ...demoTool("write", `Write data through ${host}.`, "HIGH") },
  ];
}
