# Upstream release image with this fork's backend on top.
# fork/update.sh keeps the version in step with the merged release.
ARG FRIGATE_VERSION=0.18.4
# Image flavor, for example "-tensorrt" or "-rocm"
ARG FRIGATE_VARIANT=

FROM ghcr.io/blakeblackshear/frigate:${FRIGATE_VERSION}${FRIGATE_VARIANT}

COPY frigate /opt/frigate/frigate
COPY migrations /opt/frigate/migrations
COPY web/public/locales/en/config /opt/frigate/web/locales/en/config
