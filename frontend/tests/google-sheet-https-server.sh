#!/usr/bin/env bash
# Isolated local browser fixture only. Use a runtime certificate, not mkcert
# downloads or machine trust changes, and always remove the temporary key.
set -euo pipefail
umask 077
certificate_dir="$(mktemp -d)"
server_pid=""
cleanup() {
  if [[ -n "$server_pid" ]]; then
    kill "$server_pid" 2>/dev/null || true
    wait "$server_pid" 2>/dev/null || true
  fi
  rm -rf "$certificate_dir"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=127.0.0.1 \
  -addext subjectAltName=IP:127.0.0.1 -keyout "$certificate_dir/key.pem" -out "$certificate_dir/cert.pem" >/dev/null 2>&1
./node_modules/.bin/next dev --hostname 127.0.0.1 --port 3443 --experimental-https \
  --experimental-https-key "$certificate_dir/key.pem" --experimental-https-cert "$certificate_dir/cert.pem" &
server_pid="$!"
wait "$server_pid"
server_pid=""
