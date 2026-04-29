#!/usr/bin/env bash
set -euo pipefail

APP_DIR=/opt/proxmox-pure-snap-restore
TARBALL=/tmp/repo.tar.gz
INSTALL_DOCKER=/tmp/install_docker.sh

# 1. Install Docker if missing.
if ! command -v docker >/dev/null 2>&1; then
    echo "[deploy] installing docker"
    bash "$INSTALL_DOCKER"
else
    echo "[deploy] docker already installed: $(docker --version)"
fi

# 2. Unpack repo.
mkdir -p "$APP_DIR"
tar -xzf "$TARBALL" -C "$APP_DIR"
echo "[deploy] repo unpacked to $APP_DIR"

# 3. Generate .env if absent.
cd "$APP_DIR"
if [ ! -f .env ]; then
    echo "[deploy] generating .env"
    SECRET_KEY=$(openssl rand -base64 48 | tr -d '\n')
    # Fernet wants url-safe base64 of 32 bytes.
    ENC_KEY=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\n')'='
    HOST_IP=$(hostname -I | awk '{print $1}')
    cat > .env <<EOF
APP_SECRET_KEY=${SECRET_KEY}
APP_ENCRYPTION_KEY=${ENC_KEY}
APP_DB_URL=sqlite+aiosqlite:////data/app.db
APP_CORS_ORIGINS=http://localhost:8080,http://${HOST_IP}:8080
APP_ADMIN_USERNAME=admin
APP_ADMIN_PASSWORD=
APP_JWT_ALG=HS256
APP_JWT_EXPIRES_MINUTES=480
APP_LOG_LEVEL=INFO
EOF
    chmod 600 .env
    echo "[deploy] admin seeded with blank password; set a new one at first login"
else
    echo "[deploy] .env already present, leaving it alone"
fi

mkdir -p data

# 4. Build & start.
echo "[deploy] building images"
docker compose build
echo "[deploy] starting stack"
docker compose up -d
sleep 3
docker compose ps
echo "[deploy] done. UI -> http://$(hostname -I | awk '{print $1}'):8080  API -> http://$(hostname -I | awk '{print $1}'):8000/api/health"
