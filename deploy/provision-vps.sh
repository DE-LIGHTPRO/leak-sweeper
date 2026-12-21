#!/usr/bin/env bash
# Provision /opt/leak-sweeper on a fresh Debian or Ubuntu VPS.
# Run as root AFTER the repository has been synced to /opt/leak-sweeper
# (deploy/push-to-vps.sh does this automatically from the Mac).
set -euo pipefail

APP_DIR="/opt/leak-sweeper"
SERVICE_USER="leaksweeper"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root (or via sudo)." >&2
  exit 1
fi
if [ ! -f "$APP_DIR/config.json" ] || [ ! -f "$APP_DIR/sweeper/__main__.py" ]; then
  echo "App files not found in $APP_DIR." >&2
  exit 1
fi

echo "[1/6] Installing system packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip build-essential python3-dev \
  libssl-dev libffi-dev ca-certificates rsync >/dev/null

echo "[2/6] Creating service user and directories..."
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
mkdir -p "$APP_DIR/data" "$APP_DIR/logs" "$APP_DIR/inbox"
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"
chmod 700 "$APP_DIR" "$APP_DIR/data" "$APP_DIR/inbox" "$APP_DIR/logs"
[ -f "$APP_DIR/config.json" ] && chmod 600 "$APP_DIR/config.json"
[ -f "$APP_DIR/data/master.key" ] && chmod 600 "$APP_DIR/data/master.key"
[ -f "$APP_DIR/data/vault-mnemonic.txt" ] && chmod 600 "$APP_DIR/data/vault-mnemonic.txt"
[ -f "$APP_DIR/data/state.db" ] && chmod 600 "$APP_DIR/data/state.db"
rm -f "$APP_DIR"/data/state.db-shm "$APP_DIR"/data/state.db-wal

echo "[3/6] Installing Python dependencies into a virtualenv..."
# Never run pip as root: build the venv as the service user.
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  su -s /bin/bash "$SERVICE_USER" -c "python3 -m venv '$APP_DIR/.venv'"
fi
su -s /bin/bash "$SERVICE_USER" -c "'$APP_DIR/.venv/bin/python' -m pip install --disable-pip-version-check --no-input --quiet --upgrade pip && '$APP_DIR/.venv/bin/python' -m pip install --disable-pip-version-check --no-input --quiet -r '$APP_DIR/deploy/requirements.txt'"

echo "[4/6] Running offline self-test..."
if ! su -s /bin/bash "$SERVICE_USER" -c "cd '$APP_DIR' && '$APP_DIR/.venv/bin/python' -m sweeper selftest" | tail -n 3; then
  echo "Self-test failed; refusing to enable service." >&2
  exit 1
fi

echo "[5/6] Installing systemd unit..."
install -m 0644 "$APP_DIR/deploy/leak-sweeper.service" /etc/systemd/system/leak-sweeper.service
systemctl daemon-reload
systemctl enable leak-sweeper >/dev/null
systemctl restart leak-sweeper

echo "[6/6] Waiting for service to come up..."
sleep 6
systemctl --no-pager --full status leak-sweeper | head -n 14 || true
echo
echo "Logs: journalctl -u leak-sweeper -f"
echo "Dashboard (local only): ssh -L 8787:127.0.0.1:8787 root@<this-server>"
