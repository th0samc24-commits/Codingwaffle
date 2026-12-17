#!/usr/bin/env bash
# One-command setup for a fresh Ubuntu/Debian server (e.g. a £4/month Hetzner or DigitalOcean box).
# Run from inside the cloned repo:   bash deploy/install.sh
# Installs Python deps in .venv and a systemd service that keeps the bot running 24/7
# (restarts on crash and after reboots). Safe to re-run after `git pull` to update.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
SUDO=""
if [ "$(id -u)" -ne 0 ]; then SUDO="sudo"; fi

echo "==> Installing system packages"
$SUDO apt-get update -qq
$SUDO apt-get install -y -qq python3 python3-venv python3-pip git sqlite3 >/dev/null

echo "==> Creating Python environment"
cd "$REPO_DIR"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

if [ ! -f .env ]; then
    cp .env.example .env
    chmod 600 .env
    echo "==> Created .env (paper mode). Edit it with:  nano $REPO_DIR/.env"
fi
chmod 600 .env

echo "==> Running tests"
.venv/bin/python -m pytest -q

echo "==> Installing services"
for svc in memebot memebot-record; do
    sed -e "s#__DIR__#$REPO_DIR#g" -e "s#__USER__#$RUN_USER#g" "deploy/$svc.service" \
        | $SUDO tee "/etc/systemd/system/$svc.service" >/dev/null
done
$SUDO systemctl daemon-reload
$SUDO systemctl enable memebot >/dev/null 2>&1
$SUDO systemctl restart memebot

cat <<MSG

Done. The bot is running in the background and will restart automatically.

  Live log:        journalctl -u memebot -f        (Ctrl+C to stop watching)
  Status:          systemctl status memebot
  Restart:         sudo systemctl restart memebot   (after editing .env)
  Stop:            sudo systemctl stop memebot
  Report:          cd $REPO_DIR && .venv/bin/python -m memebot report
  Update:          cd $REPO_DIR && git pull && bash deploy/install.sh

  Record market data for tuning instead of trading:
                   sudo systemctl stop memebot && sudo systemctl start memebot-record
                   (then: .venv/bin/python -m memebot tune)

With TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID set in .env, control it from your phone: send /help to your bot.
MSG
