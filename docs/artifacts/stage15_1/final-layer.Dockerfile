FROM uchet-retail:stage151
ARG RETAIL_SOURCE_REV
COPY --chown=retail:retail ops/retail/deploy/site_admin.py /opt/retail/apps/erpnext/ops/retail/deploy/site_admin.py
RUN printf '%s\n' "$RETAIL_SOURCE_REV" > /opt/retail/config/source-revision
LABEL org.opencontainers.image.revision=$RETAIL_SOURCE_REV
