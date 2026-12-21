#!/usr/bin/env bash
# Prepare a local image layer from a verified 15.4 parent without starting the site.
set -euo pipefail
umask 077

kit=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
baseline=acbb9a5860a1561d38a6e456c63bc473885aece5
runtime_baseline=f78ada22dec510b48380e7b76b21af0ab3f8ea3b
source_image=${1:?Укажите локальный образ этапа 15.4}
mode=${2:-build}
[[ "$mode" == "build" || "$mode" == "check" ]]
prefix=apps/retail_management
image_path=/opt/retail/apps/erpnext/$prefix
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT

if [[ -f "$kit/runtime.patch" ]]; then
	(cd "$kit" && sha256sum --check SHA256SUMS)
	revision=$(cat "$kit/revision")
	cp "$kit/runtime.patch" "$temp/runtime.patch"
else
	repo=$(git -C "$kit" rev-parse --show-toplevel)
	revision=$(git -C "$repo" rev-parse HEAD)
	git -C "$repo" merge-base --is-ancestor "$baseline" "$revision"
	git -C "$repo" diff --no-ext-diff --no-renames "$baseline" "$revision" -- "$prefix" > "$temp/runtime.patch"
fi
[[ "$revision" =~ ^[a-f0-9]{40}$ && -s "$temp/runtime.patch" ]]
image_id=$(docker image inspect "$source_image" --format '{{.Id}}')
current=$(docker run --rm --network none --entrypoint cat "$image_id" /opt/retail/config/source-revision)
if [[ "$current" != "$baseline" && "$current" != "$runtime_baseline" ]]; then
	echo "Ожидается проверенный слой 15.4, найден $current." >&2
	exit 1
fi

mkdir "$temp/layer"
mapfile -t paths < <(sed -n 's|^+++ b/apps/retail_management/||p' "$temp/runtime.patch")
(( ${#paths[@]} > 0 ))
for path in "${paths[@]}"; do
	[[ "$path" =~ ^([a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(py|html|json|js|css|toml)$ ]]
	mkdir -p "$temp/layer/$(dirname "$path")"
	if docker run --rm --network none --entrypoint test "$image_id" -f "$image_path/$path"; then
		docker run --rm --network none --entrypoint cat "$image_id" "$image_path/$path" > "$temp/layer/$path"
	fi
done
(
	cd "$temp/layer"
	git apply --check -p3 "$temp/runtime.patch"
	git apply -p3 "$temp/runtime.patch"
)
echo "Патч применим к образу $image_id"
if [[ "$mode" == "check" ]]; then exit 0; fi

parent="uchet-retail:stage155-parent-${image_id:7}"
tag="uchet-retail:stage155-${revision:0:12}-${image_id:7:10}"
if docker image inspect "$tag" >/dev/null 2>&1; then
	echo "Тег $tag уже существует." >&2
	exit 1
fi
docker image tag "$image_id" "$parent"
cat > "$temp/Dockerfile" <<EOF
FROM $parent
COPY --chown=retail:retail layer/ $image_path/
WORKDIR /opt/retail
RUN printf '%s\\n' "$revision" > config/source-revision && python -m compileall -q "$image_path"
LABEL org.opencontainers.image.revision=$revision
EOF
docker build --network none --pull=false -t "$tag" "$temp"
printf 'Кандидат %s\n' "$tag"
docker image inspect "$tag" --format '{{.Id}}'
