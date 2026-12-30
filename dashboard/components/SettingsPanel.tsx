"use client";

import { FormEvent, useEffect, useState, type Dispatch, type SetStateAction } from "react";
import { apiFetch } from "@/lib/client";
import type { DashboardData, DataSource } from "@/lib/useDashboardData";
import type { RouterSettings } from "@/lib/types";
import { Badge, Button, Icon, Panel, Toggle } from "./ui";

const STORAGE_KEY = "jarvis.dashboard.router.v1";

export default function SettingsPanel({ data, setData, source, refresh, notify }: { data: DashboardData; setData: Dispatch<SetStateAction<DashboardData>>; source: DataSource; refresh: () => Promise<void>; notify: (message: string, tone?: "success" | "error") => void }) {
  const [form, setForm] = useState<RouterSettings>(data.router);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => { setForm(data.router); }, [data.router]);
  useEffect(() => {
    if (source !== "demo") return;
    try {
      const saved = window.localStorage.getItem(STORAGE_KEY);
      if (saved) setForm((current) => ({ ...current, ...JSON.parse(saved) as Partial<RouterSettings> }));
    } catch { /* Ignore malformed local preferences. */ }
  }, [source]);

  function update<K extends keyof RouterSettings>(key: K, value: RouterSettings[K]) {
    setForm((current) => ({ ...current, [key]: value }));
    setError("");
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    setError("");
    if (form.cloud_enabled && !form.privacy_mode && (!form.cloud_provider.trim() || !form.cloud_model.trim())) {
      setError("Cloud routing needs a provider and model, or enable privacy mode/keep cloud routing disabled.");
      return;
    }
    setSaving(true);
    try {
      if (source === "demo") {
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(form));
        setData((current) => ({ ...current, router: form }));
        notify("Demo routing preferences saved in this browser. No live Jarvis settings were changed.");
      } else {
        const updated = await apiFetch<RouterSettings>("v1/settings/model-router", { method: "POST", body: JSON.stringify({ cloud_enabled: form.cloud_enabled, privacy_mode: form.privacy_mode, fast_model: form.fast_model, reasoning_model: form.reasoning_model, cloud_model: form.cloud_model, cloud_provider: form.cloud_provider }) });
        setData((current) => ({ ...current, router: updated }));
        await refresh();
        notify("Model-router settings updated through Jarvis.");
      }
    } catch (caught) { setError(caught instanceof Error ? caught.message : "Could not save settings."); }
    finally { setSaving(false); }
  }

  function resetDemo() {
    const defaults: RouterSettings = { cloud_enabled: false, privacy_mode: true, fast_model: "gemma3:4b", reasoning_model: "qwen2.5:7b", cloud_model: "", cloud_provider: "", cloud_consent_required: true, cloud_api_key_configured: false };
    setForm(defaults);
    if (source === "demo") { window.localStorage.setItem(STORAGE_KEY, JSON.stringify(defaults)); setData((current) => ({ ...current, router: defaults })); notify("Demo routing preferences reset."); }
  }

  return <div className="page-stack settings-page">
    <div className="settings-hero"><div className="settings-hero-icon"><Icon name="settings" size={25}/></div><div><h2>Routing & privacy</h2><p>Simple requests stay on a fast local model. Complex work uses cloud only with explicit consent.</p></div><Badge tone={form.privacy_mode ? "purple" : form.cloud_enabled ? "warning" : "success"}>{form.privacy_mode ? "PRIVACY MODE" : form.cloud_enabled ? "CLOUD ALLOWED" : "LOCAL ONLY"}</Badge></div>
    <div className="routing-diagram"><div className="route-node route-local"><div className="route-node-icon"><Icon name="memory" size={21}/></div><div><strong>Local Ollama</strong><span>Default · private by design</span></div><Badge tone="success">FAST</Badge></div><div className="route-connector"><span/><Icon name="arrow" size={16}/><span/></div><div className="route-node route-cloud"><div className="route-node-icon"><Icon name="spark" size={21}/></div><div><strong>Cloud planner</strong><span>Complex reasoning · consent required</span></div><Badge tone={form.cloud_enabled && !form.privacy_mode ? "warning" : "neutral"}>{form.cloud_enabled && !form.privacy_mode ? "OPTIONAL" : "OFF"}</Badge></div></div>
    <form onSubmit={save} className="settings-form">
      <Panel title="Routing rules" description="Changes apply to the model router, not to individual tool permissions.">
        <div className="setting-row"><div><strong>Cloud routing</strong><p>Allow complex requests to use a configured cloud planner when the caller explicitly consents.</p></div><Toggle checked={form.cloud_enabled} onChange={(value) => update("cloud_enabled", value)} label="Enable cloud routing"/></div>
        <div className="setting-row privacy-row"><div><strong>Privacy mode</strong><p>Force every request to the local models, even when cloud routing is enabled. Private data always stays local.</p></div><Toggle checked={form.privacy_mode} onChange={(value) => update("privacy_mode", value)} label="Enable privacy mode"/></div>
        <div className="settings-divider"/>
        <div className="field-row"><label className="field"><span>Fast local model</span><input value={form.fast_model} onChange={(event) => update("fast_model", event.target.value)} placeholder="gemma3:4b" required/></label><label className="field"><span>Reasoning local model</span><input value={form.reasoning_model} onChange={(event) => update("reasoning_model", event.target.value)} placeholder="qwen2.5:7b" required/></label></div>
        <div className="settings-divider"/>
        <div className="field-row"><label className="field"><span>Cloud provider</span><input value={form.cloud_provider} onChange={(event) => update("cloud_provider", event.target.value)} placeholder="e.g. openai" disabled={!form.cloud_enabled || form.privacy_mode}/></label><label className="field"><span>Cloud model</span><input value={form.cloud_model} onChange={(event) => update("cloud_model", event.target.value)} placeholder="e.g. gpt-4o-mini" disabled={!form.cloud_enabled || form.privacy_mode}/></label></div>
        <div className="security-note"><Icon name="key" size={16}/><span>Cloud API key status: <strong>{form.cloud_api_key_configured ? "configured (masked)" : "not configured"}</strong>. Add credentials through Jarvis’s environment or encrypted vault, never this form.</span></div>
        {error && <div className="form-error" role="alert">{error}</div>}
        <div className="form-actions settings-actions"><Button type="submit" disabled={saving}>{saving ? <><span className="spinner"/> Saving…</> : <><Icon name="check" size={16}/> Save routing settings</>}</Button>{source === "demo" && <Button type="button" variant="ghost" onClick={resetDemo}>Reset demo defaults</Button>}<span className="save-mode">{source === "demo" ? "Saved locally for demo" : "Saved to Jarvis runtime · use JARVIS_* env for restart persistence"}</span></div>
      </Panel>
      <div className="settings-side"><Panel title="Local vs. cloud" description="A deterministic policy, not a model suggestion"><div className="routing-explainer"><div><span className="route-number">01</span><div><strong>Simple commands</strong><p>Use the fast local model, even when cloud is available.</p></div></div><div><span className="route-number">02</span><div><strong>Complex reasoning</strong><p>Use cloud only when configured, online, and explicitly consented.</p></div></div><div><span className="route-number">03</span><div><strong>Private observations</strong><p>Private data and privacy mode always select local routing.</p></div></div></div></Panel><Panel title="Current policy" description="Always enforced by Jarvis"><div className="current-policy-list"><div><Icon name="shield" size={16}/><span>Cloud consent required</span><Badge tone="success">ON</Badge></div><div><Icon name="memory" size={16}/><span>Private data stays local</span><Badge tone="success">ON</Badge></div><div><Icon name="key" size={16}/><span>Secrets stay out of the UI</span><Badge tone="success">ON</Badge></div></div></Panel></div>
    </form>
  </div>;
}
