# Voice Agent Gateway

Open-source, provider-neutral gateway that connects **phone numbers**, **conversation providers** and **agents**,
managed over a **REST API** and an **MCP endpoint** (usable from ChatGPT, Claude and other remote-MCP clients).
It runs as a single web service on Render (or anywhere that runs a Python ASGI app) with Postgres for configuration.

```
                 ┌──────────────── one web service ─────────────────┐
 ChatGPT / MCP ─▶│ /mcp  (Streamable HTTP, OAuth 2.1 or API key)     │
 scripts, UI   ─▶│ /api/v1 (REST)            ──┐                     │
                 │                             ▼                     │
                 │        service layer (validation, audit) ──▶ Postgres
                 │                             │                     │
 Carrier ◀──────▶│ /carriers/<kind>/…  CarrierAdapter ◀─ bridge ─▶ ProviderAdapter ◀──▶ Provider
 (Twilio…)       │ webhooks + media WS                               │  (OpenAI Realtime, ElevenLabs…)
                 └───────────────────────────────────────────────────┘
```

## Core model

| Entity | Notes |
|---|---|
| Carrier connection | An account at a telephony carrier, driven by a carrier adapter (`twilio`, `test`). |
| Phone number | E.164 number + optional alias (e.g. "Frankfurt") on a carrier connection. |
| Conversation provider | A configured provider account, driven by a provider adapter (`openai_realtime`, `elevenlabs`, `test`). |
| Agent | Provider-neutral profile: instructions, greeting, language, voice hint, settings. |
| Mapping | **Many-to-many** agent ↔ provider link. Holds provider-specific `settings` and an optional `remote_agent_ref` (e.g. an ElevenLabs `agent_id` or an OpenAI stored prompt `pmpt_…`). |
| Inbound route | Per number: which agent answers, through which provider (+ optional task). |
| Call | Direction, combination used, status, timing, transcript, result. |
| Audit entry | Who (principal), via which interface (rest/mcp), what changed (field-level diff, secrets redacted). |

**Outbound:** choose from-number, destination, provider, agent and an optional task per call.
**Inbound:** the gateway looks up the called number's route and picks provider + agent.

### Compatibility checks (before any call or route change)

The check is generic. It uses only the adapter protocol: number enabled and voice-capable, carrier and provider support the direction, agent enabled,
mapping exists and is enabled, the provider's own `check_binding` rules pass (e.g. ElevenLabs requires `remote_agent_ref`),
both sides share a media format (e.g. `ws-stream:pcmu@8000`), credentials are configured, and the destination is valid E.164
and inside the allowed prefixes. Invalid combinations are rejected with machine-readable error codes; nothing is dialed or saved.

## Adapters

The core never imports a concrete carrier or provider. Adding one means writing a class against
[`app/adapters/base.py`](app/adapters/base.py) and registering it (or listing your module in `GATEWAY_ADAPTER_MODULES`):

* `CarrierAdapter`: `capabilities()`, `check_config()`, `place_call()`, `hangup()`, `attach_number()`, optional `build_router()` for webhooks/media; audio leg exposed as a `CarrierStream`.
* `ProviderAdapter`: `capabilities()`, `check_config()`, `check_binding()`, `open_session()` → `ProviderSession` yielding normalized events (`audio`, `clear`, `transcript`, `result`, `end`, `error`).

Built in:

| Kind | Type | Notes |
|---|---|---|
| `twilio` | carrier | REST dialing, signed webhooks, bidirectional Media Streams (G.711 µ-law 8 kHz). Can verify an existing number and point its Voice URL at the gateway. |
| `openai_realtime` | provider | Realtime API (GA) over WebSocket, `audio/pcmu` passthrough, barge-in with truncation, `report_call_result` + `end_call` tools. Agent runs from gateway instructions; optional `pmpt_…` stored prompt as `remote_agent_ref`. |
| `elevenlabs` | provider | ElevenLabs Agents WebSocket via signed URL; `remote_agent_ref` = ElevenLabs `agent_id`; call context as dynamic variables; optional overrides. The ElevenLabs agent must use `ulaw_8000` input and output. |
| `test` | both | In-process simulation with configurable capabilities (directions, media formats, required remote ref, outcomes) for tests and demos. |

## MCP tools

| Area | Tools (scope) |
|---|---|
| Numbers & carriers | `list_phone_numbers`, `get_phone_number`, `list_carrier_connections` (read) · `add_phone_number`, `update_phone_number`, `create_carrier_connection`, `update_carrier_connection` (config) |
| Providers & agents | `list_adapters`, `list_providers`, `list_agents`, `get_agent` (read) · `create_provider`, `update_provider`, `create_agent`, `update_agent` (config) |
| Mappings & routing | `list_mappings`, `get_inbound_route`, `validate_outbound_call`, `validate_inbound_route` (read) · `map_agent_to_provider`, `unmap_agent_from_provider`, `set_inbound_route` (config) |
| Calls | `get_call`, `list_calls` (read) · `start_call`, `hangup_call`, `simulate_inbound_call` (calls; simulation only for test carriers) |
| Audit | `list_audit_log` (read) |

Example prompt in ChatGPT: *"Route incoming calls on the Frankfurt number to the reception agent, use provider B and validate it."*
→ `set_inbound_route(number="Frankfurt", agent="reception", provider="B")` saves the route only if valid and returns it with the validation result.

## Security

* **Scopes:** `read`, `config`, `calls`, `admin`, enforced identically for REST and MCP.
* **Credentials:** bootstrap `GATEWAY_ADMIN_TOKEN`; API keys (`POST /api/v1/api-keys`, shown once, stored hashed);
  OAuth 2.1 for MCP clients (dynamic client registration, PKCE S256, refresh rotation). On the consent page the approver
  enters the approval password, picks scopes and their name, which becomes the audit principal (e.g. `Mehmet via ChatGPT`).
* **Secrets:** write-only. Pass `env:VAR_NAME` (recommended) or a literal (Fernet-encrypted with `GATEWAY_SECRET_KEY`).
  Responses and audit entries only show `{"source": "env", "ref": "...", "available": true}` or `********`. Credential-like
  keys in `config` are refused, and env references to `GATEWAY_*`, `DATABASE_URL`, `RENDER_*` are blocked.
* **Endpoint overrides** (`api_base`, `ws_url`, …) are disabled unless `GATEWAY_ALLOW_ENDPOINT_OVERRIDES=true`, so a
  `config`-scope principal cannot redirect provider credentials to another host.
* Twilio webhooks are signature-checked; media streams require a per-call one-time token.
* Optional `GATEWAY_OUTBOUND_ALLOWED_PREFIXES` (and per-carrier `allowed_destination_prefixes`) limit where calls can go.

## Deploy on Render

1. Push this repository to GitHub, then in Render choose **New → Blueprint** and select it (`render.yaml` creates the web service and Postgres).
2. Set `TWILIO_AUTH_TOKEN`, `OPENAI_API_KEY` and/or `ELEVENLABS_API_KEY` in the service environment.
3. Note the generated `GATEWAY_ADMIN_TOKEN`. MCP endpoint: `https://<service>.onrender.com/mcp`.
4. In ChatGPT (developer mode) add the MCP server URL with OAuth; approve with the admin token (or `GATEWAY_OAUTH_APPROVAL_PASSWORD`).

Use an always-on instance for real phone traffic (free instances sleep; Twilio webhooks would time out). Run one worker:
live media bridges are held in memory.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./gateway.db` | Postgres on Render (`postgres://` is accepted). |
| `PUBLIC_BASE_URL` | `RENDER_EXTERNAL_URL` | Public https base used in webhooks, media URLs and OAuth metadata. |
| `GATEWAY_SECRET_KEY` | (dev key) | Encrypts stored secrets. Required in production. |
| `GATEWAY_ADMIN_TOKEN` | – | Bootstrap admin bearer token. |
| `GATEWAY_OAUTH_APPROVAL_PASSWORD` | admin token | Password on the OAuth consent page. |
| `GATEWAY_OUTBOUND_ALLOWED_PREFIXES` | – | Comma-separated E.164 prefixes allowed for outbound calls. |
| `GATEWAY_MAX_CONCURRENT_CALLS` / `GATEWAY_MAX_CALL_SECONDS` | 10 / 1800 | Safety limits. |
| `GATEWAY_ALLOW_ENDPOINT_OVERRIDES` | false | Allow adapter endpoint overrides (tests, self-hosted providers). |
| `GATEWAY_ADAPTER_MODULES` | – | Extra modules that register adapters. |

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest                                   # SQLite
TEST_DATABASE_URL=postgres://… pytest    # same suite on Postgres
uvicorn app.main:create_app --factory --reload
```

The test suite runs the real app under uvicorn and covers: the many-to-many compatibility matrix and routing with test
adapters; the full MCP acceptance scenario with the official MCP SDK client (both the 2026-07-28 and the handshake-era
protocol) including persistence across a restart; scope enforcement, secret redaction and audit; the OAuth flow;
and wire-protocol tests of the Twilio, OpenAI Realtime and ElevenLabs adapters against protocol fakes (signed webhooks,
media stream, barge-in, tool calls, hangup, status callbacks).

`scripts/e2e_real.py` runs the end-to-end check against a deployed gateway with a real Twilio number and a real provider,
driven only through MCP.

## License

MIT
