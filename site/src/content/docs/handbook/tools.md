---
title: Tools
description: All 13 gateway tools in detail.
sidebar:
  order: 2
---

Every handler here also returns a `trace_id` (8-char hex) in its success
and error envelopes. Use it in bug reports — the same id appears in the
gateway log lines for that request. See the
[Operations page](/tool-compass/handbook/operations/) for more.

## compass

Search for tools. Describe what you want to do and get back only the relevant tools. By default (`hybrid_search`) the semantic (HNSW) and lexical signals are fused with Reciprocal Rank Fusion, and an exact tool-name paste (`exact_name_boost`) ranks #1. Also searches for matching tool chains (workflows).

:::note
When Ollama is unreachable, `compass()` falls back to SQLite `LIKE`
lexical search over the same index. Results are marked `degraded: true`
and the response gains a `warnings[]` array telling you what to start.
See [Degraded modes](/tool-compass/handbook/operations/#degraded-modes).
:::

```python
compass(
    intent="I need to generate an AI image from a text description",
    top_k=3,
    category=None,
    server=None,
    min_confidence=0.3,
    include_chains=True
)
```

| Parameter | Required | Description |
|-----------|----------|-------------|
| `intent` | yes | Natural language description of your task |
| `top_k` | no | Maximum results to return (1-10, default 5) |
| `category` | no | Filter by category (`file`, `git`, `database`, `ai`, `search`, `analysis`, etc.) |
| `server` | no | Filter by server (`bridge`, `doc`, `comfy`, `video`, `chat`) |
| `min_confidence` | no | Minimum similarity score (0-1, default 0.3) |
| `include_chains` | no | Also search for matching workflows (default true) |
| `include_schemas` | no | Attach full `inputSchema` inline on matches for 2-hop `compass() -> execute()` calls (default false) |

Returns matched tools with confidence scores, a ranked `servers` rollup, token savings, hints, and any matching chains.

## compass_servers

Find or list MCP servers by natural-language intent, domain keyword, or category. Use this when dozens of servers are connected and you want to discover *which server* handles a capability before drilling into its tools.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `query` | no | Intent, domain keyword, or server name (omit to list all servers) |
| `category` | no | Optional category filter (`audio`, `creative`, `analysis`, `file`, `search`, etc.) |
| `include_sample_tools` | no | Include up to 5 representative/matching entry tools per server (default true) |

## describe

Get the full schema for one tool or a batch of tools before calling `execute()`.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `tool_name` | no | Single qualified tool name (e.g., `jam:play_song`) or comma-separated names |
| `tool_names` | no | Optional list of tool names for batch schema lookup in one round-trip |

Returns the tool's complete `inputSchema` — required fields, per-parameter descriptions, enums, and defaults — alongside the collapsed `parameters` view (or `{tools, count, not_found}` for batch lookups).

## execute

Run any indexed tool directly through the gateway. Validates arguments against the cached schema before connecting, enforces per-backend `allow_tools`/`deny_tools` and `tool_timeouts`, forwards `notifications/progress`, and forwards non-text MCP blocks (`ImageContent`, `AudioContent`, `EmbeddedResource`, `ResourceLink`) natively without base64 JSON duplication.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `tool_name` | yes | Tool to execute (e.g., `jam:view_piano_roll`) |
| `arguments` | no | Arguments to pass to the tool as a dictionary |
| `dry_run` | no | Validate arguments, policy, and resolved timeout without executing (default false) |

## compass_categories

List all tool categories and connected MCP servers. Use this to understand what kinds of tools are available before searching. Takes no arguments.

## compass_status

System health and configuration overview. Returns index stats, backend connection status, hot cache status, sync status, chain info, and the analytics degraded flag.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `active` | no | When `true`, runs a live per-backend liveness probe (catches hung-but-connected backends). Default `false` (passive counters only). |

## compass_analytics

Usage statistics, accuracy metrics, and performance data.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `timeframe` | no | Time window (`1h`, `24h`, `7d`, `30d`, default `24h`) |
| `include_failures` | no | Include details about failed tool calls (default true) |

Returns search stats, top tools, success rates, failure details, chain stats, and hot cache info.

## compass_chains

Discover and manage common multi-tool workflows. Chains are auto-detected from usage patterns or manually defined.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `action` | no | `list` (default), `create`, or `detect` |
| `chain_name` | for create | Name for the new chain |
| `tools` | for create | Ordered list of tool names |
| `description` | no | Description for the new chain |

## compass_sync

Rebuild the HNSW search index from connected backends. Normally sync happens automatically on startup.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `force` | no | Force full rebuild even if no changes detected (default false) |

## compass_resources, compass_prompts & read_resource

Passthrough tools for MCP resources and prompt templates across connected backends (`server:uri` and `server:prompt` qualification) without loading every backend directly into the host client.

## compass_audit

Comprehensive system diagnostic covering index integrity, backend health, hot cache, chains, analytics, and configuration.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `include_tools` | no | Include full list of all indexed tools (default false) |
| `timeframe` | no | Timeframe for analytics (`1h`, `24h`, `7d`, `30d`, default `24h`) |
