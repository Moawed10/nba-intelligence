#!/bin/sh
# Runs the sync worker and the API under macOS launchd on a development Mac, so both start at
# login and restart after a crash or a watchdog exit. Hosted deployments use docker-compose.yml.
# macOS keeps launchd agents out of Desktop, Documents and Downloads: with the project there,
# they exit 78 (EX_CONFIG) before writing a log. Move the project or grant Full Disk Access first.
#
#   sh scripts/launchd.sh install     write the agents to ~/Library/LaunchAgents and start them
#   sh scripts/launchd.sh uninstall   stop them and remove the files
#   sh scripts/launchd.sh status      show whether each is running
set -eu

BACKEND="$(cd "$(dirname "$0")/.." && pwd -P)"
AGENTS="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
WORKER="com.nba-intelligence.worker"
API="com.nba-intelligence.api"
ONLINE="com.nba-intelligence.online"

plist() {
  label="$1" log="$2"
  shift 2
  args=""
  for arg in "$@"; do args="$args<string>$arg</string>"; done
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>$args</array>
  <key>WorkingDirectory</key><string>$BACKEND</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$BACKEND/.cache/$log</string>
  <key>StandardErrorPath</key><string>$BACKEND/.cache/$log</string>
</dict>
</plist>
EOF
}

case "${1:-}" in
  install)
    mkdir -p "$AGENTS" "$BACKEND/.cache"
    plist "$WORKER" sync-worker.log /usr/bin/caffeinate -i "$BACKEND/.venv/bin/python" -m app.cli sync-worker \
      > "$AGENTS/$WORKER.plist"
    plist "$API" api.log "$BACKEND/.venv/bin/python" -m uvicorn --factory app.main:build --port 8000 \
      > "$AGENTS/$API.plist"
    labels="$WORKER $API"
    if grep -q "^NBA_ONLINE_DATABASE_URL=." "$BACKEND/.env" 2>/dev/null; then
      plist "$ONLINE" online.log "$BACKEND/.venv/bin/python" -m app.cli online worker \
        > "$AGENTS/$ONLINE.plist"
      labels="$labels $ONLINE"
    fi
    for label in $labels; do
      launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
      launchctl bootstrap "$DOMAIN" "$AGENTS/$label.plist"
    done
    echo "installed $labels"
    ;;
  uninstall)
    for label in "$WORKER" "$API" "$ONLINE"; do
      launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
      rm -f "$AGENTS/$label.plist"
    done
    echo "removed $WORKER, $API and $ONLINE"
    ;;
  status)
    for label in "$WORKER" "$API" "$ONLINE"; do
      if launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
        launchctl print "$DOMAIN/$label" | awk -v l="$label" '/^\tstate|^\tpid/ {printf "%s %s\n", l, $0}'
      else
        echo "$label not installed"
      fi
    done
    ;;
  *)
    echo "usage: sh scripts/launchd.sh install|uninstall|status" >&2
    exit 2
    ;;
esac
