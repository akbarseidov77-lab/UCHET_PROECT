#!/usr/bin/env bash
# Operate on the owner-approved local image only. Never initialize or restore a live site.
set -euo pipefail
umask 077
kit=$(cd -- "$(dirname -- "$0")" && pwd)
cd "$kit"
sha256sum -c SHA256SUMS
rev=$(cat revision)
[[ "$rev" =~ ^[0-9a-f]{40}$ ]]
base=uchet-retail:stage15-history-20261219
target=uchet-retail:stage152-history-${rev:0:12}
root=$HOME/uchet-retail-test
envfile=$HOME/uchet-local-test/site.env
deploy=$root/ops/retail/deploy
project=uchet-local-test
site=uchet.localhost
path=/opt/retail/apps/erpnext/apps/retail_management/retail_management
inside=/opt/retail/apps/erpnext/ops/retail/deploy/inside.sh
unset RETAIL_IMAGE RETAIL_SITE RETAIL_PROJECT COMPOSE_FILE COMPOSE_PROFILES
cd "$root"
exec 9>"$HOME/uchet-local-test/.stage152.lock"
flock -n 9
dc=(docker compose --env-file "$envfile" -f "$deploy/compose.yaml")
tool() { "${dc[@]}" run --rm --no-deps -T tools "$inside" "$@"; }
# No eval/source of site.env. Check effective Compose settings, including environment overrides.
"${dc[@]}" --profile manual config --format json | python3 -c '
import json, sys
c=json.load(sys.stdin)
s=c["services"]
if c["name"] != "uchet-local-test" or any(s[k]["image"]!="uchet-retail:stage15-history-20261219"
 or s[k]["environment"]["RETAIL_SITE"]!="uchet.localhost"
 or s[k]["environment"]["RETAIL_URL"]!="https://uchet.localhost:8443" for k in ("proxy","app","tools")):
 sys.exit("Unexpected site, project or image. Stop.")
'
image=$(docker image inspect "$base" --format '{{.Id}}')
app=$("${dc[@]}" ps -q app)
[[ -n "$app" && $(docker inspect "$app" --format '{{.Image}}') == "$image" ]]
[[ $(docker inspect "$app" --format '{{index .Config.Labels "com.docker.compose.project"}}') == "$project" ]]
echo "Source image $image"
docker exec "$app" cat /opt/retail/config/source-revision
docker exec "$app" test -f "/opt/retail/sites/$site/site_config.json"
if docker inspect "$app" --format '{{range .Mounts}}{{println .Destination}}{{end}}' | grep -q '^/opt/retail/apps'; then
    echo "Mounted code requires separate review"; exit 1
fi
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir "$tmp/layer"
# Only files in this patch enter the build. Existing history modules stay in the parent image.
mapfile -t files < <(sed -n 's|^+++ b/apps/retail_management/retail_management/||p' "$kit/retail.patch")
(( ${#files[@]} > 0 ))
for file in "${files[@]}"; do
    [[ $file =~ ^((www|public)/)?[a-zA-Z0-9_-]+\.(py|html|js|css)$ ]]
    mkdir -p "$tmp/layer/$(dirname "$file")"
    if docker exec "$app" test -f "$path/$file"; then
        docker cp "$app:$path/$file" "$tmp/layer/$file"
        [[ -f "$tmp/layer/$file" && ! -L "$tmp/layer/$file" ]]
        docker run --rm --network none --entrypoint cat "$image" "$path/$file" | cmp - "$tmp/layer/$file"
    fi
done
(
    cd "$tmp/layer"
    git apply --check -p4 "$kit/retail.patch"
    git apply -p4 "$kit/retail.patch"
    docker run --rm -i --network none --entrypoint python "$image" -c 'import ast,sys; ast.parse(sys.stdin.read())' < register.py
)
echo "Patch applies. Check history views and empty dashboard on an isolated copy before Apply."
if [[ ${1:-check} == check ]]; then exit 0; fi
[[ $1 == build || ( $1 == apply && ${2:-} == "$image" && ${3:-} == rehearsed-owner-approved ) ]]
[[ $(grep -c '^RETAIL_IMAGE=' "$envfile") == 1 ]]
[[ $(docker image inspect "$base" --format '{{.Id}}') == "$image" ]]
cat >"$tmp/Dockerfile" <<EOF
FROM $base
COPY --chown=retail:retail layer/ $path/
RUN printf '%s\\n' "$rev" > /opt/retail/config/source-revision
LABEL org.opencontainers.image.revision=$rev
EOF
if [[ $1 == build ]]; then
    docker build --network none --pull=false -t "$target" -f "$tmp/Dockerfile" "$tmp"
    docker run --rm --network none --entrypoint python "$target" -m compileall -q "$path"
    echo "Candidate $target"
    docker image inspect "$target" --format '{{.Id}}'
    exit 0
fi
[[ ${4:-} == "$(docker image inspect "$target" --format '{{.Id}}')" ]]
for file in "${files[@]}"; do
    docker run --rm --network none --entrypoint cat "$target" "$path/$file" | cmp - "$tmp/layer/$file"
done
tool status | python3 -c '
import json,sys
d=json.load(sys.stdin)
if d["imports_pending"] or d["valuation_pending"]: sys.exit("Wait for background operations")
'
backup=$(mktemp -d "$HOME/uchet-backup-152-XXXXXXXX")
echo "Private rollback folder: $backup"
cp -a "$envfile" "$backup/site.env"
printf '%s\n' "$image" > "$backup/image.id"
docker image save -o "$backup/previous.tar" "$base"
cp -a "$deploy/compose.yaml" "$backup/compose.yaml"
# Capture external archives and private configuration before scheduled pruning can run.
"${dc[@]}" stop proxy app
echo "Service stopped. Keep it stopped if any subsequent verification fails."
"${dc[@]}" run --rm --no-deps -T tools tar -C / -cf - backups run/retail/private > "$backup/archives.tar"
"${dc[@]}" run --rm --no-deps -T proxy tar -C /run/retail -cf - tls > "$backup/tls.tar"
tool backup > "$backup/backup.log"
name=$(tail -1 "$backup/backup.log")
[[ $name == "$site"-* && $name != */* ]]
tool verify "$name"
"${dc[@]}" stop db cache queue
for volume in sites db-data queue-data; do
    actual="${project}_$volume"
    [[ $(docker volume inspect "$actual" --format '{{index .Labels "com.docker.compose.project"}}') == "$project" ]]
    docker run --rm --network none -u 0 --entrypoint tar -v "$actual:/source:ro" "$image" -C /source -cf - . > "$backup/$volume.tar"
done
(cd "$backup"; for f in *.tar; do tar tf "$f" >/dev/null; done; sha256sum *.tar site.env image.id compose.yaml > SHA256SUMS; sha256sum -c SHA256SUMS)
"${dc[@]}" up -d --wait db cache queue
export RETAIL_IMAGE=$target
tool migrate
"${dc[@]}" up -d --wait --no-build app
# Persist the tag without changing any other settings.
cmp "$envfile" "$backup/site.env"
sed -i "s|^RETAIL_IMAGE=.*|RETAIL_IMAGE=$target|" "$envfile"
unset RETAIL_IMAGE
"${dc[@]}" up -d --wait --no-build proxy
RETAIL_CONFIG=$envfile bash "$deploy/retail-deploy.sh" status
"${dc[@]}" exec -T proxy curl -fsS --cacert /run/retail/tls/fullchain.pem --resolve "$site:8443:127.0.0.1" "https://$site:8443/assets/retail_management/retail-register.js" >/dev/null
echo "Verify today's balances, photos, historical Excel sales and dashboard before reopening."
