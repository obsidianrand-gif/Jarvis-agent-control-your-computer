"use client";

import { FormEvent, useMemo, useState, type Dispatch, type SetStateAction } from "react";
import { apiFetch, formatDate, titleCase } from "@/lib/client";
import type { DashboardData, DataSource } from "@/lib/useDashboardData";
import type { AuditEvent, MemoryItem, SchedulerRule } from "@/lib/types";
import { Badge, Button, EmptyState, Icon, Panel, Toggle } from "./ui";

type ControlTab = "chat" | "tools" | "scheduler" | "memory" | "audit" | "secrets";
type ChatMessage = { id: string; role: "user" | "assistant"; text: string; demo?: boolean };
type PendingConfirmation = { confirmation_id?: string; id?: string; tool_ref?: string; risk?: string; required_auth?: string; prompt?: string; expires_at?: number };
type CommandResponse = { spoken_response?: string; response?: string; status?: string; pending_confirmation?: string | null; confirmation?: PendingConfirmation | null; results?: unknown[] };

const tabs: { id: ControlTab; label: string; icon: string }[] = [
  { id: "chat", label: "Chat with Jarvis", icon: "chat" },
  { id: "tools", label: "Active tools", icon: "plug" },
  { id: "scheduler", label: "Scheduler rules", icon: "clock" },
  { id: "memory", label: "Memory", icon: "memory" },
  { id: "audit", label: "Audit log", icon: "audit" },
  { id: "secrets", label: "Secrets", icon: "key" },
];
const riskTone = (risk?: string | null): "danger" | "warning" | "success" => risk === "HIGH" ? "danger" : risk === "MEDIUM" ? "warning" : "success";
const statusTone = (status?: string | null): "danger" | "warning" | "success" => ["FAILED", "DENIED", "ERROR"].includes(status || "") ? "danger" : ["PENDING", "RETRY_SCHEDULED"].includes(status || "") ? "warning" : "success";

export default function ControlPanel({ data, setData, source, refresh, notify }: { data: DashboardData; setData: Dispatch<SetStateAction<DashboardData>>; source: DataSource; refresh: () => Promise<void>; notify: (message: string, tone?: "success" | "error") => void }) {
  const [tab, setTab] = useState<ControlTab>("chat");
  const [chat, setChat] = useState<ChatMessage[]>([{ id: "welcome", role: "assistant", text: "Hi Jordan — I’m ready when you are. Ask for a status, a reminder, or a smart-home action." }]);
  const [message, setMessage] = useState("");
  const [sending, setSending] = useState(false);
  const [pending, setPending] = useState<PendingConfirmation | null>(null);
  const [authMethod, setAuthMethod] = useState("pin");
  const [credential, setCredential] = useState("");
  const [toolQuery, setToolQuery] = useState("");
  const [memoryQuery, setMemoryQuery] = useState("");
  const [reminderText, setReminderText] = useState("");
  const [reminderWhen, setReminderWhen] = useState("");
  const [reminderChannel, setReminderChannel] = useState("jarvis");
  const [ruleType, setRuleType] = useState("battery_low");
  const [ruleNotification, setRuleNotification] = useState("");
  const [ruleConfig, setRuleConfig] = useState("{}");
  const [creating, setCreating] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const [killSwitching, setKillSwitching] = useState(false);

  const filteredTools = useMemo(() => data.tools.filter((tool) => `${tool.name} ${tool.description || ""} ${tool.server}`.toLowerCase().includes(toolQuery.toLowerCase())), [data.tools, toolQuery]);
  const filteredMemories = useMemo(() => data.memories.filter((item) => `${item.text} ${item.kind} ${item.id}`.toLowerCase().includes(memoryQuery.toLowerCase())), [data.memories, memoryQuery]);
  const activeTools = data.tools.filter((tool) => tool.enabled).length;

  async function sendMessage(event: FormEvent) {
    event.preventDefault();
    const text = message.trim();
    if (!text || sending) return;
    setMessage("");
    setChat((current) => [...current, { id: `user-${Date.now()}`, role: "user", text }]);
    setSending(true);
    try {
      if (source === "demo") {
        const response = text.toLowerCase().includes("remember") ? "I can help with memory, but this is a demo preview. Connect FastAPI to read or write your real memory." : text.toLowerCase().includes("remind") ? "Demo only: I would schedule that reminder after checking your notification preferences. No job was created." : "Demo response: no Jarvis command was executed. Connect FastAPI to chat with your local agent.";
        setChat((current) => [...current, { id: `assistant-${Date.now()}`, role: "assistant", text: response, demo: true }]);
      } else {
        const response = await apiFetch<CommandResponse>("v1/command", { method: "POST", body: JSON.stringify({ command: text, session_id: "dashboard-web" }) });
        const responseText = response.spoken_response || response.response || (response.status ? `Jarvis finished with status ${titleCase(response.status)}.` : "Jarvis received the command.");
        setChat((current) => [...current, { id: `assistant-${Date.now()}`, role: "assistant", text: responseText }]);
        if (response.pending_confirmation && response.confirmation) setPending({ ...response.confirmation, confirmation_id: response.confirmation.confirmation_id || response.pending_confirmation });
        else setPending(null);
      }
    } catch (error) {
      setChat((current) => [...current, { id: `error-${Date.now()}`, role: "assistant", text: error instanceof Error ? `I couldn’t reach Jarvis: ${error.message}` : "I couldn’t reach Jarvis. Check the connection and try again." }]);
    } finally { setSending(false); }
  }

  async function respondToConfirmation(confirmed: boolean) {
    const id = pending?.confirmation_id || pending?.id;
    if (!id) { notify("The confirmation identifier is missing.", "error"); return; }
    setSending(true);
    try {
      const response = await apiFetch<CommandResponse>(`v1/confirmations/${encodeURIComponent(id)}`, { method: "POST", body: JSON.stringify({ confirmed, ...(confirmed && pending?.required_auth && pending.required_auth !== "none" ? { auth_method: authMethod, credential } : {}) }) });
      setChat((current) => [...current, { id: `confirmation-${Date.now()}`, role: "assistant", text: response.spoken_response || response.response || (confirmed ? "The action was approved and Jarvis resumed it." : "The action was rejected.") }]);
      setPending(null); setCredential("");
      await refresh();
      notify(confirmed ? "Confirmation sent to Jarvis." : "Action rejected.");
    } catch (error) { notify(error instanceof Error ? error.message : "Confirmation failed.", "error"); }
    finally { setSending(false); }
  }

  async function toggleKillSwitch(engaged: boolean) {
    setKillSwitching(true);
    try {
      if (source === "demo") {
        setData((current) => ({ ...current, killSwitch: engaged, status: { ...current.status, kill_switch: engaged } }));
        notify(`${engaged ? "Demo kill switch engaged" : "Demo kill switch disengaged"} locally. No live agent was changed.`);
      } else {
        await apiFetch("v1/kill-switch", { method: "POST", body: JSON.stringify({ engaged }) });
        await refresh();
        notify(engaged ? "Kill switch engaged. Jarvis execution is stopped." : "Kill switch disengaged.");
      }
    } catch (error) { notify(error instanceof Error ? error.message : "Could not change the kill switch.", "error"); }
    finally { setKillSwitching(false); }
  }

  async function createReminder(event: FormEvent) {
    event.preventDefault();
    if (!reminderText.trim() || !reminderWhen) { notify("Add reminder text and a date/time.", "error"); return; }
    setCreating(true);
    const fireAt = new Date(reminderWhen).toISOString();
    try {
      if (source === "demo") {
        const rule: SchedulerRule = { id: `demo-reminder-${Date.now()}`, rule_type: "calendar", enabled: true, config: { fire_at: fireAt, channel: reminderChannel }, notification: { text: reminderText }, created_at: new Date().toISOString() };
        setData((current) => ({ ...current, rules: [...current.rules, rule] }));
        notify("Demo reminder added locally. No scheduler job was created.");
      } else {
        await apiFetch("v1/scheduler/reminders", { method: "POST", body: JSON.stringify({ text: reminderText, fire_at: fireAt, channels: [reminderChannel] }) });
        await refresh(); notify("Durable reminder scheduled through Jarvis.");
      }
      setReminderText(""); setReminderWhen("");
    } catch (error) { notify(error instanceof Error ? error.message : "Could not create the reminder.", "error"); }
    finally { setCreating(false); }
  }

  async function createRule(event: FormEvent) {
    event.preventDefault();
    let config: Record<string, unknown>;
    try { config = JSON.parse(ruleConfig) as Record<string, unknown>; if (!config || Array.isArray(config) || typeof config !== "object") throw new Error(); }
    catch { notify("Rule configuration must be a JSON object.", "error"); return; }
    if (!ruleNotification.trim()) { notify("Add a notification message for the rule.", "error"); return; }
    setCreating(true);
    try {
      if (source === "demo") {
        const rule: SchedulerRule = { id: `demo-rule-${Date.now()}`, rule_type: ruleType, enabled: true, config, notification: { text: ruleNotification }, created_at: new Date().toISOString() };
        setData((current) => ({ ...current, rules: [...current.rules, rule] }));
        notify("Demo rule added locally. No live scheduler rule was created.");
      } else {
        await apiFetch("v1/scheduler/rules", { method: "POST", body: JSON.stringify({ rule_type: ruleType, config, notification: { text: ruleNotification } }) });
        await refresh(); notify("Scheduler rule created through Jarvis.");
      }
      setRuleNotification(""); setRuleConfig("{}");
    } catch (error) { notify(error instanceof Error ? error.message : "Could not create the rule.", "error"); }
    finally { setCreating(false); }
  }

  async function cancelRule(rule: SchedulerRule) {
    try {
      if (source === "demo") setData((current) => ({ ...current, rules: current.rules.map((item) => item.id === rule.id ? { ...item, enabled: false } : item) }));
      else { await apiFetch(`v1/scheduler/rules/${encodeURIComponent(rule.id)}`, { method: "DELETE" }); await refresh(); }
      notify(`${rule.rule_type} rule disabled.`);
    } catch (error) { notify(error instanceof Error ? error.message : "Could not disable the rule.", "error"); }
  }

  async function forgetMemory(item: MemoryItem) {
    try {
      if (source === "demo") setData((current) => ({ ...current, memories: current.memories.filter((memory) => memory.id !== item.id) }));
      else { await apiFetch(`v1/memory/${encodeURIComponent(item.id)}`, { method: "DELETE" }); await refresh(); }
      notify("Memory entry forgotten.");
    } catch (error) { notify(error instanceof Error ? error.message : "Could not forget the memory.", "error"); }
  }

  async function verifyAudit() {
    setVerifying(true);
    try {
      if (source === "demo") notify("Demo audit rows are shown. Start FastAPI to verify the real hash chain.");
      else {
        const result = await apiFetch<{ ok: boolean; events: number; error?: string }>("v1/audit/verify");
        setData((current) => ({ ...current, auditOk: result.ok, auditCount: result.events }));
        notify(result.ok ? `Audit chain verified across ${result.events} events.` : result.error || "Audit verification failed.", result.ok ? "success" : "error");
        await refresh();
      }
    } catch (error) { notify(error instanceof Error ? error.message : "Audit verification failed.", "error"); }
    finally { setVerifying(false); }
  }

  return <div className="page-stack control-page">
    <section className={`kill-switch-card ${data.killSwitch ? "kill-switch-engaged" : ""}`}><div className="kill-switch-icon"><Icon name="power" size={22}/></div><div className="kill-switch-copy"><div><h2>Global kill switch</h2><Badge tone={data.killSwitch ? "danger" : "success"}>{data.killSwitch ? "ENGAGED" : "DISENGAGED"}</Badge></div><p>{data.killSwitch ? "Jarvis execution is stopped. Tools cannot run until you disengage it." : "Jarvis is allowed to run through its normal policy and confirmation gate."}</p></div><div className="kill-switch-control"><span>{data.killSwitch ? "Stop all actions" : "Allow actions"}</span><Toggle checked={data.killSwitch} disabled={killSwitching} onChange={(value) => void toggleKillSwitch(value)} label={data.killSwitch ? "Disengage global kill switch" : "Engage global kill switch"}/></div></section>
    <div className="control-tabs" role="tablist" aria-label="Control panel sections">{tabs.map((item) => <button key={item.id} role="tab" aria-selected={tab === item.id} className={tab === item.id ? "control-tab-active" : ""} onClick={() => setTab(item.id)}><Icon name={item.icon} size={16}/>{item.label}{item.id === "tools" && <span>{activeTools}</span>}{item.id === "memory" && <span>{data.memories.length}</span>}</button>)}</div>

    {tab === "chat" && <div className="chat-layout">
      <Panel title="Jarvis chat" description="Commands go through the local planner and policy gate" action={<Badge tone={source === "demo" ? "neutral" : "success"}>{source === "demo" ? "DEMO CHAT" : "LIVE CHAT"}</Badge>} className="chat-panel">
        <div className="chat-messages">{chat.map((item) => <div key={item.id} className={`chat-message chat-${item.role}`}>{item.role === "assistant" && <div className="chat-avatar">J</div>}<div className="chat-bubble"><p>{item.text}</p>{item.demo && <span>Demo response · not executed</span>}</div></div>)}{sending && <div className="chat-message chat-assistant"><div className="chat-avatar">J</div><div className="chat-bubble typing"><i/><i/><i/></div></div>}</div>
        {pending && <div className="confirmation-card"><div className="confirmation-heading"><Icon name="shield" size={19}/><div><strong>Confirmation required</strong><span>{pending.tool_ref || "Jarvis action"} · {pending.risk || "MEDIUM"} risk</span></div><Badge tone={riskTone(pending.risk)}>{pending.risk || "MEDIUM"}</Badge></div><p>{pending.prompt || "Review this action before Jarvis resumes it."}</p>{pending.required_auth && pending.required_auth !== "none" && <div className="field-row"><label className="field"><span>Verified proof method</span><select value={authMethod} onChange={(event) => setAuthMethod(event.target.value)}><option value="pin">PIN</option><option value="biometric">Biometric</option></select></label><label className="field"><span>{authMethod === "pin" ? "PIN" : "Biometric proof"}</span><input type="password" value={credential} onChange={(event) => setCredential(event.target.value)} autoComplete="off" placeholder="Enter proof at approval"/></label></div>}<div className="form-actions"><Button variant="danger" disabled={sending} onClick={() => void respondToConfirmation(false)}>Reject</Button><Button disabled={sending} onClick={() => void respondToConfirmation(true)}><Icon name="check" size={15}/>Approve & resume</Button></div><small className="field-help">Proof is sent only with this explicit approval and is not stored by the dashboard.</small></div>}
        <form className="chat-composer" onSubmit={sendMessage}><textarea value={message} onChange={(event) => setMessage(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void sendMessage(event as unknown as FormEvent); } }} placeholder="Ask Jarvis to do something…" rows={2} maxLength={4000}/><Button type="submit" disabled={!message.trim() || sending} aria-label="Send message"><Icon name="arrow" size={18}/></Button></form><div className="chat-hints"><button onClick={() => setMessage("What is my current status?")}>What’s my status?</button><button onClick={() => setMessage("Remind me to review the vault tomorrow")}>Schedule a reminder</button><button onClick={() => setMessage("Turn on the living room light")}>Control a device</button></div>
      </Panel>
      <div className="chat-side"><Panel title="Policy at a glance" description="The gate cannot be bypassed from chat"><div className="policy-rules"><div><Badge tone="success">LOW</Badge><span>Runs automatically</span></div><div><Badge tone="warning">MEDIUM</Badge><span>Explicit confirmation</span></div><div><Badge tone="danger">HIGH</Badge><span>Confirmation + verified proof</span></div></div></Panel><Panel title="Session" description="Local command session"><div className="session-meta"><span>Session</span><strong>dashboard-web</strong><span>Agent</span><strong>{(typeof data.status.agent_runs === "string" ? data.status.agent_runs : "ready").toLowerCase()}</strong><span>Max steps</span><strong>{String(data.status.max_steps || "8")}</strong></div></Panel></div>
    </div>}

    {tab === "tools" && <Panel title="Active tools" description={`${activeTools} enabled declarations · unknown tools are denied by default`} action={<div className="search-field compact"><Icon name="search" size={16}/><input value={toolQuery} onChange={(event) => setToolQuery(event.target.value)} placeholder="Find a tool…" aria-label="Find a tool"/></div>}><div className="table-wrap"><table className="data-table tools-table"><thead><tr><th>Tool</th><th>Server</th><th>Risk</th><th>Policy</th><th>Status</th></tr></thead><tbody>{filteredTools.map((tool) => <tr key={tool.name}><td><strong>{tool.name}</strong><small>{tool.description || "Declared Jarvis tool"}</small></td><td><span className="server-label">{tool.server}</span></td><td><Badge tone={riskTone(tool.risk)}>{tool.risk}</Badge></td><td>{tool.risk === "LOW" ? "Automatic" : tool.risk === "MEDIUM" ? "Confirm" : "Confirm + proof"}</td><td><span className={`status-text ${tool.enabled ? "status-enabled" : ""}`}><i/>{tool.enabled ? "Active" : "Inactive"}</span></td></tr>)}</tbody></table></div>{!filteredTools.length && <EmptyState title="No matching tools">Try a different tool name or server.</EmptyState>}</Panel>}

    {tab === "scheduler" && <div className="scheduler-layout"><div className="scheduler-forms"><Panel title="New durable reminder" description="Uses Jarvis’s encrypted scheduler and notification outbox"><form className="form-stack" onSubmit={createReminder}><label className="field"><span>Reminder text</span><input required value={reminderText} onChange={(event) => setReminderText(event.target.value)} placeholder="Review the encrypted vault"/></label><div className="field-row"><label className="field"><span>Date and time</span><input type="datetime-local" required value={reminderWhen} onChange={(event) => setReminderWhen(event.target.value)}/></label><label className="field"><span>Delivery channel</span><select value={reminderChannel} onChange={(event) => setReminderChannel(event.target.value)}><option value="jarvis">Jarvis alert</option><option value="email">Email</option><option value="sms">SMS</option><option value="telegram">Telegram</option><option value="whatsapp">WhatsApp</option></select></label></div><Button type="submit" disabled={creating}><Icon name="clock" size={16}/>{creating ? "Creating…" : "Schedule reminder"}</Button></form></Panel><Panel title="New event rule" description="Rules stay encrypted in the scheduler database"><form className="form-stack" onSubmit={createRule}><div className="field-row"><label className="field"><span>Rule type</span><select value={ruleType} onChange={(event) => setRuleType(event.target.value)}><option value="battery_low">Battery low</option><option value="phone_offline">Phone offline</option><option value="file_appeared">File appeared</option><option value="geofence">Geofence</option><option value="sensor_state_change">Sensor state change</option><option value="calendar">Calendar</option></select></label><label className="field"><span>Configuration (JSON object)</span><textarea value={ruleConfig} onChange={(event) => setRuleConfig(event.target.value)} rows={3} spellCheck={false}/></label></div><label className="field"><span>Notification text</span><input required value={ruleNotification} onChange={(event) => setRuleNotification(event.target.value)} placeholder="Tell me when this happens"/></label><Button type="submit" disabled={creating}><Icon name="plus" size={16}/>{creating ? "Creating…" : "Create event rule"}</Button></form></Panel></div><Panel title="Scheduler rules" description="Disable a rule without deleting its history" className="rules-panel"><div className="rule-list">{data.rules.map((rule) => <div className={`rule-row ${!rule.enabled ? "rule-disabled" : ""}`} key={rule.id}><div className="rule-icon"><Icon name="clock" size={18}/></div><div className="rule-main"><div><strong>{titleCase(rule.rule_type)}</strong><Badge tone={rule.enabled ? "success" : "neutral"}>{rule.enabled ? "Enabled" : "Disabled"}</Badge></div><p>{String(rule.notification?.text || rule.notification?.body || "No notification text")}</p><code>{rule.id}</code><details><summary>Configuration</summary><pre>{JSON.stringify(rule.config || {}, null, 2)}</pre></details></div><button className="button button-ghost button-small" disabled={!rule.enabled} onClick={() => void cancelRule(rule)}>Disable</button></div>)}{!data.rules.length && <EmptyState icon="clock" title="No scheduler rules">Create an event rule or durable reminder to get started.</EmptyState>}</div></Panel></div>}

    {tab === "memory" && <Panel title="Memory browser" description="Search local memories and forget entries you no longer want" action={<div className="search-field compact"><Icon name="search" size={16}/><input value={memoryQuery} onChange={(event) => setMemoryQuery(event.target.value)} placeholder="Search memory…" aria-label="Search memory"/></div>}><div className="memory-list">{filteredMemories.map((item) => <article className="memory-row" key={item.id}><div className="memory-icon"><Icon name="memory" size={19}/></div><div className="memory-main"><div><Badge tone="purple">{titleCase(item.kind)}</Badge><span>{formatDate(item.created_at)}</span></div><p>{item.text}</p><small>{item.id}{item.session_id ? ` · session ${item.session_id}` : ""}{item.user_id ? ` · ${item.user_id}` : ""}</small></div><Button variant="ghost" className="danger-text" onClick={() => void forgetMemory(item)}><Icon name="trash" size={15}/>Forget</Button></article>)}{!filteredMemories.length && <EmptyState icon="memory" title="No memories found">Try another search, or add context through a Jarvis command.</EmptyState>}</div><div className="policy-callout compact-callout"><Icon name="shield" size={17}/><div><strong>Forget is a real deletion request.</strong><p>Live requests use Jarvis’s memory API. Demo removals only change this browser’s sample data.</p></div></div></Panel>}

    {tab === "audit" && <Panel title="Audit log" description="Append-only, hash-chained events · newest activity first" action={<Button variant="secondary" onClick={() => void verifyAudit()} disabled={verifying}><Icon name="refresh" size={15}/>{verifying ? "Verifying…" : "Verify chain"}</Button>}><div className={`audit-status ${data.auditOk === false ? "audit-status-bad" : ""}`}><Icon name={data.auditOk === false ? "close" : "shield"} size={18}/><div><strong>{data.auditOk === false ? "Chain verification needs attention" : data.auditOk === null ? "Verification not run" : "Hash chain verified"}</strong><span>{data.auditCount} events in the verified log · {data.audit.length} shown here</span></div><Badge tone={data.auditOk === false ? "danger" : "success"}>{data.auditOk === false ? "CHECK" : data.auditOk === null ? "UNKNOWN" : "VERIFIED"}</Badge></div><div className="table-wrap"><table className="data-table audit-table"><thead><tr><th>Seq</th><th>Time</th><th>Event</th><th>Tool</th><th>Risk / decision</th><th>Result</th><th>Hash</th></tr></thead><tbody>{[...data.audit].sort((a, b) => b.seq - a.seq).map((event: AuditEvent) => <tr key={event.seq}><td><code>#{event.seq}</code></td><td>{formatDate(event.ts)}</td><td><strong>{titleCase(event.event_type)}</strong>{event.session_id && <small>{event.session_id}</small>}</td><td><code>{event.tool_ref || "—"}</code></td><td><Badge tone={riskTone(event.risk)}>{event.risk || "—"}</Badge><small>{event.decision || "—"}</small></td><td><Badge tone={statusTone(event.result_status)}>{titleCase(event.result_status || "RECORDED")}</Badge></td><td><code className="hash-value" title={event.hash}>{event.hash ? `${event.hash.slice(0, 10)}…` : "—"}</code></td></tr>)}</tbody></table></div>{!data.audit.length && <EmptyState icon="audit" title="No audit events">Run a Jarvis command to create the first event.</EmptyState>}</Panel>}

    {tab === "secrets" && <div className="secrets-view"><Panel title="Masked secrets status" description="Only configuration state is shown. Secret values are never returned to the dashboard."><div className="secret-grid">{data.secrets.map((secret) => <div className="secret-card" key={secret.name}><div className="secret-card-icon"><Icon name="key" size={18}/></div><div><strong>{secret.name}</strong><span>{secret.configured ? "Configured · value masked" : "Not configured"}</span></div><Badge tone={secret.configured ? "success" : "neutral"}>{secret.configured ? "SET" : "EMPTY"}</Badge><code>{secret.value || "—"}</code></div>)}</div></Panel><div className="policy-callout"><Icon name="key" size={19}/><div><strong>Secrets belong in the vault or environment.</strong><p>The dashboard does not provide a secret-value editor. Connector authentication accepts vault references only; API keys and tokens remain outside browser storage.</p></div></div></div>}
  </div>;
}
