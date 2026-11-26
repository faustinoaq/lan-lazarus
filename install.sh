#!/usr/bin/env bash
# Despliega en la Raspberry Pi: ./install.sh [host]   (o RPI_HOST en deploy.env)
set -euo pipefail
cd "$(dirname "$0")"
[[ -f deploy.env ]] && source deploy.env
HOST="${1:-${RPI_HOST:-}}"
[[ -n "$HOST" ]] || { echo "uso: ./install.sh <host-de-la-pi>  (o RPI_HOST=... en deploy.env)"; exit 1; }
ssh "$HOST" 'sudo mkdir -p /opt/rpi-wol/static; id rpi-wol >/dev/null 2>&1 || sudo useradd --system --no-create-home --home-dir /var/lib/rpi-wol --shell /usr/sbin/nologin rpi-wol'
tar czf - app.py static rpi-wol.service | ssh "$HOST" 'sudo tar xzf - -C /opt/rpi-wol && \
  sudo install -m644 /opt/rpi-wol/rpi-wol.service /etc/systemd/system/rpi-wol.service && \
  sudo systemctl daemon-reload && sudo systemctl enable rpi-wol && sudo systemctl restart rpi-wol && \
  sleep 1 && systemctl --no-pager status rpi-wol | head -8'
