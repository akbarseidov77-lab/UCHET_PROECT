#!/usr/bin/env bash
set -euo pipefail

retail_repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
source "$retail_repo/ops/retail/versions.env"
: "${RETAIL_BENCH_DIR:?Specify the absolute Bench directory}"
: "${RETAIL_SITE:?Specify the isolated site name}"
[[ "$RETAIL_SITE" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]
cd "$RETAIL_BENCH_DIR"
export FRAPPE_BENCH_ROOT="$PWD" FRAPPE_BENCH_PATH="$PWD"

retail_attach_app() {
    local app_name=$1 app_path=$2
    if [[ -e "apps/$app_name" || -L "apps/$app_name" ]]; then
        [[ "$(realpath "apps/$app_name")" == "$(realpath "$app_path")" ]] || {
            printf 'Bench already has a different checkout of %s\n' "$app_name" >&2
            return 1
        }
    else
        ln -s "$app_path" "apps/$app_name"
    fi
    grep -Fxq "$app_name" sites/apps.txt || printf '%s\n' "$app_name" >> sites/apps.txt
}

retail_install_local_apps() {
    [[ "$(git -C apps/frappe rev-parse HEAD)" == "$RETAIL_FRAPPE_REV" ]]
    git -C "$retail_repo" merge-base --is-ancestor "$RETAIL_ERPNEXT_BASE" HEAD
    retail_attach_app erpnext "$retail_repo"
    retail_attach_app retail_management "$retail_repo/apps/retail_management"
    uv pip install --python env/bin/python -e apps/erpnext -e apps/retail_management
}

case "${1:-}" in
    attach) retail_install_local_apps ;;
    new-demo)
        [[ ! -e "sites/$RETAIL_SITE" ]]
        db_options=(--db-root-username "${RETAIL_DB_ADMIN:-root}")
        if [[ -n "${RETAIL_DB_SOCKET:-}" ]]; then
            db_options+=(--db-socket "$RETAIL_DB_SOCKET")
        fi
        bench new-site "$RETAIL_SITE" "${db_options[@]}" --install-app erpnext
        bench --site "$RETAIL_SITE" set-config retail_demo 1 --parse
        bench --site "$RETAIL_SITE" install-app retail_management
        ;;
    build)
        yarn --cwd apps/erpnext install --ignore-scripts --frozen-lockfile
        yarn --cwd apps/erpnext/banking install --frozen-lockfile
        yarn --cwd apps/erpnext/islands install --frozen-lockfile
        bench build --force
        ;;
    check) bench --site "$RETAIL_SITE" execute retail_management.checks.run ;;
    status)
        bench --site "$RETAIL_SITE" list-apps
        bench --site "$RETAIL_SITE" doctor
        curl -fsS -H "Host: $RETAIL_SITE" "${RETAIL_HTTP_ORIGIN:-http://127.0.0.1:8300}/api/method/ping"
        ;;
    backup) bench --site "$RETAIL_SITE" backup --with-files ;;
    migrate) bench --site "$RETAIL_SITE" migrate ;;
    *) printf 'Usage: %s attach|new-demo|build|check|status|backup|migrate\n' "$0" >&2; exit 2 ;;
esac
