#!/usr/bin/env bash
# Restore a stopped snapshot to a different Compose project, without overwriting current volumes.
set -euo pipefail
umask 077
[[ ${2:-} == approved-offline-recovery ]]
cd "${1:?Private backup folder required}"
sha256sum -c SHA256SUMS
image=$(cat image.id)
[[ "$image" =~ ^sha256:[a-f0-9]{64}$ ]]
[[ -z $(docker ps -q --filter label=com.docker.compose.project=uchet-local-test) ]]
if ! docker image inspect "$image" >/dev/null 2>&1; then docker load -i previous.tar; fi
project="uchet-recovery-$(date +%s)"
mkdir "$project"
cp compose.yaml site.env "$project/"
tar -C "$project" -xf archives.tar
tar -C "$project" -xf tls.tar
cd "$project"
tag=uchet-retail:$project
docker tag "$image" "$tag"
export RETAIL_PROJECT=$project RETAIL_IMAGE="$tag" RETAIL_BIND=127.0.0.1
export RETAIL_PRIVATE_DIR="$PWD/run/retail/private" RETAIL_TLS_DIR="$PWD/tls" RETAIL_BACKUP_DIR="$PWD/backups"
dc=(docker compose -p "$project" -f compose.yaml --env-file site.env)
# Pre-fill empty volumes before Compose can copy image contents into them.
printf 'volumes:\n' > recovery.yaml
for volume in sites db-data queue-data; do
    actual="${project}_$volume"
    if docker volume inspect "$actual" >/dev/null 2>&1; then exit 1; fi
    docker volume create --label "com.docker.compose.project=$project" "$actual"
    printf '  %s: {external: true, name: %s}\n' "$volume" "$actual" >>recovery.yaml
    [[ $(docker volume inspect "$actual" --format '{{index .Labels "com.docker.compose.project"}}') == "$project" ]]
    docker run --rm -i -u 0 --network none --entrypoint sh -v "$actual:/dest" "$image" \
        -ec 'cd /dest; test -z "$(ls -A)"; tar -xpf -' < "../$volume.tar"
done
"${dc[@]}" -f recovery.yaml create --no-build --pull never db cache queue app proxy
echo "Recovered stopped project: $project. Verify before starting or accepting traffic."
