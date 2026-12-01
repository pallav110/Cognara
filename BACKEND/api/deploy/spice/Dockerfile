# Thin wrapper around the official Spice runtime:
# official image is distroless (no shell/curl), so we copy `spiced`
# onto Debian for healthchecks + secret-reload restarts.
ARG SPICE_IMAGE=spiceai/spiceai:latest
FROM ${SPICE_IMAGE} AS spice

# Ubuntu 24.04: spiced needs glibc >= 2.39 (Debian bookworm is 2.36).
FROM ubuntu:24.04

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=spice /usr/local/bin/spiced /usr/local/bin/spiced
COPY --from=spice /usr/local/bin/libpdfium.so /usr/local/bin/libpdfium.so
COPY run_spice.sh /usr/local/bin/run_spice.sh
RUN chmod +x /usr/local/bin/run_spice.sh

ENV LD_LIBRARY_PATH=/usr/local/bin
ENV HOME=/app
ENV TMPDIR=/app/tmp
WORKDIR /app

ENTRYPOINT ["/usr/local/bin/run_spice.sh"]
