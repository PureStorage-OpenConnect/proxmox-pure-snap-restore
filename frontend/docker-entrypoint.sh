#!/bin/sh
# Run by the nginx image's /docker-entrypoint.sh before nginx starts.
# Generates a self-signed cert/key pair if /data/certs is empty so the server
# can come up on first boot. Operators replace these via the Settings UI.
set -e

CERT_DIR="${CERT_DIR:-/data/certs}"
CERT_FILE="${CERT_DIR}/cert.pem"
KEY_FILE="${CERT_DIR}/key.pem"

mkdir -p "$CERT_DIR"

if [ ! -s "$CERT_FILE" ] || [ ! -s "$KEY_FILE" ]; then
  echo "[tls-bootstrap] generating self-signed TLS certificate at ${CERT_DIR}"
  CN="${TLS_CN:-proxmox-pure-snap-restore}"
  openssl req -x509 -nodes -newkey rsa:2048 \
    -keyout "$KEY_FILE" -out "$CERT_FILE" \
    -days 825 -subj "/CN=${CN}" \
    -addext "subjectAltName=DNS:${CN},DNS:localhost,IP:127.0.0.1" \
    >/dev/null 2>&1
  chmod 600 "$KEY_FILE"
  chmod 644 "$CERT_FILE"
fi

