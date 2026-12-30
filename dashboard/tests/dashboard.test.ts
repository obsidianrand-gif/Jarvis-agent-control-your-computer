import assert from "node:assert/strict";
import test from "node:test";
import { formatDate, titleCase } from "../lib/client";
import { DEMO_MESSAGES, DEMO_TOOLS, demoPreview } from "../lib/demo";

test("demo inbox covers every requested channel without pretending to be live", () => {
  assert.deepEqual(new Set(DEMO_MESSAGES.map((message) => message.channel)), new Set(["whatsapp", "telegram", "sms", "email", "jarvis"]));
  assert.ok(DEMO_MESSAGES.every((message) => message.status && message.created_at));
});

test("demo tool declarations retain their policy risk", () => {
  assert.ok(DEMO_TOOLS.some((tool) => tool.risk === "LOW"));
  assert.ok(DEMO_TOOLS.some((tool) => tool.risk === "MEDIUM"));
  assert.ok(DEMO_TOOLS.some((tool) => tool.risk === "HIGH"));
});

test("OpenAPI preview generates bounded, policy-labelled operations", () => {
  const tools = demoPreview("https://api.example.com/openapi.json", "openapi");
  assert.ok(tools.length >= 3);
  assert.ok(tools.some((tool) => tool.method === "GET" && tool.risk === "LOW"));
  assert.ok(tools.some((tool) => tool.method === "DELETE" && tool.risk === "HIGH"));
  assert.ok(tools.every((tool) => tool.consent === (tool.risk === "LOW" ? "auto" : "confirm")));
});

test("MCP preview includes generated tools and does not require credentials", () => {
  const tools = demoPreview("https://mcp.example.com/tools", "mcp");
  assert.ok(tools.length >= 2);
  assert.ok(tools.every((tool) => tool.name && tool.description));
});

test("display helpers handle backend timestamps and labels", () => {
  assert.equal(titleCase("battery_low"), "Battery Low");
  assert.equal(formatDate("not-a-date"), "not-a-date");
  assert.equal(formatDate(null), "—");
  assert.ok(formatDate(1_767_014_400).length > 0);
});
