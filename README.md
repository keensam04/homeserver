# Homeserver — Zero-to-Production Homelab Runbook

Complete end-to-end architecture and rebuild runbook for a headless **Debian 13 (Trixie)** server running on a **Dell Latitude E6400** (Core 2 Duo, 8 GB RAM) with an external **WD Elements** HDD (`ext4`, label `Elements`, mounted at `/mnt/wd_photos` — often via a **CALANDIS ExpressCard → USB 3.0** adapter on top of the laptop’s native USB 2.0), **Rootless Docker**, **Tailscale Split DNS**, **Caddy** reverse proxy (`./files_root` → `/srv/files`), **Immich** (library on the WD drive; private **Google Cloud Run** ML via Compose sidecar `gcp_ml_proxy`), **Home Assistant** system monitoring, **LLM Guard Proxy** (`llm-guard-proxy`: local reversible PII/secret masking + OpenRouter Verified ZDR), and **Hermes Agent** (Nous Research; OpenRouter via `llm-guard-proxy` + WhatsApp; Compose service `hermes` with state bind-mounted from `~/.hermes/`).

---

## Repository Structure (`~/homelab`)

This repository tracks all infrastructure-as-code, reverse-proxy rules, custom ML proxy code, host collector scripts, and Home Assistant configuration while excluding secrets and live container data via `.gitignore`:

```text
~/homelab/
├── README.md                                  # This operational & rebuild runbook
├── docker-compose.yml                         # Master stack (Home Assistant, Immich, Valkey, Postgres, Caddy, gcp-ml-proxy, llm-guard-proxy, hermes)
├── Caddyfile                                  # Reverse proxy routes (HTTPS on Tailscale, HTTP on LAN) + 600s streaming timeouts
├── .env.example                               # Sanitized environment variable template (copy to .env)
├── .gitignore                                 # Excludes .env, key.json, secrets.yaml, DBs, runtime volumes & .txt metrics
├── backup_to_wd.sh                            # Nightly PostgreSQL dump & 7-day retention script (2:30 AM IST)
├── immich/
│   └── immich-config.json                     # Exported Immich admin settings (ML URL, jobs, ffmpeg, etc.)
├── gcp-ml-proxy/
│   └── proxy.py                               # Lightweight OIDC token-injecting proxy for private Cloud Run ML
├── hermes/
│   └── SOUL.md                                # Hermes persona (Chief of Staff + critic); mounted read-only into the container
├── llm-guard-proxy/
│   ├── Dockerfile                             # python:3.12-slim non-root container (~24 MiB RAM, read-only FS)
│   ├── masker.py                              # Reversible PII/gov-ID/secret masking core + SSE stream unmasker
│   ├── proxy.py                               # Local OpenAI-compatible proxy -> OpenRouter (enforces ZDR, zero-PII logs)
│   ├── zdr_catalog.py                         # Narrows /v1/models to live ZDR, tool-capable models
│   ├── test_masker.py                         # Unit tests for masking, checksums, tool_calls, and SSE chunking
│   └── test_zdr_catalog.py                    # Unit tests for the ZDR model-list filter
└── homeassistant/
    ├── collect_metrics.sh                     # 1-minute host collector (CPU temp, battery %, AC status, time remaining)
    └── config/
        ├── configuration.yaml                 # Home Assistant config, command_line sensors & Immich REST uptime sensor
        └── media/
            ├── azan.mp3                       # Daytime Azan audio for Google Cast playback
            └── azan_fajr.mp3                  # Fajr Azan audio for Google Cast playback
```

*(Note: `~/homelab/.env`, `~/homelab/gcp-ml-proxy/key.json`, `~/homelab/homeassistant/config/secrets.yaml`, live databases, ephemeral `*.txt` metric files, and Hermes state under `~/.hermes/` are intentionally excluded from Git.)*

---

## Phase 0: Debian 13 (Trixie) Headless Server Installation

1. **Create Bootable USB:**
   * Download the Debian 13 (`trixie`) netinst AMD64 ISO (`debian-13.x.x-amd64-netinst.iso`) and flash it to a USB drive using Rufus, BalenaEtcher, or `dd`.

2. **Boot & Run Text Installer:**
   * Boot the Dell Latitude E6400 from USB (`F12` at the Dell logo) and choose **Install** (non-graphical text installer).
   * **Hostname:** `homeserver` | **Domain name:** *(leave blank)*
   * **Root password:** *(leave blank — automatically grants your regular user `sudo` privileges)*
   * **User account:** `keensam04`
   * **Partitioning:** **Guided - use entire disk -> All files in one partition** (keep default swap; 50% compressed ZRAM is added in Phase 1).
   * **Archive Mirror:** **India -> deb.debian.org** (if a mirror times out, press `Esc` / **Go Back** and pick another mirror).

3. **Software Selection (`tasksel`) — Crucial for Low RAM:**
   * Uncheck **Debian desktop environment** and **GNOME** (keeps idle RAM under ~250 MB).
   * Check ONLY:
     * `[*]` **SSH server**
     * `[*]` **standard system utilities**

4. **Finish & Log In via SSH:**
   * Remove USB, reboot, and connect over SSH: `ssh keensam04@<SERVER_IP>`.

---

## Phase 1: System Hardening, Headless Laptop, Static IP & Memory Tuning (8 GB RAM)

### A. Hostname, Local mDNS (`.local`) & Essential Tools

*(Keep `avahi-daemon` and `avahi-utils` enabled for Home Assistant LAN device discovery and `.local` subdomain resolution.)*

```bash
sudo hostnamectl set-hostname homeserver
# Also set 127.0.1.1 homeserver in /etc/hosts if the installer left a different name.
sudo apt update && sudo apt install -y openssh-server avahi-daemon avahi-utils curl ca-certificates gnupg \
  rsync lm-sensors acpi
sudo systemctl enable --now ssh avahi-daemon
# CPU temp for Home Assistant collect_metrics.sh:
grep -qxF coretemp /etc/modules || echo coretemp | sudo tee -a /etc/modules
sudo modprobe coretemp
```

### B. Prevent Lid-Close & Idle Sleep

```bash
sudo sed -i 's/^#*HandleLidSwitch=.*/HandleLidSwitch=ignore/' /etc/systemd/logind.conf
sudo sed -i 's/^#*HandleLidSwitchExternalPower=.*/HandleLidSwitchExternalPower=ignore/' /etc/systemd/logind.conf
sudo sed -i 's/^#*HandleLidSwitchDocked=.*/HandleLidSwitchDocked=ignore/' /etc/systemd/logind.conf
sudo sed -i 's/^#*IdleAction=.*/IdleAction=ignore/' /etc/systemd/logind.conf
sudo systemctl restart systemd-logind
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
```

### C. Fast Boot, Screen Blanking & Power Savings

```bash
sudo sed -i 's/GRUB_CMDLINE_LINUX_DEFAULT="quiet"/GRUB_CMDLINE_LINUX_DEFAULT="quiet consoleblank=60"/' /etc/default/grub
sudo sed -i 's/^GRUB_TIMEOUT=.*/GRUB_TIMEOUT=1/' /etc/default/grub
sudo update-grub

sudo apt install -y powertop iw
cat <<EOF | sudo tee /etc/systemd/system/powertop.service
[Unit]
Description=Powertop tunings
After=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/powertop --auto-tune

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now powertop.service
```

### D. ZRAM Compressed Swap (50% RAM) & Unprivileged Port 80 for Caddy

```bash
sudo apt install -y zram-tools
cat <<EOF | sudo tee /etc/default/zramswap
ALGO=zstd
PERCENT=50
PRIORITY=100
EOF
sudo systemctl restart zramswap

cat <<EOF | sudo tee /etc/sysctl.d/99-homelab.conf
vm.swappiness=100
vm.vfs_cache_pressure=50
vm.page-cluster=0
net.ipv4.ip_unprivileged_port_start=80
EOF
sudo sysctl --system
```

### E. Static LAN IP, DNS Resolution & Wi-Fi Power-Saving Fix

Google Home speakers bypass local mDNS (`.local`) and Tailscale DNS, requiring a permanent IPv4 LAN address (`192.168.88.200`) to stream local media (`azan.mp3` and TTS) reliably. Because static interfaces disable DHCP updates to `/etc/resolv.conf`, configure static nameservers explicitly.

1. **Configure `/etc/resolv.conf`:**
   ```bash
   cat <<EOF | sudo tee /etc/resolv.conf
   nameserver 1.1.1.1
   nameserver 8.8.8.8
   nameserver 192.168.88.1
   EOF
   ```

2. **Back up and configure `/etc/network/interfaces`:**
   ```bash
   sudo cp /etc/network/interfaces /etc/network/interfaces.bak
   cat <<EOF | sudo tee /etc/network/interfaces
   source /etc/network/interfaces.d/*

   auto lo
   iface lo inet loopback

   auto wlp12s0
   iface wlp12s0 inet static
   	address 192.168.88.200/24
   	gateway 192.168.88.1
   	dns-nameservers 192.168.88.1 8.8.8.8
   	wpa-ssid Dunder MiffLAN
   	wpa-psk  YOUR_WIFI_PASSWORD
   	post-up /usr/sbin/iw dev wlp12s0 set power_save off
   EOF
   ```

3. **Publish `.local` Subdomain A Records via Avahi (`avahi-publish`):**
   ```bash
   cat <<EOF | sudo tee /etc/systemd/system/avahi-files-alias.service
   [Unit]
   Description=Publish .local subdomain A records via Avahi
   After=avahi-daemon.service
   Requires=avahi-daemon.service

   [Service]
   Type=simple
   ExecStart=/bin/sh -c '/usr/bin/avahi-publish -a -R files.homeserver.local 192.168.88.200 & /usr/bin/avahi-publish -a -R immich.homeserver.local 192.168.88.200 & /usr/bin/avahi-publish -a -R homeassist.homeserver.local 192.168.88.200 & exec /usr/bin/avahi-publish -a -R hermes.homeserver.local 192.168.88.200'
   Restart=always
   RestartSec=5

   [Install]
   WantedBy=multi-user.target
   EOF

   sudo systemctl daemon-reload && sudo systemctl enable --now avahi-files-alias
   ```

4. **Reboot and verify static IP, DNS & mDNS resolution:**
   ```bash
   sudo reboot
   # After reconnecting via ssh keensam04@192.168.88.200:
   ip -br a && ping -c 2 deb.debian.org && avahi-resolve -n files.homeserver.local immich.homeserver.local homeassist.homeserver.local hermes.homeserver.local
   ```

### F. External WD Elements Drive Auto-Mount & Unified File Root

*(Keep Immich PostgreSQL on the internal SSD; store the Immich media library on `/mnt/wd_photos`. Live disk is **ext4** label `Elements`, UUID `19035f49-c068-4b26-b4c3-ed81bc35a535`. Prefer UUID in fstab — `/dev/sdc1` vs `/dev/sdb1` can change after ExpressCard/USB re-plug. Raise `x-systemd.device-timeout` if the adapter enumerates slowly; `nofail` keeps boot going if the drive is missing.)*

1. **Identify the disk:** `lsusb`, `lsblk -o NAME,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINT,TRAN,MODEL`
2. **Create mount points and `/etc/fstab` (ext4 + bind into `files_root` for Caddy `/wd_drive/`):**
   ```bash
   sudo mkdir -p /mnt/wd_photos /home/keensam04/homelab/files_root/wd_drive /home/keensam04/homelab/files_root/certs

   # Live values — confirm with: sudo blkid /dev/sdX1
   UUID=19035f49-c068-4b26-b4c3-ed81bc35a535  /mnt/wd_photos  ext4  defaults,noatime,commit=60,nofail,x-systemd.device-timeout=30  0  2
   /mnt/wd_photos  /home/keensam04/homelab/files_root/wd_drive  none  bind,nofail  0  0
   ```
   Append those two lines to `/etc/fstab` (via `sudo tee -a` or editor), then:
   ```bash
   sudo systemctl daemon-reload
   sudo mount /mnt/wd_photos
   sudo mount /home/keensam04/homelab/files_root/wd_drive
   # Avoid `mount -a` while debugging a flaky USB/ExpressCard disk — a hung mount can stick in D-state.
   sudo chown -R keensam04:keensam04 /mnt/wd_photos
   findmnt /mnt/wd_photos /home/keensam04/homelab/files_root/wd_drive
   df -hT /mnt/wd_photos
   ```
3. **Prepare Immich library dirs and `.immich` markers** (also set `UPLOAD_LOCATION=/mnt/wd_photos/immich_library` in `.env` — see [`.env.example`](.env.example)):
   ```bash
   mkdir -p /mnt/wd_photos/immich_library/{upload,library,thumbs,encoded-video,profile,backups}
   mkdir -p /mnt/wd_photos/homelab_backup/db
   touch /mnt/wd_photos/immich_library/.immich
   touch /mnt/wd_photos/immich_library/{upload,library,thumbs,encoded-video,profile,backups}/.immich
   find /mnt/wd_photos/immich_library -maxdepth 2 -name ".immich"
   ```
4. **After any remount / ExpressCard re-seat**, recreate containers that bind the WD path so they do not keep a stale mount (Caddy 500 `readdirent ... input/output error` is the usual symptom):
   ```bash
   cd ~/homelab && docker compose up -d --force-recreate caddy immich-server
   ```

---

## Phase 2: Rootless Docker & Tailscale Split DNS

### A. Install Docker Engine (Rootless Mode)

Use the official convenience script (`https://get.docker.com`). Do **not** leave a system-wide `docker.service` enabled for day-to-day use — this host runs **rootless** Docker under user `keensam04`.

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo apt install -y uidmap
dockerd-rootless-setuptool.sh install

# Persist user services across logout/reboot (required for rootless dockerd + Compose stack)
loginctl show-user keensam04 | grep Linger   # expect Linger=no before first enable
sudo loginctl enable-linger keensam04
loginctl show-user keensam04 | grep Linger   # expect Linger=yes (survives reboot)
systemctl --user is-enabled docker.service   # expect enabled
```

### B. Install Tailscale & Wildcard Split DNS (`*.homeserver.tailscale`)

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo systemctl enable --now tailscaled
sudo tailscale up
```

*(In the Tailscale Machines Console, click `...` next to `homeserver` -> **Disable key expiry**.)*

```bash
TS_IP=$(tailscale ip -4)
sudo apt install -y dnsmasq
cat <<EOF | sudo tee /etc/dnsmasq.d/tailscale-domains.conf
interface=tailscale0
bind-interfaces
address=/.homeserver.tailscale/${TS_IP}
EOF
sudo systemctl restart dnsmasq
```

*(In the Tailscale DNS Console, add `${TS_IP}` as a **Custom Nameserver** with **Restrict to domain** set to `tailscale`.)*

---

## Phase 3: Private Google Cloud Run ML Proxy (`gcp-ml-proxy`)

Heavy ML workloads (Smart Search `ViT-B-32`, Facial Recognition `buffalo_l`, and `PP-OCRv5`) are offloaded from the Core 2 Duo to a private Google Cloud Run service (`https://immich-ml-322344819122.us-west1.run.app`) with **Require authentication** enforced.

Path: `immich_server` → `http://gcp_ml_proxy:3003` (Compose/container DNS on `homelab_default`; service name `gcp-ml-proxy` also resolves) → IAM sidecar [`gcp-ml-proxy/proxy.py`](gcp-ml-proxy/proxy.py) → Cloud Run. **Do not** use `http://172.17.0.1:3003` (that was the old host tunnel).

* **GCP IAM Setup:**
  * Dedicated least-privilege service account: `immich-ml-invoker` (zero project-wide roles).
  * Scoped permission: `roles/run.invoker` (`Cloud Run Invoker`) bound strictly to the `immich-ml` Cloud Run service in `us-west1`.
  * Service account JSON key at `~/homelab/gcp-ml-proxy/key.json` (`chmod 600`, gitignored).
* **Containerized Auth Sidecar** (see [`docker-compose.yml`](docker-compose.yml) service `gcp-ml-proxy`, container name `gcp_ml_proxy`):
  * Listens on `:3003` **inside** the container only (no host port publish).
  * Fetches/caches Google Cloud OIDC ID tokens via `google-auth` and injects `Authorization: Bearer <token>` toward Cloud Run.
* **Migrate off the obsolete host systemd proxy** (if an older rebuild left it behind):
  ```bash
  sudo systemctl stop immich-ml-proxy.service 2>/dev/null || true
  sudo systemctl disable immich-ml-proxy.service 2>/dev/null || true
  sudo rm -f /etc/systemd/system/immich-ml-proxy.service
  sudo systemctl daemon-reload
  sudo systemctl reset-failed
  ```
* **Verify ML Sidecar Health** (from Immich’s network namespace):
  ```bash
  docker exec immich_server curl -sS -w '\nHTTP %{http_code}\n' http://gcp_ml_proxy:3003/ping
  # Expected: pong  /  HTTP 200
```

---

## Phase 4: Clone Repository, Deploy Stack & Configure Scheduled Cron Jobs

### A. Clone Repo & Initialize Secrets

This repo **is** `~/homelab` on the server (configs are edited/tested there, then committed). On a fresh rebuild:

```bash
git clone git@github.com:keensam04/homeserver.git ~/homelab
cd ~/homelab
mkdir -p immich/postgres caddy/data caddy/config files_root/{wd_drive,certs}

# Create live .env from template — set a strong DB_PASSWORD (never commit .env)
cp .env.example .env
nano .env
# Confirm UPLOAD_LOCATION=/mnt/wd_photos/immich_library and DB_DATA_LOCATION=./immich/postgres

# Place GCP invoker key (see Phase 3) and optional Home Assistant secrets.yaml
chmod 600 gcp-ml-proxy/key.json
```

Checked-in stack sources (do not paste large copies into this runbook — edit the files):

* [`docker-compose.yml`](docker-compose.yml) — HA, Immich, Valkey, Postgres, Caddy, `gcp-ml-proxy`, `llm-guard-proxy`, `hermes` (per-service `mem_limit` values sized for 8 GB; see table below)
* [`Caddyfile`](Caddyfile) — Tailscale HTTPS + LAN HTTP; root `/srv/files` ← `./files_root`
* [`immich/immich-config.json`](immich/immich-config.json) — exported Immich admin settings for rebuilds
* [`gcp-ml-proxy/proxy.py`](gcp-ml-proxy/proxy.py) — Cloud Run IAM proxy
* [`llm-guard-proxy/`](llm-guard-proxy/) — local reversible PII/secret masking proxy (`127.0.0.1:4000`) for Hermes → OpenRouter
* [`backup_to_wd.sh`](backup_to_wd.sh), [`homeassistant/collect_metrics.sh`](homeassistant/collect_metrics.sh), [`homeassistant/config/configuration.yaml`](homeassistant/config/configuration.yaml)

**Container memory limits** (`mem_limit` in `docker-compose.yml`, sized for 8 GB RAM):

| Service | Limit | Notes |
| --- | --- | --- |
| `homeassistant` | 1500m | |
| `immich-server` | 1500m | ML offloaded to Cloud Run |
| `database` (Postgres) | 768m | `shm_size: 256mb` |
| `redis` (Valkey) | 128m | |
| `caddy` | 64m | |
| `gcp-ml-proxy` | 128m | |
| `llm-guard-proxy` | 128m | ~24 MiB idle; reversible PII masking + ZDR |
| `hermes` | 1024m | Single gateway process (all profiles) |

### B. Caddy Reverse Proxy & Streaming Timeouts (`Caddyfile`)

* Enforces **HTTPS-only** (`tls internal`) on Tailscale (`https://immich.homeserver.tailscale`, `https://homeassist.homeserver.tailscale`, `https://files.homeserver.tailscale`, `https://hermes.homeserver.tailscale`) with permanent HTTP-to-HTTPS redirects.
* Serves LAN endpoints over **HTTP** (`http://immich.homeserver.local`, `http://homeassist.homeserver.local`, `http://files.homeserver.local`, `http://hermes.homeserver.local`, `http://192.168.88.200`).
* Hermes Webapp is reverse-proxied to host `127.0.0.1:9120` (gateway listener). See Phase 5 §3 for `webapp.public_url` / Host-header limits.
* File browser root is **`/srv/files`** (Compose bind of `./files_root`), so `http://files.homeserver.local/wd_drive/` is the WD bind mount and `.../certs/caddy-root.crt` is the internal CA.
* Configures `flush_interval -1` and `600s` read/write/header timeouts on Immich reverse proxy blocks so large uploads to `/mnt/wd_photos` and `/api/sync/stream` SSE never hit Caddy’s default 60s cutoff (`504`/`502` or `NSURLErrorDomain -1001`).
* Rootless Caddy needs `net.ipv4.ip_unprivileged_port_start=80` (Phase 1 D) and `cap_add: [NET_BIND_SERVICE]` (already in Compose).
* **Reload Caddy after edits:**
  ```bash
  docker exec caddy caddy reload --config /etc/caddy/Caddyfile
  ```

### C. Start All Services

```bash
cd ~/homelab && docker compose up -d
```

### D. Automated Cron Jobs (`crontab -e`)

Two scheduled host cron jobs handle nightly backups and 1-minute hardware telemetry for Home Assistant:

```cron
# 1. Nightly PostgreSQL dump to WD Elements external drive at 2:30 AM IST (retains last 7 days)
30 2 * * * /home/keensam04/homelab/backup_to_wd.sh

# 2. 1-minute hardware & battery collector for Home Assistant command_line sensors
* * * * * /home/keensam04/homelab/homeassistant/collect_metrics.sh
```

* **`backup_to_wd.sh`:** Verifies `/mnt/wd_photos` is mounted (`mountpoint -q`), dumps `immich_postgres` via `pg_dumpall` into `/mnt/wd_photos/homelab_backup/db/immich_db_YYYY-MM-DD.sql.gz`, and prunes snapshots older than 7 days.
* **`homeassistant/collect_metrics.sh`:** Reads `coretemp` CPU temperature, `BAT0/capacity`, `AC/online`, and computes remaining battery charge/discharge time (`Xh YYm left`, `Xh YYm to full`, or `On AC Power`), writing ephemeral `.txt` files into `~/homelab/homeassistant/config/`.

### E. Export & Install Caddy Root CA Certificate on VPN Clients

To trust `*.homeserver.tailscale` HTTPS endpoints without browser or iOS Immich app certificate errors:

```bash
mkdir -p ~/homelab/files_root/certs
docker cp caddy:/data/caddy/pki/authorities/local/root.crt ~/homelab/files_root/certs/caddy-root.crt
```

* **Android:** Download `caddy-root.crt` from `http://192.168.88.200/certs/caddy-root.crt` (ensure no `.txt` extension is appended), then install under **Settings > Security & privacy > More security & privacy > Encryption & credentials > Install a certificate > CA certificate**.
* **iOS / iPadOS:** Download `caddy-root.crt` in **Safari** from `http://files.homeserver.local/certs/caddy-root.crt`, install under **Settings > General > VPN & Device Management**, and enable full trust under **Settings > General > About > Certificate Trust Settings**.
* **Windows / macOS:** Import `caddy-root.crt` into **Trusted Root Certification Authorities** (Windows) or **System Keychain > Always Trust** (macOS).

---

## Phase 5: Post-Deploy App Configuration

### 1. Home Assistant (`https://homeassist.homeserver.tailscale` or `http://homeassist.homeserver.local`)

* **Network & Reverse Proxy Settings:**
  * Under **Settings > System > Network > Home Assistant URL**, disable **Automatic** for **Local network** and set `http://192.168.88.200:8123` (raw IP required so Google Home speakers can stream local audio).
  * Under **Settings > System > Network > HTTP server > Reverse proxy**, enable **Trust X-Forwarded-For** with `127.0.0.1/32` and `::1/128` as **Trusted proxies**.
* **System Health & Battery Runtime Monitoring (`System` Dashboard):**
  * `command_line` sensors in `configuration.yaml` read `/config/cpu_temp.txt`, `/config/battery_pct.txt`, `/config/ac_online.txt`, and `/config/battery_time.txt` (`sensor.server_battery_time_remaining`).
  * `/mnt/wd_photos` is mounted read-only (`/mnt/wd_photos:ro`) for System Monitor disk usage tracking.
  * Native `rest` binary sensor (`binary_sensor.immich_service_status`) polls `http://127.0.0.1:2283/api/server/ping` (replacing Uptime Kuma to conserve RAM).
* **Local Media, Google Cast & Automations:**
  * `azan.mp3` and `azan_fajr.mp3` are tracked in `~/homelab/homeassistant/config/media/` (`chmod 644`).
  * Configure **Google Cast** (`hall_speaker`), **Islamic Prayer Times** (5-Time Daily Azan YAML), and the **Last notification** sensor (`Neotrack` school bus announcement).
* **Bluetooth:**
  * Ignore the built-in LITE-ON Bluetooth integration (incompatible with Rootless Docker D-Bus and lacks BLE).

### 2. Immich (`https://immich.homeserver.tailscale` or `http://immich.homeserver.local`)

* **Import checked-in admin settings:** After the stack is up, open **Administration > Settings**, use **Export/Import** (or equivalent) to apply [`immich/immich-config.json`](immich/immich-config.json). That file is the source of truth for this host and currently encodes:
  * **ML URL:** `http://gcp_ml_proxy:3003` (container DNS on `homelab_default` — **not** `172.17.0.1:3003`)
  * **FFmpeg / video:** `transcode: disabled`, `accel: disabled`
  * **Job concurrency:** `1` for library / sidecar / migration / metadata / thumbnails / smart search / faces / OCR / video conversion (leave lightweight queues such as notifications at their exported values unless the box is overloaded)
* **Verify ML** after import:
  ```bash
  docker exec immich_server curl -sS -w '\nHTTP %{http_code}\n' http://gcp_ml_proxy:3003/ping
  ```
* **Re-export after UI tweaks** so the repo stays current:
  ```bash
  # Download from Immich Admin → Settings → Export, then:
  #   mv ~/Downloads/immich-config.json ~/homelab/immich/immich-config.json
  ```
* **iOS Mobile App Routing & Sync Recovery:**
  * Enable **Automatic URL Switching** (`http://immich.homeserver.local` on home Wi-Fi, `https://immich.homeserver.tailscale` externally) and confirm iOS **Local Network** permission is granted for Immich.
  * If mobile sync stalls (`Sync failed` / `NSURLErrorDomain -1001`): open **Profile > App Settings > Reset SQLite Database**, force-close the app, reopen, re-select backup albums, and run initial catch-up sync in the foreground.

### 3. Hermes Agent (`http://hermes.homeserver.local`)

Hermes runs as the Compose service `hermes` (`nousresearch/hermes-agent:latest`, `network_mode: host`, `command: ["gateway", "run"]`, `mem_limit: 1024m`). State is bind-mounted from the host: `/home/keensam04/.hermes` ↔ `/opt/data` in the container. Secrets live in `~/.hermes/.env`, non-secret settings in `~/.hermes/config.yaml`. Do **not** commit that directory. Inference is remote via **OpenRouter**; WhatsApp is the messaging front end. The Webapp is served by the gateway on `127.0.0.1:9120` and proxied by Caddy.

**Rootless Docker ownership:** the image `chown`s `/opt/data` to its internal `hermes` user (uid 10000), which maps to a host subuid (e.g. `109999`), while container root maps to `keensam04`. Do **not** set `HERMES_UID` / `HERMES_GID` in Compose or `.env` — under rootless Docker they map to the wrong host uid and cause `PermissionError` on `/opt/data/*`. Host access to those files needs `sudo` or `docker exec`. If permissions drift:

```bash
docker exec hermes chown -R 10000:10000 /opt/data
docker restart hermes
```

#### A. Deploy & CLI alias

```bash
mkdir -p ~/.hermes
cd ~/homelab && docker compose up -d hermes

# Run the CLI inside the container (no host install). Add to ~/.bashrc:
alias hermes='docker exec -it hermes hermes'

hermes doctor
hermes config set terminal.backend local   # no Docker-in-Docker inside the container
```

Scripts/cron should use `docker exec hermes hermes …` (no `-it`).

#### B. OpenRouter + LLM Guard Proxy (`llm-guard-proxy`)

All Hermes LLM calls route through the local Compose sidecar `llm-guard-proxy` (`http://127.0.0.1:4000/v1`, `read_only: true`, non-root, ~24 MiB RAM), which holds the real `OPENROUTER_API_KEY`, enforces OpenRouter `provider: {data_collection: "deny", zdr: true}`, logs only entity counts (never prompts/PII), and performs **reversible masking** before forwarding to OpenRouter and unmasking in JSON replies, SSE streams, and `tool_calls`:

* **Partial masking:** public email domains preserved (`<EMAIL_…>@gmail.com`), private domains masked fully; UPI handles preserved; phone numbers & WhatsApp JIDs preserve country code (`+91 <PHONE_…>`, `91<PHONE_…>@s.whatsapp.net`).
* **Government IDs & cards:** Aadhaar/VID (Verhoeff checksum), cards (Luhn), IBAN (mod-97), GSTIN, PAN, TAN, DL, US SSN, UK NINO, Indian vehicle reg, plus context-gated passport, voter ID, UAN, ABHA, and bank accounts.
* **Secrets & passwords:** PEM/base64 private keys, known token prefixes (`sk-`, `sk-or-`, `ghp_`, `AKIA`, `xox*-`, `AIza`, JWTs), URL credentials, Bearer tokens, and labelled passwords/OTPs/PINs.

**OpenRouter account settings:** in [Privacy Settings](https://openrouter.ai/settings/privacy), select **All models, Verified ZDR only**, turn **OFF** all three **Safety Retention exceptions**, keep data-training/discount toggles **OFF**, and confirm **Input & Output Logging** is **OFF** in Observability.

**Dynamic ZDR-only model picker:** the proxy answers `GET /v1/models` itself. It fetches OpenRouter's `/endpoints/zdr` and `/models` with the real key (authenticated calls already honour the account's **Verified ZDR only** policy), keeps models with a non-Safety-Retention endpoint that supports `tools`, and caches the result for 15 minutes (`ZDR_CATALOG_TTL`). It fails closed: with no cached list and OpenRouter unreachable it returns `502`, never the unfiltered catalog. Hermes reaches it as the custom provider `guard` with `discover_models: true`, so `/model` always reflects OpenRouter's live ZDR list. The built-in `openrouter` and `nous` picker rows are hidden so nothing can bypass the proxy.

```bash
# 1. Put OPENROUTER_API_KEY and a generated LLM_PROXY_API_KEY in ~/homelab/.env, then start the proxy:
cd ~/homelab && docker compose up -d --build llm-guard-proxy
curl -sf http://127.0.0.1:4000/health

# 2. Point Hermes at the local proxy as custom provider "guard" (Hermes never holds the real OpenRouter key):
hermes config set OPENROUTER_API_KEY "<LLM_PROXY_API_KEY from ~/homelab/.env>"
hermes config set providers.guard.name "LLM Guard (ZDR)"
hermes config set providers.guard.api http://127.0.0.1:4000/v1
hermes config set providers.guard.key_env OPENROUTER_API_KEY
hermes config set providers.guard.transport chat_completions
hermes config set providers.guard.discover_models true
hermes config set providers.guard.default_model deepseek/deepseek-v4.1-flash-1214
hermes config set model.provider custom:guard
hermes config set model.base_url http://127.0.0.1:4000/v1
hermes config set model.default deepseek/deepseek-v4.1-flash-1214
hermes config set model_catalog.excluded_providers "[openrouter, nous]"
docker restart hermes
hermes model --refresh   # wipe the picker's disk cache after model-list changes

# 3. Run proxy unit tests (optional, after edits):
python3 -m unittest discover -s ~/homelab/llm-guard-proxy -p "test_*.py" -v
```

#### C. WhatsApp gateway

```bash
hermes whatsapp
# or: hermes gateway setup → WhatsApp
```

* Pair via QR (**WhatsApp → Linked Devices**). Prefer a dedicated bot number; self-chat is fine for testing.
* **Allowed users:** phone numbers with country code, no `+` / spaces (e.g. `919876543210`).
* **Home chat ID (cron delivery):** leave blank during wizard, then in the WhatsApp chat with Hermes send `/sethome` (or `/whoami` for the exact ID, usually `9198…@s.whatsapp.net`).
* The WhatsApp session is stored under `~/.hermes` (never commit it).

#### D. Always-on (boot)

No Hermes systemd unit is needed. `restart: unless-stopped` plus rootless Docker (`systemctl --user is-enabled docker.service`, `Linger=yes`; Phase 2 A) starts the container at boot.

```bash
docker ps --filter name=hermes
docker logs --tail 50 hermes
```

#### E. Webapp behind Caddy

1. **mDNS:** ensure `avahi-files-alias` publishes `hermes.homeserver.local` → `192.168.88.200` (Phase 1 E; restart the unit after editing).
2. **Caddy:** the checked-in [`Caddyfile`](Caddyfile) already proxies `http://hermes.homeserver.local` and `https://hermes.homeserver.tailscale` to `127.0.0.1:9120`; reload after edits:
   ```bash
   docker exec caddy caddy reload --config /etc/caddy/Caddyfile
   ```
3. **Auth + public URL** (required once the Webapp is reachable beyond loopback):
   ```bash
   hermes webapp password --username admin   # hash stored under dashboard.basic_auth in config.yaml
   hermes config set webapp.enabled true
   hermes config set webapp.host 127.0.0.1
   hermes config set webapp.port 9120
   # Canonical browser origin (Host/Origin allowlist). Currently LAN-only:
   hermes config set webapp.public_url http://hermes.homeserver.local
   docker restart hermes
   hermes webapp --status
   ```
4. Open **`http://hermes.homeserver.local`** and sign in with the username/password from step 3.

**Host header / dual URLs:** Hermes trusts only the hostname in `webapp.public_url` (plus loopback). Visiting a different name (e.g. `https://hermes.homeserver.tailscale` while `public_url` is `.local`) returns `Invalid Host header`. Multi-host aliases (`dashboard.extra_public_urls` / `trusted_hosts`) are **not** in released Hermes yet — pick one canonical URL. When switching later:

```bash
hermes config set webapp.public_url https://hermes.homeserver.tailscale
docker restart hermes
```

Plain LAN HTTP disables some browser “secure context” APIs; Tailscale HTTPS is better long-term once you flip `public_url`.

#### F. Persona (`SOUL.md`, repo-managed and read-only)

[`hermes/SOUL.md`](hermes/SOUL.md) is the agent's persona and standing rules (Chief of Staff and primary counsel, critic stance, boundaries). It is tracked in this repo and bind-mounted **read-only** over the live file, so Hermes can read it but cannot rewrite it:

```yaml
# docker-compose.yml → hermes → volumes
- ./hermes/SOUL.md:/opt/data/SOUL.md:ro
```

* **Edit:** change `~/homelab/hermes/SOUL.md` on the host, review, commit, then `docker restart hermes` and send `/new` in WhatsApp/Webapp (running sessions keep the old prompt). Keep the file at mode `644` so the container user (uid 10000) can read it.
* **Verify the lock:** `docker exec hermes sh -c 'echo x >> /opt/data/SOUL.md'` must fail with `Read-only file system`.
* **Size budget:** the file is injected into every prompt; keep it under 500 words (`wc -w hermes/SOUL.md`).
* **First-time install:** `/opt/data/SOUL.md` must already exist before the mount (it does after the first container start), because Docker cannot create a mount target inside the subuid-owned `~/.hermes`.
* **Profiles:** this file is the *default* profile's persona only. Give other profiles their own `profiles/<name>/SOUL.md` instead of reusing it.
* **`USER.md` is intentionally not mounted.** It lives in `~/.hermes/memories/` and Hermes updates it as it learns. This repo is public, so personal details must stay out of git. Audit it periodically (`docker exec hermes cat /opt/data/memories/USER.md`) for stale entries, secrets, or injected instructions.
* **Runtime enforcement still matters:** prompt rules are not security controls. Keep a dedicated OpenRouter key with a hard credit limit and restrict the WhatsApp allowlist to your own number.

#### G. Skills (optional prune)

Many builtins ship enabled (`hermes skills list --enabled-only`). On this headless box, disable GUI/heavy creatives you will not use (`computer-use`, `manim-video`, `claude-code`, `codex`, etc.) via `hermes skills config` to keep prompts smaller.

#### H. Day-2

```bash
cd ~/homelab && docker compose pull hermes && docker compose up -d hermes   # update
hermes doctor
hermes gateway status
hermes webapp --status
```

* **Stale "previous update did not restart gateways" warning** (left over from a host install): remove `/opt/data/fleet_restart_pending` and `/opt/data/logs/update_receipts` via `docker exec hermes rm -rf …`, then restart.
* **Backups:** `~/.hermes/` holds `.env`, `config.yaml`, `SOUL.md`, `memories/` (`MEMORY.md`, `USER.md`), sessions and the WhatsApp session. Keep it in an encrypted backup outside git. Only non-secret files (`SOUL.md`, sanitized `config.yaml`, custom skills) are candidates for the repo.
