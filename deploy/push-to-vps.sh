#!/usr/bin/env bash
# Deploy leak-sweeper from this Mac to a fresh Debian/Ubuntu VPS over SSH.
#
# Usage:
#   deploy/push-to-vps.sh root@SERVER_IP
#
# The target must be reachable over SSH as root (key-based auth recommended).
# This snapshots the encrypted SQLite state safely, ships code + config + vault
# key, installs dependencies in a virtualenv, and enables the systemd service.
# IMPORTANT: stop the Mac agent first (launchctl bootout ...) so two sweepers
# never run with the same Telegram bot token / destination at the same time.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "Usage: $0 root@SERVER_IP" >&2
  exit 1
fi
TARGET="$1"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/leak-sweeper-deploy.XXXXXX")"
cleanup() { rm -rf "$STAGE"; }
trap cleanup EXIT

echo "[1/4] Staging local files..."
rsync -a \
  --exclude '.git' --exclude '__pycache__' --exclude '*.pyc' \
  --exclude 'logs' --exclude 'launchd' --exclude '.venv' \
  --exclude 'inbox/processed' --exclude 'data/backups' \
  --exclude 'data/state.db*' --exclude 'inbox/*' \
  "$HERE"/ "$STAGE"/
mkdir -p "$STAGE/data" "$STAGE/logs" "$STAGE/inbox"

# Consistent online snapshot of the encrypted state database.
if [ -f "$HERE/data/state.db" ]; then
  python3 - "$HERE/data/state.db" "$STAGE/data/state.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close(); src.close()
PY
  chmod 600 "$STAGE/data/state.db"
fi
chmod 600 "$STAGE/config.json" 2>/dev/null || true
[ -f "$STAGE/data/master.key" ] && chmod 600 "$STAGE/data/master.key"
[ -f "$STAGE/data/vault-mnemonic.txt" ] && chmod 600 "$STAGE/data/vault-mnemonic.txt"

echo "[2/4] Uploading to $TARGET:/opt/leak-sweeper ..."
ssh -o StrictHostKeyChecking=accept-new "$TARGET" "mkdir -p /opt/leak-sweeper"
rsync -az --delete --no-perms --no-owner --no-group \
  --exclude '.venv' --exclude 'logs' --exclude 'inbox' --exclude 'data' \
  "$STAGE"/ "$TARGET":/opt/leak-sweeper/
rsync -az "$STAGE/data/" "$TARGET":/opt/leak-sweeper/data/
rsync -az "$STAGE/config.json" "$TARGET":/opt/leak-sweeper/config.json

echo "[3/4] Provisioning and starting the service..."
ssh -o StrictHostKeyChecking=accept-new "$TARGET" "bash /opt/leak-sweeper/deploy/provision-vps.sh"

echo "[4/4] Done. Verify: ssh $TARGET 'systemctl is-active leak-sweeper; journalctl -u leak-sweeper -n 20 --no-pager'"
echo "Dashboard tunnel: ssh -L 8787:127.0.0.1:8787 $TARGET"
