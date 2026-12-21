# tea-agent

*Have a cup of tea while the agent handles the household chores.*

A self-hosted, privacy-first household assistant and local 4K media stack deployed via hardened Docker Compose profiles (`--profile assistant`, `--profile media`, `--profile cart-worker`).

## Documentation

- [AGENTS.md](AGENTS.md) — Hard security & architecture invariants and swarm workflow rules
- [ROADMAP.md](ROADMAP.md) — Milestone waves and implementation status
- [docs/contracts/mcp-tools.md](docs/contracts/mcp-tools.md) — Frozen MCP tool & sandbox interface contracts

## Verification

```bash
make test-invariants
```
