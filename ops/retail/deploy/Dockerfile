# syntax=docker/dockerfile:1
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
SHELL ["/bin/bash", "-eu", "-o", "pipefail", "-c"]
RUN --mount=type=secret,id=build_ca,target=/run/secrets/build_ca,mode=0444 apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt_tls=() \
    && if [[ -r /run/secrets/build_ca ]]; then apt_tls=(-o Acquire::https::CaInfo=/run/secrets/build_ca); fi \
    && apt-get "${apt_tls[@]}" update \
    && apt-get "${apt_tls[@]}" install -y --no-install-recommends build-essential pkg-config git curl openssl \
       libmariadb-dev mariadb-client nginx file gettext fonts-dejavu-core libpango-1.0-0 \
       libpangoft2-1.0-0 libharfbuzz0b shared-mime-info tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home retail \
    && mkdir -p /opt/retail/{apps,sites/assets,config,logs} /opt/toolchain \
    && chown -R retail:retail /opt/retail /opt/toolchain
ENV DEBIAN_FRONTEND=noninteractive
ENV PATH=/opt/retail/env/bin:/opt/toolchain/node/bin:/opt/toolchain/bin:$PATH \
    UV_PYTHON_INSTALL_DIR=/opt/toolchain/python UV_SYSTEM_CERTS=true \
    FRAPPE_BENCH_ROOT=/opt/retail FRAPPE_BENCH_PATH=/opt/retail
USER retail
WORKDIR /opt/retail

COPY --chown=retail:retail . apps/erpnext/
ARG RETAIL_SOURCE_REV=unrecorded
RUN --mount=type=secret,id=build_ca,target=/run/secrets/build_ca,mode=0444 \
    --mount=type=cache,target=/home/retail/.cache/yarn,uid=1000,gid=1000 \
    --mount=type=cache,target=/home/retail/.cache/uv,uid=1000,gid=1000 \
    bash apps/erpnext/ops/retail/deploy/image-build.sh "$RETAIL_SOURCE_REV"
EXPOSE 8000 9000 8443
ENTRYPOINT ["/usr/bin/tini", "--"]
LABEL org.opencontainers.image.revision=$RETAIL_SOURCE_REV
