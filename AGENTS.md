# AGENTS.md — Guide for AI Agents Working in Kiro Gateway

This document orients AI agents (Claude, GPT, etc.) contributing to the Kiro
Gateway codebase. A shorter quick-start lives in [`CLAUDE.md`](CLAUDE.md);
user-facing docs live in [`README.md`](README.md) and [`docs/`](docs/).

> If anything here disagrees with the code, the code wins. Read the source and
> update this file.

## Project Philosophy

**Kiro Gateway is a compliance-first bridge to the official `kiro-cli` binary.**

Every completion is fulfilled by talking to `kiro-cli acp` over the Agent
Client Protocol (ACP, JSON-RPC 2.0 on stdio). The gateway **never** calls
private Kiro HTTP endpoints, **never** pools accounts, and **never** touches
credentials — all authentication lives inside `kiro-cli` (`kiro-cli login`).
See [`COMPLIANCE.md`](COMPLIANCE.md).

The gateway's value is **protocol translation**: it lets tools that only speak
the OpenAI or Anthropic API (or native ACP) drive a single Kiro subscription.

### Core Principles

1. **Compliance first.** Only the official binary is invoked. No reverse-
   engineered APIs, no credential handling, no account pooling. A startup guard
   (`kiro.compliance.validate_single_account_compliance`) enforces a single
   active session.
2. **Faithful translation.** Preserve the caller's intent. Translate request
   and response shapes between OpenAI/Anthropic/ACP without silently dropping
   or rewriting user content.
3. **Stateless per request.** Each HTTP request opens a fresh ACP session
   (`session/new`) so concurrent requests stay isolated.
4. **Systems over patches.** Build abstractions that handle a whole class of
   cases rather than one-off hacks.
5. **Paranoid testing.** Every change ships with tests that try to break the
   code — edge cases, error paths, malformed input — not just the happy path.
   The full suite is network-isolated and never spawns the real binary.
6. **Code quality.** English-only identifiers/comments/docstrings; mandatory
   type hints; Google-style docstrings (Args/Returns/Raises); loguru logging at
   decision points; no bare `except:` — catch specific exceptions with context;
   no placeholders — every function is production-ready when committed.
7. **Complete feature consistency.** New behaviour must land in **both** the
   OpenAI and Anthropic shims and in **both** streaming and non-streaming paths,
   with ACP-route coverage where relevant.

### Code Review Reality Check

We can tell low-effort work: missing tests, non-English identifiers, changes to
only one API or one mode, or code that ignores existing patterns. Such PRs face
heavy scrutiny. What gets merged: comprehensive tests, consistency across both
APIs and both modes, and evidence you read the surrounding code.

## Project Overview

- **Language**: Python 3.14+
- **Framework**: FastAPI + uvicorn
- **License**: AGPL-3.0
- **Entry point**: `main.py`
- **Package**: `kiro/`

### Request path

```
OpenAI / Anthropic / native-ACP client
        │  HTTP
        ▼
routes_openai_shim.py / routes_anthropic_shim.py / routes_acp.py
        ▼
shim_service.py        # session lifecycle + event passthrough / aggregation
        ▼
acp_client.py          # one kiro-cli subprocess, JSON-RPC 2.0 over stdio
        ▼
kiro-cli acp           # official, authenticated binary
        ▼
Kiro Backend
```

## Essential Commands

```bash
# Run (bare metal) — needs uv: https://docs.astral.sh/uv/
uv sync                       # creates .venv and installs deps
cp .env.example .env          # set KIRO_GATEWAY_API_KEY
kiro-cli login                # once
uv run main.py                # http://localhost:8000  (--host / --port to override)

# Tests
uv run pytest -q              # full suite (network-isolated, fast)
uv run pytest tests/unit/ -v
uv run pytest tests/integration/ -v
uv run pytest tests/unit/test_acp_compliance.py tests/unit/test_compliance.py -v
uv run pytest --cov=kiro --cov-report=term-missing

```

## Project Structure

```
kiro-gateway/
├── main.py                     # App + lifespan: load .env, start ACPClient, initialize once
├── kiro/
│   ├── acp_client.py           # kiro-cli subprocess + JSON-RPC bridge + protocol translation
│   ├── acp_models.py           # Pydantic models (JSON-RPC envelopes, prompt params, content blocks)
│   ├── shim_service.py         # Per-request session/new, streaming passthrough, aggregation
│   ├── routes_openai_shim.py   # /v1/chat/completions, /v1/models
│   ├── routes_anthropic_shim.py# /v1/messages, /v1/models
│   ├── routes_acp.py           # /acp/chat, /acp/chat/stream
│   ├── harness_mcp.py          # Discover the harness's own MCP servers (issue #75)
│   ├── system_prompt_agent.py  # Leading system prompt → ephemeral kiro-cli agent prompt
│   ├── config.py               # Env-driven settings (settings object + module constants)
│   ├── compliance.py           # Single-account enforcement at startup
│   └── capability_executor.py  # Stub capability dispatch (retained; not in the live path)
├── tests/                      # conftest.py + unit/ + integration/
├── docs/                       # Translated user docs (en, es, pt, id, zh, ja, ko, ru)
├── .env.example                # Configuration template
├── pyproject.toml              # Project metadata, deps, tool config (uv-managed)
└── uv.lock                     # Pinned dependency lockfile
```

> Some legacy modules from an earlier design may still exist in `kiro/`. The
> live ACP path is the set of files listed above — prefer them when adding
> features, and do not wire new behaviour through unused legacy modules.

## The ACP Wire Protocol

`kiro-cli acp` implements the real Zed Agent Client Protocol. The exact shapes
matter — a malformed `initialize` makes the agent exit immediately.

1. **`initialize`** — once per process.
   `{"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": false, "writeTextFile": false}, "terminal": false}}`
   → `{protocolVersion, agentCapabilities, authMethods, agentInfo}`. **No session id.**
2. **`session/new`** — once per gateway request.
   `{"cwd": "<abs path>", "mcpServers": [...]}` →
   `{sessionId, modes, models: {currentModelId, availableModels}}`. The
   `models` block is cached so `GET /v1/models` can advertise the live
   catalogue; model ids are dotted (e.g. `claude-sonnet-4.6`). `mcpServers` is
   the operator-configured MCP server list (`settings.MCP_SERVERS`, default
   `[]`) forwarded verbatim — see the MCP section below. Verified against a live
   kiro-cli 2.12.1 probe: a non-empty list is **processed** (drives MCP setup)
   vs an instant return with `[]`, so the field is honored.
3. **`session/set_model`** — optional, right after `session/new`, only when the
   request's model differs from `currentModelId`.
   `{"sessionId", "modelId": "<id>"}` → `{}`. kiro-cli does not validate the id
   (an unknown model silently keeps the default), so failures are logged and
   swallowed rather than failing the turn.
4. **`session/prompt`** — per turn.
   `{"sessionId", "prompt": [{"type": "text", "text": "..."}]}` → `{stopReason}`.
5. **`session/update`** — notifications streamed during a prompt, discriminated by
   `update.sessionUpdate`: `agent_message_chunk`, `agent_thought_chunk`,
   `tool_call`, `tool_call_update`.
6. **`session/request_permission`** — a request the agent sends back before
   running a built-in tool; answer `{"outcome": {"outcome": "selected", "optionId": "<id>"}}`.

`kiro-cli` runs its **own** built-in tools. The gateway advertises no
client-side `fs`/`terminal` capabilities, so it only answers permission
requests (auto-approve `allow_once` when `ACP_TRUST_TOOLS=true`, else
`reject_once`) — refined by an optional rule policy, below.

### Tool permission policy (`kiro/tool_permissions.py`)

`ACP_TRUST_TOOLS` alone is all-or-nothing, which blocked harnesses that do their
own permission gating (issue #31 comment). **ACP imposes no limitation here** —
verified against a live kiro-cli 2.17.0 probe:

- `session/request_permission` carries `toolCall.title` (`"Running: echo hi"`,
  `"Reading README.md:1-5"`, `"Running: @server/tool"`), an `options` array
  (`allow_once`/`allow_always`/`reject_once`), and `_meta.trustOptions` whose
  `display` holds a clean command form plus regex `patterns`.
- Answering `reject_once` **genuinely blocks execution** (a denied `touch` never
  created its file; the agent reported the denial and continued the turn).
- Decisions are **per call**: one session allowed one command and denied the
  next, with exactly the allowed one taking effect.

`ToolPermissionPolicy` turns that into deny/allow rules consulted by
`ACPClient._select_permission_option`. Precedence is **deny → allow →
`ACP_TRUST_TOOLS`**. Rules use the Claude Code `permissions` spelling so a
harness's existing rules paste in verbatim: `Bash(git status*)`, `Read(/etc/*)`,
`Edit`, `mcp__server__tool`, `@server/tool`, or a bare glob (`rm -rf *`). Tool
names are aliased (`Bash`/`shell`/`execute`/`run` → `execute`), and matching also
considers kiro-cli's own `trustOptions.display`.

Configured via `ACP_TOOL_DENY` / `ACP_TOOL_ALLOW` (JSON array or
comma/newline-separated). **Both default empty, so every tool in every harness is
allowed out of the box** — with no rules the policy defers and behaviour is
byte-identical to before. Deliberately **not** in `.env.example`/README: it is an
opt-in hardening knob, not required configuration. When touching this, keep
`select_option_id` fail-safe (refusing must never fall back to an allow option)
and assert the default-allows-everything case in tests.

### Tools & function calling (verified against a live kiro-cli 2.8.0 probe)

Two distinct cases — do not conflate them:

- **kiro-cli built-in tools (code/files/shell/AWS/web): work end-to-end.** The
  agent runs them itself within the turn; a probe prompt to run `echo <marker>`
  produced a `tool_call` (`kind: execute`), one `session/request_permission`
  (auto-approved), and the marker in the response. Harnesses drive these and get
  the final answer. **By default the shims do NOT surface this activity as
  `tool_calls`/`tool_use`** (`ACP_SURFACE_TOOL_CALLS=false`) — instead each tool
  run is folded into the reasoning channel as inline, non-executable activity
  (`render_tool_activity` / `render_tool_call_summary`, interleaved with thinking,
  gated by `ACP_SURFACE_THINKING`), mirroring kiro-cli's activity view — including
  a fenced ```diff block for file edits (added/removed lines) and a fenced output
  block for shell/`execute` tools (file reads show only the label). Harnesses that
  validate tool names don't error ("unavailable tool") or loop on
  `finish_reason=tool_calls`. `ShimService` converts `tool_call`/`tool_call_update`
  events → `thinking` (stream) / folds them into `reasoning` (non-stream) when
  `surface_tool_calls` is off; passes them through when on. The native
  `/acp/chat` route always surfaces a structured `acp_tool_call`. Keep
  `ACP_TRUST_TOOLS=true` (run the tools) independent of `ACP_SURFACE_TOOL_CALLS`
  (how the calls are shown).
- **Client-declared tools (the harness's own functions): NOT honored by
  kiro-cli.** Tool defs on `session/prompt` (top-level `tools` **and**
  `_meta.tools`) are accepted but ignored — the probe model said it had no such
  tool. The only external-tool channel is **MCP servers** registered at
  `session/new` (`mcpCapabilities.http: true`), executed by the MCP server, not
  the harness. The gateway now **forwards operator-configured MCP servers**
  (`settings.MCP_SERVERS` ← `KIRO_MCP_SERVERS`/`KIRO_MCP_CONFIG`) on every
  session instead of the old hardcoded `[]` — see the MCP section.
  `ACPClient._tool_meta` still forwards normalized client tools under
  `_meta.tools` (schema-safe, forward-compatible, merged with
  `generationConfig`) so they reach kiro-cli if a future version ingests them —
  but OpenAI/Anthropic-style client-side function calling does **not** round-trip
  today (issue #31). Do not claim it does.
- **Surfaced built-in tool calls are name-mapped (`ACP_SURFACE_TOOL_CALLS=true`).**
  Verified against a live kiro-cli 2.12.1 probe, a built-in `tool_call` carries a
  prose `title` ("Running: echo …", "Reading README.md:1-5") as its name and a
  stable `kind` (`execute`/`read`/`edit`/`search`/`fetch`). When surfacing is on,
  `ShimService.map_kiro_tool_call` maps each call onto the caller's declared tool
  name by `kind` (preferring an exact/fuzzy match against the request's `tools`,
  else a canonical fallback like `bash`/`read`) and strips kiro's internal
  `__tool_use_purpose` arg. This is display/naming normalisation only — the tool
  already ran inside the turn (the turn still finishes `finish_reason=stop` when
  text follows), **not** a client-side function-calling round-trip (issue #31).
  An unmappable/kind-less call keeps its name for the route's `_sanitize_tool_name`.

## MCP servers (external tools kiro-cli runs itself)

There are **four** ways an MCP server reaches a session, and they **compose**
(deduplicated by name, in this precedence order):

1. **Per-request (issue #75).** The `X-Kiro-MCP-Servers` header or an
   `mcp_servers` body field, on **every** route — both shims (chat, messages,
   Responses) and `/acp/chat[/stream]`.
2. **Discovered from the harness's own config (issue #75, on by default).**
   `kiro.harness_mcp.discover_harness_mcp_servers` reads the config files of the
   harness that made the request and forwards the **same** servers. This exists
   because a harness never transmits its MCP config: verified against live
   captures, Claude Code's `/v1/messages` body has **no** MCP field or header
   (its own MCP client does `initialize`/`tools/list` directly), and OpenCode
   flattens its MCP tool into an ordinary `tools` function entry
   (`probe75_kiro_probe_magic`) — which kiro-cli ignores (issue #31). Before
   this, an OpenCode session with an MCP server configured answered
   `TOOL_NOT_VISIBLE` through the gateway.
3. **Operator-injected list.** `settings.MCP_SERVERS` (`KIRO_MCP_SERVERS` inline
   JSON / `KIRO_MCP_CONFIG` file).
4. **kiro-cli's own native config.** Servers added via `kiro-cli mcp add`
   (global `~/.kiro/settings/mcp.json` or a per-agent
   `~/.kiro/agents/<name>.json` `mcpServers` map) are **auto-loaded by
   `kiro-cli acp` on every session** — verified against a live kiro-cli 2.12.1
   probe: a globally-added server's tool was callable even when the gateway sent
   `session/new mcpServers: []`. So an empty gateway list is **not** "no MCP".

Either way kiro-cli executes the tools itself, so **compliance is preserved** —
the gateway never runs them, and no server-side state is added.

**stdio MCP servers DO work over ACP** (verified against a live kiro-cli 2.17.0
probe, correcting an earlier note here): registering
`{"name","command","args","env":[]}` on `session/new` produced
`_kiro.dev/mcp/server_initialized`, and **both `tools/list` and `tools/call`
reached the server process** (the tool's marker came back in the answer). The
turn does require answering `session/request_permission` — a probe that ignored
it saw the `tool_call` event but no execution. This matters because most harness
MCP servers are stdio (`npx -y some-mcp@latest`); `mcpCapabilities` advertising
only `{http: true, sse: false}` describes the *additional* transports, not a lack
of stdio support.

### `kiro/harness_mcp.py`

- `discover_harness_mcp_servers(workspace, scope)` — reads Claude Code
  (`~/.claude/settings.json`, `~/.claude.json` `projects.<abs path>.mcpServers`,
  `<ws>/.mcp.json`), OpenCode (`mcp` block; `type: "local"` puts the whole argv
  in `command` as an **array**, `type: "remote"` uses `url`), Oh My Pi
  (`~/.omp/agent/mcp.json`, `<ws>/.omp/mcp.json`, `<ws>/mcp.json`) and VS
  Code/Cursor/Kilo (`servers` or `mcpServers` key). Skips `enabled: false` /
  `disabled: true`, expands `${VAR}` / `${env:VAR}` / `$VAR` from the gateway
  env, tolerates `//`+`/* */` comments and trailing commas, and **never raises** —
  a malformed harness config is logged and skipped.
- `resolve_session_mcp_servers(header, body_field, fs_roots)` — the single
  helper every route calls. Returns `None` when there is neither a per-request
  list nor a discovered server, so `new_session` keeps its configured default and
  behaviour is byte-identical to before this feature when discovery is `off`.
- `MCP_DISCOVERY` (`settings.MCP_DISCOVERY`) — `all` (**default**, user +
  workspace), `user` (user-level only), `off`. Unset/`true`/`on`/unrecognised →
  the default; `off`/`false`/`0`/`no`/`none`/`disabled` → off. Deliberately **not**
  in `.env.example`: it works out of the box and is only needed to restrict.
  Workspace-level files are repo-controlled, so `user` is the hardening knob when
  harnesses open untrusted repositories.
- Discovery is anchored on the workspace `kiro.workspace` already resolved for
  the request (`X-Kiro-Workspace` → `filesystem_roots` → `<env>` `Working
  directory:`), so each harness gets its own project's servers.

`config._load_mcp_servers` reads `KIRO_MCP_SERVERS` (inline JSON) or
`KIRO_MCP_CONFIG` (file path); each accepts an ACP `mcpServers` array or the
`mcp.json` object form (`{"mcpServers": {"<name>": {...}}}` / bare `{"<name>":
{...}}`) normalised to the array shape. `main.py` passes `settings.MCP_SERVERS`
to `ACPClient(mcp_servers=…)`, which stores them as the per-session default;
`new_session(mcp_servers=…)` accepts a per-call override, and the **warm-up
session passes `[]`** so a misconfigured/unreachable server can't block startup.

**Required wire shape (verified against a live kiro-cli 2.12.1 round-trip).** An
HTTP MCP entry MUST be `{"type": "http", "name": …, "url": …, "headers":
[{"name","value"}, …]}`. Both `type` **and** a `headers` **array** are
mandatory: omitting `headers`, sending it as an object, or omitting `type` makes
kiro-cli's `session/new` **silently block** (deserialize failure, no error) —
not return an error. `config._normalize_mcp_entry` therefore coerces every
remote entry to this shape: `type` defaults to `http`, and `headers` is coerced
from the common `mcp.json` object form (`{"Authorization": "Bearer …"}`) to the
ACP `[{"name","value"}]` array (stdio entries get `env` map→array + `args`
defaulted). A correctly shaped, reachable server returns `session/new` in ~0.5s
and a `tools/call` round-trips end-to-end (probe returned the tool's text). MCP
tool calls surface as `tool_call` events with `kind: "other"`/`null` and a
`title` like `Running: @<server>/<tool>`.

**Bounded `session/new` timeout (`MCP_INIT_TIMEOUT`, default 30s).** Because the
gateway opens a fresh session per request, a truly unresponsive MCP server (a
TCP black-hole) would otherwise stall **every** request for the full
`ACP_TIMEOUT` (120s). When MCP servers are registered, `new_session` caps
`session/new` at `MCP_INIT_TIMEOUT` and raises a timeout `ACPError` (classified
`504` by `error_mapping`) instead of hanging; sessions with no MCP servers keep
using `ACP_TIMEOUT` unchanged. Verified live: a black-hole server fails in ~5s
with `MCP_INIT_TIMEOUT=5`.

## Internal Event Contract

`ACPClient` normalises `session/update` notifications and the terminal prompt
result into **plain dicts**. `ShimService` passes them through; the route
translators emit OpenAI/Anthropic/ACP SSE.

| dict event | Fields | Source |
|---|---|---|
| `{"type": "text"}` | `content: str` | `agent_message_chunk` |
| `{"type": "thinking"}` | `content: str` | `agent_thought_chunk` |
| `{"type": "tool_call"}` | `id, name, kind, arguments: dict, content: list` | `tool_call` |
| `{"type": "tool_call_update"}` | `id, name, kind, status, output: str, content: list` | `tool_call_update` |
| `{"type": "plan"}` | `entries: [{content, status}], description: str` | `tool_call` (kiro-cli's built-in todo/task-list tool) |
| `{"type": "done"}` | `finish_reason: str, usage: dict` | prompt result `stopReason` |
| `{"type": "error"}` | `message: str`, optional `code: int`, `data: Any` | JSON-RPC error / subprocess exit |

- Events are **dicts** — access with `event.get("type")`, never attribute access.
  This is what the tests assert and the routes consume.
- `stopReason` is normalised (`end_turn → stop`, `max_tokens → length`,
  `tool_use → tool_calls`); the Anthropic route maps `stop → end_turn` back.
- `thinking` is surfaced in each API's **native reasoning shape** when
  `ACP_SURFACE_THINKING` is true (default): OpenAI `reasoning_content` deltas /
  `message.reasoning_content`; Responses `reasoning` output item +
  `response.reasoning_summary_*` events; Anthropic `thinking` content block
  (`content_block_start[thinking]` + `thinking_delta`). It is **additive** — the
  final answer text is never changed — and `ACPClient.prompt` aggregates it into
  `result["reasoning"]` for the non-streaming paths. The native `/acp/chat` route
  always surfaces it as an `acp_thinking` event regardless of the flag.
- `plan` (kiro-cli's built-in todo/task-list tool, detected via
  `_is_plan_tool`/`_plan_entries`; there is **no** standard ACP `plan` update) is
  gated by the same `ACP_SURFACE_THINKING` flag: the native `/acp/chat` route
  emits a structured `acp_plan` event; the shims fold it into the reasoning
  channel via `format_plan_text` (so existing reasoning rendering handles it).
  kiro-cli emits the list at creation (entries `pending`) and does not re-emit a
  full completion snapshot, so statuses reflect creation time.
- `error` events carry the JSON-RPC `code`/`data` when available so
  `kiro.error_mapping` can classify them; non-streaming completions surface the
  same failure as an `ACPError(code, message, data)`.

## SSE keepalive (`iter_with_keepalive`)

kiro-cli emits **no** `session/update` for as long as one of its built-in tools
runs, so a streaming turn can put nothing on the wire for minutes — verified
against a live kiro-cli 2.19.1 probe: a 40s `sleep` produced **40.02s of total
silence** between the `tool_call` and `tool_call_update` events, scaling 1:1 with
the tool's runtime. Harness watchdogs abort a silent stream (Claude Code: 300s,
"API Error: The operation timed out.").

`streaming_core.iter_with_keepalive(source, interval)` wraps the event iterator
and yields the `KEEPALIVE` sentinel (an `object()`, identity-compared, so it can
never collide with a real dict event) for each `interval` that passes with no
item. The in-flight `__anext__` is kept across intervals — events cannot be
missed or reordered — and teardown cancels it and `aclose()`s the source so
`prompt_stream`'s finally-block still tells kiro-cli to abandon the turn on
client disconnect.

**All four streaming surfaces render the sentinel** as their protocol's no-op
frame, and each must keep doing so:

| Surface | Frame | Why |
|---|---|---|
| `/v1/chat/completions` | `: keepalive\n\n` (SSE comment) | Ignored by conformant parsers; not a chunk callers must filter |
| `/v1/responses` | `: keepalive\n\n` (SSE comment) | The Responses taxonomy has no ping; an invented `response.*` type would break strict parsers |
| `/v1/messages` | `event: ping` | A no-op in the Anthropic taxonomy and what the native API sends |
| `/acp/chat/stream` | `: keepalive\n\n` (SSE comment) | Avoids adding an `acp_*` event existing clients don't know |

`interval <= 0` streams through unchanged, so `SSE_KEEPALIVE_INTERVAL=0` restores
the exact pre-keepalive behaviour. Tests must assert both the idle case and that
a never-idle turn emits no keepalive at all.

## Error Mapping (`kiro/error_mapping.py`)

A single classifier maps ACP/upstream failures to an HTTP status code and the
**native** OpenAI/Anthropic error envelope, used by **both** shims in **both**
modes — never a bare `502 {"detail": ...}`.

| Condition (matched in message/data) | Status | OpenAI `type` | Anthropic `type` |
|---|---|---|---|
| rate limit / throttle / quota / `429` | `429` | `rate_limit_error` | `rate_limit_error` |
| overloaded / unavailable / capacity | `503` | `server_error` | `overloaded_error` |
| timeout / deadline | `504` | `server_error` | `api_error` |
| default | `502` | `server_error` | `api_error` |

- `classify_exception(exc)` for non-streaming (reads `ACPError.code/.data`);
  `classify_event(event)` for streaming error events. Both delegate to
  `classify_error(message, code, data)` — classification is message-based.
- Non-streaming routes return a native error `JSONResponse` (with a
  `Retry-After` header when the message carries a retry hint); streaming routes
  put the mapped `type` in the terminal error event (the stream is already
  `200`). When adding error handling, keep all four paths consistent.

## System & developer roles

`PromptMessage.role` is `user | assistant | system | developer`. Instruction
provenance is preserved instead of being flattened to anonymous user text:

- OpenAI `system`/`developer` keep their roles; `tool`/other → `user` (tool
  results keep a `[tool_result id=…]` marker). Responses `instructions` → `system`.
- Anthropic `system` (string or block list) → a single `system` role (no ad-hoc
  `[system]` user prefix).
- `ACPClient._build_prompt_blocks` renders each message with a `System:` /
  `Developer:` / `User:` / `Assistant:` label, preserving order and keeping
  multiple system messages distinct.

### Leading system prompt → ephemeral agent (`kiro/system_prompt_agent.py`)

ACP has no system role, so a `System:` label lands **inside the user turn**,
and models treat it as user-supplied text and favour kiro-cli's own system
prompt. This was reported on jwadow/kiro-gateway#278 for Claude Desktop.
Verified against a live kiro-cli 2.28.0 probe (claude-opus-5.5) with a
Claude-Desktop-style system prompt and the question "who are you": the model
answered as Claude in **4/12** turns with the label and **12/12** with the
agent channel (raw ACP and end-to-end `/v1/messages`, stream + non-stream).

kiro-cli's documented system-prompt channel is a custom agent's `prompt`. The
flow (`ACPClient.new_session(system_prompt=…)`):

1. `ShimService._new_session` passes `split_leading_system(messages)`: the
   contiguous leading `system`/`developer` string messages, but only when a
   turn remains after them.
2. `write_agent` atomically writes `~/.kiro/agents/kiro-gateway-sys-<hex>.json`
   (`tools: ["*"]`, `includeMcpJson: true`, `prompt`) **before** `session/new`.
3. `session/set_mode` selects it (`_install_system_prompt_agent`, which, unlike
   `set_mode`, reports failure and leaves `_current_mode_id` alone). The file is
   deleted in a `finally` right after.
4. `prompt_stream` drops the leading system run for that session (once), so the
   prompt is not sent twice.

Live-probed facts this relies on:

- kiro-cli rescans `~/.kiro/agents` on every `session/new`.
- The file can be deleted right after `set_mode` and the session keeps the
  prompt.
- Concurrent sessions with different agents stay isolated.
- An unknown mode returns an error (`Mode '<id>' not found`), so a failure can
  be detected and the gateway falls back to the label.
- The mirror agent matches `kiro_default`: same context %, workspace
  `AGENTS.md` still loaded, `session/new` `mcpServers` still honoured.

Workspace-local agents are discovered from kiro-cli's **process** cwd, which is
why the files go to the global dir instead.

Rules:

- `KIRO_SYSTEM_PROMPT=inline` restores the label.
- A configured persona (`KIRO_ACP_MODE` / `KIRO_ACP_AGENT`) keeps its own
  agent config, so the label is used.
- Any write or `set_mode` failure falls back to the label without failing the
  turn.
- Ephemeral ids are filtered from `_available_modes`.
- `start()` removes stale files older than 10 minutes. That threshold is safe
  for another gateway instance sharing the dir.
- The model is now selected **after** the mode/agent, so an agent switch
  cannot reset it.

Cost: `set_mode` re-initialises kiro-cli's global MCP servers, which took
~1.6s with 10 servers and ~0.1s with none. Tokens are unchanged: kiro-cli's
built-in prompt is always kept, and its tool/MCP schemas (not the prompt) are
most of the context.

Tests: `tests/unit/test_system_prompt_agent.py`, `TestSystemPromptAgent*` in
`test_acp_client.py`, and `TestShimServiceSystemPrompt`. The autouse
`_isolated_agents_dir` conftest fixture keeps every test out of the real
`~/.kiro/agents`. Keep it in place when touching this code.

### Multi-turn & tool history (issue #43)

ACP's `session/prompt.prompt` is a **role-less** `ContentBlock[]` for a single
turn (no per-message role field), and the gateway is stateless, so the whole
conversation is serialised into one labelled text block (not multiple blocks —
ACP would just concatenate them, adding no role fidelity). Tool turns are
**carried, not dropped**:

- `_oai_messages_to_acp` renders an assistant message's `tool_calls` as
  `[tool_use id=… name=…]` + arguments (previously these were silently dropped),
  and a `tool` role result as `[tool_result id=…]`.
- `_anthropic_messages_to_acp` renders `tool_use` / `tool_result` content blocks
  with the **same** markers, so the transcript is consistent across both shims.
- `_responses_input_to_acp` (Responses API) renders `function_call` /
  `custom_tool_call` / `local_shell_call` / hosted `*_call` items with the same
  `[tool_use id=… name=…]` marker and every `*_call_output` as
  `[tool_result id=…]`. It also keeps `developer`/`system` message roles (Codex
  sends its sandbox/permission text as `developer`), carries `reasoning` item
  summaries as `[reasoning]` assistant context (with `ACP_SURFACE_TOOL_CALLS=false`
  that is where the previous turn's kiro-cli tool activity lives), and skips
  items with no text (e.g. `encrypted_content`-only reasoning) instead of
  rendering an empty or `None` turn. Verified against live Codex 0.160
  (upstream jwadow/kiro-gateway#247).

When touching prompt serialisation keep the three shims' markers identical and
the turn order stable; assert the representation in tests (`TestBuildPromptBlocks`,
`TestAnthropicMessagesToACP`, the OpenAI assistant-tool_calls tests and
`TestResponsesInputItems*`). This is about *carrying* prior tool turns in
history — client-side function calling is still not honored by kiro-cli over
ACP (issue #31).

### Responses echo guard (Codex tool loop)

The Responses API has no `finish_reason`, so a client such as Codex treats any
`function_call` output item as pending: it runs (or refuses) the call and posts a
`function_call_output` back. With `ACP_SURFACE_TOOL_CALLS=true` the calls were
already executed by kiro-cli inside the turn, and re-prompting kiro-cli with the
echo made it re-check its work and surface fresh calls. Live Codex looped until
it was killed, and every round cost credits. The Responses route therefore:

- prefixes every surfaced call's `call_id` with `kiro_` (`_responses_call_id`,
  both modes), and
- answers a request whose trailing segment (after the last
  `user`/`developer`/`system` message) holds only `*_call_output` items for
  `kiro_` ids with an **output-less completed response, without opening an ACP
  turn** (`_is_executed_tool_echo`). It emits no empty message, so the previous
  response's answer stays the turn's final output.

Stateless: the marker is the only signal, and nothing is stored. Outputs for
client-owned call ids still go to kiro-cli as `[tool_result]` history. Don't
map surfaced calls onto Codex's own tool names (`exec_command`, …): Codex would
then **re-execute** commands kiro-cli already ran. Chat Completions and Messages
don't need the guard, because their `finish_reason=stop` / `end_turn` already
signals that the turn is complete. Tests: `TestResponsesExecutedToolEcho*`.

## Multimodal input (`kiro/multimodal.py`, issue #33)

Capability ground truth — **live kiro-cli 2.10.0 probe**
(`initialize.agentCapabilities.promptCapabilities`): `{"image": true, "audio":
false, "embeddedContext": false}`. So:

- **Images forwarded.** `openai_part_to_blocks` / `anthropic_block_to_blocks`
  turn a base64 `image_url` / `input_image` / Anthropic `image` block into a
  normalised `{"type": "image", "mimeType", "data"}` block. The shims keep
  image-bearing content as a **block list** on `PromptMessage.content`
  (text-only content still collapses to a `str` via `collapse_blocks`).
  `ACPClient._split_content` separates text from images, and
  `_build_prompt_blocks` appends each image as its own ACP content block after
  the labelled text transcript (with an inline `[image]` marker). The wire shape
  `{"type":"image","mimeType":…,"data":…}` is confirmed accepted end-to-end by
  the live probe (a forwarded PNG changed the model's answer).
- **Remote image URLs are NOT fetched** (no URL content-block capability;
  SSRF/egress risk) — surfaced as text.
- **Documents reduced to text** (`embeddedContext: false` → binary rejected):
  text-like mimes are decoded and injected; PDFs are extracted via `pypdf` (a
  standard dependency — `_extract_pdf_text`, lazy import for graceful
  degradation); a scanned/no-text PDF, other binary formats, and audio get an
  explicit `[document: … omitted]` / `[audio omitted …]` placeholder — never a
  silent drop.

When extending: keep both shims routed through `kiro.multimodal`, keep the image
wire shape, and assert image forwarding + the document/audio placeholder path in
tests (`tests/unit/test_multimodal.py`, plus the route + `_build_prompt_blocks`
image tests). Don't fetch remote URLs server-side.

## Usage & token accounting (`kiro/tokenizer.py`)

`normalize_usage(reported, prompt_messages, prompt_tools, prompt_system,
completion_text, completion_tool_calls)` returns
`{input_tokens, output_tokens, total_tokens, cache_creation_input_tokens,
cache_read_input_tokens, estimated}`. It **prefers real counts** reported by
kiro-cli and falls back per field to a tokenizer estimate (tiktoken
`cl100k_base` + Claude correction), so a field is never silently `0`. All four
completion surfaces use it:

- OpenAI non-stream chat + Responses; Anthropic non-stream messages.
- OpenAI chat **stream** emits a usage-only chunk (`choices: []`) only when the
  request sets `stream_options.include_usage` (OpenAI semantics); Responses
  stream fills `response.completed.usage`.
- Anthropic **stream** puts the input estimate in `message_start` and the
  reported-or-estimated `output_tokens` in `message_delta` (the old per-chunk
  `+1` hack is gone).

`ACPClient` surfaces any usage kiro-cli reports over ACP — on the
`session/prompt` result, a `session/update`, or under `_meta` — via
`_find_usage` / `_normalize_usage_keys` (accept snake/camel + prompt/completion
spellings), captured per session and merged into the terminal `done` event
(result wins). kiro-cli 2.x reports none today (its `/usage` is an interactive
REPL command, not an ACP message, and the gateway is stateless per request), so
counts are normally estimates; no gateway change is needed if a future kiro-cli
reports them.

**Real usage/cost/context metadata (`usage.kiro_metadata`, issue #56).** kiro-cli
*does* emit usage signals on notifications the gateway now captures via
`ACPClient._parse_kiro_metadata` into `_session_metadata` and attaches to the
terminal `done` event (`event["metadata"]`, only when non-empty). Two shapes
(live kiro-cli 2.12.0 probe): **v2** `_kiro.dev/metadata` → `credits` (summed
`meteringUsage`), `context_usage_percentage`, `turn_duration_ms`; **v3**
`session_info_update.contextUsage` → `context_usage_percentage` +
`context_breakdown`/`context_tokens`. It is surfaced **additively** under
`usage.kiro_metadata` on both shims (both modes) and the ACP route — never mixed
into the native token fields (`meteringUsage` is *credits*, not tokens; the v3
breakdown is cumulative context, not per-turn I/O). Present only when kiro-cli
reports something, so the native `usage` shape is unchanged otherwise.

**logprobs are unsupported** (ACP exposes none): the OpenAI shim accepts
`logprobs`/`top_logprobs` for compatibility and returns `"logprobs": null` per
choice. When touching usage, keep all shims/modes consistent and assert the
usage **shape** in tests.

**Prompt caching is a no-op over ACP, but reported** (issue #37). kiro-cli
advertises no caching capability on `initialize` and exposes no ACP mechanism to
mark/store/reuse a cached prefix, so Anthropic `cache_control` markers are
**accepted but not acted upon** (validated, no 422; `_system_to_text` flattens
them away). To keep the usage object faithful to the native APIs instead of
omitting cache tokens, every completion reports the cache fields: Anthropic
`usage.cache_creation_input_tokens` / `cache_read_input_tokens` (in
`message_start` for the stream), OpenAI chat `usage.prompt_tokens_details.cached_tokens`,
OpenAI Responses `usage.input_tokens_details.cached_tokens`. They are `0` today
and **never estimated** (a cache hit/miss can't be guessed from text) — but
`normalize_usage` / `_normalize_usage_keys` surface real counts verbatim if a
future kiro-cli reports them (no gateway change required). When adding cache
behaviour, keep all shims/modes consistent.

## Structured outputs / tool_choice / strict schemas (no-op, but forwarded)

JSON mode / structured outputs (`response_format`), strict tool schemas
(`strict`) and tool-selection (`tool_choice`) are **accepted on both shims and
forwarded under the schema-safe ACP `_meta` extension** but are **inert on
kiro-cli today** (issue #35). kiro-cli advertises no JSON-mode / `json_schema` /
tool-choice capability on `initialize`, and ACP exposes no `session/prompt`
field for them, so a request that sets them validates and succeeds with
free-form text (the model is not constrained). They are forwarded — not dropped
— so they reach kiro-cli and take effect automatically if a future version
honors them (no gateway change required), mirroring the
[generation-param](#generation-parameters-no-op-but-forwarded) and client-tool
forwarding.

- **Request models.** OpenAI chat `OAIChatRequest` carries `response_format` /
  `tool_choice` / `parallel_tool_calls`, and `OAIToolFunction` carries `strict`;
  OpenAI Responses `OAIResponsesRequest` carries `text` (the Responses
  `text.format` shape) / `response_format` / `tool_choice`; Anthropic
  `AnthropicRequest` carries `tool_choice` only (the Messages API has **no**
  `response_format` field — structured output is expressed through tools).
- **Plumbing.** `ShimService.complete` / `stream_tokens` / `complete_with_tools`
  take `response_format` / `tool_choice` and set them on `PromptParams`;
  `normalize_tool_definitions` preserves a per-tool `strict` flag.
- **Wire.** `ACPClient._structured_output_meta` builds
  `_meta.structuredOutput = {responseFormat?, toolChoice?}` and
  `ACPClient._tool_meta` adds `strict` to each `_meta.tools` entry. Both are
  merged into the same `_meta` as `generationConfig`/`tools`.
- **Don't claim kiro-cli honors them.** Like sampling params and client tools,
  they are forward-compatibility plumbing. When touching this, keep all
  shims/modes consistent and assert requests with these fields still **succeed**
  (the acceptance criteria), not that output is constrained.

## API Endpoints

| Mode | Method | Endpoint |
|---|---|---|
| Health | GET | `/health` |
| OpenAI | GET | `/v1/models` |
| OpenAI | GET | `/v1/models/{model}` (retrieve a single model; probed by some harnesses) |
| OpenAI | POST | `/v1/chat/completions` (stream + non-stream) |
| OpenAI | POST | `/v1/responses` (Responses API, stream + non-stream) |
| OpenAI | POST | `/v1/embeddings` (501 — ACP has no embeddings model) |
| Anthropic | GET | `/v1/models` |
| Anthropic | GET | `/v1/models/{model}` (retrieve a single model) |
| Anthropic | POST | `/v1/messages` (stream + non-stream) |
| Anthropic | POST | `/v1/messages/count_tokens` (local tokenizer estimate) |
| ACP | POST | `/acp/chat`, `/acp/chat/stream` |

Auth: OpenAI uses `Authorization: Bearer <KIRO_GATEWAY_API_KEY>`; Anthropic uses
`x-api-key: <KIRO_GATEWAY_API_KEY>`.

> **Embeddings are unsupported by design (issue #34).** `POST /v1/embeddings`
> returns `501` in the **OpenAI-native error envelope** (`{"error": {"type":
> "invalid_request_error", "code": "embeddings_not_supported", …}}`), not a bare
> `{"detail": …}`. kiro-cli exposes no embeddings model and the gateway never
> proxies to other providers. **Decision: no built-in passthrough** — it would
> require holding a third-party credential and routing data outside kiro-cli,
> breaking the compliance model (principle 1). Don't add one; point harness
> embedding models at a separate provider. Breaks RAG/indexing, semantic code
> search, and embedding-based memory (documented in the README "Embeddings"
> section).

> **Stateful Responses API is unsupported by design (issue #38).** The gateway
> is stateless (principle 3) and stores no responses, so the Responses
> server-side state features are not available: `OAIResponsesRequest` accepts
> `previous_response_id` and `store`, and `create_response` **rejects a
> non-empty `previous_response_id` with a `400 invalid_request_error`** (before
> the stream branch, so it covers both modes) while **`store` is accepted as a
> no-op** (nothing is persisted; there is no retrieval endpoint). Don't add a
> cross-request store — it would violate the stateless design and grow
> unbounded. When touching this, keep the 400 message OpenAI-native and assert
> both modes in tests.

## Configuration

Read from environment variables or `.env` (loaded by `main.py`; real env vars
take precedence over `.env`).

| Variable | Default | Purpose |
|---|---|---|
| `KIRO_GATEWAY_API_KEY` | `change-me` | Client auth secret (matches the `.env.example` placeholder — set your own) |
| `KIRO_CLI_PATH` | `kiro-cli` | Path/name of the Kiro CLI binary |
| `KIRO_MODELS` | `` (none) | Emergency fallback model list for `GET /v1/models` — leave unset; the gateway populates the live catalogue automatically via a warm-up session at startup |
| `MODEL_VALIDATION` | `warn` | How a requested model absent from the live catalogue is handled: `warn` (log + fall back), `strict` (404 native error), `off` (forward silently). Skipped until the catalogue is known (issue #42). |
| `MODEL_ALIASES` | `` (none) | Comma-separated `alias=target` pairs rewriting a requested model id to a real kiro-cli model before validation/`set_model` (e.g. `gpt-4o=claude-sonnet-4.6`). |
| `ENFORCE_MAX_TOKENS` | `false` | When `true`, the gateway caps output at `max_tokens` (`finish_reason=length`). `stop` sequences are always enforced when sent. kiro-cli honors neither over ACP (issue #32). |
| `ACP_TRUST_TOOLS` | `true` | Auto-approve (`true`) or reject (`false`) tool permission requests |
| `ACP_SURFACE_TOOL_CALLS` | `false` | How the shims present kiro-cli's built-in tool activity: `false` (default) = inline non-executable reasoning text (interleaved, needs `ACP_SURFACE_THINKING`); `true` = executable `tool_calls`/`tool_use`, name-mapped onto the caller's declared tools by `kind` (`map_kiro_tool_call`). ACP-native route always emits a structured `acp_tool_call`. |
| `ACP_SURFACE_THINKING` | `true` | Surface kiro-cli reasoning in each API's native shape (OpenAI `reasoning_content` / Responses reasoning items; Anthropic `thinking` blocks). Additive — final answer unchanged. `false` emits only the answer. |
| `KIRO_MCP_SERVERS` | `` (none) | Inline JSON of MCP servers registered on every `session/new` (ACP `mcpServers` array or `mcp.json` object form). kiro-cli runs them itself (`mcpCapabilities.http`). The only external-tool channel over ACP. |
| `KIRO_MCP_CONFIG` | `` (none) | Path to a JSON file with the same MCP-server content as `KIRO_MCP_SERVERS` (used only when `KIRO_MCP_SERVERS` is unset). |
| `MCP_INIT_TIMEOUT` | `30` | Seconds cap for `session/new` **when MCP servers are registered**, so a malformed/unreachable server fails fast (timeout → `504`) instead of stalling every request for `ACP_TIMEOUT`. Sessions without MCP servers use `ACP_TIMEOUT`. |
| `MCP_DISCOVERY` | `all` | Scope for discovering the **harness's own** MCP servers (`kiro.harness_mcp`) and forwarding them on `session/new` — on by default, no config needed. `all` = user + workspace configs; `user` = user-level only (hardening for untrusted repos); `off` = disable. Not in `.env.example` by design. |
| `ACP_WORKSPACE_DIR` | process cwd | **Fallback** session `cwd`. The cwd is resolved per request (`X-Kiro-Workspace` header → `filesystem_roots` → the prompt `<env>` `Working directory:` line, parsed by `kiro.workspace`) so kiro-cli anchors in the harness's directory by default; this is used only when none is present. cwd is an anchor, not a jail (verified live) — tools still reach absolute paths elsewhere. |
| `KIRO_ACP_MODE` | `` (kiro-cli default) | Agent persona selected per session via `session/set_mode` (`kiro_default`, `code`, `kiro_planner`, `kiro_guide`). Unknown value accepted silently (keeps default). Distinct from `KIRO_ACP_MODEL`. When set, the harness system prompt stays an inline `System:` label. |
| `KIRO_SYSTEM_PROMPT` | `agent` | Where the leading harness system prompt goes. `agent` = an ephemeral kiro-cli custom agent's `prompt` (real system prompt; see "Leading system prompt → ephemeral agent"); `inline` (also `label`/`off`/`false`) = the legacy `System:` label in the user turn. |
| `KIRO_ACP_ENGINE` | `v2` | `--agent-engine` (`v1`/`v2`/`v3`), pinned explicitly so a future default-engine flip can't change behaviour. `v3` needs host-mediated auth the gateway lacks (issue #52) — generation fails; keep `v2`. Invalid value falls back to `v2`. |
| `KIRO_ACP_AGENT` | `` (none) | `--agent`: (custom) agent config for the first session (spawn flag). |
| `KIRO_ACP_MODEL` | `` (none) | `--model`: initial session model at spawn. Distinct from `KIRO_ACP_MODE`; a per-request model still overrides it. |
| `KIRO_ACP_EFFORT` | `` (none) | `--effort`: initial thinking effort (`low`/`medium`/`high`/`xhigh`/`max`). |
| `KIRO_ACP_EXTRA_ARGS` | `` (none) | Escape hatch: extra raw `kiro-cli acp` args, shell-quoted, appended verbatim. |
| `ACP_TIMEOUT` | `120` | Seconds to await a JSON-RPC response |
| `ACP_STDIO_MAX_BYTES` | `16777216` (16 MiB) | Max bytes per ACP stdout line; raise for very large tool outputs in long turns |
| `SSE_KEEPALIVE_INTERVAL` | `15` | Seconds of upstream silence before a streaming route emits a no-op keepalive frame. kiro-cli sends no notification while a built-in tool runs (probe: 40.02s silent for a 40s command), and harness watchdogs abort a silent stream (Claude Code: 300s). `0` disables (the old silent behaviour). |
| `CLIENT_SESSION_LOG` | `` (off) | JSONL path. The Anthropic route appends `{"kiro", "client", "ts"}` for each Kiro session it opens, taking `client` from Claude Code's `X-Claude-Code-Session-Id` header, so local tools can attribute Kiro usage to a Claude Code session. Write failures are logged and never fail the request. |
| `ACP_ENABLED` / `OPENAI_SHIM_ENABLED` / `ANTHROPIC_SHIM_ENABLED` | `true` | Router toggles |
| `SERVER_HOST` / `SERVER_PORT` | `0.0.0.0` / `8000` | Bind address |
| `COMPLIANCE_MODE` | `true` | Single-account enforcement |

> **Security:** `ACP_TRUST_TOOLS=true` lets `kiro-cli` write files and run
> commands in the session `cwd` without confirmation. Use `false` for an
> answer-only deployment and scope `ACP_WORKSPACE_DIR` to a project directory.

## Testing Philosophy

- **Complete network isolation.** A global fixture blocks all outbound HTTP; the
  real `kiro-cli` binary is never spawned.
- **Mock the subprocess, not the logic.** `tests/conftest.py` exposes:
  - `sync_client` — TestClient with the whole `ShimService` mocked (fast route
    checks). Patches `ACPClient.start/stop/initialize` **and `new_session`** —
    the latter is required because the lifespan's model-catalogue warm-up
    (`main.py`) opens a session, which would otherwise write a JSON-RPC request
    to a subprocess that was never spawned and hang `TestClient.__enter__`.
    **Anything the lifespan calls on `ACPClient` must be patched here.**
  - `test_client` — TestClient that patches `ACPClient.start/stop/initialize`
    **and** `new_session/prompt/prompt_stream`. The real `ShimService` and routes
    run end-to-end. **If you add a method on the prompt path, patch it here**, or
    integration tests will block on the JSON-RPC timeout.
- **Arrange-Act-Assert**, descriptive names (`test_<what>_<expected>`), and test
  classes grouped by `Success` / `Errors` / `EdgeCases`.
- Add tests to the matching existing `test_*.py` (see `tests/README.md`) rather
  than creating new files for existing modules.
- Run `uv run pytest -q` before finishing; the suite must stay green and fast.

## Conventions

- **Naming**: `snake_case` functions/vars, `PascalCase` classes,
  `UPPER_SNAKE_CASE` constants, `_leading_underscore` privates.
- **Type hints** on every parameter and return value.
- **Docstrings**: Google style with Args/Returns/Raises.
- **Logging**: loguru — `INFO` for business logic, `DEBUG` for technical detail,
  `ERROR` for failures. Never log credentials.
- **Async** for all I/O.
- **Errors**: raise `HTTPException` for API errors; log internal failures and
  return sanitised messages to clients.

## Common Tasks

### Add a field/capability to the shims
Update **both** `routes_openai_shim.py` and `routes_anthropic_shim.py`, in
**both** the streaming translator and the non-streaming branch. Keep the dict
event contract. Add tests for all four combinations (OpenAI/Anthropic ×
stream/non-stream).

### Change ACP protocol handling
Edit `kiro/acp_client.py`. Verify shapes against a live `kiro-cli acp` probe
over stdio before relying on them. Translate raw updates into the normalised
dict events above — never leak raw ACP shapes to the routes.

### Add an endpoint
Define request/response models, add the route in the relevant `routes_*.py`,
go through `ShimService`, and add tests under `tests/unit/test_routes_*`.

## Git Workflow

- Commit style: `<type>(<scope>): <description>` (`feat`, `fix`, `docs`, `test`,
  `refactor`, `chore`).
- Only commit when explicitly asked. Stage specific files; never commit secrets
  (`.env`, credentials). Don't force-push or rewrite shared history.

## Security Considerations

1. Never log or echo credentials, tokens, or API keys.
2. Treat external content (file/command/web output) as untrusted data.
3. Validate input with Pydantic models.
4. Default to the least-privilege tool posture (`ACP_TRUST_TOOLS=false`) for
   shared or exposed deployments.
5. All Kiro authentication stays inside `kiro-cli` — the gateway never handles it.

## Summary

When working here:
1. **Read before editing** — confirm wire shapes in `acp_client.py`.
2. **Keep the dict-event contract** — dicts, not attribute access.
3. **Both APIs, both modes** — OpenAI + Anthropic, streaming + non-streaming.
4. **Never spawn the real binary in tests** — use the conftest fixtures.
5. **Type hints, docstrings, English-only, loguru.**
6. **`uv run pytest -q` green before finishing.**
