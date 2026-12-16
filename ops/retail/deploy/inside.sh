#!/usr/bin/env bash
set -euo pipefail
umask 077
op_dir=/opt/retail/apps/erpnext/ops/retail/deploy
case "$1" in
    init|init-synthetic|restore|migrate|business)
        # The maintenance service reads host-owned secrets as container root.
        # Serving processes use the unprivileged retail account.
        trap 'chown -hR retail:retail /opt/retail/sites' EXIT
        ;;
esac
if [[ "$1" == backup ]]; then
    flock -x /backups/.retail.lock python -P "$op_dir/site_admin.py" "$@"
else
    python -P "$op_dir/site_admin.py" "$@"
fi
