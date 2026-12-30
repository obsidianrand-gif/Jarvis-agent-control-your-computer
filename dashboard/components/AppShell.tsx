"use client";

import { useEffect, useState } from "react";
import { useDashboardData } from "@/lib/useDashboardData";
import { Badge, Button, Icon, Spinner } from "./ui";
import Overview from "./Overview";
import ConnectorStudio from "./ConnectorStudio";
import UnifiedInbox from "./UnifiedInbox";
import ControlPanel from "./ControlPanel";
import SettingsPanel from "./SettingsPanel";

export type Page = "overview" | "connectors" | "inbox" | "control" | "settings";

const navigation: { id: Page; label: string; icon: string; section?: string }[] = [
  { id: "overview", label: "Overview", icon: "grid", section: "WORKSPACE" },
  { id: "connectors", label: "Connector Studio", icon: "plug", section: "WORKSPACE" },
  { id: "inbox", label: "Unified Inbox", icon: "inbox", section: "WORKSPACE" },
  { id: "control", label: "Control panel", icon: "chat", section: "MANAGE" },
  { id: "settings", label: "Settings", icon: "settings", section: "MANAGE" },
];

const pageTitles: Record<Page, { eyebrow: string; title: string; description: string }> = {
  overview: { eyebrow: "Workspace", title: "Overview", description: "Your Jarvis control center at a glance." },
  connectors: { eyebrow: "Govern", title: "Connector Studio", description: "Bring new capabilities in without losing control." },
  inbox: { eyebrow: "Communicate", title: "Unified Inbox", description: "Every channel, one calm thread." },
  control: { eyebrow: "Manage", title: "Control panel", description: "Chat, tools, scheduler, memory, and policy in one place." },
  settings: { eyebrow: "Preferences", title: "Settings", description: "Choose how Jarvis routes work and protects your data." },
};

export default function AppShell() {
  const { data, setData, source, loading, lastUpdated, refresh } = useDashboardData();
  const [page, setPage] = useState<Page>("overview");
  const [mobileNav, setMobileNav] = useState(false);
  const [toast, setToast] = useState<{ message: string; tone?: "success" | "error" } | null>(null);

  useEffect(() => {
    if (!toast) return;
    const timer = window.setTimeout(() => setToast(null), 4500);
    return () => window.clearTimeout(timer);
  }, [toast]);

  const notify = (message: string, tone: "success" | "error" = "success") => setToast({ message, tone });
  const navigate = (next: Page) => { setPage(next); setMobileNav(false); window.scrollTo({ top: 0, behavior: "smooth" }); };
  const title = pageTitles[page];

  return <div className="app-shell">
    {mobileNav && <button className="nav-scrim" aria-label="Close navigation" onClick={() => setMobileNav(false)} />}
    <aside className={`sidebar ${mobileNav ? "sidebar-open" : ""}`}>
      <div className="brand"><div className="brand-mark">J<span>✦</span></div><div><strong>JARVIS</strong><small>CONTROL CENTER</small></div><button className="sidebar-close" onClick={() => setMobileNav(false)} aria-label="Close navigation"><Icon name="close"/></button></div>
      <nav className="sidebar-nav" aria-label="Main navigation">{navigation.map((item, index) => <div key={item.id}>{(index === 0 || navigation[index - 1].section !== item.section) && item.section && <div className="nav-section-label">{item.section}</div>}<button className={`nav-item ${page === item.id ? "nav-item-active" : ""}`} onClick={() => navigate(item.id)}><Icon name={item.icon} size={19}/><span>{item.label}</span>{item.id === "inbox" && data.messages.some((message) => ["PENDING", "RETRY_SCHEDULED"].includes(message.status)) && <span className="nav-count">{data.messages.filter((message) => ["PENDING", "RETRY_SCHEDULED"].includes(message.status)).length}</span>}</button></div>)}</nav>
      <div className="sidebar-bottom"><div className="local-card"><div className="local-card-icon"><Icon name="shield" size={19}/></div><div><strong>Local first</strong><p>Your data stays in your control.</p></div></div><div className="sidebar-profile"><div className="avatar">JD</div><div><strong>Jordan Davis</strong><small>Local workspace</small></div><span className="online-dot"/></div></div>
    </aside>
    <main className="main-shell">
      <header className="topbar"><div className="topbar-left"><button className="mobile-menu" onClick={() => setMobileNav(true)} aria-label="Open navigation"><Icon name="menu"/></button><div className="topbar-breadcrumb"><span>JARVIS</span><Icon name="chevron" size={12}/><strong>{title.title}</strong></div></div><div className="topbar-actions"><div className={`connection-pill connection-${source}`}><span className="connection-dot"/>{source === "live" ? "Jarvis connected" : source === "partial" ? "Partial connection" : "Demo preview"}</div><button className="icon-button topbar-refresh" onClick={() => void refresh()} aria-label="Refresh data" disabled={loading}>{loading ? <Spinner/> : <Icon name="refresh" size={17}/>}</button><button className="icon-button notification-button" onClick={() => navigate("inbox")} aria-label="Open notifications"><Icon name="bell" size={18}/><span/></button><div className="topbar-avatar">JD</div></div></header>
      <div className="content-wrap">
        <div className="page-title-row"><div><div className="page-eyebrow">{title.eyebrow}</div><h1>{title.title}</h1><p>{title.description}</p></div><div className="page-title-meta"><Badge tone={source === "live" ? "success" : source === "partial" ? "warning" : "neutral"}>{source === "demo" ? "DEMO DATA" : source === "partial" ? "PARTIAL LIVE" : "LIVE DATA"}</Badge>{lastUpdated && <span>Updated {lastUpdated.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</span>}</div></div>
        {source !== "live" && <div className={`demo-banner ${source === "partial" ? "demo-banner-partial" : ""}`}><div className="demo-banner-icon"><Icon name="spark" size={18}/></div><div><strong>{source === "partial" ? "Some panels are using demo data" : "You’re exploring in demo mode"}</strong><p>{source === "partial" ? "The available Jarvis endpoints are live; unavailable panels are clearly marked with sample data." : "Sample data is shown so you can explore. Start FastAPI and set JARVIS_API_URL to connect live panels."}</p></div><Button variant="ghost" onClick={() => void refresh()}><Icon name="refresh" size={14}/> Retry connection</Button></div>}
        {page === "overview" && <Overview data={data} source={source} onNavigate={navigate}/>}
        {page === "connectors" && <ConnectorStudio notify={notify}/>}
        {page === "inbox" && <UnifiedInbox data={data} setData={setData} source={source} refresh={refresh} notify={notify}/>}
        {page === "control" && <ControlPanel data={data} setData={setData} source={source} refresh={refresh} notify={notify}/>}
        {page === "settings" && <SettingsPanel data={data} setData={setData} source={source} refresh={refresh} notify={notify}/>}
      </div>
      <footer className="app-footer"><span>JARVIS · Local-first control plane</span><span><Icon name="shield" size={13}/> Policy and consent remain enforced by Jarvis</span></footer>
    </main>
    {toast && <div className={`toast toast-${toast.tone || "success"}`} role="status"><span className="toast-icon"><Icon name={toast.tone === "error" ? "close" : "check"} size={16}/></span>{toast.message}<button onClick={() => setToast(null)} aria-label="Dismiss notification"><Icon name="close" size={15}/></button></div>}
  </div>;
}
