#!/bin/sh
set -e

exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port "${HEMS_PORT:-8099}" --proxy-headers --forwarded-allow-ips="*"
