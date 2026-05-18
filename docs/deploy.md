# Deploying on free infrastructure

Total cost: €0. Everything below uses free tiers checked in December 2026.

The default deployment is a static site that replays a recorded period. It needs no
server. Running Headway live on a VM (section 2) is optional.

## 1. Default: recorded demo on Cloudflare Pages
1. **Record.** Run Headway on any machine that can stay on, such as a laptop, for the
   period you want to show. Set `HEADWAY_USER_AGENT` in `.env` first.
   ```bash
   docker compose build
   docker compose run --rm api load-static
   docker compose up -d
   ```
   Start at least an hour before the period, because each frame shows the hour before it.
   The archiver writes every 10 minutes, so wait that long after the period ends.
2. **Export.** Times are Berlin time.
   ```bash
   docker compose exec processor headway export-demo \
     --date YYYY-MM-DD --start 07:00 --end 10:00 --out data/demo
   ```
   This replays the archive and writes one frame every 5 minutes for each line and
   direction, in the JSON format of `/api/lines/{id}/marey`. Predictions are cut 15
   minutes ahead, which is as far as the page draws. The scorecard is included if
   `data/model/scorecard.json` exists.
3. **Deploy.** Needs Node.js and a free Cloudflare account.
   ```bash
   npx wrangler@4 login
   npx wrangler@4 pages project create headway --production-branch main   # first time only
   ./scripts/deploy_pages.sh data/demo
   ```

The page first asks for an API. If none answers, it loads `demo/`, shows "Recorded from
VBB live data on <date>", and **Replay 60×** plays the frames. Simulator recordings get a
different banner, and the script refuses to publish them unless `ALLOW_SIM=1` is set.

To preview locally: `DRY_RUN=1 ./scripts/deploy_pages.sh data/demo`, then
`python3 -m http.server -d dist/pages 8080`.

## 2. Optional: run it live
### Server: Oracle Cloud Always Free (Frankfurt)
1. Create an account with home region **eu-frankfurt-1** (data stays in Germany).
2. Create a VM: shape `VM.Standard.A1.Flex`, **2 OCPU, 12 GB RAM** (the Always Free
   limit since 15 Jun 2026), Ubuntu 24.04 aarch64, 100 GB boot volume.
   If Frankfurt has no A1 capacity, retry later or at off-peak hours.
3. Keep only port 22 open in the VCN security list. The tunnel in step 5 needs no open port.
4. On the VM:
   ```bash
   sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git
   sudo usermod -aG docker $USER            # then log out and back in
   git clone https://github.com/daniyalmalik10/headway && cd headway
   mkdir -p data && sudo chown 10001 data   # the containers run as uid 10001
   cp .env.example .env && nano .env        # set HEADWAY_USER_AGENT with your contact
   docker compose build
   docker compose run --rm api load-static  # downloads VBB static GTFS, keeps rail
   docker compose up -d
   ```
5. Put the API behind HTTPS with a free Cloudflare Tunnel (`cloudflared`), so no
   certificate management is needed and the VM's IP stays private.
6. Refresh static GTFS weekly: `crontab -e` →
   `0 4 * * 1 cd ~/headway && docker compose run --rm api load-static --download && docker compose restart ingest`.
   (`ingest` reads the route list only when it starts.)

Oracle reclaims idle Always Free instances (under 20% CPU, network *and* memory for 7 days).
Check the VM's memory use after a few days; below about 2.4 GB of 12 GB it may count as idle.

### Frontend
Deploy the page as in section 1 and point it at the API with
`https://<project>.pages.dev/?api=https://api.<your-domain>`, or set `window.HEADWAY_API`
in a small `config.js`. Add the Pages origin to `HEADWAY_CORS_ORIGINS`. If the API goes
down, the page falls back to the recorded demo.

### Observability: Grafana Cloud Free
1. Create a free stack (10k series, 14-day retention).
2. Copy the Prometheus remote-write URL, user and an access-policy token into `.env`.
3. `docker compose --profile observability up -d alloy`
4. Load the SLO rules: `mimirtool rules load ops/alerts/slo-rules.yml` (address and key from the stack page).

## 3. Training the real model
Let the archiver run for 3 to 4 weeks (VBB has no public history, so this archive
is the only training data), then:
```bash
docker compose exec processor headway backtest --archive data/archive --label "VBB GTFS-RT, <dates>"
docker compose restart processor   # picks up data/model and starts live predictions
```
