# openRuyi Lookout — single-container image.
#
# Fedora base: native `rpm` Python bindings and git are first-class here, which
# is why the SPEC source and version comparison need no extra tooling. The image runs
# on compatible Linux kernels (see docs/deployment.md confinement requirements); the host
# distribution is independent of the Fedora base image. One supervisor process runs the API, the web
# server, and the periodic collectors — a container has no systemd user timers.
#
# openRuyi packaging repository: https://github.com/openRuyi-Project/openRuyi
# SPDX-FileCopyrightText: (C) 2026 Institute of Software, Chinese Academy of Sciences (ISCAS)
# SPDX-FileCopyrightText: (C) 2026 openRuyi Project Contributors
# SPDX-License-Identifier: MulanPSL-2.0

# ---- frontend build stage -------------------------------------------------
ARG FEDORA_IMAGE=registry.fedoraproject.org/fedora:43@sha256:7bc1df1ba612dfd63f1eae89b6a91a7d75b2df994f4c35287e4165375c5ce1fd
ARG NODE_IMAGE=docker.io/library/node:26.11.1-bookworm-slim@sha256:86f07bc9c5dce4578cf37e5a418b7bfc7f817cda25cde66e2b66e95ed86c4567
ARG CHECK_RUNTIME_IMAGE=application
FROM ${NODE_IMAGE} AS frontend-dependencies
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
COPY frontend/scripts/harden-http-cache.cjs frontend/scripts/adapt-redocly.cjs ./scripts/
RUN npm install --global npm@12.2.0 \
    && node --version && npm --version && npm ci
FROM frontend-dependencies AS frontend
COPY frontend/ ./
COPY LICENSES/ /build/LICENSES/
ENV ASTRO_TELEMETRY_DISABLED=1
RUN npm run quality && npm run check && npm run build && npm prune --omit=dev

# ---- Python dependency build stage ----------------------------------------
FROM ${FEDORA_IMAGE} AS python-builder
ARG SYSTEM_REFRESH=manual
# Build native pip extensions on the same Fedora/Python ABI as the runtime.
# Compilers and development headers never enter the final image.
RUN echo "System dependency refresh: $SYSTEM_REFRESH" && dnf install -y \
        python3 python3-pip python3-devel \
        gcc gcc-c++ make libcurl-devel openssl-devel autoconf automake libtool \
    && dnf clean all

COPY backend/requirements.lock /tmp/requirements.lock
RUN python3 -m venv --system-site-packages /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip==26.2.1 \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.lock \
    && rm -f /tmp/requirements.lock \
    && /opt/venv/bin/python -m pip uninstall --yes pip

FROM python-builder AS application-metadata
ARG RELEASE_VERSION="development"
COPY backend/pyproject.toml /build/pyproject.toml
COPY scripts/stamp-release-version.py /build/stamp-release-version.py
RUN /opt/venv/bin/python /build/stamp-release-version.py /build/pyproject.toml "$RELEASE_VERSION"
ARG SOURCE_REVISION=""
RUN printf '%s\n' "$SOURCE_REVISION" > /build/source-revision

# ---- runtime stage --------------------------------------------------------
FROM ${FEDORA_IMAGE} AS runtime-system
ARG SYSTEM_REFRESH=manual
# Keep native rpm and the existing Python RPM macro surface for SPEC parsing.
# pycurl needs the shared curl/OpenSSL libraries, not their development headers.
RUN echo "System dependency refresh: $SYSTEM_REFRESH" && dnf install -y \
        python3 python3-rpm rpm-build systemd-rpm-macros \
        python-rpm-macros python3-rpm-macros pyproject-rpm-macros python3-rpm-generators \
        git libstdc++ libatomic libcurl openssl-libs libseccomp catatonit \
    && dnf clean all
FROM runtime-system AS application
# Build, test and runtime use the same Node/npm, independent of Fedora updates.
COPY --from=frontend /usr/local/bin/node /usr/local/bin/node
COPY --from=frontend /usr/local/lib/node_modules/npm/ /usr/local/lib/node_modules/npm/
COPY --from=frontend /usr/local/LICENSE /usr/local/share/licenses/node/LICENSE
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version && npm --version
RUN install -d -m 0755 -o 10001 -g 10001 /home/tracker /data
ENV HOME=/home/tracker
USER 10001:10001
COPY --from=python-builder /opt/venv/ /opt/venv/

WORKDIR /app
COPY backend/ /app/backend/
COPY --from=application-metadata /build/pyproject.toml /app/backend/pyproject.toml
COPY --from=application-metadata /build/source-revision /app/backend/source-revision
COPY config/ /app/config/
COPY deploy/ /app/deploy/
COPY LICENSE /app/LICENSE
COPY LICENSES/ /app/LICENSES/
COPY --from=frontend /build/frontend/dist/ /app/frontend/dist/
COPY --from=frontend /build/frontend/node_modules/ /app/frontend/node_modules/
COPY frontend/server.mjs /app/frontend/server.mjs

# State and the managed SPEC clone live on a mounted volume, outside the image.
ENV PYTHONPATH=/app/backend \
    TRACKER_CONFIG=/config/tracker.toml \
    TRACKER_DB=/data/state/tracker.sqlite3 \
    TRACKER_SPEC_REPO=/data/spec-full.git \
    PORT=8080 \
    GIT_TERMINAL_PROMPT=0 \
    PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin
# The deployment entrypoints mount explicit persistent storage; no anonymous volume.
EXPOSE 8080

ARG SOURCE_REVISION=""
ARG SOURCE_URL=""
ARG RELEASE_VERSION="development"
ARG FEDORA_IMAGE
# LABEL inherits Fedora's legacy application identity; omitting it would retain
# Fedora's URL/name/version on this image. Empty values suppress that attribution.
LABEL name="" vendor="" version="" license="" \
      org.opencontainers.image.name="" \
      org.opencontainers.image.url="" \
      org.opencontainers.image.license=""
LABEL org.opencontainers.image.revision=$SOURCE_REVISION \
      org.opencontainers.image.source=$SOURCE_URL \
      org.opencontainers.image.base.name=$FEDORA_IMAGE \
      org.opencontainers.image.version=$RELEASE_VERSION \
      org.opencontainers.image.title="openRuyi Lookout" \
      org.opencontainers.image.vendor="openRuyi Project" \
      org.opencontainers.image.licenses="MulanPSL-2.0"

# The web server has no built-in auth; put access control in front of it if exposed.
# Health check uses python (always present) rather than adding curl to the image.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python3 -c "import os,urllib.request; host=os.environ.get('HOST') or '127.0.0.1'; host='127.0.0.1' if host in ('0.0.0.0','::') else host; host='['+host+']' if ':' in host and not host.startswith('[') else host; urllib.request.urlopen('http://%s:%s/livez' % (host,os.environ['PORT']), timeout=3).read()" || exit 1

# Reap orphaned Git/RPM helpers without stealing the supervisor's child statuses.
ENTRYPOINT ["/usr/libexec/catatonit/catatonit", "--", "/opt/venv/bin/python", "/app/deploy/container-entrypoint.py"]

# Independent dependency stages survive application source and label changes.
FROM python-builder AS test-dependencies
COPY backend/requirements-test.lock /tmp/requirements-test.lock
RUN /opt/venv/bin/python -m ensurepip \
    && /opt/venv/bin/python -m pip install --no-cache-dir --upgrade pip==26.2.1 \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements-test.lock \
    && rm /tmp/requirements-test.lock

FROM ${CHECK_RUNTIME_IMAGE} AS check
USER 0
COPY --from=test-dependencies /opt/venv/ /opt/venv/
COPY --from=frontend-dependencies /build/frontend/ /app/frontend/
USER 10001:10001

# A build without --target must produce the application, not its test tools.
FROM application AS runtime
