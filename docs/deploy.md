# Deploying on free infrastructure

Total cost: €0. Everything below uses free tiers checked in December 2026.

## 1. Server: Oracle Cloud Always Free (Frankfurt)
1. Create an account with home region **eu-frankfurt-1** (data stays in Germany).
2. Create a VM: shape `VM.Standard.A1.Flex`, **2 OCPU, 12 GB RAM** (the Always Free
   limit since 15 Jun 2026), Ubuntu 24.04 aarch64, 100 GB boot volume.
   If Frankfurt has no A1 capacity, retry later or at off-peak hours.
3. Open port 443 in the VCN security list (and only 443 and 22).
4. On the VM:
   ```bash
   sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git
   sudo usermod -aG docker $USER && newgrp docker
   git clone https://github.com/daniyalmalik10/headway && cd headway
   cp .env.example .env && nano .env        # set HEADWAY_USER_AGENT with your contact
   docker compose build
   docker compose run --rm api load-static  # downloads VBB static GTFS, keeps rail
   docker compose up -d
   ```
5. Put the API behind HTTPS with a free Cloudflare Tunnel (`cloudflared`), so no
   certificate management is needed and the VM's IP stays private.
6. Refresh static GTFS weekly: `crontab -e` →
   `0 4 * * 1 cd ~/headway && docker compose run --rm api load-static --download`.

Oracle reclaims idle Always Free instances (under 20% CPU, network *and* memory for 7 days).
A running Headway keeps memory well above that, but do not leave an empty VM around.

## 2. Frontend: Cloudflare Pages
Deploy `src/headway/api/static/` as a static site (no build step). Point it at the
API with `https://<project>.pages.dev/?api=https://api.<your-domain>` or set
`window.HEADWAY_API` in a small `config.js`. Add the Pages origin to `HEADWAY_CORS_ORIGINS`.

## 3. Observability: Grafana Cloud Free
1. Create a free stack (10k series, 14-day retention).
2. Copy the Prometheus remote-write URL, user and an access-policy token into `.env`.
3. `docker compose --profile observability up -d alloy`
4. Load the SLO rules: `mimirtool rules load ops/alerts/slo-rules.yml` (address and key from the stack page).

## 4. Training the real model
Let the archiver run for 3 to 4 weeks (VBB has no public history, so this archive
is the only training data), then:
```bash
docker compose exec processor headway backtest --archive data/archive --label "VBB GTFS-RT, <dates>"
docker compose restart processor   # picks up data/model and starts live predictions
```
