#!/usr/bin/env bash
set -euo pipefail
deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
project_dir=$(cd -- "$deploy_dir/../../.." && pwd)
: "${RETAIL_CONFIG:?Specify the absolute path to the site env file}"
[[ "$RETAIL_CONFIG" = /* && -r "$RETAIL_CONFIG" ]]
compose=(docker compose --env-file "$RETAIL_CONFIG" -f "$deploy_dir/compose.yaml")
if [[ -n "${RETAIL_OFFLINE_OVERRIDE:-}" ]]; then
    compose+=(-f "$RETAIL_OFFLINE_OVERRIDE")
fi
inside=/opt/retail/apps/erpnext/ops/retail/deploy/inside.sh
tool() {
    "${compose[@]}" run --rm -T tools "$inside" "$@"
}
case "${1:-}" in
    build)
        image=$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["app"]["image"])')
        revision=$(git -C "$project_dir" rev-parse HEAD)
        build_args=()
        if [[ -n "${RETAIL_BUILD_CA:-}" ]]; then
            build_args=(--secret "id=build_ca,src=$RETAIL_BUILD_CA")
        fi
        git -C "$project_dir" archive "$revision" | docker build "${build_args[@]}" \
            -f ops/retail/deploy/Dockerfile -t "$image" --build-arg "RETAIL_SOURCE_REV=$revision" -
        ;;
    package)
        [[ $# = 2 && "$2" = /* ]]
        umask 077
        revision=$(git -C "$project_dir" rev-parse HEAD)
        image=$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["app"]["image"])')
        [[ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" = "$revision" ]]
        mkdir "$2"
        package_dir=$2
        image_list=$("${compose[@]}" config --images | sort -u)
        mapfile -t images <<<"$image_list"
        [[ ${#images[@]} -ge 3 ]]
        aliases=()
        for reference in "${images[@]}"; do
            image_id=$(docker image inspect --format '{{.Id}}' "$reference")
            tag="uchet-offline/image:${image_id#sha256:}"
            docker tag "$image_id" "$tag"
            aliases+=("$reference=$tag")
        done
        "${compose[@]}" --profile manual config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
images = dict(alias.split("=", 1) for alias in sys.argv[1:])
print(json.dumps({"services": {name: {"image": images[info["image"]], "pull_policy": "never"}
    for name, info in services.items()}}, indent=2))
' "${aliases[@]}" > "$package_dir/offline.compose.json"
        portable_images=("${aliases[@]#*=}")
        docker image inspect --format '{"id":{{json .Id}},"repo_digests":{{json .RepoDigests}}}' \
            "${images[@]}" | python3 -c '
import json, sys
revision, *aliases = sys.argv[1:]
images = {}
for alias, image in zip(aliases, sys.stdin, strict=True):
    reference, local_tag = alias.split("=", 1)
    images[reference] = {**json.loads(image), "local_tag": local_tag}
print(json.dumps({"source_revision": revision, "images": images}, indent=2))
' "$revision" "${aliases[@]}" > "$package_dir/RELEASE-MANIFEST.json"
        docker save "${portable_images[@]}" | gzip -1 > "$package_dir/images.tar.gz"
        git -C "$project_dir" archive --format=tar.gz "$revision" > "$package_dir/source.tar.gz"
        (cd "$package_dir" && sha256sum images.tar.gz source.tar.gz offline.compose.json RELEASE-MANIFEST.json > SHA256SUMS)
        ;;
    init|init-synthetic)
        "${compose[@]}" up -d --wait db cache queue
        tool "$1"
        ;;
    business|backup|verify|migrate|status)
        action=$1
        shift
        tool "$action" "$@"
        if [[ "$action" = status ]]; then
            "${compose[@]}" exec -T proxy sh -c 'curl --fail --silent --show-error --cacert /run/retail/tls/fullchain.pem --resolve "$RETAIL_SITE:8443:127.0.0.1" "https://$RETAIL_SITE:8443/api/method/ping"'
            printf '\n'
            "${compose[@]}" ps
        fi
        ;;
    restore)
        [[ $# = 2 ]]
        "${compose[@]}" up -d --wait db cache queue
        tool "$@"
        ;;
    start) "${compose[@]}" up -d --wait ;;
    stop) "${compose[@]}" stop ;;
    restart)
        case "${2:-}" in
            "") "${compose[@]}" restart ;;
            app|proxy|db|cache|queue) "${compose[@]}" restart "$2" ;;
            web|websocket|worker|scheduler)
                "${compose[@]}" exec -T app supervisorctl -c /opt/retail/apps/erpnext/ops/retail/deploy/supervisord.conf restart "$2" ;;
            *) exit 2 ;;
        esac
        ;;
    update)
        # Rehearse a restore and migration on an isolated copy before this command.
        # Set RETAIL_CONFIG to the new image tag and retain the previous image.
        [[ $# = 2 ]]
        tool verify "$2"
        "${compose[@]}" stop proxy app
        tool migrate
        "${compose[@]}" up -d --wait
        ;;
    remove-test)
        [[ "${2:-}" = delete-synthetic-volumes ]]
        project=$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')
        [[ "$project" == *-test ]]
        "${compose[@]}" down --volumes
        ;;
    *)
        echo "Usage: $0 build|package|init|init-synthetic|business|start|stop|restart|status|backup|verify|restore|migrate|update|remove-test" >&2
        exit 2
        ;;
esac
