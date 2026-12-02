#!/bin/sh
# Daily backup that leaves the server: dumps the database with backend/scripts/backup.sh (inside
# the api container, keeping 14 days there), then copies the dumps to the rclone remote named by
# BACKUP_REMOTE in .env, for example "b2-crypt:nba-intelligence" (set up with `rclone config`).
# With `--check`, it also restores the newest dump into a scratch database to prove it works.
set -eu

cd "$(dirname "$0")/.."
env_value() { sed -n "s/^$1=//p" .env | tail -1; }
POSTGRES_PASSWORD="$(env_value POSTGRES_PASSWORD)"
BACKUP_REMOTE="$(env_value BACKUP_REMOTE)"
DB="postgresql://nba@db:5432/nba_intelligence"
LOCAL="$PWD/backups"

docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" api sh scripts/backup.sh "$DB" /data/backups
mkdir -p "$LOCAL"
docker compose cp api:/data/backups/. "$LOCAL/"
find "$LOCAL" -type f -mtime +14 -delete

if [ "${1:-}" = "--check" ]; then
  newest="$(docker compose exec -T api sh -c 'ls -t /data/backups/*.dump | head -1')"
  docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" api sh scripts/restore_check.sh "$newest" "$DB"
fi

if [ -z "$BACKUP_REMOTE" ]; then
  echo "BACKUP_REMOTE is not set in .env; backups are only on this server" >&2
  exit 1
fi
rclone copy "$LOCAL" "$BACKUP_REMOTE" --max-age 48h
echo "backups copied to $BACKUP_REMOTE"
