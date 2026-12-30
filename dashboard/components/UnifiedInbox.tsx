"use client";

import { useEffect, useMemo, useState, type Dispatch, type SetStateAction } from "react";
import { apiFetch, formatDate, titleCase } from "@/lib/client";
import type { DashboardData } from "@/lib/useDashboardData";
import type { DataSource } from "@/lib/useDashboardData";
import type { InboxMessage } from "@/lib/types";
import { Badge, Button, EmptyState, Icon, Panel } from "./ui";

const channels = ["whatsapp", "telegram", "sms", "email", "jarvis"];
const channelLabels: Record<string, string> = { whatsapp: "WhatsApp", telegram: "Telegram", sms: "SMS", email: "Email", jarvis: "Jarvis" };

interface Thread { id: string; channel: string; messages: InboxMessage[]; latest: InboxMessage; }

function makeThreads(messages: InboxMessage[]): Thread[] {
  const groups = new Map<string, InboxMessage[]>();
  messages.forEach((message) => {
    const id = message.group_id || `message-${message.id}`;
    groups.set(id, [...(groups.get(id) || []), message]);
  });
  return [...groups.entries()].map(([id, groupMessages]) => {
    const sorted = [...groupMessages].sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
    return { id, channel: sorted[sorted.length - 1]?.channel || "jarvis", messages: sorted, latest: sorted[sorted.length - 1] };
  }).sort((a, b) => String(b.latest.created_at).localeCompare(String(a.latest.created_at)));
}

function statusTone(status: string): "success" | "warning" | "danger" | "neutral" | "info" {
  if (["DELIVERED", "READ", "ACKNOWLEDGED"].includes(status)) return "success";
  if (["PENDING", "RETRY_SCHEDULED", "ESCALATED"].includes(status)) return "warning";
  if (["FAILED", "EXHAUSTED"].includes(status)) return "danger";
  return "neutral";
}

export default function UnifiedInbox({ data, setData, source, refresh, notify }: { data: DashboardData; setData: Dispatch<SetStateAction<DashboardData>>; source: DataSource; refresh: () => Promise<void>; notify: (message: string, tone?: "success" | "error") => void }) {
  const [channel, setChannel] = useState("all");
  const [query, setQuery] = useState("");
  const [selectedId, setSelectedId] = useState("");
  const [acknowledging, setAcknowledging] = useState(false);
  const threads = useMemo(() => makeThreads(data.messages), [data.messages]);
  const filteredThreads = useMemo(() => threads.filter((thread) => {
    const matchesChannel = channel === "all" || thread.messages.some((message) => message.channel === channel);
    const text = `${thread.latest.body || ""} ${thread.latest.recipient || ""} ${thread.latest.channel}`.toLowerCase();
    return matchesChannel && (!query.trim() || text.includes(query.trim().toLowerCase()));
  }), [threads, channel, query]);
  const selected = filteredThreads.find((thread) => thread.id === selectedId) || filteredThreads[0];

  useEffect(() => {
    if (!filteredThreads.some((thread) => thread.id === selectedId)) setSelectedId(filteredThreads[0]?.id || "");
  }, [filteredThreads, selectedId]);

  async function acknowledge(thread: Thread) {
    if (!thread.latest.group_id) { notify("This demo message has no durable notification group to acknowledge.", "error"); return; }
    setAcknowledging(true);
    try {
      if (source === "demo") {
        setData((current) => ({ ...current, messages: current.messages.map((message) => message.group_id === thread.id ? { ...message, status: "ACKNOWLEDGED" } : message) }));
        notify("Demo acknowledgment applied locally. No notification was sent to Jarvis.");
      } else {
        await apiFetch("v1/notifications/ack", { method: "POST", body: JSON.stringify({ group_id: thread.id }) });
        await refresh();
        notify("Notification group acknowledged. Escalation has been stopped.");
      }
    } catch (error) {
      notify(error instanceof Error ? error.message : "Could not acknowledge the notification.", "error");
    } finally { setAcknowledging(false); }
  }

  return <div className="inbox-page">
    <div className="inbox-toolbar"><div className="search-field"><Icon name="search" size={17}/><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search messages or recipients…" aria-label="Search inbox"/></div><div className="channel-filter">{[{ id: "all", label: "All channels" }, ...channels.map((item) => ({ id: item, label: channelLabels[item] }))].map((item) => <button key={item.id} className={channel === item.id ? "filter-active" : ""} onClick={() => setChannel(item.id)}>{item.label}{item.id !== "all" && <span>{data.messages.filter((message) => message.channel === item.id).length}</span>}</button>)}</div></div>
    <div className="inbox-layout">
      <Panel title="Conversations" description={`${filteredThreads.length} threads`} className="thread-list-panel">
        <div className="thread-list">{filteredThreads.map((thread) => <button key={thread.id} className={`thread-item ${selected?.id === thread.id ? "thread-item-active" : ""}`} onClick={() => setSelectedId(thread.id)}><div className={`channel-avatar channel-${thread.channel}`}>{thread.channel === "whatsapp" ? "WA" : thread.channel === "telegram" ? "TG" : thread.channel === "sms" ? "SMS" : thread.channel === "email" ? "@" : "J"}</div><div className="thread-item-main"><div><strong>{channelLabels[thread.channel] || titleCase(thread.channel)}</strong><time>{formatDate(thread.latest.created_at)}</time></div><p>{thread.latest.body || "No message preview"}</p><div className="thread-item-bottom"><Badge tone={statusTone(thread.latest.status)}>{titleCase(thread.latest.status)}</Badge>{thread.messages.length > 1 && <span>{thread.messages.length} messages</span>}</div></div></button>)}{!filteredThreads.length && <EmptyState icon="inbox" title="No conversations found">Try another channel or search term.</EmptyState>}</div>
      </Panel>
      <Panel title={selected ? channelLabels[selected.channel] || titleCase(selected.channel) : "Conversation"} description={selected ? `${selected.messages.length} message${selected.messages.length === 1 ? "" : "s"} · ${selected.latest.recipient || "Jarvis alert"}` : "Select a conversation"} action={selected && <Button variant="secondary" disabled={acknowledging || selected.latest.status === "ACKNOWLEDGED"} onClick={() => void acknowledge(selected)}><Icon name="check" size={15}/>{acknowledging ? "Acknowledging…" : selected.latest.status === "ACKNOWLEDGED" ? "Acknowledged" : "Acknowledge"}</Button>} className="thread-detail-panel">
        {selected ? <div className="thread-detail"><div className="thread-detail-banner"><div className={`channel-avatar channel-${selected.channel}`}>{selected.channel === "whatsapp" ? "WA" : selected.channel === "telegram" ? "TG" : selected.channel === "sms" ? "SMS" : selected.channel === "email" ? "@" : "J"}</div><div><strong>{channelLabels[selected.channel] || titleCase(selected.channel)}</strong><span>{selected.latest.recipient || "Unspecified recipient"}</span></div><Badge tone={statusTone(selected.latest.status)}>{titleCase(selected.latest.status)}</Badge></div><div className="message-list">{selected.messages.map((message) => <div key={message.id} className={`message-row message-${message.direction}`}><div className="message-bubble"><div className="message-meta"><span>{message.direction === "inbound" ? "Received" : message.direction === "outbound" ? "Sent" : "Jarvis alert"}</span><time>{formatDate(message.created_at)}</time></div><p>{message.body || <span className="muted">Message body withheld by privacy settings.</span>}</p><div className="message-status"><Badge tone={statusTone(message.status)}>{titleCase(message.status)}</Badge><span>{titleCase(message.source)}</span></div></div></div>)}</div><div className="thread-footnote"><Icon name="shield" size={14}/><span>Acknowledgment stops future escalation for this notification group. It does not delete the audit trail.</span></div></div> : <EmptyState icon="inbox" title="Your inbox is quiet">New messages and Jarvis alerts will appear here.</EmptyState>}
      </Panel>
    </div>
    <div className="inbox-channel-legend"><span><i className="legend-dot legend-whatsapp"/>WhatsApp</span><span><i className="legend-dot legend-telegram"/>Telegram</span><span><i className="legend-dot legend-sms"/>SMS</span><span><i className="legend-dot legend-email"/>Email</span><span><i className="legend-dot legend-jarvis"/>Jarvis alerts</span><span className="inbox-privacy"><Icon name="shield" size={13}/> Bodies are redacted when privacy settings require it.</span></div>
  </div>;
}
