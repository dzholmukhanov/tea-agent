# Roadmap

Development is organized into gated waves. Each wave is reviewed, verified against [AGENTS.md](AGENTS.md), and squash-merged into `main` as clean logical commits.

## Wave 0 — Foundation, Contracts & Guardrails *(complete)*
- [x] Public repository setup and `.gitignore` hygiene
- [x] `AGENTS.md` hard security and architecture invariants
- [x] `.gitleaks.toml` and `.pre-commit-config.yaml` secret protection
- [x] Root `docker-compose.yml` networks, profiles, and hardening anchors
- [x] `.env.example`, `Makefile`, and `pyproject.toml`
- [x] Shared interface contracts (`docs/contracts/mcp-tools.md`, `config/*.example.yaml`)
- [x] Automated invariant test suite (`tests/test_invariants.py`)

## Wave 1 — Core Stacks & Trusted MCP Servers *(complete)*
- [x] **Media Stack (`--profile media`):** `stacks/media/compose.yml`, `compose.intel-quicksync.yml`, and `stacks/media/recyclarr/` 4K Wi-Fi profile
- [x] **Core Assistant (`--profile assistant`):** `apps/assistant/` (Telegram gateway, `users.yaml` auth router, LangGraph orchestrator, `schedules.yaml` APScheduler, HITL approval flow)
- [x] **Trusted MCP Servers:**
  - [x] `apps/mcp-servers/gmail/` (per-user OAuth isolation, no `gmail.send`)
  - [x] `apps/mcp-servers/calendar/` (shared calendar)
  - [x] `apps/mcp-servers/weather/` (Open-Meteo default + pluggable provider interface)
  - [x] `apps/mcp-servers/media-bridge/` (scoped Seerr REST client over `media_bridge`)

## Wave 2 — Untrusted Sandboxes & Integration *(complete)*
- [x] `apps/sandboxes/pdf-parser/` (`network_mode: none`, untrusted text delimiter contract)
- [x] `apps/sandboxes/cart-worker/` (`--profile cart-worker`, pluggable store recipe interface, pre-checkout stop)
- [x] End-to-end integration tests for auth isolation, group-chat tool stripping, HITL gates, and `media_bridge` scoping

## Wave 3 — Onboarding, Examples & CI/CD *(complete)*
- [x] `examples/starter-household/` generic starter pack (users, schedules, sample skills)
- [x] `scripts/setup.py` (`make init` interactive onboarding & OAuth helper)
- [x] `.github/workflows/` CI (invariant tests, unit tests, lint, `gitleaks`, multi-arch `amd64`/`arm64` GHCR image builds)
- [x] `LICENSE` and `THIRD_PARTY_LICENSES.md`
