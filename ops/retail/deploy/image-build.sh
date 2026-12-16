#!/usr/bin/env bash
set -euo pipefail
source apps/erpnext/ops/retail/versions.env
if [[ -r /run/secrets/build_ca ]]; then
    export CURL_CA_BUNDLE=/run/secrets/build_ca GIT_SSL_CAINFO=/run/secrets/build_ca
    export SSL_CERT_FILE=/run/secrets/build_ca NODE_EXTRA_CA_CERTS=/run/secrets/build_ca
fi
curl -fsSL 'https://github.com/astral-sh/uv/releases/download/0.13.9/uv-x86_64-unknown-linux-gnu.tar.gz' \
    -o /opt/toolchain/uv.tar.gz
printf '%s  %s\n' a7fbaff2b9a271d85c1bdb540941090fd1ce011797b4abeb48e4dcd39c2471d5 /opt/toolchain/uv.tar.gz | sha256sum --check
tar -xzf /opt/toolchain/uv.tar.gz -C /opt/toolchain --strip-components=1 uv-x86_64-unknown-linux-gnu/uv
rm /opt/toolchain/uv.tar.gz
mkdir -p /opt/toolchain/bin /opt/toolchain/node
mv /opt/toolchain/uv /opt/toolchain/bin/uv
curl -fsSL "https://nodejs.org/dist/v${RETAIL_NODE}/node-v${RETAIL_NODE}-linux-x64.tar.xz" -o /opt/toolchain/node.tar.xz
curl -fsSL "https://nodejs.org/dist/v${RETAIL_NODE}/SHASUMS256.txt" \
    | awk -v file="node-v${RETAIL_NODE}-linux-x64.tar.xz" '$2 == file {print $1 "  /opt/toolchain/node.tar.xz"}' \
    | sha256sum --check
tar -xJf /opt/toolchain/node.tar.xz -C /opt/toolchain/node --strip-components=1
rm /opt/toolchain/node.tar.xz
npm install -g "yarn@${RETAIL_YARN}"
uv venv --python "$RETAIL_PYTHON" env
uv venv --python "$RETAIL_PYTHON" /opt/toolchain/bench
uv pip install --python /opt/toolchain/bench/bin/python "frappe-bench==${RETAIL_BENCH}" supervisor==4.3.0
for command in bench supervisord supervisorctl; do
    ln -s "/opt/toolchain/bench/bin/$command" "/opt/toolchain/bin/$command"
done

git init -q apps/frappe
git -C apps/frappe remote add origin https://github.com/frappe/frappe.git
git -C apps/frappe fetch --depth 1 origin "$RETAIL_FRAPPE_REV"
git -C apps/frappe checkout --detach FETCH_HEAD
[[ "$(git -C apps/frappe rev-parse HEAD)" == "$RETAIL_FRAPPE_REV" ]]
patch_dir="$PWD/apps/erpnext/ops/retail/deploy/patches"
git -C apps/frappe apply --check "$patch_dir/frappe-meteorjson.patch"
git -C apps/frappe apply "$patch_dir/frappe-meteorjson.patch"
ln -s /opt/retail/apps/erpnext/apps/retail_management apps/retail_management
printf '%s\n' frappe erpnext retail_management > sites/apps.txt
printf '%s\n' '{"socketio_port":9000}' > sites/common_site_config.json

yarn_flags=(--frozen-lockfile --non-interactive --network-timeout 240000 --network-concurrency 4)
yarn --cwd apps/frappe install "${yarn_flags[@]}"
yarn --cwd apps/frappe/island-toolchain install "${yarn_flags[@]}"
yarn --cwd apps/erpnext install "${yarn_flags[@]}" --ignore-scripts
yarn --cwd apps/erpnext/banking install "${yarn_flags[@]}"
yarn --cwd apps/erpnext/islands install "${yarn_flags[@]}"

uv pip install --python env/bin/python --require-hashes --only-binary :all: --no-deps \
    -r "$patch_dir/meteorjson-linux-x86_64.txt"
uv pip install --python env/bin/python -e apps/frappe -e apps/erpnext -e apps/retail_management
uv pip check --python env/bin/python
/opt/toolchain/bench/bin/python -c 'import importlib.util; assert importlib.util.find_spec("orjson") is None'
env/bin/python -c 'import importlib.util, meteorjson; assert meteorjson.__version__ == "3.13.0"; assert importlib.util.find_spec("orjson") is None'
(cd sites && python -m frappe.utils.bench_helper frappe build --production --force)
uv pip freeze --python env/bin/python > config/python-packages.txt
uv pip freeze --python /opt/toolchain/bench/bin/python > config/bench-packages.txt
dpkg-query -W > config/system-packages.txt
cp apps/erpnext/ops/retail/versions.env config/versions.env
printf '%s\n' "$1" > config/source-revision
cp -a sites/assets release-assets

# Completed webpack/esbuild output is served from public directories. The
# island build toolchains and ERPNext's frontend packages are build inputs.
rm -rf apps/frappe/island-toolchain/node_modules apps/erpnext/node_modules \
    apps/erpnext/banking/node_modules apps/erpnext/islands/node_modules /home/retail/.npm/_cacache
