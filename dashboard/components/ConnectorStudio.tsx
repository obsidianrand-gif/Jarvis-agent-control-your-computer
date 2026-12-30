"use client";

import { FormEvent, useEffect, useMemo, useState } from "react";
import { demoPreview, DEMO_CONNECTORS } from "@/lib/demo";
import { formatDate, titleCase } from "@/lib/client";
import type { Connector, ConnectorKind, ConnectorTool, ConsentLevel, RiskLevel } from "@/lib/types";
import { Badge, Button, EmptyState, Icon, Panel, Toggle } from "./ui";

const STORAGE_KEY = "jarvis.dashboard.connectors.v1";
const riskTone = (risk: RiskLevel) => risk === "HIGH" ? "danger" : risk === "MEDIUM" ? "warning" : "success";

export default function ConnectorStudio({ notify }: { notify: (message: string, tone?: "success" | "error") => void }) {
  const [connectors, setConnectors] = useState<Connector[]>(DEMO_CONNECTORS);
  const [hydrated, setHydrated] = useState(false);
  const [url, setUrl] = useState("");
  const [kind, setKind] = useState<ConnectorKind>("openapi");
  const [authMethod, setAuthMethod] = useState("none");
  const [vaultReference, setVaultReference] = useState("");
  const [risk, setRisk] = useState<RiskLevel>("MEDIUM");
  const [consent, setConsent] = useState<ConsentLevel>("confirm");
  const [previewTools, setPreviewTools] = useState<ConnectorTool[]>([]);
  const [previewing, setPreviewing] = useState(false);
  const [previewNotice, setPreviewNotice] = useState("");
  const [formError, setFormError] = useState("");

  useEffect(() => {
    try {
      const saved = window.localStorage.getItem(STORAGE_KEY);
      if (saved) {
        const parsed = JSON.parse(saved) as Connector[];
        if (Array.isArray(parsed)) setConnectors(parsed);
      }
    } catch { /* A corrupt local preference should not block the studio. */ }
    setHydrated(true);
  }, []);

  useEffect(() => {
    if (hydrated) window.localStorage.setItem(STORAGE_KEY, JSON.stringify(connectors));
  }, [connectors, hydrated]);

  const enabledCount = useMemo(() => connectors.filter((connector) => connector.enabled).length, [connectors]);

  async function preview(event?: FormEvent) {
    event?.preventDefault();
    setFormError("");
    setPreviewNotice("");
    let parsed: URL;
    try {
      parsed = new URL(url);
      if (!["http:", "https:"].includes(parsed.protocol) || parsed.username || parsed.password) throw new Error();
    } catch {
      setFormError("Enter a valid HTTP(S) URL without credentials embedded in it.");
      return;
    }
    if (authMethod !== "none" && !vaultReference.trim()) {
      setFormError("Add a vault key or secret reference for the selected authentication method.");
      return;
    }
    setPreviewing(true);
    setPreviewTools([]);
    try {
      const response = await fetch("/api/connectors/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, kind }),
      });
      const body = await response.json() as { tools?: ConnectorTool[]; error?: string };
      if (response.ok && body.tools?.length) {
        setPreviewTools(body.tools.map((tool) => ({ ...tool, risk, consent, enabled: true })));
        setPreviewNotice("Live tool preview received from the connector. Review before adding it.");
      } else {
        setPreviewTools(demoPreview(url, kind).map((tool) => ({ ...tool, risk, consent, enabled: true })));
        setPreviewNotice(body.error ? `Live preview unavailable (${body.error}). Showing generated demo tools — not a verified connection.` : "Showing generated demo tools — not a verified connection.");
      }
    } catch {
      setPreviewTools(demoPreview(url, kind).map((tool) => ({ ...tool, risk, consent, enabled: true })));
      setPreviewNotice("Preview service unavailable. Showing generated demo tools — not a verified connection.");
    } finally {
      setPreviewing(false);
    }
  }

  function addConnector(event: FormEvent) {
    event.preventDefault();
    if (!previewTools.length) { setFormError("Preview the connector before adding it."); return; }
    let hostname = "Connector";
    try { hostname = new URL(url).hostname; } catch { /* URL was validated during preview. */ }
    const connector: Connector = {
      id: `connector-${Date.now()}`,
      name: hostname.replace(/^www\./, ""),
      url,
      kind,
      enabled: false,
      risk,
      consent,
      authConfigured: authMethod !== "none" && Boolean(vaultReference.trim()),
      tools: previewTools,
      created_at: new Date().toISOString(),
    };
    setConnectors((current) => [connector, ...current]);
    setUrl(""); setVaultReference(""); setPreviewTools([]); setPreviewNotice(""); setFormError("");
    notify(`${connector.name} added to the local connector workspace. It is disabled until you enable it.`);
  }

  function updateConnector(id: string, changes: Partial<Connector>) {
    setConnectors((current) => current.map((connector) => connector.id === id ? { ...connector, ...changes } : connector));
  }

  function removeConnector(connector: Connector) {
    setConnectors((current) => current.filter((item) => item.id !== connector.id));
    notify(`${connector.name} removed from this browser workspace.`);
  }

  return <div className="page-stack">
    <div className="section-intro"><div><h2>Add a new capability</h2><p>Paste a specification or server URL, inspect its operations, then choose the consent policy.</p></div><Badge tone="purple"><Icon name="plug" size={13}/> {enabledCount} enabled</Badge></div>
    <div className="connector-layout">
      <Panel title="New connector" description="Authentication uses vault references, never inline secret values." className="connector-form-panel">
        <form onSubmit={preview} className="form-stack">
          <div className="field-row"><label className="field"><span>Connector type</span><select value={kind} onChange={(event) => { setKind(event.target.value as ConnectorKind); setPreviewTools([]); }}><option value="openapi">OpenAPI / Swagger</option><option value="mcp">MCP server</option></select></label><label className="field"><span>Risk level</span><select value={risk} onChange={(event) => { const value = event.target.value as RiskLevel; setRisk(value); setConsent(value === "LOW" ? "auto" : "confirm"); setPreviewTools((tools) => tools.map((tool) => ({ ...tool, risk: value, consent: value === "LOW" ? "auto" : "confirm" }))); }}><option value="LOW">LOW · automatic</option><option value="MEDIUM">MEDIUM · confirm</option><option value="HIGH">HIGH · confirm + proof</option></select></label></div>
          <label className="field"><span>{kind === "openapi" ? "OpenAPI / Swagger URL" : "MCP server URL"}</span><div className="input-with-icon"><Icon name="external" size={16}/><input type="url" required value={url} onChange={(event) => { setUrl(event.target.value); setPreviewTools([]); setPreviewNotice(""); }} placeholder={kind === "openapi" ? "https://api.example.com/openapi.json" : "https://mcp.example.com/tools"}/></div></label>
          <div className="field-row"><label className="field"><span>Authentication</span><select value={authMethod} onChange={(event) => setAuthMethod(event.target.value)}><option value="none">No authentication</option><option value="bearer">Bearer token</option><option value="api_key">API key</option><option value="oauth2">OAuth 2.0</option></select></label><label className="field"><span>Vault key / secret reference</span><input value={vaultReference} onChange={(event) => setVaultReference(event.target.value)} placeholder={authMethod === "none" ? "Not required" : "e.g. connectors.my_api.token"} disabled={authMethod === "none"} autoComplete="off"/></label></div>
          <div className="security-note"><Icon name="key" size={16}/><span>Store the actual credential in Jarvis’s encrypted vault. Only its reference belongs here; the dashboard will not save or display the secret.</span></div>
          <div className="form-actions"><Button type="submit" disabled={previewing}>{previewing ? <><span className="spinner"/> Previewing…</> : <><Icon name="search" size={16}/> Preview generated tools</>}</Button><Button type="button" variant="secondary" disabled={!previewTools.length} onClick={addConnector}><Icon name="plus" size={16}/> Add connector</Button></div>
          {formError && <div className="form-error" role="alert">{formError}</div>}
          {previewNotice && <div className="preview-notice"><Icon name="spark" size={15}/>{previewNotice}</div>}
        </form>
      </Panel>
      <Panel title="Generated tool preview" description={previewTools.length ? `${previewTools.length} operations found · review risk before enabling` : "Preview operations will appear here"} className="preview-panel">
        {previewTools.length ? <div className="tool-preview-list">{previewTools.map((tool) => <div className="tool-preview-row" key={`${tool.name}-${tool.path || ""}`}><div className="tool-method">{tool.method || "MCP"}</div><div className="tool-preview-main"><strong>{tool.name}</strong><span>{tool.path || tool.description}</span></div><Badge tone={riskTone(tool.risk)}>{tool.risk}</Badge><span className="consent-label">{tool.consent === "auto" ? "Auto" : "Confirm"}</span></div>)}</div> : <EmptyState icon="plug" title="No tools previewed yet"><p>Enter a URL above to inspect generated operations.</p></EmptyState>}
      </Panel>
    </div>

    <Panel title="Your connectors" description="Enable or disable workspace entries. Jarvis policy still governs execution." action={<Badge tone="neutral">BROWSER WORKSPACE</Badge>} className="connector-list-panel">
      {connectors.length ? <div className="connector-cards">{connectors.map((connector) => <article className={`connector-card ${connector.enabled ? "connector-enabled" : ""}`} key={connector.id}><div className="connector-card-top"><div className="connector-logo"><Icon name={connector.kind === "openapi" ? "external" : "plug"}/></div><div className="connector-identity"><div><h3>{connector.name}</h3><Badge tone={connector.enabled ? "success" : "neutral"}>{connector.enabled ? "Enabled" : "Disabled"}</Badge></div><a href={connector.url} target="_blank" rel="noreferrer">{connector.url}<Icon name="external" size={12}/></a><span>{titleCase(connector.kind)} · {connector.tools.length} tools · added {formatDate(connector.created_at)}</span></div><Toggle checked={connector.enabled} onChange={(enabled) => { updateConnector(connector.id, { enabled }); notify(`${connector.name} ${enabled ? "enabled" : "disabled"} in this workspace.`); }} label={`${connector.enabled ? "Disable" : "Enable"} ${connector.name}`}/></div><div className="connector-card-meta"><div><span>Risk level</span><select value={connector.risk} onChange={(event) => updateConnector(connector.id, { risk: event.target.value as RiskLevel, consent: event.target.value === "LOW" ? "auto" : "confirm" })}><option value="LOW">LOW</option><option value="MEDIUM">MEDIUM</option><option value="HIGH">HIGH</option></select></div><div><span>Consent</span><select value={connector.consent} onChange={(event) => updateConnector(connector.id, { consent: event.target.value as ConsentLevel })}><option value="auto">Automatic · LOW only</option><option value="confirm">Explicit confirmation</option></select></div><div><span>Authentication</span><Badge tone={connector.authConfigured ? "success" : "neutral"}>{connector.authConfigured ? "Vault configured" : "No auth configured"}</Badge></div><button className="icon-button danger-icon" onClick={() => removeConnector(connector)} aria-label={`Remove ${connector.name}`}><Icon name="trash" size={16}/></button></div><div className="connector-tools-mini">{connector.tools.slice(0, 4).map((tool) => <span key={tool.id}><i className={tool.risk.toLowerCase()}/>{tool.name}</span>)}{connector.tools.length > 4 && <span>+{connector.tools.length - 4} more</span>}</div></article>)}</div> : <EmptyState icon="plug" title="No connectors yet">Add your first OpenAPI or MCP connector above.</EmptyState>}
    </Panel>
    <div className="policy-callout"><Icon name="shield" size={19}/><div><strong>Enablement is not authorization.</strong><p>Connector preferences are stored only in this browser. Register approved servers in Jarvis’s operator-controlled MCP registry to make them available to the agent; execution still passes through the policy gate.</p></div></div>
  </div>;
}
