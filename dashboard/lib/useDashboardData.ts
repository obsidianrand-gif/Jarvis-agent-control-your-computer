"use client";

import { useCallback, useEffect, useState } from "react";
import { apiFetch } from "./client";
import {
  DEMO_AUDIT,
  DEMO_MEMORIES,
  DEMO_MESSAGES,
  DEMO_RULES,
  DEMO_ROUTER,
  DEMO_SECRETS,
  DEMO_TOOLS,
} from "./demo";
import type { AuditEvent, InboxMessage, MemoryItem, RouterSettings, SchedulerRule, SecretStatus, ActiveTool } from "./types";

export type DataSource = "demo" | "live" | "partial";

export interface DashboardData {
  status: Record<string, unknown>;
  tools: ActiveTool[];
  messages: InboxMessage[];
  audit: AuditEvent[];
  memories: MemoryItem[];
  rules: SchedulerRule[];
  router: RouterSettings;
  secrets: SecretStatus[];
  auditOk: boolean | null;
  auditCount: number;
  killSwitch: boolean;
}

const initialData: DashboardData = {
  status: { status: "demo", agent_runs: "ready", mcp_servers: ["system", "home_assistant"] },
  tools: DEMO_TOOLS,
  messages: DEMO_MESSAGES,
  audit: DEMO_AUDIT,
  memories: DEMO_MEMORIES,
  rules: DEMO_RULES,
  router: DEMO_ROUTER,
  secrets: DEMO_SECRETS,
  auditOk: true,
  auditCount: 128,
  killSwitch: false,
};

type Result<T> = { status: "fulfilled"; value: T } | { status: "rejected"; reason: unknown };

export function useDashboardData() {
  const [data, setData] = useState<DashboardData>(initialData);
  const [source, setSource] = useState<DataSource>("demo");
  const [loading, setLoading] = useState(true);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    const requests = {
      status: apiFetch<Record<string, unknown>>("v1/status"),
      tools: apiFetch<{ tools?: ActiveTool[] }>("v1/dashboard/tools"),
      messages: apiFetch<{ messages?: InboxMessage[] }>("v1/notifications/inbox?include_body=true&debug=true&limit=100"),
      audit: apiFetch<{ events?: AuditEvent[]; ok?: boolean; audit_count?: number }>("v1/dashboard/audit?limit=100"),
      memories: apiFetch<{ items?: MemoryItem[]; memories?: MemoryItem[] }>("v1/memory?limit=100"),
      rules: apiFetch<{ rules?: SchedulerRule[] }>("v1/scheduler/rules"),
      router: apiFetch<RouterSettings>("v1/settings/model-router"),
      secrets: apiFetch<{ secrets?: SecretStatus[] }>("v1/dashboard/secrets"),
    } as const;
    const entries = Object.entries(requests) as [keyof typeof requests, Promise<unknown>][];
    const results = (await Promise.allSettled(entries.map(([, request]) => request))) as Result<unknown>[];
    const liveKeys = entries
      .filter((_, index) => results[index].status === "fulfilled")
      .map(([key]) => key);
    setData((previous) => {
      const next = { ...previous };
      results.forEach((result, index) => {
        const key = entries[index][0];
        if (result.status === "rejected") return;
        const value = result.value as Record<string, unknown>;
        if (key === "status") next.status = value;
        if (key === "tools") next.tools = (value.tools as ActiveTool[] | undefined) || [];
        if (key === "messages") next.messages = (value.messages as InboxMessage[] | undefined) || [];
        if (key === "audit") {
          next.audit = (value.events as AuditEvent[] | undefined) || [];
          next.auditOk = typeof value.ok === "boolean" ? value.ok : null;
          next.auditCount = typeof value.audit_count === "number" ? value.audit_count : next.audit.length;
        }
        if (key === "memories") next.memories = ((value.items || value.memories) as MemoryItem[] | undefined) || [];
        if (key === "rules") next.rules = (value.rules as SchedulerRule[] | undefined) || [];
        if (key === "router") next.router = value as unknown as RouterSettings;
        if (key === "secrets") next.secrets = (value.secrets as SecretStatus[] | undefined) || [];
        if (key === "status") {
          next.killSwitch = Boolean(value.kill_switch);
          if (value.audit && typeof value.audit === "object") {
            const audit = value.audit as Record<string, unknown>;
            next.auditOk = typeof audit.ok === "boolean" ? audit.ok : next.auditOk;
            next.auditCount = typeof audit.events === "number" ? audit.events : next.auditCount;
          }
        }
      });
      return next;
    });
    const liveCount = liveKeys.length;
    setSource(liveCount === 0 ? "demo" : liveCount === entries.length ? "live" : "partial");
    setLastUpdated(new Date());
    setLoading(false);
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  return { data, setData, source, loading, lastUpdated, refresh };
}
