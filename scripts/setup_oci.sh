#!/usr/bin/env bash
# Automated bootstrap script to run ON the Oracle Cloud Ubuntu VM inside ~/Option-Bot.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BOT_USER="${USER}"

echo "==> [1/6] Setting system timezone to Asia/Kolkata (IST)..."
sudo timedatectl set-timezone Asia/Kolkata
date

echo "==> [2/6] Installing system dependencies..."
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git sqlite3 curl

echo "==> [3/6] Creating Python virtual environment and installing requirements..."
cd "${APP_DIR}"
python3 -m venv venv
"${APP_DIR}/venv/bin/pip" install --upgrade pip
"${APP_DIR}/venv/bin/pip" install -r requirements.txt

echo "==> [4/6] Preparing .env and data directory..."
mkdir -p "${APP_DIR}/data/cache"
if [[ ! -f "${APP_DIR}/.env" ]]; then
  cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  chmod 600 "${APP_DIR}/.env"
  echo "Created ${APP_DIR}/.env from .env.example (remember to add KITE_API_KEY & KITE_API_SECRET)."
else
  chmod 600 "${APP_DIR}/.env"
  echo "Existing ${APP_DIR}/.env preserved."
fi

echo "==> [5/6] Running unit & integration test suite..."
PYTHONPATH="${APP_DIR}/src" "${APP_DIR}/venv/bin/pytest" "${APP_DIR}/tests" -v

echo "==> [6/6] Installing systemd service (option-bot.service)..."
sudo tee /etc/systemd/system/option-bot.service > /dev/null <<EOF
[Unit]
Description=Option-Bot: Zerodha Weekly Option Chain Trading Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${BOT_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/venv/bin/python ${APP_DIR}/main.py
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable option-bot

PUBLIC_IP="$(curl -4 -s https://ifconfig.me || true)"
echo ""
echo "============================================================"
echo "OCI VM setup complete!"
echo "Detected Public IPv4 : ${PUBLIC_IP:-unknown}"
echo "Verify this matches your OCI Reserved Public IP and whitelist it on:"
echo "  https://developers.kite.trade/profile"
echo ""
echo "Next:"
echo "  1. Edit secrets:   nano ${APP_DIR}/.env"
echo "  2. Daily token:    ${APP_DIR}/venv/bin/python ${APP_DIR}/main.py --auth-url"
echo "  3. Start service:  sudo systemctl start option-bot"
echo "  4. Watch logs:     journalctl -u option-bot -f"
echo "============================================================"
