# Hosting it, step by step

This guide rents one server for everything. To pay nothing, with the Mac still collecting the data, use [free-hosting.md](free-hosting.md) instead.

The order to put NBA Intelligence on a server of its own. Steps marked **you** need your accounts, money or choices; everything else is commands to paste. [deployment.md](deployment.md) explains each part in more depth.

Nothing here has run on a real server yet: Docker isn't available on the development Mac, so CI is the only place the stack has run. CI also checks the edge profile and the Caddyfile.

## What you need first (you)

1. **A server.** Any provider's small Linux VPS running Ubuntu 24.04, with about 2 CPUs and 4 GB of memory (PostgreSQL, the API with its models, the worker and the site share it). Add your Mac's SSH public key when you create it (`cat ~/.ssh/id_ed25519.pub`, or make one with `ssh-keygen -t ed25519`).
2. **A domain name.** Avoid "nba" in it: the name is the NBA's trademark. In the domain's DNS settings, add an **A record** pointing at the server's IP address.
3. **Free accounts** for later steps: [healthchecks.io](https://healthchecks.io) for alerts, an uptime monitor such as UptimeRobot, and object storage for backups, such as Backblaze B2 or Cloudflare R2.

## 1. Prepare the server

```bash
ssh root@<server-ip>
git clone https://github.com/Moawed10/nba-intelligence.git /srv/nba-intelligence
cd /srv/nba-intelligence
sh deploy/server-setup.sh
```

The repository is private, so `git clone` asks for your GitHub login: use a [personal access token](https://github.com/settings/tokens) with read access to this repository as the password, or add the server's own SSH key as a read-only deploy key. `server-setup.sh` installs Docker and rclone, turns on automatic security updates, opens only SSH, HTTP and HTTPS, and switches SSH to keys only.

## 2. Check the server can reach the NBA

```bash
cp .env.example .env && nano .env   # at least POSTGRES_PASSWORD for now
docker compose build worker
docker compose run --rm --no-deps worker python -m app.cli source-check
```

It must print `"reachable": true` for both `stats` and `live`. Run it again on the next two days: the NBA often blocks cloud servers, sometimes only after a while. If it fails, keep going but leave the worker out of step 5 and follow [the remote worker arrangement](deployment.md#nba-source-access): the Mac (or another machine at home) runs the worker against the server's database.

## 3. Fill in `.env`

Fill in every line of `.env` (the comments say what each is). For `POSTGRES_PASSWORD`, use `openssl rand -hex 24`.

## 4. Copy the data and the model from the Mac

Restoring this Mac's database is much faster than downloading everything again (the career backfill alone takes hours). **On the Mac:**

```bash
cd ~/Projects/nba-intelligence/backend
sh scripts/backup.sh nba_intelligence ~/nba-transfer
.venv/bin/python -m app.cli artifacts export <active-version> ~/nba-transfer/release.tar.gz
scp ~/nba-transfer/*.dump ~/nba-transfer/release.tar.gz root@<server-ip>:/srv/nba-intelligence/
```

The active version is on the site's Models page, or `psql -d nba_intelligence -c "select version from model_releases where status='active'"`.

**On the server:**

```bash
cd /srv/nba-intelligence
export GIT_SHA=$(git rev-parse HEAD)
docker compose build
docker compose up -d db
docker compose cp ./*.dump db:/tmp/restore.dump
docker compose exec db pg_restore --no-owner -U nba -d nba_intelligence /tmp/restore.dump
docker compose run --rm migrate
docker compose up -d --wait api
docker compose cp release.tar.gz api:/tmp/release.tar.gz
docker compose exec api python -m app.cli artifacts import /tmp/release.tar.gz
docker compose exec api python -m app.cli artifacts verify <active-version>
```

Keep `release.tar.gz` somewhere off the server too, for example a private draft GitHub release: `gh release create model-<version> release.tar.gz --draft`.

## 5. Start everything

```bash
docker compose --profile edge up -d --wait
curl -fsS https://<your-domain>/api/v1/health
docker compose exec api python -m app.cli ops-check
```

`/api/v1/health` shows the commit you built. The first HTTPS request can take a few seconds while Caddy gets the certificate.

## 6. Alerts and backups

1. **Alerts:** in healthchecks.io, create a check with a 5-minute period and a 10-minute grace time, and put its ping URL in `.env` as `HC_PING_URL`. Add your support email (or phone app) as the notification method. Then run `sh deploy/ops-check.sh`: the check should turn green.
2. **Uptime:** in the uptime monitor, watch `https://<your-domain>/` and `https://<your-domain>/api/v1/readiness` every few minutes.
3. **Backups:** create a bucket, then `rclone config` to add it as a remote, plus a `crypt` remote on top so backups are encrypted. Put that remote in `.env` as `BACKUP_REMOTE` (for example `b2-crypt:nba-intelligence`). Run `sh deploy/offsite-backup.sh --check` once: it backs up, restores into a scratch database to prove it works, and copies off the server.
4. **Schedule both:** `crontab deploy/crontab.example`.

## 7. Retire the Mac's copy

Once the server runs, stop the Mac's worker and API, so one copy is clearly the real one: `sh backend/scripts/launchd.sh uninstall`. Skip this if the Mac is the remote worker from step 2.

## 8. A week of proof

Leave it running for seven days that include game nights, without new features. Then:

```bash
docker compose exec api python -m app.cli sync-report   # 95% or more of syncs succeeded
```

and read the uptime monitor's percentage (99% or more). Those two numbers are the release thresholds in [release-readiness.md](release-readiness.md).

## Updating it later

```bash
cd /srv/nba-intelligence && sh deploy/offsite-backup.sh
git pull && export GIT_SHA=$(git rev-parse HEAD)
docker compose build && docker compose --profile edge up -d --wait
curl -fsS https://<your-domain>/api/v1/health   # shows the new commit
```
