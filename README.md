<p align="center">
  <img src="docs/assets/hero-banner.jpg" alt="tea-agent — steaming cup of green tea beside a home mini-server with household automation icons" width="100%">
</p>

<h1 align="center">tea-agent</h1>

<p align="center">
  <em>Have a cup of tea while the agent handles the household chores.</em>
</p>

<p align="center">
  <a href="https://github.com/dzholmukhanov/tea-agent/actions/workflows/ci.yml"><img src="https://github.com/dzholmukhanov/tea-agent/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/dzholmukhanov/tea-agent/actions/workflows/docker-publish.yml"><img src="https://github.com/dzholmukhanov/tea-agent/actions/workflows/docker-publish.yml/badge.svg" alt="Docker Build &amp; Publish"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT License"></a>
</p>

**tea-agent** is a self-hosted, privacy-first household assistant and local 4K media stack deployed via hardened, modular Docker Compose profiles.

## Modular Compose Profiles

Run only the stacks you need from the root `docker-compose.yml`:

| Profile | Services | Purpose |
| :--- | :--- | :--- |
| `--profile assistant` | `assistant`, `mcp-gmail`, `mcp-calendar`, `mcp-weather`, `mcp-media`, `pdf-parser` | Telegram household assistant, LangGraph orchestrator, APScheduler, trusted MCP servers, and offline PDF parser |
| `--profile media` | `jellyfin`, `seerr`, `radarr`, `recyclarr`, `prowlarr`, `bazarr`, `gluetun`, `qbittorrent` | Local 4K media acquisition and streaming stack (`stacks/media/compose.yml`) |
| `--profile cart-worker` | `cart-worker` | Opt-in Playwright browser sandbox for structured shopping-cart preparation (stops before checkout) |

## Architecture Summary

<p align="center">
  <img src="docs/assets/architecture-overview.jpg" alt="Isolated Household Assistant and 4K Media stacks connected only by a single secure media_bridge conduit" width="90%">
</p>

```mermaid
flowchart LR
    subgraph Assistant["--profile assistant (UID 10001)"]
        TG["Telegram Gateway & Auth Router"]
        ORCH["LangGraph Orchestrator & Scheduler"]
        subgraph Internal["assistant_internal (internal: true)"]
            GMAIL["mcp-gmail\n(Per-User OAuth, Drafts Only)"]
            CAL["mcp-calendar\n(Shared Calendar, HITL)"]
            WX["mcp-weather\n(Open-Meteo + Plugins)"]
            MEDIA_MCP["mcp-media\n(Seerr Client Only)"]
        end
        PDF["pdf-parser\n(network_mode: none)"]
        CART["cart-worker\n(--profile cart-worker, Pre-Checkout)"]
        TG --> ORCH
        ORCH --> GMAIL & CAL & WX & MEDIA_MCP
        ORCH -.-> PDF & CART
    end

    subgraph Media["--profile media (UID 10002)"]
        SEERR["Seerr\n(Requests UI & API)"]
        RADARR["Radarr + Recyclarr + Prowlarr + Bazarr"]
        VPN["Gluetun VPN -> qBittorrent"]
        JF["Jellyfin\n(/data/media:ro)"]
        SEERR --> RADARR --> VPN
        RADARR --> JF
    end

    MEDIA_MCP ==>|"media_bridge (internal: true)"| SEERR
```

- **Core Assistant (`apps/assistant/`):** Telegram gateway, allowlist `AuthRouter` (`config/users.yaml`), LangGraph orchestrator, APScheduler (`config/schedules.yaml`), and a path-guarded Living Skills loader reading `${DATA_DIR}/skills`.
- **Trusted MCP Servers (`apps/mcp-servers/`):**
  - `mcp-gmail` — Per-user isolated Gmail server (private DMs only; drafts only).
  - `mcp-calendar` — Shared household Google Calendar server.
  - `mcp-weather` — Forecast server using Open-Meteo by default with a pluggable provider registry.
  - `mcp-media` — Scoped Seerr REST API client connected exclusively over `media_bridge`.
- **Untrusted Sandboxes (`apps/sandboxes/`):**
  - `pdf-parser` — Stateless PDF text extractor running completely offline (`network_mode: none`).
  - `cart-worker` — Opt-in browser automation worker with pluggable store recipes; accepts only a structured item list, stops before checkout, returns a checkout URL, and rejects payment fields.
- **Media Stack (`stacks/media/`):** Self-contained 4K stack with Recyclarr quality profiles, Jellyfin streaming (read-only media mount), and qBittorrent confined to the Gluetun VPN network namespace.

## Security Invariants

Every container and configuration change is guarded by `tests/test_invariants.py` and `gitleaks`:

- **Zero host socket or privileged containers:** No Docker socket mounts and no `privileged: true` anywhere.
- **Hardened non-root containers:** Distinct non-root UIDs/GIDs for Assistant (`ASSISTANT_UID=10001`) vs. Media (`MEDIA_UID=10002`), with `cap_drop: [ALL]` and `security_opt: [no-new-privileges:true]` on every service.
- **Optional gVisor isolation:** Untrusted services (`pdf-parser`, `cart-worker`, `qbittorrent`) support `UNTRUSTED_RUNTIME=runsc`.
- **Strict network segmentation:** `assistant_internal` and `media_bridge` are `internal: true`; `media_bridge` connects **only** `mcp-media` to `seerr`; `pdf-parser` uses `network_mode: none`; `qbittorrent` uses `network_mode: service:gluetun`.
- **Per-user token & scope isolation:** Personal OAuth tokens live exclusively inside `mcp-gmail` (strictly limited to `gmail.readonly`, `gmail.modify`, and `gmail.compose` — send permission is forbidden). Group chats and scheduled jobs automatically strip all `personal`-scoped tools.
- **Direct LLM calls only:** Uses official Anthropic, OpenAI, Google, or local Ollama SDKs with `LANGSMITH_TRACING=false` and `LANGSMITH_GATEWAY=""` by default.
- **Prompt-injection defense & HITL:** External content (emails, PDFs, web pages) is fenced in `<untrusted_content>` tags. Email-triggered calendar mutations, all calendar deletions, and all shopping-cart runs require explicit human approval via Telegram inline `[Approve]` / `[Reject]` buttons.

## Quickstart

For full bare-metal host preparation (OS/LVM partitioning, Docker Engine, `/data` UID ownership, Intel Quick Sync, optional gVisor, Media Stack SSH-tunnel wiring, and Google OAuth), see the **[Host Deployment Guide](docs/deployment.md)**.

1. **Initialize local configuration** (creates `.env` with `0600` permissions, `config/users.yaml`, `config/schedules.yaml`, and `0700` token directories):

   ```bash
   make init
   ```

   Or start from the generic templates in [`examples/starter-household/`](examples/starter-household/README.md).

2. **Start the desired profile(s):**

   ```bash
   make up-assistant   # Assistant + trusted MCP servers + offline pdf-parser
   make up-media       # Local 4K media stack
   make up-all         # Assistant + media + opt-in cart-worker
   make down           # Stop all profiles
   ```

   For optional Intel Quick Sync hardware transcoding on Jellyfin, layer `compose.intel-quicksync.yml` (`docker compose -f docker-compose.yml -f compose.intel-quicksync.yml --profile media up -d` — see [docs/deployment.md](docs/deployment.md#2-base-hardening-docker-engine--hardware-transcoding-gids)).

## Verification

```bash
make test-invariants   # Hard security & architecture invariant checks
make test              # Full unit and end-to-end integration test suite
make lint              # Ruff lint and format checks
make security-check    # Gitleaks secret & policy scan (.gitleaks.toml)
```

## Documentation & Licensing

- [docs/deployment.md](docs/deployment.md) — End-to-end bare-metal host setup, `/data` provisioning, Media stack wiring, and smoke tests
- [docs/credentials-guide.md](docs/credentials-guide.md) — Beginner-friendly walkthrough for creating VPN, Telegram, LLM, Radarr/Seerr, and Google OAuth keys
- [AGENTS.md](AGENTS.md) — Hard security & architecture invariants and contributor workflow rules
- [ROADMAP.md](ROADMAP.md) — Milestone waves and implementation status
- [docs/contracts/mcp-tools.md](docs/contracts/mcp-tools.md) — Frozen MCP tool and sandbox interface contracts
- [examples/starter-household/README.md](examples/starter-household/README.md) — Copyable generic starter pack (configs & Living Skills)
- [LICENSE](LICENSE) — MIT License
- [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) — Upstream container image and runtime library license attributions
