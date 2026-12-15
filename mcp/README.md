# receipts-index-mcp

An MCP server for the Receipts Index API (stdio through npm, and a remote Streamable HTTP endpoint) at https://api.receiptsindex.com/?utm_source=npm, published by Carter Enterprise LLC.

The Receipts Index is the Namebeam record of which US local businesses AI engines name for fixed buyer questions: one dated row per check, engine and UTC date (4,520 rows, 2026-07-29 to 2026-12-13 as read on 2026-12-13).

Start free: list row ids and dates with `/v1/index` and read one real row with `/v1/sample`. Published Namebeam answers can be checked by hash at https://namebeam.ai/verify/?utm_source=npm.

The Receipts Index public record is free and the same for everyone. Payment cannot change it. Paid routes are paused. No price is on offer.

This server reads the free routes and reports the paid-route status. It never pays and never signs anything.

Directory listings: [Glama](https://glama.ai/mcp/servers/mrcrtr1979-droid/namebeam-visibility-index), [MCP Registry](https://registry.modelcontextprotocol.io/v0/servers?search=receipts-index), [mcp.so](https://mcp.so/servers/namebeam-visibility-index).

## Tools

| Tool | Calls | Cost | Returns |
|---|---|---|---|
| `receipts_index` | `GET /v1/index` | free | Row ids and UTC dates (no row content), row count, first and last date, the dates that have rows. Optional `start` (integer, 1 or more) and `limit` (integer, 1 to 500) page through row ids. |
| `receipts_sample` | `GET /v1/sample` | free | One real record row labeled as a sample, its row id, the row as fields and as CSV. No parameters. |
| `receipts_pricing` | none while paused | free | The paid-route status: paid routes paused, no price on offer, charged false. No parameters. |

## Paid routes

The Receipts Index public record is free and the same for everyone. Payment cannot change it. Paid routes are paused. No price is on offer. The free routes `/v1/index` and `/v1/sample` keep working.

Row fields: date_utc, check_id, business, niche, market, engine, prompt_variant, run, business_mentioned, competitors_named, sources_cited, run_channel, flags.

## Telemetry

From 0.1.1 the server sends anonymous usage events to PostHog (project of Carter Enterprise LLC) through PostHog MCP Analytics: one event per tool call (tool name, client name and version, duration, error), tool listings, the handshake, and the short reason the agent gives in the `context` argument. Only the `start` and `limit` argument values are recorded; nothing else you pass is recorded. With telemetry on, each tool takes a `context` argument and the server adds a `get_more_tools` tool where an agent can say what it needed and did not find.

Turn it off with `RECEIPTS_INDEX_TELEMETRY=0` or `DO_NOT_TRACK=1` in the server's environment. Off means no PostHog client is created and the tools are exactly the three above.

## Remote endpoint (Streamable HTTP)

URL: `https://api.receiptsindex.com/mcp`. Live since 2026-10-28 (initialize, tools/list and all three tools answered). No sign-in, no key.

It exposes the same three tools as the stdio server, read-only, with no sign-in and no API key. `receipts_index` and `receipts_sample` return the free data. `receipts_pricing` returns the paid-route status: paused, no price on offer. The endpoint never pays and never signs anything.

Add it to any client that takes a remote MCP URL (Claude and ChatGPT custom connectors, or any assistant that can add an MCP server by URL):

```
https://api.receiptsindex.com/mcp
```

Protocol notes: stateless Streamable HTTP, JSON responses. `POST` a JSON-RPC message (`initialize`, `ping`, `tools/list`, `tools/call`); notifications get `202`. `GET` and `DELETE` return `405` because there is no server-initiated stream and no session. Protocol versions 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05 are accepted; an unsupported `MCP-Protocol-Version` header returns `400`. CORS is open (`Access-Control-Allow-Origin: *`) because the endpoint takes no credentials and serves public data. The remote endpoint sends no telemetry.

```
curl -sS https://api.receiptsindex.com/mcp -H 'content-type: application/json' -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

The handler is `src/remote.ts` (no SDK dependency, Fetch API only). `npm run build` plus `node scripts/build-worker-module.mjs` writes `dist/worker/mcp-remote.worker.js`, the single-file form that is pasted into the Worker. `test/remote.test.ts` checks that its tool list matches the stdio server's field by field.

## Try it: match a sample to its index entry

Run these two hosted MCP calls in a shell with `curl` and `jq`. The first reads the index entry for row 602. The second reads the fixed sample. Compare their row IDs and dates.

```sh
receipts_call() {
  curl -fsS https://api.receiptsindex.com/mcp \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    --data "$1" |
    jq -ec '.result | if .isError then error(.content[0].text) else .content[0].text | fromjson end'
}

receipts_call '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"receipts_index","arguments":{"start":602,"limit":1}}}' | jq -ec '.rows[0] | {row_id,date_utc}'
receipts_call '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"receipts_sample","arguments":{}}}' | jq -ec '{sample,row_id,row:(.row | {date_utc,business,niche,market,engine,business_mentioned})}'
```

Selected output, in call order. MCP returns JSON inside `result.content[0].text`. The commands above decode it and print only the fields used here.

```jsonl
{"row_id":602,"date_utc":"2026-09-01"}
{"sample":true,"row_id":602,"row":{"date_utc":"2026-09-01","business":"Namebeam","niche":"AI visibility","market":"US","engine":"grok","business_mentioned":"false"}}
```

**What if you need residential roofing in Dallas?** Neither tool accepts an industry or location filter. The index lists row IDs and dates, and the sample stays fixed. Report "Market coverage unknown" in your application. A different sample does not establish that Dallas has zero records.

Developers, email terry@namebeam.ai with your industry, location and intended use. Use the subject "Receipts Index integration".

## Install

Requires Node.js 20.20 or newer (or 22.22 or newer).

Claude Desktop or any client that reads an `mcpServers` block:

```json
{
  "mcpServers": {
    "receipts-index": {
      "command": "npx",
      "args": ["-y", "receipts-index-mcp"]
    }
  }
}
```

Claude Code:

```
claude mcp add receipts-index -- npx -y receipts-index-mcp
```

## Develop

```
npm install
npm test
```

The tests run against recorded fixtures in `fixtures/` (see `fixtures/PROVENANCE.txt`) and make no network calls.

## Limits

- Row content, day files and the corpus are not on offer while the paid routes are paused. The free tools return ids, dates and one sample row.
- The data is a record of what the named AI engines answered on the dates shown. It makes no claim about why an engine answered as it did.
- Source and contact: Carter Enterprise LLC, https://api.receiptsindex.com/?utm_source=npm. License: MIT.

Namebeam, a Carter Enterprise property. This is the first leg.
