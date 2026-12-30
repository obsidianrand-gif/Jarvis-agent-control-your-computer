import { NextRequest, NextResponse } from "next/server";
import { parse as parseYaml } from "yaml";

export const dynamic = "force-dynamic";

type PreviewTool = {
  id: string;
  name: string;
  method?: string;
  path?: string;
  description: string;
  risk: "LOW" | "MEDIUM" | "HIGH";
  consent: "auto" | "confirm";
  enabled: boolean;
};

function safeUrl(value: string): URL {
  let url: URL;
  try { url = new URL(value); } catch { throw new Error("Enter a valid absolute URL."); }
  if (url.protocol !== "https:" && url.protocol !== "http:") throw new Error("Only HTTP and HTTPS URLs are supported.");
  if (url.username || url.password) throw new Error("Do not put credentials in the URL; use a vault reference.");
  const hostname = url.hostname.toLowerCase();
  const privateHost = hostname === "localhost" || hostname === "127.0.0.1" || hostname === "::1" || hostname.startsWith("10.") || hostname.startsWith("192.168.") || /^172\.(1[6-9]|2\d|3[01])\./.test(hostname);
  if (privateHost && process.env.JARVIS_ALLOW_PRIVATE_CONNECTORS !== "true") {
    throw new Error("Private connector URLs are disabled. Set JARVIS_ALLOW_PRIVATE_CONNECTORS=true for a local development proxy.");
  }
  return url;
}

function toolRisk(method: string): PreviewTool["risk"] {
  if (method === "GET" || method === "HEAD" || method === "OPTIONS") return "LOW";
  if (method === "POST") return "MEDIUM";
  return "HIGH";
}

function makeTool(name: string, description: string, risk: PreviewTool["risk"], method?: string, path?: string): PreviewTool {
  return { id: name, name, description, risk, consent: risk === "LOW" ? "auto" : "confirm", enabled: true, ...(method ? { method, path } : {}) };
}

function openApiTools(document: unknown): PreviewTool[] {
  if (!document || typeof document !== "object") throw new Error("The OpenAPI document is not an object.");
  const spec = document as Record<string, unknown>;
  if (!spec.openapi && !spec.swagger) throw new Error("The response is not an OpenAPI/Swagger document.");
  const paths = spec.paths && typeof spec.paths === "object" ? spec.paths as Record<string, Record<string, unknown>> : {};
  const tools: PreviewTool[] = [];
  for (const [path, operations] of Object.entries(paths)) {
    for (const [rawMethod, operation] of Object.entries(operations || {})) {
      const method = rawMethod.toUpperCase();
      if (!["GET", "POST", "PUT", "PATCH", "DELETE"].includes(method) || !operation || typeof operation !== "object") continue;
      const item = operation as Record<string, unknown>;
      const name = typeof item.operationId === "string" && item.operationId ? item.operationId : `${method.toLowerCase()}_${path.replace(/[^a-zA-Z0-9]/g, "_")}`;
      const description = typeof item.summary === "string" ? item.summary : typeof item.description === "string" ? item.description : `${method} ${path}`;
      tools.push(makeTool(name, description, toolRisk(method), method, path));
    }
  }
  if (!tools.length) throw new Error("No operations were found in this OpenAPI document.");
  return tools.slice(0, 100);
}

async function readResponse(response: Response): Promise<unknown> {
  const text = await response.text();
  if (text.length > 2_000_000) throw new Error("The connector response is too large to preview.");
  try { return JSON.parse(text); } catch { return parseYaml(text); }
}

async function previewOpenApi(url: URL): Promise<PreviewTool[]> {
  const response = await fetch(url, { headers: { accept: "application/json, application/yaml, text/yaml, */*" }, redirect: "error", cache: "no-store", signal: AbortSignal.timeout(12_000) });
  if (!response.ok) throw new Error(`OpenAPI preview returned ${response.status}.`);
  return openApiTools(await readResponse(response));
}

async function previewMcp(url: URL): Promise<PreviewTool[]> {
  const response = await fetch(url, {
    method: "POST",
    headers: { accept: "application/json, text/event-stream", "content-type": "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list", params: {} }),
    redirect: "error",
    cache: "no-store",
    signal: AbortSignal.timeout(12_000),
  });
  if (!response.ok) throw new Error(`MCP preview returned ${response.status}.`);
  const raw = await response.text();
  let document: unknown;
  try { document = JSON.parse(raw); } catch {
    const dataLine = raw.split("\n").find((line) => line.startsWith("data:"));
    if (!dataLine) throw new Error("The MCP server did not return a JSON-RPC response.");
    document = JSON.parse(dataLine.slice(5).trim());
  }
  const result = (document as { result?: { tools?: unknown } }).result;
  if (!result || !Array.isArray(result.tools)) throw new Error("The MCP response did not contain a tools list.");
  return result.tools.slice(0, 100).map((item, index) => {
    const tool = item as Record<string, unknown>;
    const name = typeof tool.name === "string" ? tool.name : `tool_${index + 1}`;
    const description = typeof tool.description === "string" ? tool.description : `MCP tool ${name}`;
    const annotations = tool.annotations as Record<string, unknown> | undefined;
    const risk = annotations?.destructiveHint === true || annotations?.idempotentHint === false ? "HIGH" : "MEDIUM";
    return makeTool(name, description, risk);
  });
}

export async function POST(request: NextRequest) {
  try {
    const body = await request.json() as { url?: string; kind?: string };
    if (!body.url || !body.kind || !["openapi", "mcp"].includes(body.kind)) return NextResponse.json({ error: "A URL and connector kind are required." }, { status: 422 });
    const url = safeUrl(body.url);
    const tools = body.kind === "openapi" ? await previewOpenApi(url) : await previewMcp(url);
    return NextResponse.json({ tools, source: "live", preview: true }, { headers: { "cache-control": "no-store" } });
  } catch (error) {
    const message = error instanceof Error ? error.message : "Connector preview failed.";
    return NextResponse.json({ error: message, source: "demo" }, { status: 502 });
  }
}
