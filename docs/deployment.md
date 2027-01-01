# Bare-Metal Host Deployment Guide

This is the **primary setup reference** for deploying **tea-agent** on a dedicated Linux server—follow Steps 1–7 in order. The `make` targets below are thin shortcuts wrapping `scripts/setup.py` and `docker compose`.

---

## 1. Host OS & Storage Partitioning

1. **Install Ubuntu Server 24.04 LTS** (or Debian 12) with **OpenSSH Server** enabled.
   - Skip snap-based Docker during OS installation so you can install the official Docker Engine below.
   - In BIOS/UEFI, enable **Power On after power loss** and ensure Intel iGPU is enabled if using hardware transcoding.
2. **Split OS and Media Storage with LVM:**
   - Give `/` (OS + Docker images) ~120–160 GiB (`ubuntu-lv`).
   - Create a dedicated logical volume mounted at **`/data`** (`data-lv`, `ext4`) for the remaining space so torrent downloads can never fill the root OS filesystem.
   - *(Later, to expand storage with a second SSD, mount the new drive at `/data` and migrate existing files with `rsync -aH` to preserve atomic hardlinks.)*
3. **Network:**
   - Connect via **Gigabit Ethernet** (or 5 GHz Wi-Fi with the appropriate Netplan `regulatory-domain` and `band: 5GHz`).
   - Reserve a **static local IP** for the host via DHCP reservation in your router (e.g. `192.168.1.50`).

---

## 2. Base Hardening, Docker Engine & Hardware Transcoding GIDs

SSH into the host (`ssh <user>@<host-ip>`) and install base packages, firewall rules, and Docker Engine:

```bash
df -h / /data

sudo apt update && sudo apt upgrade -y
sudo apt install -y ca-certificates curl git gnupg make ufw python3-yaml

# Allow only SSH and Jellyfin on the LAN by default
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp
sudo ufw allow 8096/tcp
sudo ufw --force enable

# Official Docker Engine + Compose plugin
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
```

Log out and SSH back in so the `docker` group takes effect, then verify Docker and check whether your host has an **Intel iGPU with Quick Sync**:

```bash
docker --version && docker compose version

# Check CPU/GPU and inspect Intel Quick Sync device + group IDs
lscpu | grep -i "model name"
lspci | grep -iE "vga|display|3d"
ls -la /dev/dri/
getent group render video   # Use the numeric GIDs for RENDER_GID and VIDEO_GID in .env
```

> **Why Intel Quick Sync is optional:** Hardware transcoding lives in a separate override ([`compose.intel-quicksync.yml`](../compose.intel-quicksync.yml)) because it mounts `/dev/dri` and sets Intel's `iHD` VA-API driver, which would fail or misconfigure hosts without an Intel iGPU (AMD/ARM servers, VMs, or macOS dev machines). Direct Play never needs Quick Sync; Quick Sync helps when Jellyfin has to transcode 4K video or burn in subtitles for a client.
> - **Intel CPU/iGPU with `/dev/dri/renderD128` present:** Record the numeric `render` and `video` GIDs above (you can also confirm the render device group with `stat -c '%g' /dev/dri/renderD128`) and use `make up-media-quicksync` in Step 5.
> - **No Intel iGPU (AMD/ARM, VM, or no `/dev/dri/renderD128`):** Leave `RENDER_GID`/`VIDEO_GID` at their defaults and use `make up-media` in Step 5.

---

## 3. Provision Isolated `/data` Directories (`10001` vs. `10002`)

`tea-agent` enforces distinct non-root UIDs for the Assistant stack (`ASSISTANT_UID=10001`) and Media stack (`MEDIA_UID=10002`). Keeping `/data/torrents` and `/data/media` on the same `/data` filesystem enables zero-copy atomic hardlinks:

```bash
# Assistant Living Skills (UID 10001 only)
sudo mkdir -p /data/skills
sudo chown -R 10001:10001 /data/skills

# Media Stack (UID 10002 only)
sudo mkdir -p /data/{torrents,media/movies,cache/jellyfin,config/{jellyfin,seerr,radarr,recyclarr,prowlarr,bazarr,gluetun,qbittorrent}}
sudo chown -R 10002:10002 /data/torrents /data/media /data/cache /data/config
```

---

## 4. Clone, Onboard & Configure OAuth (`make init`)

```bash
git clone https://github.com/dzholmukhanov/tea-agent.git
cd tea-agent

# Generates .env (0600), config/users.yaml, config/schedules.yaml, and
# config/tokens/{gmail,calendar} (0700)
make init

# Copy generic starter Living Skills into /data/skills and preserve UID 10001 ownership
sudo cp -n examples/starter-household/skills/* /data/skills/
sudo chown -R 10001:10001 /data/skills
```

Edit the generated gitignored local files (need step-by-step help creating any key or token? See the **[Credentials & Keys Setup Guide](credentials-guide.md)**):

- **`.env`:**
  - `TZ` (`make init` auto-detects `RENDER_GID` and `VIDEO_GID` on Linux hosts with `/dev/dri/renderD128`; defaults are `109` and `44`, and they are ignored when running `make up-media`)
  - `TELEGRAM_BOT_TOKEN` (from `@BotFather`; disable **Group Privacy** in BotFather if you want the bot to read non-command messages in your household group)
  - Direct LLM API key (`ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `OPENAI_API_KEY`, or `OLLAMA_BASE_URL`) — `LANGSMITH_TRACING=false` remains enforced
  - WireGuard VPN credentials (`VPN_SERVICE_PROVIDER`, `WIREGUARD_PRIVATE_KEY`, `WIREGUARD_ADDRESSES`, `VPN_SERVER_COUNTRIES`) and `SUBTITLE_LANGUAGES`
- **`config/users.yaml` & `config/schedules.yaml`:** Fill in real Telegram user IDs and your allowlisted group chat ID.
- **`/data/skills/`:** Customize your private household Living Skills (never committed to Git).

Generate Google OAuth consent URLs (drafts-only Gmail scopes + shared Calendar) and run the read-only pre-flight audit:

```bash
make oauth
make check
```

### Optional: Enable gVisor (`runsc`) Sandbox Runtime

To run untrusted containers (`qbittorrent`, `pdf-parser`, `cart-worker`) under gVisor instead of standard `runc`, install `runsc`, register it with Docker, and switch `UNTRUSTED_RUNTIME` in `.env` (or skip this section to stay on `runc`):

```bash
curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
  | sudo tee /etc/apt/sources.list.d/gvisor.list > /dev/null
sudo apt update && sudo apt install -y runsc
sudo runsc install -- --network=host && sudo systemctl restart docker
docker run --runtime=runsc --rm hello-world
sed -i 's/^UNTRUSTED_RUNTIME=.*/UNTRUSTED_RUNTIME=runsc/' .env
```

> **Note (`--network=host` on `runsc`):** Passing `-- --network=host` to `runsc install` tells gVisor to use each container's assigned Linux network namespace (rather than replacing it with Netstack), which is required so `qbittorrent` can share `gluetun`'s VPN namespace cleanly without breaking `gluetun`'s routes or port `8080`.

---

## 5. Start & Wire the Media Stack (`--profile media`)

Start the Media stack using the Intel Quick Sync override if your host has an Intel iGPU with `/dev/dri/renderD128` (otherwise run `make up-media` for Direct Play / CPU fallback):

```bash
make up-media-quicksync
# Without an Intel iGPU:
# make up-media
```

1. **Verify the WireGuard VPN kill-switch** before downloading anything:
   ```bash
   make vpn-check
   # Runs: docker exec tea-gluetun wget -O- --timeout=5 https://ipinfo.io
   ```
   Confirm the returned IP/location belongs to your VPN provider, not your home ISP.
   - *(Tip: If `tea-gluetun` loops on WireGuard `i/o timeout`, your provider may have rotated server keys since the image was built. Refresh `/data/config/gluetun/servers.json` and recreate `gluetun` + `qbittorrent` with `make vpn-update-servers`.)*

2. **Open an SSH tunnel from your workstation** to reach the localhost-bound admin UIs safely:
   ```bash
   ssh -L 5055:127.0.0.1:5055 -L 7878:127.0.0.1:7878 -L 9696:127.0.0.1:9696 \
       -L 6767:127.0.0.1:6767 -L 8080:127.0.0.1:8080 <user>@<host-ip>
   ```
   - *(Tip: Because laptop sleep closes SSH tunnels, you can save those `LocalForward` lines under a `Host tea-tunnel` entry in `~/.ssh/config` and reconnect with `ssh -N tea-tunnel` — or `autossh -M 0 -N tea-tunnel` to auto-reconnect after sleep.)*

3. **Wire services in order:** *(Inside each app's settings, always use Docker Compose service names like `gluetun:8080`, `radarr:7878`, `prowlarr:9696`, and `jellyfin:8096` — never `localhost`, which refers to each container itself.)*
   1. **qBittorrent (`http://localhost:8080`):** Retrieve the initial temp password with `docker logs tea-qbittorrent`, change it under *Settings → Web UI*, set Default Save Path to `/data/torrents`, and scroll down to click **Save**.
   2. **Radarr (`http://localhost:7878`):** Add Root Folder `/data/media/movies`; add qBittorrent as a Download Client (`gluetun`, port `8080`, Use SSL unchecked — Username/Password can be left blank because `qbittorrent` bypasses auth on the internal `media_internal` subnet); copy Radarr's API key into `.env` as `RADARR_API_KEY=...`, then sync the declarative **`4K Wi-Fi`** quality profile immediately:
      ```bash
      make recyclarr-sync
      ```
   3. **Prowlarr (`http://localhost:9696`):** Add your indexers and connect Radarr under *Settings → Apps* (`Sync Level: Full Sync`, Prowlarr Server `http://prowlarr:9696`, Radarr Server `http://radarr:7878`, Radarr API key). *(Avoid putting Prowlarr tags on indexers unless Radarr also carries the same tags in Prowlarr, otherwise Prowlarr will skip syncing those indexers.)*
   4. **Bazarr (`http://localhost:6767`):** Connect Radarr (`radarr`, port `7878`), configure subtitle providers & `SUBTITLE_LANGUAGES`, and enable audio sync.
   5. **Jellyfin (`http://<host-ip>:8096`):** Complete the welcome wizard first, add a Movies library pointing to `/data/media/movies` (mounted read-only), and if using Quick Sync, enable **Intel QuickSync (QSV)** under *Dashboard → Playback → Transcoding*.
   6. **Seerr (`http://localhost:5055`):**
      - Sign in with your Jellyfin admin account (`http://`, Hostname `jellyfin`, Port `8096`, URL Base empty).
      - Connect Radarr (`radarr`, port `7878`, Radarr API key), click **Test** to populate Quality Profiles/Root Folders/Tags, select default profile **`4K Wi-Fi`**, and check **Enable Automatic Search**.
      - Copy Seerr's API key into `.env` as `SEERR_API_KEY=...`.
      - *(Optional)* To let family devices reach Seerr directly on the LAN without an SSH tunnel, set `SEERR_BIND_IP=0.0.0.0` in `.env`, run `make up-media-quicksync` (or `make up-media`), and run `sudo ufw allow 5055/tcp`.

---

## 6. Start the Assistant Stack & Smoke-Test (`--profile assistant`)

```bash
# Start all Assistant services:
make up-assistant

# Or start with just one action first (e.g. Seerr movie search/requests only):
# Set ENABLED_MCP_SERVERS=media in .env, then run:
make up-assistant-only SERVICES="mcp-media"

# Or include the opt-in cart-worker sandbox:
make up-all
```

Verify core invariants from Telegram:
- **Private DM:** Check recent emails or create a draft (confirms per-user `mcp-gmail` isolation; send capability is impossible).
- **Allowlisted group chat:** Confirm Gmail tools are stripped/blocked, check weather (`mcp-weather`), request a movie (`mcp-media` → Seerr over `media_bridge`), and test a calendar deletion to confirm the inline `[Approve]` / `[Reject]` HITL gate.

---

## 7. Connect Streaming Clients & Everyday Tips

Point your TV / mobile Jellyfin clients at `http://<host-ip>:8096` and play a 4K movie to verify smooth **Direct Play** over local Wi-Fi.

- **Faster TV sign-in (Quick Connect):** On your TV, choose Quick Connect to get a 6-digit code, then open `http://<host-ip>:8096` in your phone/laptop browser → click your **profile icon** (top-right) → **Quick Connect** → enter the code and click **Authorize**.
- **Deleting movies properly:** Jellyfin mounts `/data/media` **read-only (`:ro`)** by design so TV clients cannot delete files. Delete movies in **Radarr** (check *Delete movie folder*) and also remove the torrent + files in **qBittorrent** to reclaim hardlinked disk space; Jellyfin clears removed movies on its next library scan.
- **Multi-language / non-English movies:** Recyclarr manages `4K Wi-Fi` daily, so for another language (e.g. Russian dubs/dual-audio), **Clone** `4K Wi-Fi` in Radarr (e.g. `4K Wi-Fi (Russian)`), set **Language: `Any`** (many non-English tracker titles omit language tags), tag those indexers in **Radarr → Settings → Indexers**, and click **Test** in Seerr's Radarr config to select the profile/tag. For original audio with multi-language subtitles, configure your languages in **Bazarr**.
