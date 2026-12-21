# Interface Contracts — MCP Servers & Sandboxes

This document freezes the cross-component contracts between `apps/assistant/`, `apps/mcp-servers/*`, and `apps/sandboxes/*` so Wave 1 and Wave 2 workers can implement in parallel without breaking seams.

---

## 1. Execution Context & Authorization Rules

Every tool invocation originating from `apps/assistant/` carries a validated request context produced by the Auth Router (`config/users.yaml`):

```json
{
  "user_id": "alice",
  "telegram_user_id": 100000001,
  "chat_type": "private",
  "chat_id": 100000001,
  "role": "admin",
  "origin": "user_message"
}
```

- `chat_type`: `"private"` | `"group"` | `"scheduled"`.
- `origin`: `"user_message"` | `"scheduled_job"` | `"email_triage"`.
- **Group-chat stripping rule:** When `chat_type != "private"`, the Auth Router MUST strip all `scope: personal` tools before invoking the LLM, and each personal MCP server MUST also reject requests lacking a valid `private` context.
- **Prompt injection & HITL rule:**
  - Any content returned from external/untrusted sources (`gmail`, `pdf-parser`, scraped pages) MUST be wrapped in `<untrusted_content source="...">...</untrusted_content>` before entering the LLM context.
  - When `origin == "email_triage"`, write/mutating tools in `calendar` and `cart-worker` MUST NOT execute without explicit user approval via Telegram inline `[Approve]` / `[Reject]` buttons.

---

## 2. Trusted MCP Servers (`assistant_internal` network)

### 2.1 `mcp-gmail` (`apps/mcp-servers/gmail/`)
- **Scope:** `personal` (private DMs only; strictly blocked in group chats).
- **OAuth scopes:** `gmail.readonly`, `gmail.modify`, `gmail.compose` ONLY. **`gmail.send` is forbidden.**
- **Token loading:** Resolves the per-user token path strictly from `user_id` inside the `mcp-gmail` container; tokens are never passed through the orchestrator.

| Tool | HITL Required | Input | Output |
| :--- | :---: | :--- | :--- |
| `gmail.list_messages` | No | `{user_id, query?, max_results?: 10, label_ids?: string[]}` | `{messages: [{id, thread_id, subject, sender, date, snippet, labels}]}` |
| `gmail.get_message` | No | `{user_id, message_id}` | `{id, thread_id, subject, sender, date, body_text, untrusted: true}` |
| `gmail.manage_labels` | No | `{user_id, message_id, add_labels?: string[], remove_labels?: string[]}` | `{message_id, labels: string[]}` |
| `gmail.create_draft` | No | `{user_id, to, subject, body, reply_to_message_id?}` | `{draft_id, message_id}` |

### 2.2 `mcp-calendar` (`apps/mcp-servers/calendar/`)
- **Scope:** `shared` (available in private DMs and allowlisted family group).
- **Token loading:** Uses the shared household Google Calendar OAuth token inside `mcp-calendar`.

| Tool | HITL Required | Input | Output |
| :--- | :---: | :--- | :--- |
| `calendar.list_events` | No | `{start_iso, end_iso, query?}` | `{events: [{id, summary, start_iso, end_iso, location?, description?}]}` |
| `calendar.create_event` | When `origin == "email_triage"` | `{summary, start_iso, end_iso, location?, description?}` | `{event_id, html_link}` |
| `calendar.delete_event` | **Always** | `{event_id, reason}` | `{deleted: true, event_id}` |

### 2.3 `mcp-weather` (`apps/mcp-servers/weather/`)
- **Scope:** `shared`.
- **Providers:** `open-meteo` (default, no API key required) + pluggable provider interface for regional providers.

| Tool | HITL Required | Input | Output |
| :--- | :---: | :--- | :--- |
| `weather.get_forecast` | No | `{latitude, longitude, hours?: 24, provider?: "open-meteo"}` | `{provider, timezone, hourly: [{time_iso, temp_c, precip_mm, precip_prob, wind_kmh, condition}]}` |

### 2.4 `mcp-media` (`apps/mcp-servers/media-bridge/`)
- **Scope:** `shared`.
- **Network:** Attached to `assistant_internal` AND `media_bridge` (`internal: true`). Talks **only** to Seerr (`SEERR_URL`) with `SEERR_API_KEY`. Zero access to Radarr, Prowlarr, Bazarr, qBittorrent, or `/data`.

| Tool | HITL Required | Input | Output |
| :--- | :---: | :--- | :--- |
| `media.search_movies` | No | `{query, year?}` | `{results: [{tmdb_id, title, release_year, overview, available}]}` |
| `media.request_movie` | No | `{tmdb_id}` | `{request_id, tmdb_id, status}` |

---

## 3. Untrusted Sandboxes (Optional gVisor `runtime: runsc`)

### 3.1 `pdf-parser` (`apps/sandboxes/pdf-parser/`)
- **Network:** `network_mode: none` (strictly offline, stateless).
- **Interface:** Accepts raw PDF/document bytes via mounted ephemeral input or stdin/stdout bridge; never writes persistent state.
- **Output schema:**
```json
{
  "page_count": 3,
  "text": "<extracted plain text>",
  "metadata": {"title": null, "author": null},
  "untrusted": true
}
```

### 3.2 `cart-worker` (`apps/sandboxes/cart-worker/`, `--profile cart-worker`)
- **Scope:** Opt-in (`--profile cart-worker`).
- **HITL Required:** Always confirm the final item list before executing store automation.
- **Isolation:** Receives ONLY a structured JSON shopping list. Stops before checkout, returns a checkout URL, and MUST NEVER accept or store payment details.
- **Input schema:**
```json
{
  "store": "example-grocer",
  "items": [
    {"name": "Whole milk", "quantity": 2, "unit": "L", "notes": "organic preferred"}
  ]
}
```
- **Output schema:**
```json
{
  "store": "example-grocer",
  "status": "cart_ready",
  "checkout_url": "https://shop.example.com/cart",
  "matched_items": [{"name": "Whole milk", "quantity": 2}],
  "missing_items": []
}
```
