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
`deploy/oci/grab_vm.sh` asks for a free Arm VM until Oracle has one, and
`deploy/oci/cloud-init.yaml` sets it up on first boot. Nothing is done by hand on the VM.
Why this and not a PaaS: [ADR 0005](adr/0005-oracle-always-free-and-cloud-init.md).

**1. Account and API key.** Create a free account with home region **Germany Central
(Frankfurt)**, which cannot be changed later. Then, on your machine:
```bash
brew install oci-cli jq        # or your system's packages
oci setup config               # region eu-frankfurt-1; generates the API key in ~/.oci
```
In the console, open Profile → User settings → API keys → Add API key → Paste a public key,
and paste the contents of `~/.oci/oci_api_key_public.pem`. Test with `oci iam region list`.
Keep `~/.oci` and all private keys out of this repository.

**2. Network.** In the console, open Networking → Virtual cloud networks → Start VCN Wizard →
"VCN with Internet Connectivity" and keep the defaults. Only SSH (port 22) is open.

**3. Settings.** `cp deploy/oci/.env.example deploy/oci/.env` and fill it in. The file is
gitignored. To look up the IDs (a personal account can use its tenancy as compartment):
```bash
C=$(sed -n 's/^tenancy *= *//p' ~/.oci/config | head -1); echo "$C"
oci network subnet list --compartment-id "$C" --query 'data[].{name:"display-name",id:id}' --output table
oci compute image list --compartment-id "$C" --operating-system "Canonical Ubuntu" \
  --operating-system-version 24.04 --shape VM.Standard.A1.Flex --sort-by TIMECREATED \
  --query 'data[].{name:"display-name",id:id}' --output table     # newest first; not "Minimal"
```
Use the public subnet. Make an SSH key with `ssh-keygen -t ed25519 -f ~/.ssh/headway_oci` if needed.

**4. Run it.**
```bash
./deploy/oci/grab_vm.sh --check            # checks settings and free limits, creates nothing
mkdir -p ~/.local/state/headway-oci
nohup caffeinate -i ./deploy/oci/grab_vm.sh >> ~/.local/state/headway-oci/grab.log 2>&1 &
```
(`caffeinate` is macOS only; leave it out on Linux.) It tries every availability domain, waits
5 minutes and repeats, which can take minutes or days. It stops if the machine sleeps or
restarts; starting it again is safe and never creates a second VM.

| To | Run |
| --- | --- |
| follow it | `tail -f ~/.local/state/headway-oci/grab.log` |
| see if it is running | `pgrep -fl grab_vm.sh` |
| stop it | `kill $(cat ~/.local/state/headway-oci/lock/pid)` |
| get the IP once it worked | `cat ~/.local/state/headway-oci/ip` |

The script refuses anything but `VM.Standard.A1.Flex`, and refuses to go over the Always Free
totals (2 OCPU, 12 GB memory, 200 GB disk), counting what already exists.

**5. Use it.** First boot installs Docker, clones `main`, builds, loads the timetable and starts
the stack.
```bash
IP=$(cat ~/.local/state/headway-oci/ip)
ssh -i ~/.ssh/headway_oci ubuntu@$IP 'cloud-init status --wait; ls /var/lib/headway'   # want: ready
ssh -i ~/.ssh/headway_oci -N -L 8000:localhost:8000 ubuntu@$IP   # then open http://localhost:8000
```
If it says `failed`, read `/var/log/headway-setup.log` on the VM. After fixing the cause,
`sudo headway-setup` runs the setup again. The timetable is refreshed every Monday.

To update the VM: `cd ~/headway && git pull && docker compose up -d --build`. Changes to
`cloud-init.yaml` only affect new VMs.

To delete the VM, terminate it in the console under Compute → Instances and tick "Permanently
delete the attached boot volume". This also deletes the recorded archive, so copy `data/` first.

The API has no login, so it stays private. To publish it, put a Cloudflare Tunnel
(`cloudflared`) in front, which needs no open port.

Oracle may reclaim an Always Free VM whose CPU, network *and* memory use all stay under 20%
for 7 days. For 6 GB that is about 1.2 GB of memory, so check `free -h` after a few days.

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
