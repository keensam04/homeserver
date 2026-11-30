# Homeserver — Zero-to-Production Homelab Runbook

Complete end-to-end architecture and rebuild runbook for a headless **Debian 13 (Trixie)** server running on a **Dell Latitude E6400** (Core 2 Duo, 3 GB RAM) with an external **WD Elements USB 2.0 HDD** (`/mnt/wd_photos`), **Rootless Docker**, **Tailscale Split DNS**, **Caddy** reverse proxy, **Immich** (with private **Google Cloud Run** ML offloading), and **Home Assistant** system monitoring.

---

## Repository Structure (`~/homelab`)

This repository tracks all infrastructure-as-code, reverse-proxy rules, custom ML proxy code, host collector scripts, and Home Assistant configuration while excluding secrets and live container data via `.gitignore`:

```text
~/homelab/
├── README.md                                  # This operational & rebuild runbook
├── docker-compose.yml                         # Master stack (Home Assistant, Immich, Valkey, Postgres, Caddy, gcp-ml-proxy)
├── Caddyfile                                  # Reverse proxy routes (HTTPS on Tailscale, HTTP on LAN) + 600s streaming timeouts
├── .env.example                               # Sanitized environment variable template (copy to .env)
├── .gitignore                                 # Excludes .env, key.json, secrets.yaml, DBs, runtime volumes & .txt metrics
├── backup_to_wd.sh                            # Nightly PostgreSQL dump & 7-day retention script (2:30 AM IST)
├── gcp-ml-proxy/
│   └── proxy.py                               # Lightweight OIDC token-injecting proxy for private Cloud Run ML
└── homeassistant/
    ├── collect_metrics.sh                     # 1-minute host collector (CPU temp, battery %, AC status, time remaining)
    └── config/
        ├── configuration.yaml                 # Home Assistant config, command_line sensors & Immich REST uptime sensor
        └── media/
            ├── azan.mp3                       # Daytime Azan audio for Google Cast playback
            └── azan_fajr.mp3                  # Fajr Azan audio for Google Cast playback
```

*(Note: `~/homelab/.env`, `~/homelab/gcp-ml-proxy/key.json`, `~/homelab/homeassistant/config/secrets.yaml`, live databases, and ephemeral `*.txt` metric files are intentionally excluded from Git.)*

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

## Phase 1: System Hardening, Headless Laptop, Static IP & Memory Tuning (3 GB RAM)

### A. Hostname, Local mDNS (`.local`) & Essential Tools

*(Keep `avahi-daemon` and `avahi-utils` enabled for Home Assistant LAN device discovery and `.local` subdomain resolution.)*

```bash
sudo hostnamectl set-hostname homeserver
sudo apt update && sudo apt install -y openssh-server avahi-daemon avahi-utils curl ca-certificates gnupg ntfs-3g exfatprogs rsync
sudo systemctl enable --now ssh avahi-daemon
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
   ExecStart=/bin/sh -c '/usr/bin/avahi-publish -a -R files.homeserver.local 192.168.88.200 & /usr/bin/avahi-publish -a -R immich.homeserver.local 192.168.88.200 & exec /usr/bin/avahi-publish -a -R homeassist.homeserver.local 192.168.88.200'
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
   ip -br a && ping -c 2 deb.debian.org && avahi-resolve -n files.homeserver.local immich.homeserver.local homeassist.homeserver.local
   ```

### F. External WD Elements USB Drive Auto-Mount & Unified File Root

*(The Dell Latitude E6400 uses USB 2.0 `480M` controllers; keep Immich's PostgreSQL database on the internal SSD for speed and stability while storing Immich's uploaded media library on `/mnt/wd_photos`.)*

1. **Identify UUID and filesystem:** `lsblk -f`
2. **Create mount directories and add `/etc/fstab` entries (`nofail` + unified `files_root` bind mounts):**
   ```bash
   sudo mkdir -p /mnt/wd_photos
   mkdir -p ~/homelab/files_root/wd_drive

   # Replace <YOUR_UUID> and <FSTYPE> (e.g., ntfs-3g or ext4) from lsblk -f
   echo 'UUID=<YOUR_UUID> /mnt/wd_photos <FSTYPE> defaults,uid=1000,gid=1000,umask=002,nofail,x-systemd.device-timeout=5 0 2' | sudo tee -a /etc/fstab
   echo '/mnt/wd_photos /home/keensam04/homelab/files_root/wd_drive none bind,nofail 0 0' | sudo tee -a /etc/fstab

   sudo systemctl daemon-reload && sudo mount -a
   df -h /mnt/wd_photos
   ```
3. **Prepare Immich library directories and `.immich` marker files:**
   ```bash
   mkdir -p /mnt/wd_photos/immich_library/{upload,library,thumbs,encoded-video,profile,backups}
   touch /mnt/wd_photos/immich_library/.immich
   touch /mnt/wd_photos/immich_library/{upload,library,thumbs,encoded-video,profile,backups}/.immich
   find /mnt/wd_photos/immich_library -maxdepth 2 -name ".immich"
   ```

---

## Phase 2: Rootless Docker & Tailscale Split DNS

### A. Install Docker Engine (Rootless Mode)

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo apt install -y uidmap
dockerd-rootless-setuptool.sh install
loginctl enable-linger $USER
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

* **GCP IAM Setup:**
  * Dedicated least-privilege service account: `immich-ml-invoker` (zero project-wide roles).
  * Scoped permission: `roles/run.invoker` (`Cloud Run Invoker`) bound strictly to the `immich-ml` Cloud Run service in `us-west1`.
  * Service account JSON key saved locally at `~/homelab/gcp-ml-proxy/key.json` (`chmod 600`, excluded from Git).
* **Containerized Auth Sidecar (`gcp_ml_proxy`):**
  * Runs `~/homelab/gcp-ml-proxy/proxy.py` on the `homelab_default` Docker bridge network on port `3003` (replaces the earlier host-level `immich-ml-proxy.service` systemd tunnel).
  * Fetches and caches Google Cloud OIDC identity tokens via `google-auth` and injects `Authorization: Bearer <token>` on every request to Cloud Run.
* **Verify ML Sidecar Health:**
  ```bash
  docker exec immich_server curl -s http://gcp-ml-proxy:3003/ping && echo ""
  # Expected output: pong
  ```

---

## Phase 4: Clone Repository, Deploy Stack & Configure Scheduled Cron Jobs

### A. Clone Repo & Initialize Secrets

```bash
git clone git@github.com:<YOUR_GITHUB_USERNAME>/homeserver.git ~/homelab
cd ~/homelab
mkdir -p immich/postgres caddy/data caddy/config files_root/wd_drive

# Create live .env from template and set DB_PASSWORD
cp .env.example .env
nano .env

# Place your GCP service account key (chmod 600) and Home Assistant secrets.yaml
chmod 600 gcp-ml-proxy/key.json
```

### B. Caddy Reverse Proxy & Streaming Timeouts (`Caddyfile`)

* Enforces **HTTPS-only** (`tls internal`) on Tailscale (`https://immich.homeserver.tailscale`, `https://homeassist.homeserver.tailscale`, `https://files.homeserver.tailscale`) with permanent HTTP-to-HTTPS redirects.
* Serves LAN endpoints over **HTTP** (`http://immich.homeserver.local`, `http://homeassist.homeserver.local`, `http://files.homeserver.local`, `http://192.168.88.200`).
* Configures `flush_interval -1` and `600s` read/write/header timeouts on Immich reverse proxy blocks so large iPhone video uploads over USB 2.0 (`/mnt/wd_photos`) and `/api/sync/stream` SSE connections never hit Caddy's default 60s cutoff (`504`/`502` or `NSURLErrorDomain -1001`).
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

* **Machine Learning Endpoint:** Set **Administration > Settings > Machine Learning Settings > URL** to `http://gcp-ml-proxy:3003`.
* **Job Concurrency & Transcoding:** Set concurrency to **`1`** across all background queues (**Thumbnail Generation**, **Metadata Extraction**, **Smart Search**, **Facial Recognition**, **Video Transcoding**) under **Administration > Settings > Job Settings** to avoid Core 2 Duo / USB 2.0 I/O contention.
* **iOS Mobile App Routing & Sync Recovery:**
  * Enable **Automatic URL Switching** (`http://immich.homeserver.local` on home Wi-Fi, `https://immich.homeserver.tailscale` externally) and confirm iOS **Local Network** permission is granted for Immich.
  * If mobile sync stalls (`Sync failed` / `NSURLErrorDomain -1001`): open **Profile > App Settings > Reset SQLite Database**, force-close the app, reopen, re-select backup albums, and run initial catch-up sync in the foreground.
