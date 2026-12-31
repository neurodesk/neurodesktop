FROM node:24.22.3-bookworm-slim AS node

FROM python:3.15.2-slim-bookworm
ARG WORKER_UID=1000
ARG WORKER_GID=1000
ARG OPENCODE_VERSION="2.2.5"
RUN (getent group "$WORKER_GID" || groupadd --gid "$WORKER_GID" opencode) \
    && (getent passwd "$WORKER_UID" || useradd --no-create-home --home-dir /tmp/home \
        --uid "$WORKER_UID" --gid "$WORKER_GID" opencode)
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY requirements-quality.txt install_quality_tools.sh /tmp/agentic-quality/
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && apt-get update \
    && apt-get install -y --no-install-recommends bash git curl jq openssh-client acl ripgrep ca-certificates \
       xz-utils gcc libc6-dev libx11-dev xvfb x11-xserver-utils \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://opencode.ai/v2/install | bash -s -- --version "$OPENCODE_VERSION" --no-modify-path \
    && install -m 0755 /root/.opencode/bin/opencode /usr/local/bin/opencode \
    && rm -rf /root/.opencode \
    && opencode_installed_version="$(opencode --version)" \
    && test "$opencode_installed_version" = "opencode v${OPENCODE_VERSION}" \
    && bash /tmp/agentic-quality/install_quality_tools.sh /usr/local/bin \
    && pip install --no-cache-dir -r /tmp/agentic-quality/requirements-quality.txt \
       pytest==8.4.2 httpx==0.28.1 \
       PyYAML==6.0.3 jupyter-server-proxy==4.6.1 \
       astra-spec==0.1.0 astra-tools==0.3.0 anywidget==0.11.0 \
       jupyterhub==6.1.0 requests==2.34.2 ipykernel==7.4.0 websocket-client==1.9.2 \
       nibabel==5.4.2 numpy==2.5.5 \
    && rm -rf /tmp/agentic-quality
RUN npm install --prefix /opt/launcher-dom --no-audit --no-fund \
       jsdom@26.1.0 typescript@5.9.3 esbuild@0.28.2 \
       @jupyterlab/docregistry@4.6.5 @jupyterlab/coreutils@6.6.5 \
       @jupyterlab/services@7.6.5 @lumino/widgets@2.10.0 \
    && npm cache clean --force
COPY javascript-lint/package.json javascript-lint/package-lock.json /opt/javascript-lint/
RUN npm ci --prefix /opt/javascript-lint --ignore-scripts --no-audit --no-fund \
    && npm cache clean --force
COPY neurodesk-launcher/package.json neurodesk-launcher/package-lock.json /opt/neurodesk-launcher/
RUN npm ci --prefix /opt/neurodesk-launcher --ignore-scripts --no-audit --no-fund \
    && npm cache clean --force
RUN ln -s /usr/local/bin/python3 /usr/bin/python3
ENV NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES=/opt/launcher-dom/node_modules
ENV RUFF_CACHE_DIR=/tmp/ruff-cache
ENV MYPY_CACHE_DIR=/tmp/mypy-cache
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /workspace
