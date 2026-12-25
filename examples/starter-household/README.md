# Starter Household Pack

This directory contains a generic, copyable starter pack for **tea-agent** with sample user/group allowlists, scheduled jobs, and Living Skills. All values are safe placeholders with no personal or regional data.

## Quick Setup

1. **Copy configuration templates** into the gitignored local `config/` directory (never commit `config/users.yaml` or `config/schedules.yaml`):

   ```bash
   cp examples/starter-household/users.example.yaml config/users.yaml
   cp examples/starter-household/schedules.example.yaml config/schedules.yaml
   ```

   Edit `config/users.yaml` with real Telegram user and group IDs, and adjust `timezone`, cron expressions, and `target_chat_id` in `config/schedules.yaml`.

2. **Copy starter Living Skills** into `${DATA_DIR}/skills/` (defaults to `/data/skills`):

   ```bash
   mkdir -p "${DATA_DIR:-/data}/skills"
   cp -r examples/starter-household/skills/. "${DATA_DIR:-/data}/skills/"
   ```

   Ensure the assistant container's non-root user (`ASSISTANT_UID:ASSISTANT_GID`, default `10001:10001`) can read `${DATA_DIR}/skills/`. You can also run `make init` (or `python3 scripts/setup.py --copy-starter-skills`) to automate initial setup.

## Included Files

| File | Purpose |
| :--- | :--- |
| `users.example.yaml` | Allowlisted private DM users (`personal`, `shared`) and a shared household group (`shared` only) |
| `schedules.example.yaml` | Sample weekday morning weather brief and weekly curated bookstore check |
| `skills/morning_weather.md` | Generic outdoor clothing, layering, and weather gear guidance |
| `skills/grocery_store_mapping.yaml` | Generic store routing (`example-grocer`, `local-market`, `neighborhood-pharmacy`) and shopping rules |
| `skills/curated_bookstores.yaml` | Generic bookstore watchlist (`https://books.example.com`) for periodic new-arrival checks |
| `skills/meal_planning.md` | Generic 1-week household meal-planning and grocery-list workflow |

## Security Notes

- Group chats and scheduled jobs automatically strip all `personal`-scoped tools (such as Gmail). Never add `personal` to a group's `allowed_scopes`.
- If you enable the opt-in `--profile cart-worker` sandbox, every cart run requires explicit human confirmation, stops before checkout, and never handles payment credentials.
