#!/usr/bin/env bash
# Prepare a local image layer from a verified 15.3 parent without starting the site.
set -euo pipefail
umask 077

kit=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
baseline=1fa3e5cc733b66cc7c20827244497100e1e706ff
source_image=${1:?Укажите локальный образ этапа 15.3}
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
if [[ "$current" != "$baseline" ]]; then
	echo "Ожидается слой 15.3 $baseline, найден $current." >&2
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

arch=$(docker image inspect "$image_id" --format '{{.Architecture}}')
case "$arch" in
	amd64)
		wheel=zxing_cpp-3.0.0-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl
		digest=489fc0ab4af893e1b10b58b70c34db80fbbaf6e5c27c216e8f3f2367cf18a45d
		url=https://files.pythonhosted.org/packages/f8/e4/dd9ce2a725c83c15b1bc45b3d4e6be30f9528bcb9a4749002e1c4c8dca51
		;;
	arm64)
		wheel=zxing_cpp-3.0.0-cp314-cp314-manylinux_2_26_aarch64.manylinux_2_28_aarch64.whl
		digest=27901910b14e2d6a6f8eba585249d02ac23660de1a6fef3dc3a283bb017c41d0
		url=https://files.pythonhosted.org/packages/0a/3b/b76d979f74f09a7d764fe4c22583ba8322ef0f347e3193eceb1461b84913
		;;
	*) echo "Нет закреплённого колеса для архитектуры $arch." >&2; exit 1 ;;
esac
curl --fail --silent --show-error --location "$url/$wheel" -o "$temp/$wheel"
(cd "$temp" && printf '%s  %s\n' "$digest" "$wheel" | sha256sum --check)
parent="uchet-retail:stage154-parent-${image_id:7}"
tag="uchet-retail:stage154-${revision:0:12}-${image_id:7:10}"
if docker image inspect "$tag" >/dev/null 2>&1; then
	echo "Тег $tag уже существует." >&2
	exit 1
fi
docker image tag "$image_id" "$parent"
cat > "$temp/Dockerfile" <<EOF
FROM $parent
RUN --mount=type=bind,source=$wheel,target=/tmp/$wheel UV_CACHE_DIR=/tmp/zxing154-cache uv pip install --offline --no-deps --python /opt/retail/env/bin/python /tmp/$wheel && python -c 'import zxingcpp'
COPY --chown=retail:retail layer/ $image_path/
WORKDIR /opt/retail
RUN printf '%s\\n' "$revision" > config/source-revision && python -m compileall -q "$image_path"
LABEL org.opencontainers.image.revision=$revision
EOF
docker build --network none --pull=false -t "$tag" "$temp"
printf 'Кандидат %s\n' "$tag"
docker image inspect "$tag" --format '{{.Id}}'
