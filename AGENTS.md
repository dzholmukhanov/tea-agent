# AGENTS.md — Guardrails for Coding Agents & Swarms

This repository implements **tea-agent**, a self-hosted, privacy-first household assistant and local 4K media stack. Every human contributor, coding agent, and swarm worker MUST obey the invariants below. Never weaken or bypass an invariant to work around a bug.

---

## 1. Hard Security & Architecture Invariants

These rules are enforced both by code review and automatically by `tests/test_invariants.py` and `gitleaks`.

1. **No `docker.sock`:** Never mount `/var/run/docker.sock` into any container.
2. **No `gmail.send`:** Gmail OAuth scopes are strictly limited to:
   - `https://www.googleapis.com/auth/gmail.readonly`
   - `https://www.googleapis.com/auth/gmail.modify`
   - `https://www.googleapis.com/auth/gmail.compose` (drafts only)
   Never request or reference `gmail.send`.
3. **Per-User Token Isolation:**
   - Personal OAuth tokens live exclusively inside trusted MCP containers (`apps/mcp-servers/gmail/`).
   - Group chats MUST automatically strip all personal-scoped tools (such as Gmail). Personal tools are allowed in allowlisted private DMs only.
4. **Strict Network Boundaries:**
   - `assistant_internal` (`internal: true`): Orchestrator, DB, and trusted MCP servers (`gmail`, `calendar`, `weather`).
   - `media_bridge` (`internal: true`): Connects **only** `mcp-media` to `seerr`. The assistant stack has zero network or volume access to Radarr, Prowlarr, Bazarr, qBittorrent, or `/data`.
   - `pdf-parser` MUST run with `network_mode: none`.
   - `qbittorrent` MUST run exclusively inside `network_mode: service:gluetun`.
5. **Container Hardening:**
   - Every service runs as a non-root UID/GID, with distinct UIDs for the Assistant stack (`ASSISTANT_UID`, default `10001`) vs. the Media stack (`MEDIA_UID`, default `10002`). The sole exception is `gluetun`, which initializes `/etc/resolv.conf`, WireGuard, and `iptables` as container root with only `NET_ADMIN` while mapping `/gluetun` file ownership via `PUID`/`PGID` (`MEDIA_UID`/`MEDIA_GID`).
   - Every service MUST set `cap_drop: [ALL]` and `security_opt: [no-new-privileges:true]`.
   - Untrusted containers (`cart-worker`, `pdf-parser`, `qbittorrent`) MUST support an optional gVisor runtime (`runtime: ${UNTRUSTED_RUNTIME:-runc}`).
6. **Direct LLM Calls Only:**
   - Use official provider SDKs (`langchain-google-genai`, `langchain-anthropic`, `langchain-openai`, supporting local Ollama via `base_url`).
   - `LANGSMITH_TRACING` and `LANGSMITH_GATEWAY` stay disabled by default.
7. **No Secrets or Personal Data in Git:**
   - `.env`, `config/users.yaml`, `config/schedules.yaml`, OAuth token files, browser cookie directories, `/data/skills/`, and any personal specification files MUST remain gitignored and never appear in commits.
   - Public examples and documentation must use generic placeholders only.
8. **Prompt Injection Defense & Human-in-the-Loop (HITL):**
   - Wrap untrusted external content (emails, web pages, parsed PDFs) in explicit untrusted-data delimiters before passing to an LLM.
   - Email triage MUST NOT invoke Calendar write/delete or Cart tools without explicit human approval (e.g., inline `[Approve]` / `[Reject]` confirmation).
   - `cart-worker` receives only a structured item list, stops before checkout, returns a checkout URL, and never handles payment credentials.

---

## 2. Repository Layout & Ownership Boundaries

When working in a swarm, assign disjoint paths per worker to avoid merge conflicts:

| Path | Responsibility |
| :--- | :--- |
| `docker-compose.yml`, `compose.*.yml` | Root Compose entry point, networks, profiles, hardware overrides |
| `docs/contracts/` | Frozen cross-component interfaces (MCP tools, config schemas) |
| `apps/assistant/` | Telegram gateway, auth router, LangGraph orchestrator, APScheduler |
| `apps/mcp-servers/gmail/` | Per-user isolated Gmail MCP server (drafts only) |
| `apps/mcp-servers/calendar/` | Shared Google Calendar MCP server |
| `apps/mcp-servers/weather/` | Weather MCP server (Open-Meteo default + pluggable providers) |
| `apps/mcp-servers/media-bridge/` | Scoped Seerr REST API MCP server |
| `apps/sandboxes/pdf-parser/` | Stateless file/PDF parser (`network_mode: none`) |
| `apps/sandboxes/cart-worker/` | Opt-in browser cart worker with pluggable store recipes |
| `stacks/media/` | Media Compose stack + Recyclarr 4K Wi-Fi quality profile |
| `examples/` | Generic, copyable starter packs (no personal data) |
| `scripts/` | Interactive onboarding (`setup.py`) and maintenance utilities |
| `tests/` | Invariant checks, unit tests, and integration tests |

---

## 3. Git, Milestone & Swarm Workflow Rules

- **Never commit directly to `main`** and **never push to `origin`** without explicit user approval.
- **One branch / isolated workspace per worker.** Workers may make WIP commits on their own branch; the coordinator integrates completed work via **squash-merge** so `main` retains one clean commit per logical feature or milestone.
- **Freeze contracts before editing:** If a worker needs to change an interface in `docs/contracts/` or `config/*.example.yaml`, coordinate on the board first and update tests in the same milestone.
- **Verifier gate before user review:** Every milestone must pass:
  1. `make test-invariants` (`tests/test_invariants.py`)
  2. Unit/integration tests (`make test`)
  3. Linter (`make lint`)
  4. Secret scan (`make security-check` / `gitleaks`)
- **Stop at milestone boundaries:** Present a concise review packet (decisions, invariant checklist, test output, diff summary) and wait for approval before merging to `main` or starting the next wave.
