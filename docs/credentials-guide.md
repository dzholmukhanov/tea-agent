# Credentials & Keys Setup Guide

This guide walks through **where to get every key, token, and ID** needed for **tea-agent**, written for folks who don't set up APIs or VPNs every day.

> **You don't need all of these!** Every key stays private on your server in `.env` or `config/tokens/` (both are gitignored and never uploaded to GitHub). Follow **only** the sections for the stack(s) you plan to run.

---

## Quick Overview: Which Keys Do I Need?

| What you want to run | Keys you need | Can leave blank |
| :--- | :--- | :--- |
| **Media Stack only** (`--profile media`) | WireGuard VPN keys (for qBittorrent), `RENDER_GID`/`VIDEO_GID` (if Intel iGPU), then `RADARR_API_KEY` after first boot | Telegram, LLM keys, Google OAuth, `SEERR_API_KEY` |
| **Jellyfin only** (your own local movies, no torrenting) | `RENDER_GID`/`VIDEO_GID` (if Intel iGPU) | Everything else |
| **Assistant Stack** (`--profile assistant`) | `TELEGRAM_BOT_TOKEN`, **one** LLM API key (or Ollama), Telegram user/group IDs | Google OAuth (optional), VPN keys, `RADARR_API_KEY` |
| **Assistant + Media together** | Both rows above + `SEERR_API_KEY` | Any LLM providers you aren't using |

---

## Part 1: Media Stack Keys (`--profile media`)

### 1. WireGuard VPN Credentials (for qBittorrent)

**Why you need this:** In **tea-agent**, qBittorrent is locked behind a VPN container (`gluetun`) as a built-in kill-switch so torrent traffic never leaks your home IP address. Without valid VPN credentials, qBittorrent will refuse to start.

> **Common confusion:** *WireGuard* itself (`wireguard.com`) is free open-source tunnel software (already built into Gluetun), **not** a VPN service with servers. To mask your home IP, you need an account with a VPN provider that supports WireGuard and P2P/torrenting.
> - **Don't want a VPN?** Skip qBittorrent and run only Jellyfin for movies you already own locally: `docker compose -f docker-compose.yml -f compose.intel-quicksync.yml --profile media up -d jellyfin`.

#### Recommended providers for Gluetun
- **Mullvad** (`mullvad`) — Flat ~€5/month pay-as-you-go with no auto-renew and no email required. Easiest option if you just want to try the stack for a month.
- **Proton VPN Plus** (`protonvpn`) — Supports WireGuard + port forwarding (faster torrent peer connections). *(Note: Proton's free plan blocks P2P/torrenting.)*
- **AirVPN** (`airvpn`) — Budget-friendly with WireGuard + static port forwarding.

#### How to get the keys from your VPN provider
1. Sign into your VPN provider's website and look for **WireGuard configuration** (often under *Downloads*, *Manual setup*, or *Devices*):
   - **Mullvad:** Go to **Account → WireGuard configuration** → pick **Linux** → click **Generate key** → pick a country/city → click **Download file**.
   - **Proton VPN:** Go to **Downloads → WireGuard configuration** → choose **Router / Linux** → turn on **P2P** (and NAT-PMP if desired) → pick a server → click **Create** and **Download**.
   - **AirVPN:** Go to **Client Area → Config Generator** → select **Linux** → **WireGuard** → pick a country → click **Generate**.
2. Open the downloaded `.conf` file in any plain text editor. It will look roughly like this:
   ```ini
   [Interface]
   PrivateKey = <LONG_BASE64_KEY_ENDING_IN_EQUALS>
   Address = 10.x.x.x/32,fc00:xxxx::x/128
   DNS = ...
   ```
3. Copy those values **from the `[Interface]` section** (never `[Peer] PublicKey`) into `.env`:
   ```dotenv
   VPN_SERVICE_PROVIDER=mullvad          # or protonvpn, airvpn, ivpn, surfshark, etc.
   VPN_TYPE=wireguard
   WIREGUARD_PRIVATE_KEY=<paste the PrivateKey value from the .conf file>
   WIREGUARD_ADDRESSES=<paste ONLY the IPv4 Address, e.g. 10.x.x.x/32>
   VPN_SERVER_COUNTRIES=Netherlands      # country where you want torrent traffic to exit
   ```
   *(Notes: If `Address` lists both IPv4 and IPv6 after a comma, paste only the IPv4 `10.x.x.x/32` part. On Mullvad, your account must have active paid time for handshakes to succeed, and the key shown on Mullvad's **Devices** page is the **public** key — it is supposed to look different from `PrivateKey` in `.conf`.)*

---

### 2. Intel Quick Sync Group IDs (`RENDER_GID` and `VIDEO_GID`)

Only needed if your server has an Intel integrated GPU and you plan to start the Media stack with `make up-media-quicksync`. `make init` auto-detects these on Linux hosts when `/dev/dri/renderD128` is present (if you don't have an Intel iGPU and use `make up-media`, you can ignore them).

Run these two commands on your Linux server over SSH:

```bash
stat -c '%g' /dev/dri/renderD128   # Prints a number like 109 or 993 -> use for RENDER_GID
getent group video                 # Prints video:x:44:... -> use the number (44) for VIDEO_GID
```

Put those two numbers into `.env`:

```dotenv
RENDER_GID=<number from first command>
VIDEO_GID=<number from second command>
LIBVA_DRIVER_NAME=iHD
```

---

### 3. Radarr & Seerr API Keys (Fill **After** Starting the Media Stack)

**Leave `RADARR_API_KEY` and `SEERR_API_KEY` blank before your first start.** These apps create their own API keys the first time they boot:

1. Start the Media stack (`make up-media-quicksync` or `make up-media`) and open the SSH tunnel from [Step 5 of the Deployment Guide](deployment.md#5-start--wire-the-media-stack---profile-media).
2. **`RADARR_API_KEY`:** Open Radarr at `http://localhost:7878` → **Settings → General → Security → API Key** → copy it into `.env` as `RADARR_API_KEY=<key>`, then reload Recyclarr and sync immediately:
   ```bash
   make recyclarr-sync
   ```
3. **`SEERR_API_KEY`:** *(Only needed once you connect the Assistant stack.)* Open Seerr at `http://localhost:5055` → **Settings → General → API Key** → copy it into `.env` as `SEERR_API_KEY=<key>`.

---

## Part 2: Assistant Stack Keys (`--profile assistant`)

Skip this entire section if you are only running the Media stack for now.

### 1. Telegram Bot Token (`TELEGRAM_BOT_TOKEN`) & Chat IDs

#### Create your bot
1. Open Telegram and start a chat with **@BotFather** (look for the blue verified checkmark).
2. Send `/newbot`.
3. Choose a display name (e.g., `My Household Assistant`) and a username ending in `bot` (e.g., `my_tea_household_bot`).
4. BotFather replies with an HTTP API token. Paste it into `.env`:
   ```dotenv
   TELEGRAM_BOT_TOKEN=<paste token from BotFather>
   ```
5. **Allow the bot to read your household group chat:** Still in `@BotFather`, send `/mybots` → pick your bot → **Bot Settings → Group Privacy → Turn off**.

#### Find your numeric Telegram IDs (for `config/users.yaml`)
- **Your personal Telegram user ID:** Message **@userinfobot** (or **@RawDataBot**) on Telegram — it replies with your positive numeric ID (e.g., `123456789`). Put that in `config/users.yaml` under `telegram_user_id`.
- **Your household group chat ID:** Create a Telegram group, add your bot and household members, then add **@RawDataBot** briefly (or send a message and inspect `https://api.telegram.org/bot<YOUR_BOT_TOKEN>/getUpdates` in a browser) to read the group's negative ID (usually starts with `-100...`). Put that in `config/users.yaml` under `groups[].id` and in `config/schedules.yaml` under `target_chat_id`, then remove `@RawDataBot` from the group.

---

### 2. AI Model API Key (Pick **One** Provider)

**tea-agent** talks directly to your chosen AI provider (no middleman gateways). Pick **one**, set `LLM_PROVIDER` in `.env`, and fill only that provider's key:

| Provider | Set `LLM_PROVIDER=` | Where to create an API key | `.env` variable to fill |
| :--- | :--- | :--- | :--- |
| **Anthropic (Claude)** | `anthropic` | https://console.anthropic.com/ → **API Keys → Create Key** (requires adding a few dollars of prepaid API credit under *Billing*) | `ANTHROPIC_API_KEY=<key>` |
| **OpenAI (GPT)** | `openai` | https://platform.openai.com/api-keys → **Create new secret key** (requires prepaid API credit under *Billing*) | `OPENAI_API_KEY=<key>` |
| **Google (Gemini)** | `google` | https://aistudio.google.com/apikey → **Create API key** (free tier available for light personal use) | `GOOGLE_API_KEY=<key>` |
| **Local Ollama** | `ollama` | Run [Ollama](https://ollama.com/) locally on your host (no API key or cloud billing needed) | `OLLAMA_BASE_URL=http://host.docker.internal:11434/v1` |

*(Optional: set `LLM_MODEL=` to override the default model for your chosen provider, or leave it blank to use the built-in default.)*

---

### 3. Optional: Google Account OAuth Tokens (Gmail & Calendar)

**You can skip this if you don't need email triage or Google Calendar.** Everything else (Telegram, AI chat, Weather, Movie requests, Living Skills) works without it.

**Why a Google Cloud project is needed:** Google does not allow self-hosted apps to connect to Gmail or Calendar using just a Google password or App Password. Instead, you create your own **free** OAuth Client ID (no credit card or billing required) so your server talks directly to Google without any third-party app in the middle.

#### Step A: Create a free Google OAuth Client ID (~3 minutes)
1. Sign in to https://console.cloud.google.com with your Google account (skip any billing prompts).
2. Click the project dropdown at the top → **New Project** → name it `tea-agent` → **Create** (then select it).
3. In the left menu, go to **APIs & Services → Library**:
   - Search **Gmail API** → click **Enable**.
   - Search **Google Calendar API** → click **Enable**.
4. Go to **Google Auth Platform → Audience** (or **APIs & Services → OAuth consent screen**):
   - Choose **External** → enter an app name (`tea-agent`) and your email.
   - Under **Test users**, add every household member's `@gmail.com` address that will connect.
   - *(Good to know: While an External app stays in **Testing** mode, Google expires refresh tokens every **7 days**. To avoid re-authorizing weekly, click **Publish app** — since it's only for yourself, you'll just click through Google's one-time "App isn't verified → Advanced → Continue" warning.)*
5. Go to **Google Auth Platform → Clients** (or **APIs & Services → Credentials**) → **Create OAuth client ID**:
   - Application type: **Web application**
   - Under **Authorized redirect URIs**, add: `http://127.0.0.1:8085/callback`
   - Click **Create** and copy the **Client ID** and **Client Secret**.

#### Step B: Generate consent URLs & save the token files
1. On your server, run:
   ```bash
   make oauth OAUTH_ARGS="--client-id <YOUR_GOOGLE_CLIENT_ID>"
   ```
   This prints one Gmail consent URL per user in `config/users.yaml` (strictly read, label-modify, and drafts only — **never** send-mail permission) plus one URL for the shared Google Calendar.
2. Open each printed URL in a browser, approve access, and copy the `code=...` parameter from the redirected `http://127.0.0.1:8085/callback?code=...` address bar.
3. Exchange that code for a token JSON using Google's token endpoint:
   ```bash
   curl -s -X POST https://oauth2.googleapis.com/token \
     -d "code=<CODE_FROM_BROWSER>" \
     -d "client_id=<YOUR_GOOGLE_CLIENT_ID>" \
     -d "client_secret=<YOUR_GOOGLE_CLIENT_SECRET>" \
     -d "redirect_uri=http://127.0.0.1:8085/callback" \
     -d "grant_type=authorization_code"
   ```
4. Save each token JSON with `client_id`, `client_secret`, and `token_uri` included to the exact path printed by `make oauth`:
   - Gmail (per user): `config/tokens/gmail/<user_id>_gmail.json`
   - Calendar (shared): `config/tokens/calendar/calendar.json`

   Example file shape:
   ```json
   {
     "token": "<access_token from response>",
     "refresh_token": "<refresh_token from response>",
     "token_uri": "https://oauth2.googleapis.com/token",
     "client_id": "<YOUR_GOOGLE_CLIENT_ID>",
     "client_secret": "<YOUR_GOOGLE_CLIENT_SECRET>",
     "scopes": [
       "https://www.googleapis.com/auth/gmail.readonly",
       "https://www.googleapis.com/auth/gmail.modify",
       "https://www.googleapis.com/auth/gmail.compose"
     ]
   }
   ```
   *(For `calendar.json`, set `"scopes": ["https://www.googleapis.com/auth/calendar"]`.)*
5. Lock file permissions and verify:
   ```bash
   chmod 600 config/tokens/gmail/*.json config/tokens/calendar/*.json
   make check
   ```

---

## Final Check

After filling in `.env` (and any optional token files), run:

```bash
make check
```

This checks file permissions (`0600` on `.env`, `0700` on token directories), config syntax, and security invariants without connecting to the internet or exposing your secrets. Never share or commit `.env`, `config/users.yaml`, `config/schedules.yaml`, or `config/tokens/` to Git.
