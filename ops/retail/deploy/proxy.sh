#!/usr/bin/env bash
set -euo pipefail
[[ "${RETAIL_SITE:-}" =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]]
export RETAIL_SITE
envsubst '${RETAIL_SITE}' < /opt/retail/apps/erpnext/ops/retail/deploy/nginx.conf > /tmp/retail-nginx.conf
exec nginx -c /tmp/retail-nginx.conf -g 'daemon off;'
