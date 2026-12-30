export type RiskLevel = "LOW" | "MEDIUM" | "HIGH";
export type ConsentLevel = "auto" | "confirm";
export type ConnectorKind = "openapi" | "mcp";

export interface ActiveTool {
  name: string;
  risk: RiskLevel;
  enabled: boolean;
  server: string;
  description?: string;
}

export interface MemoryItem {
  id: string;
  text: string;
  kind: string;
  session_id?: string | null;
  user_id?: string | null;
  created_at?: string | number | null;
  expires_at?: string | number | null;
  score?: number;
}

export interface SchedulerRule {
  id: string;
  rule_type: string;
  enabled: boolean;
  config: Record<string, unknown>;
  notification?: Record<string, unknown>;
  last_triggered_at?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface InboxMessage {
  id: string | number;
  channel: string;
  direction: string;
  source: string;
  status: string;
  created_at: string;
  body?: string | null;
  group_id?: string | null;
  recipient?: string | null;
}

export interface AuditEvent {
  seq: number;
  ts: string;
  event_type: string;
  tool_ref?: string | null;
  risk?: string | null;
  decision?: string | null;
  result_status?: string | null;
  hash?: string;
  session_id?: string;
}

export interface ConnectorTool {
  id: string;
  name: string;
  method?: string;
  path?: string;
  description: string;
  risk: RiskLevel;
  consent: ConsentLevel;
  enabled: boolean;
}

export interface Connector {
  id: string;
  name: string;
  url: string;
  kind: ConnectorKind;
  enabled: boolean;
  risk: RiskLevel;
  consent: ConsentLevel;
  authConfigured: boolean;
  tools: ConnectorTool[];
  created_at: string;
}

export interface RouterSettings {
  cloud_enabled: boolean;
  privacy_mode: boolean;
  fast_model: string;
  reasoning_model: string;
  cloud_model: string;
  cloud_provider: string;
  cloud_consent_required: boolean;
  cloud_api_key_configured: boolean;
}

export interface SecretStatus {
  name: string;
  configured: boolean;
  value: string | null;
}

export interface ApiMeta {
  source: "jarvis" | "demo";
  warning?: string;
}
