import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { INSTRUCTIONS, PAID_ROUTES_PAUSED, PAUSED_PRICING } from "./remote.js";
import { ApiError, buildPricing, makeClient, type Client, type FetchLike, DEFAULT_BASE_URL } from "./api.js";

export const SERVER_NAME = "receipts-index";
export const SERVER_VERSION = "0.1.6";

type ToolResult = { content: { type: "text"; text: string }[]; isError?: boolean };

function ok(data: unknown): ToolResult {
  return { content: [{ type: "text", text: JSON.stringify(data, null, 2) }] };
}

function fail(e: unknown): ToolResult {
  if (e instanceof ApiError) {
    return { isError: true, content: [{ type: "text", text: "Request failed: HTTP " + e.status + " from " + e.url + ". " + e.body }] };
  }
  const msg = e instanceof Error ? e.message : String(e);
  return { isError: true, content: [{ type: "text", text: "Request failed: " + msg }] };
}

export interface ServerOptions {
  baseUrl?: string;
  fetchImpl?: FetchLike;
  client?: Client;
}

export function createServer(opts: ServerOptions = {}): McpServer {
  const client = opts.client ?? makeClient(opts.baseUrl ?? DEFAULT_BASE_URL, opts.fetchImpl);
  const server = new McpServer({ name: SERVER_NAME, version: SERVER_VERSION }, { instructions: INSTRUCTIONS });

  server.registerTool(
    "receipts_index",
    {
      title: "Receipts Index: free row index",
      description:
        "Use when the user asks how many rows the record holds, which UTC dates it lists or how many rows are listed for a date. Returns row_count, days with date_utc and rows for each listed date, first_date_utc and last_date_utc for that list, and rows_outside_days for rows excluded from that list. Each page entry has row_id and date_utc. Row ids are 1-based and follow record order. Use page.next_start while another page is available. The full days list accompanies each successful page, so use limit 1 for coverage. This tool provides no business names, engines, prompts or answers. It offers no search or date filter. It is free to call. Example: receipts_index with limit 1.",
      inputSchema: {
        start: z.number().int().min(1).optional().describe("First row ID to request. Default 1. Use page.next_start from the previous result when another page is available."),
        limit: z.number().int().min(1).max(500).optional().describe("Rows per page, 1 to 500. Default 100. Use 1 when only the coverage summary and the days list are needed.")
      },
      annotations: { title: "Receipts Index: free row index", readOnlyHint: true, openWorldHint: true }
    },
    async ({ start, limit }) => {
      try {
        const q = new URLSearchParams();
        if (start !== undefined) q.set("start", String(start));
        if (limit !== undefined) q.set("limit", String(limit));
        const qs = q.toString();
        return ok(await client.getJson("/v1/index" + (qs ? "?" + qs : "")));
      } catch (e) {
        return fail(e);
      }
    }
  );

  server.registerTool(
    "receipts_sample",
    {
      title: "Receipts Index: free sample row",
      description:
        "Use when the user wants to see what a Receipts Index row looks like. Takes no parameters. Returns a sample marker, a label, row_id 602 and a row dated 2026-09-01 in the live response read on 2026-12-11. The row contains date_utc, check_id, business, niche, market, engine, prompt_variant, run, business_mentioned, competitors_named, sources_cited, run_channel and flags. The csv field contains a header line and one data line. The tool uses a fixed row ID and accepts no business lookup. It is free to call. Example: receipts_sample with no arguments.",
      inputSchema: {},
      annotations: { title: "Receipts Index: free sample row", readOnlyHint: true, openWorldHint: true }
    },
    async () => {
      try {
        return ok(await client.getJson("/v1/sample"));
      } catch (e) {
        return fail(e);
      }
    }
  );

  server.registerTool(
    "receipts_pricing",
    {
      title: "Receipts Index: paid routes status",
      description:
        "Use when the user asks about pricing or whether paid access is available. Takes no parameters. Returns status, message and charged. The status is paid routes paused, no price is on offer and charged is false. This tool is free to call, never pays and never signs anything. Call receipts_index and receipts_sample directly for free access. Example: receipts_pricing with no arguments.",
      inputSchema: {},
      annotations: { title: "Receipts Index: paid routes status", readOnlyHint: true, openWorldHint: true }
    },
    async () => {
      if (PAID_ROUTES_PAUSED) return ok(PAUSED_PRICING);
      try {
        const wellKnown = await client.getJson("/.well-known/x402");
        let manifest: unknown = {};
        try {
          manifest = await client.getJson("/v1/manifest");
        } catch {
          // prices may already be inside the discovery file
        }
        return ok(buildPricing(wellKnown, manifest));
      } catch (e) {
        return fail(e);
      }
    }
  );

  return server;
}
