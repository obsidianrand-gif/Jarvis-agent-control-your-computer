"use client";

import { Badge, Button, Icon, Panel } from "./ui";
import { formatDate, titleCase } from "@/lib/client";
import type { DashboardData, DataSource } from "@/lib/useDashboardData";
import type { Page } from "./AppShell";

export default function Overview({ data, source, onNavigate }: { data: DashboardData; source: DataSource; onNavigate: (page: Page) => void }) {
  const activeTools = data.tools.filter((tool) => tool.enabled).length;
  const pending = data.messages.filter((message) => ["PENDING", "RETRY_SCHEDULED", "ESCALATED"].includes(message.status)).length;
  const recent = [...data.audit].sort((a, b) => b.seq - a.seq).slice(0, 5);
  const hour = new Date().getHours();
  const greeting = hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";
  const agentRuns = typeof data.status.agent_runs === "string" ? data.status.agent_runs : "ready";
  return <div className="page-stack">
    <section className="hero-card">
      <div className="hero-copy"><div className="eyebrow"><Icon name="spark" size={15}/> YOUR LOCAL COMMAND CENTER</div><h1>{greeting}, Jordan.</h1><p>Everything you need to guide Jarvis, review consent, and stay in control.</p><div className="hero-actions"><Button onClick={() => onNavigate("control")}><Icon name="chat" size={16}/> Chat with Jarvis</Button><Button variant="secondary" onClick={() => onNavigate("connectors")}><Icon name="plug" size={16}/> Add a connector</Button></div></div>
      <div className="hero-orbit" aria-hidden="true"><div className="orbit-ring orbit-ring-one"/><div className="orbit-ring orbit-ring-two"/><div className="orbit-core"><Icon name="shield" size={38}/></div><span className="orbit-dot dot-one"/><span className="orbit-dot dot-two"/></div>
    </section>

    <div className="stat-grid">
      <button className="stat-card" onClick={() => onNavigate("control")}><div className="stat-icon stat-icon-green"><Icon name="chat"/></div><div><span>Jarvis status</span><strong>{data.status.status === "demo" ? "Ready to preview" : String(data.status.status || "Connected")}</strong><small>Agent · {agentRuns.toLowerCase()}</small></div><Icon name="chevron" className="stat-chevron" size={16}/></button>
      <button className="stat-card" onClick={() => onNavigate("control")}><div className="stat-icon stat-icon-purple"><Icon name="plug"/></div><div><span>Active tools</span><strong>{activeTools}</strong><small>{data.tools.filter((tool) => tool.risk === "HIGH").length} high-risk declarations</small></div><Icon name="chevron" className="stat-chevron" size={16}/></button>
      <button className="stat-card" onClick={() => onNavigate("inbox")}><div className="stat-icon stat-icon-amber"><Icon name="inbox"/></div><div><span>Needs attention</span><strong>{pending}</strong><small>Across your unified inbox</small></div><Icon name="chevron" className="stat-chevron" size={16}/></button>
      <button className="stat-card" onClick={() => onNavigate("control")}><div className="stat-icon stat-icon-blue"><Icon name="shield"/></div><div><span>Audit chain</span><strong>{data.auditOk === false ? "Check needed" : "Verified"}</strong><small>{data.auditCount} events · append-only</small></div><Icon name="chevron" className="stat-chevron" size={16}/></button>
    </div>

    <div className="overview-grid">
      <Panel title="Recent activity" description="The latest policy and system events" action={<Button variant="ghost" onClick={() => onNavigate("control")}>View audit <Icon name="arrow" size={14}/></Button>} className="activity-panel">
        {recent.length ? <div className="activity-list">{recent.map((event) => <div className="activity-row" key={event.seq}><div className={`activity-marker ${event.risk === "HIGH" ? "marker-high" : event.risk === "MEDIUM" ? "marker-medium" : ""}`}><Icon name={event.event_type.includes("KILL") ? "power" : event.event_type.includes("NOTIFICATION") ? "bell" : event.event_type.includes("MEMORY") ? "memory" : "audit"} size={16}/></div><div className="activity-main"><div><strong>{titleCase(event.event_type)}</strong><Badge tone={event.risk === "HIGH" ? "danger" : event.risk === "MEDIUM" ? "warning" : "success"}>{event.risk || "LOW"}</Badge></div><p>{event.tool_ref || "Jarvis control plane"} · {event.decision || event.result_status || "Recorded"}</p></div><time>{formatDate(event.ts)}</time></div>)}</div> : <div className="muted-empty">No audit events yet. Events will appear here after Jarvis runs.</div>}
      </Panel>
      <Panel title="Quick access" description="Jump back into your workflow" className="quick-panel">
        <div className="quick-list">
          {([{ page: "connectors" as Page, icon: "plug", title: "Connector Studio", text: "Preview and govern new tools" }, { page: "inbox" as Page, icon: "inbox", title: "Unified Inbox", text: "Acknowledge messages and alerts" }, { page: "settings" as Page, icon: "settings", title: "Routing & privacy", text: "Choose where Jarvis thinks" }] as const).map((item) => <button key={item.page} className="quick-link" onClick={() => onNavigate(item.page)}><span className="quick-icon"><Icon name={item.icon}/></span><span><strong>{item.title}</strong><small>{item.text}</small></span><Icon name="chevron" size={16}/></button>)}
        </div>
      </Panel>
    </div>
    <div className="overview-footnote"><Icon name="shield" size={15}/><span>{source === "demo" ? "Demo data is for interface exploration only. No Jarvis commands have been executed." : "Connected to your Jarvis control plane. Policy checks still apply to every action."}</span></div>
  </div>;
}
