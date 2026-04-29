#!/usr/bin/env bash
# Pull the image tag pinned in .env (PPS_IMAGE_TAG) and restart the
# stack. Run from the install directory (default
# /opt/proxmox-pure-snap-restore) on the host.
#
# To upgrade to a specific release without editing .env first, pass the
# tag as the first argument:
#   sudo deploy/upgrade.sh v0.2.1
#
# Rolling back works the same way: deploy/upgrade.sh v0.2.0.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/proxmox-pure-snap-restore}"
cd "$APP_DIR"

if [ "${1:-}" != "" ]; then
    NEW_TAG="$1"
    if grep -q '^PPS_IMAGE_TAG=' .env; then
        sed -i "s|^PPS_IMAGE_TAG=.*|PPS_IMAGE_TAG=${NEW_TAG}|" .env
    else
        echo "PPS_IMAGE_TAG=${NEW_TAG}" >> .env
    fi
    echo "[upgrade] pinned PPS_IMAGE_TAG=${NEW_TAG} in ${APP_DIR}/.env"
fi

docker compose pull
docker compose up -d
sleep 3
docker compose ps
echo "[upgrade] done."
