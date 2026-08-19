#!/usr/bin/env bash
# deploy.sh — pull latest code, run migrations, restart the service.
#
# Prerequisites (run once as root):
#   visudo  →  add:  netrepo ALL=(ALL) NOPASSWD: /bin/systemctl restart <SYSTEMD_SERVICE>
#
# Usage:
#   sudo -u netrepo bash deploy.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Load environment (sets SYSTEMD_SERVICE and PORT)
if [ -f .env ]; then
    export $(grep -v '^#' .env | xargs)
fi

echo "=== Net Repository deploy ==="
echo "Service : ${SYSTEMD_SERVICE:-netrepo}"
echo "Port    : ${PORT:-8001}"
echo ""

echo "→ Pulling latest code…"
git pull

echo "→ Activating virtualenv and installing dependencies…"
if [ ! -d venv ]; then
    python3 -m venv venv
fi
source venv/bin/activate
pip install -q -r requirements.txt

echo "→ Running migrations…"
python3 migrate.py

echo "→ Restarting service…"
sudo systemctl restart "${SYSTEMD_SERVICE:-netrepo}"

echo "✓ Deploy complete."
