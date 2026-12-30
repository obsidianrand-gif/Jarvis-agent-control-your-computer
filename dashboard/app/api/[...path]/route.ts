import { NextRequest, NextResponse } from "next/server";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ path: string[] }> };

function backendUrl(path: string[], request: NextRequest): string | null {
  const root = process.env.JARVIS_API_URL?.trim().replace(/\/+$/, "");
  if (!root) return null;
  let parsed: URL;
  try { parsed = new URL(root); } catch { return null; }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  const suffix = path.map((part) => encodeURIComponent(part)).join("/");
  return `${root}/${suffix}${request.nextUrl.search}`;
}

async function proxy(request: NextRequest, context: Context) {
  const { path } = await context.params;
  const target = backendUrl(path, request);
  if (!target) {
    return NextResponse.json(
      { error: "FastAPI proxy is not configured", source: "demo", hint: "Set JARVIS_API_URL to the running FastAPI origin." },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
  const method = request.method;
  const body = method === "GET" || method === "HEAD" ? undefined : await request.text();
  try {
    const response = await fetch(target, {
      method,
      body,
      cache: "no-store",
      headers: {
        accept: "application/json",
        ...(body ? { "content-type": request.headers.get("content-type") || "application/json" } : {}),
      },
      signal: AbortSignal.timeout(30_000),
    });
    const text = await response.text();
    return new NextResponse(text, {
      status: response.status,
      headers: {
        "content-type": response.headers.get("content-type") || "application/json",
        "cache-control": "no-store",
        "x-jarvis-proxy": "fastapi",
      },
    });
  } catch (error) {
    const message = error instanceof Error && error.name === "TimeoutError" ? "FastAPI request timed out" : "FastAPI is unreachable";
    return NextResponse.json({ error: message, source: "demo", hint: "Check JARVIS_API_URL and the FastAPI process." }, { status: 503, headers: { "Cache-Control": "no-store" } });
  }
}

export { proxy as GET, proxy as POST, proxy as PUT, proxy as PATCH, proxy as DELETE };
