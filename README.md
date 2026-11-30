# Zero-to-Production Homelab Rebuild Runbook

Complete end-to-end runbook—starting from flashing the Debian 13 (Trixie) USB drive on your Dell Latitude E6400 through every system tweak, static LAN IP and DNS configuration, Avahi `.local` subdomain publishing, Docker container, Tailscale HTTPS proxy, LAN file share, Cloud Run ML proxy, and post-deploy setting.

## Phase 0: Debian 13 (Trixie) Headless Server Installation

1. **Create Bootable USB:**
   * Download the Debian 13 (`trixie`) netinst AMD64 ISO (`debian-13.x.x-amd64-netinst.iso`) and flash it to a USB drive using Rufus, BalenaEtcher, or `dd`.

2. **Boot & Run Text Installer:**
   * Boot the Dell Latitude E6400 from USB (`F12` at the Dell logo) and choose **Install** (non-graphical text installer).
   * **Hostname:** `homeserver` | **Domain name:** *(leave blank)*
   * **Root password:** *(leave blank)* — leaving the root password blank automatically configures your regular user account with `sudo` privileges.
   * **User account:** Create your user (`keensam04`).
   * **Partitioning:** Choose **Guided - use entire disk -> All files in one partition** (keep default swap; we will add 50% compressed ZRAM on top).
   * **Archive Mirror:** Select **India -> deb.debian.org** (if a mirror fails or times out, press `Esc` / **Go Back** to **Choose a mirror of the Debian archive** and switch mirrors).

3. **Software Selection (`tasksel`) — Crucial for Low RAM:**
   * Uncheck **Debian desktop environment** and **GNOME** (keeps idle RAM under ~250 MB).
   * Check ONLY:
     * `[*]` **SSH server**
     * `[*]` **standard system utilities**

4. **Finish & Log In via SSH:**
   * Remove the USB drive, reboot, check the IP on screen (or router), and connect from your main computer: `ssh keensam04@<SERVER_IP>`.

## Phase 1: System Hardening, Headless Laptop, Static IP & Memory Tuning (3GB RAM)

### A. Hostname, Local mDNS (`.local`) & Essential Tools

*(Keep `avahi-daemon` and `avahi-utils` enabled for Home Assistant LAN device discovery and `.local` subdomain resolution.)*

```bash
sudo hostnamectl set-hostname homeserver
sudo apt update && sudo apt install -y openssh-server avahi-daemon avahi-utils curl ca-certificates gnupg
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

Google Home speakers bypass local mDNS (`.local`) and Tailscale DNS, requiring a permanent IPv4 LAN address (`192.168.88.200`) on your server to stream local media (`azan.mp3` and TTS) reliably. Because switching to a static interface disables DHCP updates to `/etc/resolv.conf`, configure static nameservers explicitly.

1. **Configure `/etc/resolv.conf` for outbound DNS resolution:**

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
   # This file describes the network interfaces available on your system
   # and how to activate them. For more information, see interfaces(5).

   source /etc/network/interfaces.d/*

   # The loopback network interface
   auto lo
   iface lo inet loopback

   # The primary network interface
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

   *(Replace `YOUR_WIFI_PASSWORD` with your actual Wi-Fi passphrase, and adjust `wlp12s0` / subnet if hardware changes.)*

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

## Phase 3: Google Cloud Run ML Proxy (Offloads Immich AI to GCP)

### A. Install `gcloud` CLI & Cloud Run Proxy

```bash
HOST="packages.cloud.google.com"
curl -fsSL "https://${HOST}/apt/doc/apt-key.gpg" | sudo gpg --yes --dearmor -o /usr/share/keyrings/cloud.google.gpg
echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://${HOST}/apt cloud-sdk main" | sudo tee /etc/apt/sources.list.d/google-cloud-sdk.list
sudo apt update && sudo apt install -y google-cloud-cli google-cloud-cli-cloud-run-proxy socat

gcloud auth login --no-launch-browser
gcloud config set project keensam04-immich
```

### B. Persistent Tunnel (`172.17.0.1:3003` -> Cloud Run `us-west1`)

```bash
cat <<EOF | sudo tee /etc/systemd/system/immich-ml-proxy.service
[Unit]
Description=Cloud Run Proxy for Immich ML
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER
ExecStart=/bin/sh -c '/usr/bin/socat TCP-LISTEN:3003,bind=172.17.0.1,fork,reuseaddr TCP:127.0.0.1:3003 & exec /usr/bin/gcloud run services proxy immich-ml --project=keensam04-immich --region=us-west1 --port=3003'
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now immich-ml-proxy
```

## Phase 4: Deploy Home Assistant, Immich, Caddy & LAN File Share (`~/homelab`)

### A. Create Directories, `.env` & `Caddyfile`

This Caddy configuration enforces **HTTPS-only** (`tls internal`) on your Tailscale interface (`100.115.171.93`) with automatic HTTP-to-HTTPS redirects, while serving all three `.local` services over plain **HTTP** on port `80` of your LAN IP (`192.168.88.200`):

* `http://files.homeserver.local` (or `http://192.168.88.200`) — browsable file server for `~/homelab/share` (with forced download for `.crt` files)
* `http://immich.homeserver.local` — local Immich web UI
* `http://homeassist.homeserver.local` — local Home Assistant web UI

```bash
mkdir -p ~/homelab/{homeassistant/config/media,immich/library,immich/postgres,caddy/data,caddy/config,share}

cat <<EOF > ~/homelab/.env
UPLOAD_LOCATION=./immich/library
DB_DATA_LOCATION=./immich/postgres
TZ=Asia/Kolkata
IMMICH_VERSION=release
DB_PASSWORD=REPLACE_WITH_ALPHANUMERIC_PASSWORD
DB_USERNAME=postgres
DB_DATABASE_NAME=immich
EOF

TS_IP=$(tailscale ip -4)
LAN_IP="192.168.88.200"
DOMAIN="homeserver.tailscale"
HA_SUB="homeassist"
IMMICH_SUB="immich"

cat <<EOF > ~/homelab/Caddyfile
# ==========================================
# Tailscale VPN (${TS_IP}) — HTTPS ONLY
# ==========================================
http://${IMMICH_SUB}.${DOMAIN}, http://${HA_SUB}.${DOMAIN} {
    bind ${TS_IP}
    redir https://{host}{uri} permanent
}

https://${IMMICH_SUB}.${DOMAIN} {
    bind ${TS_IP}
    tls internal
    reverse_proxy 127.0.0.1:2283
}

https://${HA_SUB}.${DOMAIN} {
    bind ${TS_IP}
    tls internal
    reverse_proxy 127.0.0.1:8123
}

# ==========================================
# Local Network (${LAN_IP}) — HTTP ONLY
# ==========================================
http://files.homeserver.local, http://${LAN_IP} {
    bind ${LAN_IP}
    root * /srv/share
    header *.crt Content-Disposition "attachment"
    file_server browse
}

http://immich.homeserver.local {
    bind ${LAN_IP}
    reverse_proxy 127.0.0.1:2283
}

http://homeassist.homeserver.local {
    bind ${LAN_IP}
    reverse_proxy 127.0.0.1:8123
}
EOF
```

### B. Master `~/homelab/docker-compose.yml`

```bash
cat <<EOF > ~/homelab/docker-compose.yml
services:
  homeassistant:
    container_name: homeassistant
    image: ghcr.io/home-assistant/home-assistant:stable
    volumes:
      - ./homeassistant/config:/config
      - ./homeassistant/config/media:/media
      - /etc/localtime:/etc/localtime:ro
    restart: unless-stopped
    network_mode: host
    mem_limit: 1200m

  immich-server:
    container_name: immich_server
    image: ghcr.io/immich-app/immich-server:\${IMMICH_VERSION:-release}
    volumes:
      - \${UPLOAD_LOCATION}:/data
      - /etc/localtime:/etc/localtime:ro
    env_file:
      - .env
    ports:
      - "2283:2283"
    extra_hosts:
      - "host.docker.internal:172.17.0.1"
    depends_on:
      - redis
      - database
    restart: unless-stopped
    mem_limit: 900m

  redis:
    container_name: immich_redis
    image: docker.io/valkey/valkey:9-alpine
    restart: unless-stopped
    mem_limit: 100m

  database:
    container_name: immich_postgres
    image: ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0
    environment:
      POSTGRES_PASSWORD: \${DB_PASSWORD}
      POSTGRES_USER: \${DB_USERNAME}
      POSTGRES_DB: \${DB_DATABASE_NAME}
      POSTGRES_INITDB_ARGS: '--data-checksums'
    volumes:
      - \${DB_DATA_LOCATION}:/var/lib/postgresql/data
    shm_size: 128mb
    restart: unless-stopped
    mem_limit: 450m

  caddy:
    container_name: caddy
    image: caddy:alpine
    restart: unless-stopped
    network_mode: host
    mem_limit: 64m
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - ./caddy/data:/data
      - ./caddy/config:/config
      - ./share:/srv/share:ro
EOF

cd ~/homelab && docker compose up -d
```

### C. Export & Install Caddy Root CA Certificate on VPN Clients

Copy Caddy's internal root certificate into `~/homelab/share/` so any phone, tablet, or laptop on your home Wi-Fi can download it from `http://files.homeserver.local/` (or `http://192.168.88.200/`) and trust your Tailscale HTTPS endpoints (`https://immich.homeserver.tailscale` and `https://homeassist.homeserver.tailscale`):

```bash
docker cp caddy:/data/caddy/pki/authorities/local/root.crt ~/homelab/share/caddy-root.crt
```

* **Install on Android (Phones & Tablets):**
  1. Download `caddy-root.crt` from `http://192.168.88.200/caddy-root.crt` (if Chrome previews the text, tap the **three-dot menu (`⋮`) -> Download (`↓`)**, and rename in the **Files** app to remove `.txt` if appended).
  2. Go to **Settings > Security & privacy > More security & privacy > Encryption & credentials > Install a certificate > CA certificate** (or search **CA certificate** in Settings) and select `caddy-root.crt`.
* **Install on iOS / iPadOS:**
  1. Download `caddy-root.crt` from `http://files.homeserver.local/caddy-root.crt` using **Safari** (if downloaded in Chrome, open it from the **Files** app) and tap **Allow** to download the profile.
  2. Install the profile under **Settings > Profile Downloaded** (or **General > VPN & Device Management**).
  3. Enable full trust under **Settings > General > About > Certificate Trust Settings** by toggling **ON** **Caddy Local Authority**.
* **Install on Windows / macOS:**
  * Download `caddy-root.crt` and add it to **Trusted Root Certification Authorities** (Windows) or **System Keychain > Always Trust** (macOS).

## Phase 5: Post-Deploy App Configuration

### 1. Home Assistant (`https://homeassist.homeserver.tailscale` or `http://homeassist.homeserver.local`)

* **Pin Local Network URL & Reverse Proxy Settings:**
  * Go to **Settings > System > Network > Home Assistant URL**, toggle **Automatic** to **OFF** under **Local network**, enter `http://192.168.88.200:8123` (keep the raw IP rather than `.local` so Google Home speakers can stream media), and click **Save**.
  * Under **Settings > System > Network > HTTP server > Reverse proxy**, enable **Trust X-Forwarded-For** and ensure `127.0.0.1/32` and `::1/128` are listed under **Trusted proxies**.
* **Local Media & Google Cast (`hall_speaker`):**
  * Place `azan.mp3` and `azan_fajr.mp3` in `~/homelab/homeassistant/config/media/` (`chmod 644`).
  * Add **Google Cast** (`hall_speaker`). If mDNS discovery inside Rootless Docker ever drops the speaker, click **Configure** (gear icon) on the Google Cast integration and enter `hall_speaker`'s LAN IP in **Known hosts**.
* **Automations (Include `id:` fields to enable execution traces):**
  * Add **Islamic Prayer Times** (Muslim World League or Karachi, School: Shafi) and import the **5-Time Daily Azan** YAML (`0.5` volume at Fajr, `1.0` daytime).
  * Enable the **Last notification** sensor in the Home Assistant Android Companion App (allowlisting `Neotrack`) and import the **Neotrack School Bus Announcement** automation.
* **Bluetooth:**
  * Ignore the built-in LITE-ON Bluetooth integration (incompatible with Rootless Docker D-Bus and lacks BLE).

### 2. Immich (`https://immich.homeserver.tailscale` or `http://immich.homeserver.local`)

* Set **Administration -> Settings -> Machine Learning Settings -> URL** to `http://172.17.0.1:3003`.
* Set **Video Transcoding** to **Disabled** and job concurrency to `1`.