#!/bin/sh
# Runs ops-check and reports the result to a healthchecks.io check, which emails you when a check
# fails or when these reports stop arriving (the server or Docker is down). From cron, every 5 min.
# HC_PING_URL is the check's ping URL, set in .env next to docker-compose.yml.
set -u

cd "$(dirname "$0")/.."
HC_PING_URL="$(sed -n 's/^HC_PING_URL=//p' .env 2>/dev/null | tail -1)"

if output="$(docker compose exec -T api python -m app.cli ops-check 2>&1)"; then
  status=""
else
  status="/fail"
fi

if [ -n "$HC_PING_URL" ]; then
  printf '%s' "$output" | tail -c 10000 |
    curl -fsS -m 10 --retry 3 --data-binary @- "$HC_PING_URL$status" > /dev/null
else
  echo "HC_PING_URL is not set in .env; ops-check result not sent" >&2
fi
[ -z "$status" ]
