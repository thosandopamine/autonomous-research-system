#!/bin/sh
# Autonomous Research System — portable runner (share = take the app).
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.lock
fi
export ARS_DATA_DIR="${ARS_DATA_DIR:-$PWD/runtime}"
mkdir -p "$ARS_DATA_DIR"
# Bundle restore: if a bundled DB exists and runtime has none, install it.
if [ -f data/app.sqlite3 ] && [ ! -f "$ARS_DATA_DIR/app.sqlite3" ]; then
  cp data/app.sqlite3 "$ARS_DATA_DIR/app.sqlite3"
  echo "Installed bundled database. Open /login to set up a NEW owner."
fi
# Local HTTP only: allow non-Secure cookies on 127.0.0.1. Behind HTTPS,
# unset this (cookies become Secure automatically).
export ARS_ALLOW_INSECURE_HTTP_LOCAL="${ARS_ALLOW_INSECURE_HTTP_LOCAL:-1}"
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${ARS_PORT:-8000}"
