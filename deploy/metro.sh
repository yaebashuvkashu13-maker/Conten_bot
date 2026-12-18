#!/usr/bin/env bash
set -euo pipefail
umask 022
cd "$(dirname "$0")/.."
[[ $EUID -eq 0 ]] || { echo "Run with sudo"; exit 1; }
base=/opt/metro-bot
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3-venv ffmpeg npm ca-certificates
id metro-bot >/dev/null 2>&1 || useradd --system --home-dir /var/lib/metro-bot --shell /usr/sbin/nologin metro-bot
install -d -o metro-bot -g metro-bot -m 700 /var/lib/metro-bot
mkdir -p "$base/app/tests"
python3 -m venv "$base/venv"
py="$base/venv/bin/python"
"$py" -m pip install -U 'yt-dlp[default]' requests numpy opencv-python-headless
npm install --prefix "$base" deno@2
export PATH="$base/node_modules/.bin:$base/venv/bin:$PATH"
deno --version
"$py" -m unittest discover -s tests -p test_pubg_auto.py
cp -r scripts config "$base/app/"
chmod -R a+rX "$base/app"
install -m 644 deploy/metro.service /etc/systemd/system/metro.service
systemctl daemon-reload
cd /var/lib/metro-bot
runuser -u metro-bot -- env PATH="$PATH" "$py" "$base/app/scripts/pubg_auto.py" --check
if [[ ! -s /etc/metro-bot.env ]]; then
    read -rp "Telegram user ID: " owner
    read -rsp "BotFather token: " token
    echo
    [[ "$owner" =~ ^[0-9]+$ && "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || exit 1
    umask 077
    printf 'OWNER_ID=%s\nBOT_TOKEN=%s\nDAILY_LIMIT=2\nINTERVAL=3600\n' "$owner" "$token" > /etc/metro-bot.env
fi
systemctl enable metro
systemctl restart metro
sleep 5
systemctl is-active metro
