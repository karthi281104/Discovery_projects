#!/bin/sh
set -eu

CERT_SRC_DIR="/etc/nginx/certs"
CERT_RUN_DIR="/tmp/certs"
mkdir -p "$CERT_RUN_DIR"

if [ -r "$CERT_SRC_DIR/tls.crt" ] && [ -r "$CERT_SRC_DIR/tls.key" ]; then
  cp "$CERT_SRC_DIR/tls.crt" "$CERT_RUN_DIR/tls.crt"
  cp "$CERT_SRC_DIR/tls.key" "$CERT_RUN_DIR/tls.key"
  chmod 0644 "$CERT_RUN_DIR/tls.crt"
  chmod 0600 "$CERT_RUN_DIR/tls.key"
else
  # Generate a local fallback certificate when external TLS certificates are not yet mounted
  openssl req -x509 -nodes -newkey rsa:2048 -days 30 \
    -keyout "$CERT_RUN_DIR/tls.key" \
    -out "$CERT_RUN_DIR/tls.crt" \
    -subj "/CN=${TLS_COMMON_NAME:-localhost}" \
    -addext "subjectAltName=DNS:${TLS_COMMON_NAME:-localhost},DNS:localhost,IP:127.0.0.1" >/dev/null 2>&1
  chmod 0644 "$CERT_RUN_DIR/tls.crt"
  chmod 0600 "$CERT_RUN_DIR/tls.key"
fi

exec "$@"

