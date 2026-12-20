#!/usr/bin/env bash
# Assemble a candidate layer from the actual local image. Does not start Compose.
set -euo pipefail
umask 077

repo=$(git -C "$(dirname -- "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)
baseline=6eb9a16077bda482a48b37a170a34fa09c209cd6
local_baseline=50b9c96b8ce89dbedd7a6c1e8377c59214c9f4c8
source_image=${1:?Укажите локальный образ этапа 15.2}
revision=$(git -C "$repo" rev-parse HEAD)
git -C "$repo" merge-base --is-ancestor "$baseline" "$revision"
prefix=apps/retail_management/retail_management
image_path=/opt/retail/apps/erpnext/$prefix
image_id=$(docker image inspect "$source_image" --format '{{.Id}}')
base_revision=$(docker run --rm --network none --entrypoint cat "$image_id" /opt/retail/config/source-revision)
if [[ "$base_revision" != "$baseline" && "$base_revision" != "$local_baseline" ]]; then
	echo "Исходная ревизия $base_revision отличается от этапа 15.2. Проверьте состав образа." >&2
	exit 1
fi
image_tag="uchet-retail:stage153-${revision:0:12}-${image_id:7:10}"
if docker image inspect "$image_tag" >/dev/null 2>&1; then
	echo "Тег $image_tag уже существует. Проверьте имеющийся кандидат." >&2
	exit 1
fi

temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
working=$temp/layer
mkdir "$working"
mapfile -t paths < <(git -C "$repo" diff --name-only --no-renames "$baseline" "$revision" -- "$prefix")
(( ${#paths[@]} > 0 ))
for path in "${paths[@]}"; do
	[[ "$path" == "$prefix/"* ]]
	internal=${path#"$prefix/"}
	[[ "$internal" =~ ^([a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(py|html|json|js|css)$ ]]
	mkdir -p "$working/$(dirname "$internal")"
	if docker run --rm --network none --entrypoint test "$image_id" -f "$image_path/$internal"; then
		docker run --rm --network none --entrypoint cat "$image_id" "$image_path/$internal" > "$working/$internal"
	elif git -C "$repo" cat-file -e "$baseline:$path" 2>/dev/null; then
		echo "В образе отсутствует $internal." >&2
		exit 1
	fi
	git -C "$repo" cat-file -e "$revision:$path"
done
git -C "$repo" diff --no-ext-diff --no-renames "$baseline" "$revision" -- "${paths[@]}" > "$temp/retail.patch"
(
	cd "$working"
	# With this path, any conflict in ported owner or POS pages ends the build before a new image exists.
	git apply --check -p4 "$temp/retail.patch"
	git apply -p4 "$temp/retail.patch"
)
docker image tag "$image_id" "uchet-retail:stage153-parent-${image_id:7}"
cat > "$temp/Dockerfile" <<EOF
FROM uchet-retail:stage153-parent-${image_id:7}
COPY --chown=retail:retail layer/ $image_path/
WORKDIR /opt/retail
RUN printf '%s\\n' "$revision" > config/source-revision && python -m compileall -q "$image_path"
LABEL org.opencontainers.image.revision=$revision
EOF
docker build --network none --pull=false -t "$image_tag" "$temp"
printf 'Исходный образ %s\n' "$image_id"
printf 'Кандидат %s\n' "$image_tag"
docker image inspect "$image_tag" --format '{{.Id}}'
