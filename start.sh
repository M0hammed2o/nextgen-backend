#!/bin/sh
set -e

echo "==> Running database migrations..."
alembic upgrade head
echo "==> Migrations complete. Starting server..."

# Client IP: uvicorn's own proxy-header handling is OFF (--no-proxy-headers).
# `--forwarded-allow-ips "*"` made uvicorn take the LEFTMOST X-Forwarded-For
# entry, which the client controls, so anyone could forge their rate-limit
# bucket. backend/app/core/proxy.py (TrustedProxyMiddleware) sets
# request.client from the RIGHTMOST trusted hop instead: TRUSTED_PROXY_HOPS
# (default 1 = one trusted proxy, the platform edge) entries counted from the
# right of X-Forwarded-For. Set TRUSTED_PROXY_HOPS=0 to ignore the header.
exec uvicorn backend.app.main:app \
    --host 0.0.0.0 \
    --port "${PORT:-10000}" \
    --workers "${WEB_CONCURRENCY:-1}" \
    --no-proxy-headers
