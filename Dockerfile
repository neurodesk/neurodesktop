# syntax=docker/dockerfile:1.28

# Pin to a specific jupyter/base-notebook date for reproducibility.
# https://quay.io/repository/jupyter/base-notebook?tab=tags
ARG BASE_IMAGE_TAG=2026-10-28
ARG APPTAINER_VERSION=1.5.5
ARG APPTAINER_GO_VERSION=1.27.4
ARG APPTAINER_GRPC_VERSION=1.85.0
ARG APPTAINER_CRYPTO_VERSION=0.59.0
ARG CVMFS_VERSION=2.14.2+ubuntu26.04
ARG CVMFS_RELEASE_VERSION=4.9
ARG CVMFS_RELEASE_SHA256=88f4bb658c2c85e77aec39181f61dea8ab641b3481a0db2b00f453beabb05395
ARG NPM_VERSION=12.2.3
ARG JUPYTER_BUILDER_VERSION=1.2.3

FROM golang:${APPTAINER_GO_VERSION}-bookworm AS go-toolchain

FROM quay.io/jupyter/base-notebook:${BASE_IMAGE_TAG} AS apptainer

USER root
COPY --from=go-toolchain /usr/local/go /usr/local/go
ENV GOPATH=/go GOTOOLCHAIN=local
ENV PATH=/usr/local/go/bin:/go/bin:${PATH}

ARG APPTAINER_VERSION
ARG APPTAINER_GO_VERSION
ARG APPTAINER_GRPC_VERSION
ARG APPTAINER_CRYPTO_VERSION

COPY --chmod=0755 scripts/apt_install_retry.sh /usr/local/bin/apt-install-retry

RUN test "$(go env GOVERSION)" = "go${APPTAINER_GO_VERSION}" \
    && apt-install-retry \
    autoconf \
    automake \
    build-essential \
    ca-certificates \
    cryptsetup \
    curl \
    fakeroot \
    git \
    libattr1-dev \
    libfuse3-dev \
    liblzo2-dev \
    liblz4-dev \
    liblzma-dev \
    libprotobuf-c-dev \
    libseccomp-dev \
    libsubid-dev \
    libtalloc-dev \
    libtool \
    libzstd-dev \
    pkg-config \
    tzdata \
    uidmap \
    wget \
    zlib1g-dev \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN --mount=type=cache,target=/go/pkg/mod \
    --mount=type=cache,target=/root/.cache/go-build \
    git clone --depth 1 --branch "v${APPTAINER_VERSION}" https://github.com/apptainer/apptainer.git /tmp/apptainer \
    && cd /tmp/apptainer \
    && for i in 1 2 3; do \
        go get \
            "google.golang.org/grpc@v${APPTAINER_GRPC_VERSION}" \
            "golang.org/x/crypto@v${APPTAINER_CRYPTO_VERSION}" \
        && go mod tidy \
        && go mod download \
        && break \
        || { if [ "$i" -eq 3 ]; then exit 1; fi; sleep 5; }; \
    done \
    && for attempt in 1 2 3 4 5; do \
        if ./scripts/download-dependencies; then \
            break; \
        fi; \
        if [ "$attempt" -eq 5 ]; then \
            echo "download-dependencies failed after ${attempt} attempts." >&2; \
            exit 1; \
        fi; \
        echo "download-dependencies attempt ${attempt}/5 failed; retrying." >&2; \
        sleep "$((attempt * 10))"; \
    done \
    && test "$(go list -m -f '{{.Version}}' golang.org/x/crypto)" = "v${APPTAINER_CRYPTO_VERSION}" \
    && gocryptfs_archive="$(echo gocryptfs_v*_src-deps.tar.gz)" \
    && test -f "${gocryptfs_archive}" \
    && gocryptfs_dir="${gocryptfs_archive%.tar.gz}" \
    && tar -xf "${gocryptfs_archive}" \
    && cd "${gocryptfs_dir}" \
    && for i in 1 2 3; do \
        go get "golang.org/x/crypto@v${APPTAINER_CRYPTO_VERSION}" \
        && go mod tidy \
        && go mod vendor \
        && break \
        || { if [ "$i" -eq 3 ]; then exit 1; fi; sleep 5; }; \
    done \
    && test "$(go list -m -f '{{.Version}}' golang.org/x/crypto)" = "v${APPTAINER_CRYPTO_VERSION}" \
    && cd .. \
    && tar -czf "${gocryptfs_archive}.patched" "${gocryptfs_dir}" \
    && mv "${gocryptfs_archive}.patched" "${gocryptfs_archive}" \
    && rm -rf "${gocryptfs_dir}" \
    && ./scripts/compile-dependencies \
    && printf '%s\n' "${APPTAINER_VERSION}" > VERSION \
    && ./mconfig --prefix=/opt/apptainer --with-suid \
    && make -C builddir \
    && make -C builddir install \
    && ./scripts/install-dependencies \
    && rm -rf /opt/apptainer/libexec/apptainer/cni \
    && /opt/apptainer/bin/apptainer --version \
    && rm -rf /tmp/apptainer

###############################################################################
# Stage 1: Builder — compile Guacamole server, patch code-server, install codex
###############################################################################
FROM quay.io/jupyter/base-notebook:${BASE_IMAGE_TAG} AS builder

USER root

ARG BUILD_ONLY_APT_PACKAGES="build-essential libcairo2-dev libjpeg-turbo8-dev libpng-dev libtool-bin freerdp3-dev libvncserver-dev libssl-dev libwebp-dev libssh2-1-dev libpango1.0-dev"
ARG GUACAMOLE_VERSION="1.6.0"
ARG CODE_SERVER_VERSION="4.144.0"
ARG SHELL_QUOTE_VERSION="1.12.0"
ARG PROXY_ADDR_VERSION="2.0.8"
ARG CROSS_SPAWN_VERSION="7.1.2"

COPY --chmod=0755 scripts/apt_install_retry.sh /usr/local/bin/apt-install-retry

# Install build dependencies + nodejs for npm operations
RUN apt-install-retry \
    ${BUILD_ONLY_APT_PACKAGES} \
    libx11-dev \
    wget \
    curl \
    && curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
    && apt-install-retry nodejs \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Build the small Glass vsock/X11 helpers for the target architecture.
COPY config/glass/glass-clipboard.c config/glass/glass-resize.c /tmp/glass/
RUN mkdir -p /opt/glass/bin \
    && cc -O2 -Wall -Wextra -o /opt/glass/bin/glass-clipboard /tmp/glass/glass-clipboard.c -lX11 \
    && cc -O2 -Wall -Wextra -o /opt/glass/bin/glass-resize /tmp/glass/glass-resize.c \
    && rm -rf /tmp/glass

# Build Guacamole server
RUN --mount=type=bind,source=config/guacamole/guacamole-1.6.0-GUACAMOLE-2328.patch,target=/tmp/guacamole/guacamole-1.6.0-GUACAMOLE-2328.patch,ro \
    --mount=type=bind,source=config/guacamole/guacamole-1.6.0-GUACAMOLE-2270.patch,target=/tmp/guacamole/guacamole-1.6.0-GUACAMOLE-2270.patch,ro \
    (curl -fsSL --retry 5 --retry-all-errors --retry-delay 5 --connect-timeout 20 --max-time 300 \
        "https://downloads.apache.org/guacamole/${GUACAMOLE_VERSION}/source/guacamole-server-${GUACAMOLE_VERSION}.tar.gz" \
        -o /tmp/guacamole-server-${GUACAMOLE_VERSION}.tar.gz \
    || curl -fsSL --retry 5 --retry-all-errors --retry-delay 5 --connect-timeout 20 --max-time 300 \
        "https://archive.apache.org/dist/guacamole/${GUACAMOLE_VERSION}/source/guacamole-server-${GUACAMOLE_VERSION}.tar.gz" \
        -o /tmp/guacamole-server-${GUACAMOLE_VERSION}.tar.gz) \
    && tar xvf /tmp/guacamole-server-${GUACAMOLE_VERSION}.tar.gz -C /tmp \
    && rm /tmp/guacamole-server-${GUACAMOLE_VERSION}.tar.gz \
    && cd /tmp/guacamole-server-${GUACAMOLE_VERSION} \
    && echo 'aee31274ae1a17ced186b2ea4a54fb4f9d2ce76992c156b7371f6a540ee41461  /tmp/guacamole/guacamole-1.6.0-GUACAMOLE-2328.patch' | sha256sum -c - \
    && patch --batch --fuzz=0 -p1 < /tmp/guacamole/guacamole-1.6.0-GUACAMOLE-2328.patch \
    && echo '828714cd5e38e39ed7b13ce46e40a66b30ad9612ea7b696987805a63ac871089  /tmp/guacamole/guacamole-1.6.0-GUACAMOLE-2270.patch' | sha256sum -c - \
    && patch --batch --fuzz=0 -p1 < /tmp/guacamole/guacamole-1.6.0-GUACAMOLE-2270.patch \
    && CFLAGS="-std=gnu17 -Wno-error=deprecated-declarations" ./configure --with-init-dir=/etc/init.d \
    && grep -qx '#define _XOPEN_SOURCE 700' config.h \
    && sed -i '/^#define _XOPEN_SOURCE 700$/d' config.h \
    && test "$(grep -Fc 'chr = memchr(haystack + off, needle[0], len - off)' src/libguac/string.c)" -eq 1 \
    && sed -i 's/chr = memchr(haystack + off,/chr = (char*) memchr(haystack + off,/' src/libguac/string.c \
    && grep -Fqx 'static guaclog_keydef* guaclog_get_known_key(int keysym) {' src/guaclog/keydef.c \
    && grep -Fqx 'static guaclog_keydef* guaclog_copy_key(guaclog_keydef* keydef) {' src/guaclog/keydef.c \
    && test "$(grep -Fxc '    guaclog_keydef* keydef;' src/guaclog/keydef.c)" -eq 1 \
    && sed -i \
       -e 's/^static guaclog_keydef\* guaclog_get_known_key/static const guaclog_keydef* guaclog_get_known_key/' \
       -e 's/guaclog_copy_key(guaclog_keydef\* keydef)/guaclog_copy_key(const guaclog_keydef* keydef)/' \
       -e 's/^    guaclog_keydef\* keydef;$/    const guaclog_keydef* keydef;/' src/guaclog/keydef.c \
    && make -j"$(nproc)" \
    && make install \
    && test -e /usr/local/lib/libguac-client-rdp.so \
    && ldconfig \
    && rm -r /tmp/guacamole-server-${GUACAMOLE_VERSION}

# Install code-server as a prebuilt binary and patch bundled npm dependencies.
RUN set -eux; \
    deb_arch="$(dpkg --print-architecture || true)"; \
    kernel_arch="$(uname -m || true)"; \
    cs_arch=""; \
    for arch in "${deb_arch}" "${kernel_arch}"; do \
    case "${arch}" in \
    amd64|x86_64) cs_arch="amd64" ;; \
    arm64|aarch64) cs_arch="arm64" ;; \
    armhf|armv7l|armv7) cs_arch="armv7l" ;; \
    esac; \
    if [ -n "${cs_arch}" ]; then break; fi; \
    done; \
    if [ -z "${cs_arch}" ]; then \
    echo "Unsupported architecture for code-server: deb_arch=${deb_arch} kernel_arch=${kernel_arch}" >&2; \
    exit 1; \
    fi; \
    cs_tar="code-server-${CODE_SERVER_VERSION}-linux-${cs_arch}.tar.gz"; \
    curl -fL --retry 5 --retry-all-errors --retry-delay 2 \
    "https://github.com/coder/code-server/releases/download/v${CODE_SERVER_VERSION}/${cs_tar}" \
    -o "/tmp/${cs_tar}"; \
    tar -xzf "/tmp/${cs_tar}" -C /tmp; \
    rm -rf /opt/code-server; \
    mv "/tmp/code-server-${CODE_SERVER_VERSION}-linux-${cs_arch}" /opt/code-server; \
    # Keep basic-ftp current in case code-server's shrinkwrap lags the patched package.
    cd /opt/code-server; \
    npm update --no-audit --no-fund basic-ftp; \
    # Normalize code-server's bundled tar to the current audited release.
    npm update --no-audit --no-fund tar; \
    npm install --save-exact --ignore-scripts --no-audit --no-fund "proxy-addr@${PROXY_ADDR_VERSION}"; \
    test "$(node -p 'require("/opt/code-server/node_modules/proxy-addr/package.json").version')" = "${PROXY_ADDR_VERSION}"; \
    npm install --save-exact --ignore-scripts --no-audit --no-fund "cross-spawn@${CROSS_SPAWN_VERSION}"; \
    test "$(node -p 'require("/opt/code-server/node_modules/cross-spawn/package.json").version')" = "${CROSS_SPAWN_VERSION}"; \
    # Keep VS Code's nested shell-quote copy on the current audited release.
    shell_quote_tar="$(npm pack --silent "shell-quote@${SHELL_QUOTE_VERSION}")"; \
    shell_quote_dir="/opt/code-server/lib/vscode/node_modules/shell-quote"; \
    rm -rf "${shell_quote_dir}"; \
    mkdir -p "${shell_quote_dir}"; \
    tar -xzf "${shell_quote_tar}" -C "${shell_quote_dir}" --strip-components=1; \
    rm -f "${shell_quote_tar}"; \
    test "$(node -p 'require("/opt/code-server/lib/vscode/node_modules/shell-quote/package.json").version')" = "${SHELL_QUOTE_VERSION}"; \
    # Strip bundled sourcemaps in the stage that unpacks them so the runtime
    # copy layer never carries them; they only serve devtools debugging.
    find /opt/code-server -type f \( -name "*.js.map" -o -name "*.css.map" \) -delete; \
    rm -f "/tmp/${cs_tar}"; \
    npm cache clean --force


FROM builder AS slurm-env-builder
ARG SLURM_ENV_VERSION="25.11.2"
ARG SLURM_ENV_SHA256="9bfd844f746c1268d6e0cb14bda586b548b1c4b12f8c72181397d0cec9ce5d39"
RUN apt-install-retry patchelf \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
COPY config/slurm/build_env_compat.sh config/slurm/fetch_slurm_source.sh config/slurm/user-env-25.11.2.patch /tmp/slurm-env/
# Falls back to SchedMD's GitHub release asset; both must match the pinned SHA-256.
RUN bash /tmp/slurm-env/fetch_slurm_source.sh "${SLURM_ENV_VERSION}" "${SLURM_ENV_SHA256}" /tmp/slurm.tar.bz2 \
    && mkdir /tmp/slurm-source \
    && tar -xjf /tmp/slurm.tar.bz2 -C /tmp/slurm-source --strip-components=1 \
    && bash /tmp/slurm-env/build_env_compat.sh /tmp/slurm-source /opt/slurm-env \
    && rm -rf /tmp/slurm.tar.bz2 /tmp/slurm-source /tmp/slurm-env

# voxl browser desktop streaming. Built against the runtime base so
# the binary links the same distro x264, libyuv, Opus and PulseAudio sonames;
# --locked holds every dependency to the crate's checksummed Cargo.lock.
FROM quay.io/jupyter/base-notebook:${BASE_IMAGE_TAG} AS voxl-builder
USER root
ARG VOXL_VERSION="0.3.4"
COPY --chmod=0755 scripts/apt_install_retry.sh /usr/local/bin/apt-install-retry
RUN apt-install-retry \
    cargo \
    rustc \
    esbuild \
    pkg-config \
    clang \
    libclang-dev \
    libx264-dev \
    libyuv-dev \
    libopus-dev \
    libpulse-dev \
    libxcb1-dev \
    ca-certificates \
    && CARGO_HOME=/tmp/cargo cargo install --locked --root /opt/voxl voxl-server --version "${VOXL_VERSION}" \
    && /opt/voxl/bin/voxl --version \
    && rm -rf /tmp/cargo /var/lib/apt/lists/*
RUN --mount=type=bind,source=config/voxl/neurodesktop-shm-private.c,target=/tmp/neurodesktop-shm-private.c,ro \
    clang -O2 -Wall -Wextra -Werror -o /opt/voxl/bin/neurodesktop-shm-private /tmp/neurodesktop-shm-private.c
# Rebuild the distro's own Xvfb with voxl's XTEST scroll-axis patch, so voxl
# scrolls smoothly instead of in wheel clicks. The source version is the xvfb
# package the runtime installs, and Debian's configure flags are kept; only the
# Xorg, Xnest, Xephyr and Xwayland servers are left out.
RUN --mount=type=bind,source=config/voxl/xorg-server-xtest-scroll.patch,target=/tmp/xorg-server-xtest-scroll.patch,ro \
    sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources \
    && apt-get -o Acquire::Retries=5 update \
    && xorg_version="$(apt-cache policy xvfb | awk '/Candidate:/ { print $2 }')" \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 install -y --no-install-recommends dpkg-dev \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 build-dep -y --no-install-recommends "xorg-server=${xorg_version}" \
    && mkdir /tmp/xorg && cd /tmp/xorg \
    && apt-get -o Acquire::Retries=5 source "xorg-server=${xorg_version}" \
    && cd xorg-server-*/ \
    && cp /tmp/xorg-server-xtest-scroll.patch debian/patches/ \
    && echo xorg-server-xtest-scroll.patch >> debian/patches/series \
    && dh_quilt_patch \
    && dh_autoreconf \
    && DEB_BUILD_PROFILES=noudeb debian/rules override_dh_auto_configure \
        vars="--disable-xorg --disable-xnest --disable-xephyr --disable-xwayland" \
    && make -j"$(nproc)" -C debian/build/main \
    && install -D -m 0755 debian/build/main/hw/vfb/Xvfb /opt/voxl/libexec/Xvfb \
    && cd / && rm -rf /tmp/xorg /var/lib/apt/lists/*

###############################################################################
# Stage 2: Final runtime image
###############################################################################
FROM quay.io/jupyter/base-notebook:${BASE_IMAGE_TAG}

LABEL maintainer="Neurodesk Project <www.neurodesk.org>"

USER root

ARG GUACAMOLE_RUNTIME_APT_PACKAGES="libfreerdp3-3 libfreerdp-client3-3 libwinpr3-3 libvncclient1"

COPY --chmod=0755 scripts/apt_install_retry.sh /usr/local/bin/apt-install-retry
# Generic retry wrapper for flaky non-apt external downloads (curl|bash
# installers, conda, git clone) that lack built-in retry — same spirit as the
# `harden download` curl --retry pattern used elsewhere in this file.
COPY --chmod=0755 scripts/retry.sh /usr/local/bin/retry

#========================================#
# Core services
#========================================#


# Install base image dependencies (runtime only — build deps are in the builder stage)
RUN apt-install-retry \
    software-properties-common \
    openjdk-21-jre-headless \
    ${GUACAMOLE_RUNTIME_APT_PACKAGES} \
    tigervnc-common \
    tigervnc-standalone-server \
    tigervnc-tools \
    xorgxrdp \
    xrdp \
    lxde \
    autocutsel \
    gvfs \
    dbus-x11 \
    acl \
    wget \
    curl \
    dirmngr \
    gpg \
    gpg-agent \
    apt-transport-https \
    xz-utils \
    unzip \
    && DEBIAN_FRONTEND=noninteractive apt-get dist-upgrade --yes \
    && usermod -a -G ssl-cert xrdp \
    # Keep xrdp's links. Root startup creates both keys in each container.
    && rm -f /etc/xrdp/rsakeys.ini /etc/ssl/private/ssl-cert-snakeoil.key /etc/ssl/certs/ssl-cert-snakeoil.pem \
    && find /etc/ssl/certs -lname ssl-cert-snakeoil.pem -delete \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# The packaged daemon runs as xrdp; sesman must give that group access to Xorg.
RUN grep -qx '#SessionSockdirGroup=root' /etc/xrdp/sesman.ini \
    && sed -i 's/^#SessionSockdirGroup=root$/SessionSockdirGroup=xrdp/' /etc/xrdp/sesman.ini \
    && grep -qx 'SessionSockdirGroup=xrdp' /etc/xrdp/sesman.ini

# Copy Guacamole server binaries and libraries from builder.
# Use tar round-trip to preserve symlinks (cp/COPY dereference them, tripling
# disk usage and producing ldconfig warnings).
RUN --mount=type=bind,from=builder,source=/,target=/tmp/builder-root,ro \
    cp /tmp/builder-root/usr/local/sbin/guacd /usr/local/sbin/guacd \
    && cp /tmp/builder-root/etc/init.d/guacd /etc/init.d/guacd \
    && cd /tmp/builder-root/usr/local/lib \
    && tar cf - libguac* | tar xf - -C /usr/local/lib/ \
    && ldconfig

# Copy code-server from builder (already patched)
RUN --mount=type=bind,from=builder,source=/opt/code-server,target=/tmp/code-server,ro \
    cp -a /tmp/code-server /opt/code-server \
    && ln -sf /opt/code-server/bin/code-server /usr/local/bin/code-server

# add a static strace executable to /opt which we can copy to containers for debugging:
RUN mkdir -p /opt/strace \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 5 --connect-timeout 20 --max-time 300 \
    "https://github.com/JuliaBinaryWrappers/strace_jll.jl/releases/download/strace-v6.7.0%2B1/strace.v6.7.0.x86_64-linux-gnu.tar.gz" \
    -o /tmp/strace.tar.gz \
    && tar xzf /tmp/strace.tar.gz -C /opt/strace --strip-components=1 \
    && rm /tmp/strace.tar.gz \
    && chmod +x /opt/strace

ARG TOMCAT_REL="11"
ARG TOMCAT_VERSION="11.0.29"
ARG TOMCAT_MIGRATION_VERSION="1.0.13"
ARG GUACAMOLE_VERSION="1.6.0"
ENV LANG=""
ENV LANGUAGE=""
ENV LC_ALL=""

# Install the source-built Apptainer tree from the build stage. This avoids the
# Launchpad API/PPA path and lets us pin scanner-fixed Go module/toolchain levels
# before upstream publishes a matching multi-arch runtime image.
COPY --from=apptainer /opt/apptainer /opt/apptainer
# apptainer is built --with-suid but runs setuid-DISABLED (see the apptainer.conf edit below), so
# unprivileged image builds fall back to the bundled proot (libexec/apptainer/bin/proot). proot is
# dynamically linked and, because it's vendored (not apt-installed), nothing pulls in its runtime
# libs. Ship libtalloc2 + libprotobuf-c1 so the proot fallback works on hosts/sessions without user
# namespaces — otherwise `apptainer build` / `singularity` fails at the mksquashfs step with
# "proot: error while loading shared libraries: libtalloc.so.2 / libprotobuf-c.so.1".
RUN ln -sf /opt/apptainer/bin/apptainer /usr/local/bin/apptainer \
    && ln -sf /opt/apptainer/bin/singularity /usr/local/bin/singularity \
    && sed -i 's/^allow setuid = yes/allow setuid = no/' /opt/apptainer/etc/apptainer/apptainer.conf \
    && apt-install-retry fuse-overlayfs squashfuse libtalloc2 libprotobuf-c1 uidmap \
    && /opt/apptainer/bin/apptainer --version \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && rm -rf /root/.cache && rm -rf /home/${NB_USER}/.cache

# Install Apache Tomcat. New releases reach the archive only after rotating
# off the primary mirror, so keep both official locations available.
RUN retry bash -o pipefail -c 'wget -q \
    "https://dlcdn.apache.org/tomcat/tomcat-${TOMCAT_REL}/v${TOMCAT_VERSION}/bin/apache-tomcat-${TOMCAT_VERSION}.tar.gz" \
    -O "/tmp/apache-tomcat-${TOMCAT_VERSION}.tar.gz" \
    || wget -q \
    "https://archive.apache.org/dist/tomcat/tomcat-${TOMCAT_REL}/v${TOMCAT_VERSION}/bin/apache-tomcat-${TOMCAT_VERSION}.tar.gz" \
    -O "/tmp/apache-tomcat-${TOMCAT_VERSION}.tar.gz"' \
    && tar -xf /tmp/apache-tomcat-${TOMCAT_VERSION}.tar.gz -C /tmp \
    && rm -rf /tmp/apache-tomcat-${TOMCAT_VERSION}.tar.gz \
    && mv /tmp/apache-tomcat-${TOMCAT_VERSION} /usr/local/tomcat \
    # Delete Tomcat's default webapps (docs, examples, manager) instead of
    # parking them: nothing ever serves them and Guacamole's ROOT webapp is
    # installed later.
    && rm -rf /usr/local/tomcat/webapps \
    && mkdir /usr/local/tomcat/webapps \
    && sed -i -E '/<Connector port="8080" protocol="HTTP\/1\.1"/ {/maxHttpRequestHeaderSize=/! s|$| maxHttpRequestHeaderSize="65536"|;}' /usr/local/tomcat/conf/server.xml \
    && grep -q 'maxHttpRequestHeaderSize="65536"' /usr/local/tomcat/conf/server.xml \
    # Tomcat otherwise listens on every local address. Guacamole is reached
    # through authenticated Jupyter Server Proxy and needs no host-facing port.
    && sed -i -E '/<Connector port="8080" protocol="HTTP\/1\.1"/ {/address=/! s|$| address="127.0.0.1"|;}' /usr/local/tomcat/conf/server.xml \
    && grep -q 'address="127.0.0.1"' /usr/local/tomcat/conf/server.xml \
    # Make the Connector port settable per-user via CATALINA_OPTS=-Dport.http=NNNN.
    # Needed under Apptainer where multiple users share the host netns and cannot
    # all bind 8080. catalina.properties supplies 8080 as the fallback so running
    # Tomcat without setenv.sh (dev / tests) still works.
    && sed -i 's|<Connector port="8080"|<Connector port="${port.http}"|' /usr/local/tomcat/conf/server.xml \
    && grep -q 'port.http' /usr/local/tomcat/conf/server.xml \
    && echo "port.http=8080" >> /usr/local/tomcat/conf/catalina.properties \
    # Prevent cookie accumulation (Safari "Request header too large" fix):
    # 1. Set sessionCookiePath="/" so all cookies share one path (no duplicates per sub-path)
    # 2. Add Rfc6265CookieProcessor with SameSite=Lax (Strict breaks proxied access in Safari)
    && sed -i 's|<Context>|<Context sessionCookiePath="/">|' /usr/local/tomcat/conf/context.xml \
    && sed -i '/<Context sessionCookiePath/a\    <CookieProcessor className="org.apache.tomcat.util.http.Rfc6265CookieProcessor" sameSiteCookies="Lax" />' /usr/local/tomcat/conf/context.xml \
    # 3. Set Max-Age on session cookie so browsers auto-expire it (24h) in default web.xml
    && sed -i '/<session-config>/,/<\/session-config>/c\    <session-config>\n        <session-timeout>30</session-timeout>\n        <cookie-config>\n            <max-age>86400</max-age>\n            <http-only>true</http-only>\n        </cookie-config>\n    </session-config>' /usr/local/tomcat/conf/web.xml \
    && chmod +x /usr/local/tomcat/bin/*.sh \
    # Ownership and modes are set in the layer that creates the tree: a later
    # `chown -R`/`chmod -R` would copy every touched file into that layer
    # again (~50 MB of duplication). Apache Tomcat ships `conf/` as 0750 and
    # a few script/dir modes that deny world read/traverse. On Apptainer/HPC
    # the container runs as an arbitrary host UID with no membership in group
    # `users`, so the chown alone is not enough - `cp -rfT
    # /usr/local/tomcat/conf ...` would silently fail and guacamole.sh could
    # not launch Tomcat. Grant world read + traverse so any NB_UID can
    # bootstrap its per-user CATALINA_BASE; write access stays owner-only.
    && chown -R ${NB_UID}:${NB_GID} /usr/local/tomcat \
    && chmod -R a+rX /usr/local/tomcat

# Install Apache Guacamole WAR and convert its Java EE servlet APIs for Tomcat 11.
#
# archive.apache.org is a slow, rate-limited mirror: the WAR is ~15 MB and a
# non-resumable `curl --retry` restarts from byte 0 on every timeout, so a slow
# transfer can never complete within a single --max-time window (see build run
# 30478316312, where every attempt reached 15.5 of 15.6 MB then hit the 300 s
# cutoff, exit code 28). Wrap each download in the `retry` helper and use
# `curl --continue-at -` so a timed-out attempt resumes from where it stopped
# instead of starting over. The per-attempt --max-time is the time budget for
# one curl invocation; the `retry` wrapper supplies the outer attempt loop.
RUN retry curl -fsSL --retry 3 --retry-all-errors --retry-delay 5 --connect-timeout 20 --max-time 300 \
    --continue-at - \
    "https://archive.apache.org/dist/guacamole/${GUACAMOLE_VERSION}/binary/guacamole-${GUACAMOLE_VERSION}.war" \
    -o /tmp/guacamole-${GUACAMOLE_VERSION}.war \
    && retry curl -fsSL --retry 3 --retry-all-errors --retry-delay 5 --connect-timeout 20 --max-time 300 \
    --continue-at - \
    "https://archive.apache.org/dist/tomcat/jakartaee-migration/v${TOMCAT_MIGRATION_VERSION}/binaries/jakartaee-migration-${TOMCAT_MIGRATION_VERSION}-shaded.jar" \
    -o /tmp/jakartaee-migration-${TOMCAT_MIGRATION_VERSION}-shaded.jar \
    && java -jar /tmp/jakartaee-migration-${TOMCAT_MIGRATION_VERSION}-shaded.jar \
    /tmp/guacamole-${GUACAMOLE_VERSION}.war \
    /usr/local/tomcat/webapps/ROOT.war \
    && rm -f /tmp/guacamole-${GUACAMOLE_VERSION}.war \
    /tmp/jakartaee-migration-${TOMCAT_MIGRATION_VERSION}-shaded.jar \
    && unzip -q /usr/local/tomcat/webapps/ROOT.war -d /usr/local/tomcat/webapps/ROOT \
    && rm /usr/local/tomcat/webapps/ROOT.war \
    && if grep -q '<session-config>' /usr/local/tomcat/webapps/ROOT/WEB-INF/web.xml; then \
        sed -i '/<session-config>/,/<\/session-config>/c\    <session-config>\n        <session-timeout>30</session-timeout>\n        <cookie-config>\n            <max-age>86400</max-age>\n            <http-only>true</http-only>\n        </cookie-config>\n    </session-config>' /usr/local/tomcat/webapps/ROOT/WEB-INF/web.xml; \
    else \
        sed -i 's|</web-app>|    <session-config>\n        <session-timeout>30</session-timeout>\n        <cookie-config>\n            <max-age>86400</max-age>\n            <http-only>true</http-only>\n        </cookie-config>\n    </session-config>\n</web-app>|' /usr/local/tomcat/webapps/ROOT/WEB-INF/web.xml; \
    fi \
    # This layer creates the extracted ROOT tree, so it also sets the
    # ownership and world-read modes the rest of /usr/local/tomcat received
    # in its install layer (see the note there).
    && chown -R ${NB_UID}:${NB_GID} /usr/local/tomcat/webapps/ROOT \
    && chmod -R a+rX /usr/local/tomcat/webapps/ROOT

# #========================================#
# # Software (as root user)
# #========================================#

# Install CVMFS
ARG CVMFS_VERSION
ARG CVMFS_RELEASE_VERSION
ARG CVMFS_RELEASE_SHA256
# CVMFS maintainer scripts must not manage services during image construction.
# Restore systemctl in this same layer; Glass needs the real binary at runtime.
RUN . /etc/os-release \
    && case "${CVMFS_VERSION}" in *"+ubuntu${VERSION_ID}") ;; *) \
        echo "CVMFS_VERSION (${CVMFS_VERSION}) does not match Ubuntu ${VERSION_ID}." >&2; \
        exit 1 ;; esac \
    && mv /usr/bin/systemctl /usr/bin/systemctl.build-original \
    && printf '#!/bin/sh\nexit 0\n' > /usr/bin/systemctl \
    && chmod 0755 /usr/bin/systemctl \
    && retry wget -q "https://cvmrepo.s3.cern.ch/cvmrepo/apt/pool/common/main/cvmfs-release_${CVMFS_RELEASE_VERSION}_all.deb" -O /tmp/cvmfs-release.deb \
    && if ! echo "${CVMFS_RELEASE_SHA256}  /tmp/cvmfs-release.deb" | sha256sum -c -; then \
        echo "CVMFS release bootstrap changed; update CVMFS_RELEASE_VERSION and CVMFS_RELEASE_SHA256 together." >&2; \
        exit 1; \
    fi \
    && dpkg -i /tmp/cvmfs-release.deb \
    && test "$(dpkg-query -W -f='${Version}' cvmfs-release)" = "${CVMFS_RELEASE_VERSION}" \
    && rm /tmp/cvmfs-release.deb \
    && apt-install-retry \
    autofs \
    cvmfs="${CVMFS_VERSION}" \
    cvmfs-fuse3="${CVMFS_VERSION}" \
    cvmfs-libs="${CVMFS_VERSION}" \
    uuid-dev \
    && mv -f /usr/bin/systemctl.build-original /usr/bin/systemctl \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Install Tools and Libs
RUN apt-install-retry \
    aria2 \
    bc \
    davfs2 \
    dnsutils \
    gedit \
    gh \
    git \
    git-annex \
    gnome-keyring \
    graphviz \
    htop \
    imagemagick \
    iputils-ping \
    # The ASTRA agent-skill hooks parse their stdin payload with jq; without it
    # every hook exits non-zero and silently provides no validation context.
    jq \
    less \
    libgfortran5 \
    libpci3 \
    lmod \
    lua-bit32 \
    lua-filesystem \
    lua-json \
    lua-lpeg \
    lua-posix \
    lua-term \
    lua5.2 \
    lxtask \
    man-db \
    nano \
    nextcloud-desktop \
    openssh-client \
    openssh-server \
    owncloud-client \
    pciutils \
    python3-setuptools \
    qdirstat \
    rsync \
    rclone \
    s3fs \
    screen \
    slurm-client \
    slurm-wlm-basic-plugins \
    slurmctld \
    slurmd \
    slurmdbd \
    mariadb-server \
    sshfs \
    munge \
    tcllib \
    tk \
    tmux \
    tree \
    vim \
    xdg-utils \
    zip \
    tcsh \
    # Remove the key created by munge's postinst in this same layer so each
    # container creates its own key on first local Slurm startup.
    && rm -f /etc/munge/munge.key \
    # Remove default SSH host keys generated by openssh-server's postinst in
    # this same layer; SFTP sshd generates per-user keys under ~/.ssh/hostkeys.
    && rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Install a targeted TinyTeX toolchain for notebook PDF export without pulling
# in the larger Debian TeX Live package set.
RUN HOME=/root /bin/bash -lc 'set -euo pipefail; \
    mkdir -p /root/.local/bin; \
    retry curl -fsSL --retry 5 --retry-all-errors --retry-delay 5 --connect-timeout 20 --max-time 300 \
    https://raw.githubusercontent.com/rstudio/tinytex/master/tools/install-bin-unix.sh \
    -o /tmp/install-bin-unix.sh && bash /tmp/install-bin-unix.sh; \
    mv /root/.TinyTeX /opt/TinyTeX; \
    tlmgr_path="$(echo /opt/TinyTeX/bin/*/tlmgr)"; \
    "${tlmgr_path}" option sys_bin /usr/local/bin >/dev/null; \
    "${tlmgr_path}" path add >/dev/null; \
    retry "${tlmgr_path}" update --self; \
    retry "${tlmgr_path}" install \
    tcolorbox \
    parskip \
    caption \
    float \
    geometry \
    amsmath \
    amsfonts \
    latex \
    upquote \
    eurosym \
    fontspec \
    unicode-math \
    fancyvrb \
    grffile \
    adjustbox \
    hyperref \
    titling \
    tools \
    booktabs \
    enumitem \
    ulem \
    soul \
    jknapltx \
    rsfs \
    graphics \
    iftex \
    xcolor \
    pdfcol; \
    rm -rf /root/.cache /root/.local'

# Install Nextflow ecosystem tools
ENV NF_NEURO_MODULES_DIR=/opt/nf-neuro/modules
ENV NF_TEST_HOME=/opt/nf-test
RUN mkdir -p "${NF_TEST_HOME}" \
    && cd /tmp \
    && retry bash -o pipefail -c 'curl -fsSL https://get.nextflow.io | bash' \
    && mv /tmp/nextflow /usr/local/bin/nextflow \
    && chmod 755 /usr/local/bin/nextflow \
    && retry bash -o pipefail -c 'wget -qO- https://get.nf-test.com | bash -s 0.9.5' \
    && test -f "${HOME}/.nf-test/nf-test.jar" \
    && cp -a "${HOME}/.nf-test/." "${NF_TEST_HOME}/" \
    && printf '%s\n' '#!/usr/bin/env bash' 'set -euo pipefail' 'exec java -jar /opt/nf-test/nf-test.jar "$@"' > /usr/local/bin/nf-test \
    && chmod 755 /usr/local/bin/nf-test \
    && mkdir -p /opt/nf-neuro \
    && retry git clone --depth=1 https://github.com/nf-neuro/modules.git "${NF_NEURO_MODULES_DIR}" \
    && chown -R ${NB_UID}:${NB_GID} /opt/nf-neuro "${NF_TEST_HOME}" "${HOME}/.nextflow" \
    && rm -rf /root/.cache "${HOME}/.nf-test" /tmp/nf-test /tmp/nextflow

# Install nodejs — needed by the codex CLI and ACP adapters at runtime and
# by hatch-jupyter-builder to compile JupyterLab extensions from source (e.g.
# jupyterlab-slurm, neurodesk-launcher). gcc for pip packages with C
# extensions (e.g. traits, which ships no cp313 wheel) is installed and
# purged inside the pip layer itself: purging in a later layer only masks
# the files with whiteouts while this layer's history keeps shipping the
# ~200 MB toolchain.
ARG NPM_VERSION
RUN retry bash -o pipefail -c 'curl -fsSL https://deb.nodesource.com/setup_24.x | bash -' \
    && apt-install-retry nodejs \
    && npm install --global "npm@${NPM_VERSION}" \
    # Node's C headers only serve node-gyp source builds, and node-gyp
    # downloads matching headers itself; nothing in this image compiles
    # native node modules against the system copy (~65 MB).
    && rm -rf /usr/include/node \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Install Firefox from Mozilla's official apt repository. This avoids both the
# Launchpad API and Ubuntu's snap-backed firefox package.
RUN --mount=type=bind,source=config/firefox,target=/tmp/firefox,ro \
    install -d -m 0755 /etc/apt/keyrings \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 5 --connect-timeout 20 https://packages.mozilla.org/apt/repo-signing-key.gpg \
    -o /etc/apt/keyrings/packages.mozilla.org.asc \
    && install -d -m 0700 /tmp/mozilla-gnupg \
    && GNUPGHOME=/tmp/mozilla-gnupg gpg -n -q --import --import-options import-show /etc/apt/keyrings/packages.mozilla.org.asc \
    | awk '/pub/{getline; gsub(/^ +| +$/, ""); if ($0 != "35BAA0B33E9EB396F59CA838C0BA5CE6DC6315A3") exit 1}' \
    && rm -rf /tmp/mozilla-gnupg \
    && printf '%s\n' 'deb [signed-by=/etc/apt/keyrings/packages.mozilla.org.asc] https://packages.mozilla.org/apt mozilla main' \
    > /etc/apt/sources.list.d/mozilla.list \
    && install -m 0644 /tmp/firefox/mozilla /etc/apt/preferences.d/mozilla \
    && apt-install-retry firefox \
    && install -m 0755 /tmp/firefox/neurodesktop-firefox /usr/local/bin/neurodesktop-firefox \
    && ln -sf /usr/local/bin/neurodesktop-firefox /usr/local/bin/firefox \
    && sed -i -E \
    -e 's|^Exec=firefox$|Exec=/usr/local/bin/neurodesktop-firefox|' \
    -e 's|^Exec=firefox([[:space:]])|Exec=/usr/local/bin/neurodesktop-firefox\1|' \
    /usr/share/applications/firefox.desktop \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && rm -rf /home/${NB_USER}/.cache /home/${NB_USER}/.local
RUN --mount=type=bind,source=config/firefox/syspref.js,target=/tmp/syspref.js,ro \
    install -d -m 0755 /etc/firefox \
    && install -m 0644 /tmp/syspref.js /etc/firefox/syspref.js

#========================================#
# Software (as notebook user)
#========================================#

USER ${NB_USER}

# Install conda packages. conda-rattler-solver 0.2.0 pulls py-rattler 0.26.0,
# whose native extension contains the vulnerable Rust zip 8.6.0 crate
# (CVE-2026-115905). The released solver cannot use the fixed py-rattler 0.28
# yet, so retain conda's supported libmamba solver and remove the unused
# opt-in Rattler plugin. The system constraint prevents a later solve from
# silently restoring a vulnerable py-rattler while allowing the fixed line.
# libmamba 2.10.0 aborts with std::bad_alloc on every file:// channel, so keep
# the 2.9.0 line and block exactly 2.10.0 until a fixed release replaces it.
RUN retry conda install --solver=libmamba -c conda-forge nb_conda_kernels \
    'libmamba=2.9.0' 'libmambapy=2.9.0' 'mamba=2.9.0' \
    && conda config --system --set solver libmamba \
    && conda remove --yes --force-remove conda-rattler-solver py-rattler \
    && conda config --system --append disallowed_packages 'py-rattler <0.28.0' \
    && conda config --system --append disallowed_packages 'libmamba ==2.10.0' \
    && conda config --system --append disallowed_packages 'libmambapy ==2.10.0' \
    && /opt/conda/bin/python -c 'import importlib.util; assert importlib.util.find_spec("rattler") is None' \
    && test "$(conda config --show solver)" = 'solver: libmamba' \
    && conda info --json >/dev/null \
    && conda clean --all -f -y \
    && conda config --system --prepend envs_dirs '~/conda-environments' \
    && rm -rf /home/${NB_USER}/.cache

# Install Python packages and JupyterLab extensions. RISE still declares the
# legacy jupyterlab-mathjax3 Python dependency, whose frontend supports only
# JupyterLab 3. Keep its distribution for dependency integrity but remove the
# exposed labextension; JupyterLab 4.6 and RISE both bundle the current
# @jupyterlab/mathjax-extension instead.
#
# The layer runs as root so build-essential (gcc for sdist-only packages with
# C extensions — traits ships no cp313 wheel) can be installed and purged in
# this same layer; a later-layer purge would keep shipping the ~200 MB
# toolchain in the install layer's history. The pip steps themselves run as
# ${NB_USER} via runuser so /opt/conda stays user-owned exactly as before;
# `env PATH=` restores the conda-first PATH that runuser resets (the
# jupyterlab-slurm source build needs jlpm and node on PATH).
# BuildKit hashes every in-scope ARG into subsequent RUN cache keys even
# without expanding it; bump BUST_CACHE_PIP to force a fresh pip-install layer.
ARG BUST_CACHE_PIP=6
ARG PIP_VERSION="26.2.2"
ARG CERTIFI_VERSION="2026.11.20"
ARG UV_VERSION="0.13.14"
ARG JUPYTER_AI_VERSION="3.2.0"
ARG JUPYTER_COLLABORATION_VERSION="4.4.2"
ARG JUPYTER_COLLABORATION_REF="3bf11cb7b271b554998105a11e6c9b8c3e376615"
ARG ASTRA_SPEC_VERSION="0.1.0"
ARG ASTRA_TOOLS_VERSION="0.3.0"
ARG ANYWIDGET_VERSION="0.11.0"
ARG IPYNIIVUE_VERSION="2.4.4"
ARG SNAKEMAKE_VERSION="9.27.2"
ARG PYJWT_VERSION="2.15.1"
ARG BROTLI_VERSION="1.2.1"
ARG JUPYTER_BUILDER_VERSION
ARG JUPYTERLAB_SLURM_REF="8dccb39808f8a1b77712a9a5773a7d2601a56683"
USER root
RUN --mount=type=bind,source=config/jupyter/patch_ipyniivue.py,target=/tmp/patch_ipyniivue.py,ro \
    --mount=type=bind,source=config/jupyter/patch_jupyterlab_slurm.py,target=/tmp/patch_jupyterlab_slurm.py,ro \
    --mount=type=bind,source=scripts/sanitize_ghapi_examples.py,target=/tmp/sanitize_ghapi_examples.py,ro \
    --mount=type=bind,source=scripts/sanitize_anthropic_examples.py,target=/tmp/sanitize_anthropic_examples.py,ro \
    --mount=type=bind,source=config/jupyter/build-constraints.txt,target=/tmp/build-constraints.txt,ro \
    install -d -m 0755 -o root -g users /opt/neurodesktop \
    && apt-install-retry build-essential libgpgme-dev libossp-uuid-dev \
    && retry git clone https://github.com/NERSC/jupyterlab-slurm.git /tmp/jupyterlab-slurm \
    && git -C /tmp/jupyterlab-slurm checkout --detach "${JUPYTERLAB_SLURM_REF}" \
    && test "$(git -C /tmp/jupyterlab-slurm rev-parse HEAD)" = "${JUPYTERLAB_SLURM_REF}" \
    && test "$(jq -r '.devDependencies["@jupyter/builder"]' /tmp/jupyterlab-slurm/package.json)" = "^${JUPYTER_BUILDER_VERSION}" \
    && /opt/conda/bin/python /tmp/patch_jupyterlab_slurm.py /tmp/jupyterlab-slurm/jupyterlab_slurm/handlers.py \
    && chown -R ${NB_UID}:${NB_GID} /tmp/jupyterlab-slurm \
    && runuser -u ${NB_USER} -- env "PATH=${PATH}" /opt/conda/bin/pip install --upgrade "pip==${PIP_VERSION}" \
    && runuser -u ${NB_USER} -- env "PATH=${PATH}" /opt/conda/bin/pip install --build-constraint /tmp/build-constraints.txt --upgrade \
    # Pin JupyterLab itself instead of inheriting the base image's release, so
    # upgrades are explicit and Renovate tracks them.
    jupyterlab==4.6.7 \
    datalad \
    nipype \
    niwrap \
    nbdev \
    # aai-octavo 0.0.8 (pulled in by nbdev) imports mdhtml.md2html.mdhtml2dom
    # inside its pytest11 plugin, which mdhtml 0.3.0 removed. Keep mdhtml on
    # the 0.2 line until aai-octavo supports mdhtml 0.3+.
    "mdhtml<0.3" \
    # aai-octavo 0.0.8 (pulled in by nbdev) imports fastcore.basics._clsmethod
    # inside its pytest11 plugin, which fastcore 2.3.48 removed. Keep fastcore
    # below 2.3.48 until aai-octavo supports fastcore 2.3.48+.
    "fastcore<2.3.48" \
    nf-core \
    pydra==1.0a13 \
    nipoppy \
    matplotlib \
    datalad-container \
    datalad-osf \
    osfclient \
    watermark \
    ipyniivue==${IPYNIIVUE_VERSION} \
    jupyterlab-niivue==0.2.7 \
    jupyter-server-proxy==4.6.1 \
    jupyterlmod \
    jupyterlab-git \
    notebook_intelligence==6.3.0 \
    # Notebook Intelligence imports mcp.server.fastmcp, which MCP 2
    # removed. Keep the v1 API until Notebook Intelligence migrates.
    "mcp>=1.30.0,<2" \
    # Jupyter AI's ACP-native chat surface. Pin the direct extension packages
    # because their independent pre-1.0 releases otherwise drift underneath
    # the stable jupyter_ai metapackage.
    jupyter_ai==${JUPYTER_AI_VERSION} \
    jupyter-ai-acp-client==0.3.4 \
    jupyter-ai-chat-commands==0.0.4 \
    jupyter-ai-persona-manager==0.2.3 \
    jupyter-ai-router==0.1.2 \
    jupyter-ai-tools==0.7.0 \
    # 0.3.2 still ships the issue #271 bug; the anchored build-time patch
    # below verifies its seams against every bump and fails loudly on a fix.
    jupyter-server-documents==0.3.3 \
    jupyter-server-mcp==0.3.0 \
    jupyterlab-chat==0.25.3 \
    jupyterlab-commands-toolkit==0.2.0 \
    jupyterlab-notebook-awareness==0.2.0 \
    # Stay on the JupyterLab 4 collaboration line. Its published frontends
    # need the scoped YDoc 4 rebuild below before JupyterLab 4.6 accepts them.
    jupyter-collaboration==${JUPYTER_COLLABORATION_VERSION} \
    jupyterlab_rise \
    jupyterlab_myst==2.7.0 \
    jupyter-sshd-proxy \
    papermill \
    ipycanvas \
    jupyter-resource-usage \
    jupyter_scheduler \
    "jupyterlab-slurm @ file:///tmp/jupyterlab-slurm" \
    httpx \
    astra-spec==${ASTRA_SPEC_VERSION} \
    astra-tools==${ASTRA_TOOLS_VERSION} \
    anywidget==${ANYWIDGET_VERSION} \
    # certifi and uv each bundle CA roots. These releases remove the
    # compromised emSign ECC Root CA - G3 trust path (GHSA-6q48-6c7w-9gw2
    # and GHSA-hq85-5cpj-mr62).
    certifi==${CERTIFI_VERSION} \
    uv==${UV_VERSION} \
    # Keep widget comms on the stable main-shell path while JupyterLab's
    # per-target comm subshell support remains experimental.
    ipykernel==6.31.0 \
    # 8.1.9/3.0.17 make the frontend wait briefly when Yjs-delivered output
    # reaches it before the widget model's kernel comm (ipywidgets #4026).
    ipywidgets==8.1.9 \
    ipyvolume \
    jupyterlab_widgets==3.0.17 \
    nbgitpuller \
    xnat \
    pytest \
    bash_kernel \
    # PyJWT 2.14.0 rejects loader-compatible, non-canonical public-key PEMs
    # before an HS256 verifier can reuse the public key as its HMAC secret
    # (CVE-2026-102268). Keep this transitive dependency on the fixed release.
    PyJWT==${PYJWT_VERSION} \
    # The base image's Conda Brotli 1.2.0 decoder has an out-of-bounds write
    # (GHSA-9v8h-qqgm-4m35). Replace it with the fixed release.
    brotli==${BROTLI_VERSION} \
    "requests>=2.34.2" \
    "chardet<8" \
    && runuser -u ${NB_USER} -- env "PATH=${PATH}" /opt/conda/bin/pip install --upgrade "litellm>=1.105.1" \
    && test "$(/opt/conda/bin/python -c 'import importlib.metadata as m; print(m.version("pip"))')" = "${PIP_VERSION}" \
    && test "$(/opt/conda/bin/python -c 'import importlib.metadata as m; print(m.version("certifi"))')" = "${CERTIFI_VERSION}" \
    && test "$(/opt/conda/bin/python -c 'import importlib.metadata as m; print(m.version("brotli"))')" = "${BROTLI_VERSION}" \
    && UV_RELEASE="$(/opt/conda/bin/uv --version)" && test "${UV_RELEASE%% (*}" = "uv ${UV_VERSION}" \
    && runuser -u ${NB_USER} -- env "PATH=${PATH}" /opt/conda/bin/pytest --help >/dev/null \
    # Replace public API sample tokens before committing source or bytecode to a layer.
    && /opt/conda/bin/python /tmp/sanitize_ghapi_examples.py \
    && /opt/conda/bin/python /tmp/sanitize_anthropic_examples.py \
    && runuser -u ${NB_USER} -- env "PATH=${PATH}" /opt/conda/bin/python -m bash_kernel.install --sys-prefix \
    && runuser -u ${NB_USER} -- env "PATH=${PATH}" /opt/conda/bin/jupyter labextension disable @jupyterlab/apputils-extension:announcements \
    && rm -rf "/opt/conda/share/jupyter/labextensions/@jupyterlab/mathjax3-extension" \
    # ipyniivue 2.4.4 otherwise syncs and imports its 5 MB ESM once per
    # model. Move that payload to a fixed, content-hashed JupyterLab asset,
    # replace its 30 ms scene polling with event-driven synchronization, and
    # add model-destruction cleanup in this install layer so the original
    # bundle does not remain in image history.
    && install -m 0755 -o root -g users /tmp/patch_ipyniivue.py /opt/neurodesktop/patch_ipyniivue.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_ipyniivue.py \
    # claude-agent-sdk (a notebook_intelligence dependency) vendors a full
    # Claude Code CLI (~260 MB). The image already ships that binary at
    # /opt/jovyan_defaults/.local/bin/claude and NBI resolves `claude` from
    # PATH (resolve_claude_cli_path) and passes it as cli_path, so the
    # bundled copy is never used — the same policy as the ACP adapters'
    # deleted vendored binaries. The test -d fails the build loudly if the
    # SDK relocates its bundle so the duplicate cannot silently return.
    && CLAUDE_SDK_DIR="$(/opt/conda/bin/python -B -c 'import claude_agent_sdk, os; print(os.path.dirname(claude_agent_sdk.__file__))')" \
    && test -d "${CLAUDE_SDK_DIR}/_bundled" \
    && rm -rf "${CLAUDE_SDK_DIR}/_bundled" \
    # Strip webpack/TS sourcemaps (~85 MB) and the heavyweight bundled test
    # suites (~60 MB) in the layer that installs them; neither is reachable
    # at runtime. The test-suite list is curated rather than a blanket
    # */tests sweep so an odd package that imports its tests keeps working.
    && SITE_PACKAGES="$(/opt/conda/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" \
    # These frontends are rebuilt below. Remove the wheel assets before this
    # layer is committed so the superseded bundles do not ship in history.
    && for package in jupyterlab_myst jupyter_collaboration_ui jupyter_docprovider; do \
        rm -rf "${SITE_PACKAGES}/${package}/labextension"; \
    done \
    && rm -rf /opt/conda/share/jupyter/labextensions/@plmbr/notebook-intelligence \
        /opt/conda/share/jupyter/labextensions/jupyterlab-myst \
        /opt/conda/share/jupyter/labextensions/@jupyter/collaboration-extension \
        /opt/conda/share/jupyter/labextensions/@jupyter/docprovider-extension \
    && find "${SITE_PACKAGES}" /opt/conda/share/jupyter -type f \( -name "*.js.map" -o -name "*.css.map" \) -delete \
    && for pkg in pandas scipy numpy matplotlib nibabel prov traits tornado psutil boutiques; do \
        if [ -d "${SITE_PACKAGES}/${pkg}" ]; then \
            find "${SITE_PACKAGES}/${pkg}" -type d \( -name tests -o -name test \) -prune -exec rm -rf {} +; \
        fi; \
    done \
    # In-layer removal of the compiler toolchain (see the layer comment).
    && apt-mark manual autofs cvmfs libc6-dev linux-libc-dev uuid-dev \
    && DEBIAN_FRONTEND=noninteractive apt-get purge --yes --auto-remove build-essential libgpgme-dev libossp-uuid-dev \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && rm -rf /home/${NB_USER}/.cache /home/${NB_USER}/.npm /root/.cache /tmp/jupyterlab-slurm

#========================================#
# Configuration (as root user)
#========================================#

USER root

# The `astra` command comes from the single conda `astra-tools` install above,
# which the viewer already depends on. Assert that exactly one `astra` is on
# PATH at the pinned version: a second isolated copy would shadow the one the
# viewer imports and let the CLI and schema drift apart silently.
RUN test "$(command -v astra)" = "/opt/conda/bin/astra" \
    && test "$(astra --version)" = "astra, version ${ASTRA_TOOLS_VERSION}" \
    && test "$(/opt/conda/bin/python -c 'import importlib.metadata as m; print(m.version("astra-spec"))')" = "${ASTRA_SPEC_VERSION}"

# Snakemake's packaging<26 conflicts with the base image's Conda requirement.
RUN UV_TOOL_DIR=/opt/uv/tools UV_TOOL_BIN_DIR=/usr/local/bin \
    /opt/conda/bin/uv tool install "snakemake==${SNAKEMAKE_VERSION}" \
    --with "packaging==25.0" --no-cache \
    --python /opt/conda/bin/python --no-python-downloads \
    && test "$(snakemake --version)" = "${SNAKEMAKE_VERSION}"

# The from-source labextension rebuilds below are the most expensive
# layers in the image. They live here — before neurocommand, the local
# extension builds, and every config/tests layer — so that config, test,
# webapp-link, and extension churn never invalidates them; their only cache
# inputs are the pip layer and their build configuration.

# NBI 6.2's published frontend supports the image's JupyterLab launcher.
# Keep one bundle copy and apply the settings/Ollama patches to that release.
ARG NBI_JUPYTERLAB_BUILDER_VERSION="4.5.11"
RUN --mount=type=bind,source=config/agents/patch_nbi.py,target=/tmp/patch_nbi.py,ro \
    NBI_PACKAGE_DIR="$(/opt/conda/bin/pip show notebook_intelligence | awk '/^Location:/ {print $2 "/notebook_intelligence"}')" \
    && test -d "${NBI_PACKAGE_DIR}" \
    && NBI_LABEXT_DIR="${NBI_PACKAGE_DIR}/labextension" \
    && APP_NBI_DIR=/opt/conda/share/jupyter/labextensions/@plmbr/notebook-intelligence \
    && rm -rf "${APP_NBI_DIR}" \
    # Strip the build's sourcemaps in the layer that installs the bundle.
    && find "${NBI_LABEXT_DIR}/static" -type f \( -name "*.js.map" -o -name "*.css.map" \) -delete \
    # One real copy: the application-level dir is a symlink into the package
    # so the two views cannot drift and the ~24 MB bundle is not shipped
    # twice. patch_nbi.py globs the application path and therefore patches
    # the single real bundle through this link.
    && ln -s "${NBI_LABEXT_DIR}" "${APP_NBI_DIR}" \
    && find "${NBI_LABEXT_DIR}/static" -type f -name 'remoteEntry*.js' | grep -q . \
    && /opt/conda/bin/python3 /tmp/patch_nbi.py \
    && rm -rf /root/.cache /home/${NB_USER}/.cache

# Workaround for jupyterlab-rise + jupyterlab-myst incompatibility:
# jupyterlab-myst's federated bundle declares @jupyterlab/markdownviewer as a
# shared module it consumes from the host. RISE's bundle does not include that
# package in its shared scope, so MyST's plugins fail to instantiate and MyST
# directives (admonitions, dropdowns, etc.) render as raw markdown in slides.
# Rebuilding MyST with --core-path pointed at RISE's app directory embeds
# @jupyterlab/markdownviewer into MyST's own bundle, so it no longer asks the
# host for it. See https://github.com/jupyterlab-contrib/rise/issues/46
# MyST 2.7.0 uses pnpm. Its published metadata requests @jupyter/ydoc 3.x,
# while JupyterLab 4.6 provides 4.x, so compile against an exact current YDoc
# and retain that exact version in both the manifest and lockfile.
# patch_jupyterlab_myst.py backports upstream PR #301 (preventing duplicate H1
# frontmatter headings) and restores JupyterLab 4.6 heading IDs and fragment
# navigation until an upstream release >2.7.0 includes them.
ARG MYST_PNPM_VERSION="11.28.10"
ARG MYST_YDOC_VERSION="4.2.0"
RUN --mount=type=bind,source=config/jupyter/patch_jupyterlab_myst.py,target=/tmp/patch_jupyterlab_myst.py,ro \
    MYST_VERSION="$(/opt/conda/bin/pip show jupyterlab_myst | awk '/^Version:/ {print $2}')" \
    && RISE_VERSION="$(/opt/conda/bin/pip show jupyterlab_rise | awk '/^Version:/ {print $2}')" \
    && MYST_PACKAGE_DIR="$(/opt/conda/bin/python -c 'import jupyterlab_myst, os; print(os.path.dirname(jupyterlab_myst.__file__))')" \
    && retry git clone --depth 1 --branch "v${MYST_VERSION}" https://github.com/jupyter-book/jupyterlab-myst.git /tmp/myst \
    && retry git clone --depth 1 --branch "v${RISE_VERSION}" https://github.com/jupyterlab-contrib/rise.git /tmp/rise \
    && /opt/conda/bin/python /tmp/patch_jupyterlab_myst.py /tmp/myst \
    && cd /tmp/myst \
    && CI=true COREPACK_HOME=/tmp/myst-corepack corepack pnpm@${MYST_PNPM_VERSION} install --frozen-lockfile --store-dir /tmp/myst-pnpm-store \
    && CI=true COREPACK_HOME=/tmp/myst-corepack corepack pnpm@${MYST_PNPM_VERSION} add --save-exact "@jupyter/ydoc@${MYST_YDOC_VERSION}" --store-dir /tmp/myst-pnpm-store \
    && CI=true COREPACK_HOME=/tmp/myst-corepack corepack pnpm@${MYST_PNPM_VERSION} run build:css \
    && CI=true COREPACK_HOME=/tmp/myst-corepack corepack pnpm@${MYST_PNPM_VERSION} run build:lib \
    && /opt/conda/bin/jupyter labextension build --core-path=/tmp/rise/app . \
    && MYST_LABEXT_DIR="${MYST_PACKAGE_DIR}/labextension" \
    && APP_MYST_DIR=/opt/conda/share/jupyter/labextensions/jupyterlab-myst \
    && rm -rf "${MYST_LABEXT_DIR}" \
    && cp -a /tmp/myst/jupyterlab_myst/labextension "${MYST_LABEXT_DIR}" \
    # Strip sourcemaps before exposing the bundle through the application symlink.
    && find "${MYST_LABEXT_DIR}/static" -type f \( -name "*.js.map" -o -name "*.css.map" \) -delete \
    && rm -rf "${APP_MYST_DIR}" \
    && ln -s "${MYST_LABEXT_DIR}" "${APP_MYST_DIR}" \
    && rm -rf /tmp/myst /tmp/rise /tmp/myst-corepack /tmp/myst-pnpm-store /home/${NB_USER}/.cache /home/${NB_USER}/.yarn

# Jupyter Collaboration 4.4.2 targets JupyterLab 4, but its published
# frontends advertise @jupyter/ydoc only through version 3 and are therefore
# rejected by JupyterLab 4.6's YDoc 4.1.1. Rebuild only the collaboration and
# document-provider frontends against the exact YDoc already used by the image.
# The two casts bridge duplicate protected TypeScript identities created by
# the workspace; they do not change runtime code or document factories.
RUN retry git clone --depth 1 --branch "v${JUPYTER_COLLABORATION_VERSION}" \
    https://github.com/jupyterlab/jupyter-collaboration.git /tmp/jupyter-collaboration \
    && test "$(git -C /tmp/jupyter-collaboration rev-parse HEAD)" = "${JUPYTER_COLLABORATION_REF}" \
    && cd /tmp/jupyter-collaboration \
    && npm pkg set "resolutions.@jupyter/ydoc=${MYST_YDOC_VERSION}" \
    && for package_dir in \
    packages/collaboration-extension \
    packages/collaborative-drive \
    packages/docprovider-extension \
    packages/docprovider; do \
        npm pkg set "dependencies.@jupyter/ydoc=^${MYST_YDOC_VERSION}" --prefix "${package_dir}"; \
    done \
    && npm pkg set "devDependencies.@jupyterlab/builder=${NBI_JUPYTERLAB_BUILDER_VERSION}" \
    --prefix packages/collaboration-extension \
    && npm pkg set "devDependencies.@jupyterlab/builder=${NBI_JUPYTERLAB_BUILDER_VERSION}" \
    --prefix packages/docprovider-extension \
    && sed -i \
    -e 's/^      yFileFactory$/      yFileFactory as never/' \
    -e 's/^      yNotebookFactory$/      yNotebookFactory as never/' \
    packages/docprovider-extension/src/filebrowser.ts \
    && YARN_ENABLE_IMMUTABLE_INSTALLS=0 retry jlpm install \
    && jlpm lerna run build \
    --scope @jupyter/collaboration \
    --scope @jupyter/collaborative-drive \
    --scope @jupyter/docprovider \
    && jlpm lerna run build:lib:prod \
    && /opt/conda/bin/jupyter labextension build \
    --core-path=/opt/conda/share/jupyter/lab packages/collaboration-extension \
    && /opt/conda/bin/jupyter labextension build \
    --core-path=/opt/conda/share/jupyter/lab packages/docprovider-extension \
    && COLLAB_SRC=/tmp/jupyter-collaboration/projects/jupyter-collaboration-ui/jupyter_collaboration_ui/labextension \
    && DOCPROVIDER_SRC=/tmp/jupyter-collaboration/projects/jupyter-docprovider/jupyter_docprovider/labextension \
    && COLLAB_DEST=/opt/conda/share/jupyter/labextensions/@jupyter/collaboration-extension \
    && DOCPROVIDER_DEST=/opt/conda/share/jupyter/labextensions/@jupyter/docprovider-extension \
    && rm -rf "${COLLAB_DEST}" "${DOCPROVIDER_DEST}" \
    && cp -a "${COLLAB_SRC}" "${COLLAB_DEST}" \
    && cp -a "${DOCPROVIDER_SRC}" "${DOCPROVIDER_DEST}" \
    # Strip the rebuild's sourcemaps in the layer that installs the bundles.
    && find "${COLLAB_DEST}/static" "${DOCPROVIDER_DEST}/static" \
    -type f \( -name "*.js.map" -o -name "*.css.map" \) -delete \
    && test "$(node -p "require('${COLLAB_DEST}/package.json').dependencies['@jupyter/ydoc']")" = "^${MYST_YDOC_VERSION}" \
    && test "$(node -p "require('${DOCPROVIDER_DEST}/package.json').dependencies['@jupyter/ydoc']")" = "^${MYST_YDOC_VERSION}" \
    && rm -rf /tmp/jupyter-collaboration /root/.cache /home/${NB_USER}/.cache /home/${NB_USER}/.yarn

# The layers from here to the local extension builds are keyed only on pinned
# versions/refs (no local files), so they change on explicit bumps and never
# on config, test, or extension churn. Keep them above every layer that bind
# mounts a repository file.

# Create cvmfs keys and data directories
RUN --mount=type=bind,source=config/cvmfs,target=/tmp/cvmfs,ro \
    mkdir -p /etc/cvmfs/keys/ardc.edu.au /etc/cvmfs/config.d \
    && mkdir -p /data /neurodesktop-storage \
    && chown ${NB_UID}:${NB_GID} /neurodesktop-storage \
    # Mode 0770 (owner jovyan:users) denied write access to HPC-style
    # unprivileged users whose UID is NOT 1000 and GID is NOT 100 - and on
    # real HPC Apptainer the directory is usually bind-mounted from a
    # per-user scratch dir anyway, so world-write is the realistic default.
    # Was breaking test_crud's /neurodesktop-storage parametrisation in the
    # HPC simulation CI job (UID 5000 could neither read nor write).
    && chmod 0777 /neurodesktop-storage \
    && install -m 0644 /tmp/cvmfs/neurodesk.ardc.edu.au.pub /etc/cvmfs/keys/ardc.edu.au/neurodesk.ardc.edu.au.pub \
    && cp /tmp/cvmfs/neurodesk.ardc.edu.au.conf* /etc/cvmfs/config.d/ \
    && chmod 0644 /etc/cvmfs/config.d/neurodesk.ardc.edu.au.conf* \
    && install -m 0644 /tmp/cvmfs/default.local /etc/cvmfs/default.local

# Install VirtualGL for opt-in application rendering through headless EGL.
ARG VIRTUALGL_VERSION="3.1.5"
ARG VIRTUALGL_AMD64_SHA256="df3f7788ce41b182a47c0d298e5cd6d2d63579522cb41825970b7726e825485e"
ARG VIRTUALGL_ARM64_SHA256="9ac238e8a18c06d84ef65444a591a7a5bb4c4ce9e8cfdd92f8a2aea35edbb5d7"
RUN set -eu; \
    virtualgl_arch="$(dpkg --print-architecture)"; \
    case "${virtualgl_arch}" in \
        amd64) virtualgl_sha256="${VIRTUALGL_AMD64_SHA256}" ;; \
        arm64) virtualgl_sha256="${VIRTUALGL_ARM64_SHA256}" ;; \
        *) echo "Unsupported VirtualGL architecture: ${virtualgl_arch}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL --retry 5 --retry-all-errors --connect-timeout 20 --max-time 300 \
        "https://github.com/VirtualGL/virtualgl/releases/download/${VIRTUALGL_VERSION}/virtualgl_${VIRTUALGL_VERSION}_${virtualgl_arch}.deb" \
        -o /tmp/virtualgl.deb; \
    printf '%s  %s\n' "${virtualgl_sha256}" /tmp/virtualgl.deb | sha256sum -c -; \
    apt-install-retry /tmp/virtualgl.deb mesa-utils mesa-utils-extra; \
    test "$(dpkg-query -W -f='${Version}' virtualgl | cut -d- -f1)" = "${VIRTUALGL_VERSION}"; \
    rm -f /tmp/virtualgl.deb; \
    apt-get clean; rm -rf /var/lib/apt/lists/*
ENV NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics,display

# Install neurocommand
ARG NEUROCOMMAND_REF=main
RUN echo "Installing neurocommand ref ${NEUROCOMMAND_REF}" \
    && retry git clone https://github.com/neurodesk/neurocommand.git /neurocommand \
    && cd /neurocommand \
    && git checkout -B main "$NEUROCOMMAND_REF" \
    && git branch --set-upstream-to=origin/main main \
    && bash build.sh --lxde --edit \
    && bash install.sh \
    && if [ ! -e /neurocommand/local/containers ] && [ ! -L /neurocommand/local/containers ]; then \
        ln -sT /neurodesktop-storage/containers /neurocommand/local/containers; \
    fi

# Install AI coding assistants. The Jupyter AI ACP adapters are installed in
# their own runtime-only layer below so adapter updates do not rebuild
# frontend assets. The adapter is installed without its bundled binary and
# drives this install via CODEX_PATH. Validate CLI upgrades with the actual T3
# and ACP initialization probes; the adapter layer also enforces its declared
# Codex dependency range.
ARG CODEX_CLI_VERSION="0.177.4"
ARG CLAUDE_CODE_VERSION="2.1.316"
# Even --version creates .codex/tmp. Keep the root build probe out of the
# notebook user's profile so app-server can create its private state.
RUN --mount=type=tmpfs,target=/root/.codex \
    npm_config_cache=/tmp/npm-root-cache npm install -g "@openai/codex@${CODEX_CLI_VERSION}" \
    && codex_installed_version="$(CODEX_HOME=/root/.codex codex --version)" \
    && test "$codex_installed_version" = "codex-cli ${CODEX_CLI_VERSION}" \
    && find "$(npm root -g)/@openai" -type f \( -name "*.js.map" -o -name "*.css.map" \) -delete \
    && rm -rf /root/.npm /tmp/npm-root-cache /home/${NB_USER}/.npm \
    && su - "${NB_USER}" -c "retry bash -o pipefail -c 'curl -fsSL https://claude.ai/install.sh | bash -s -- ${CLAUDE_CODE_VERSION}'" \
    && mkdir -p /opt/jovyan_defaults/.local/bin \
    && if [ -x /home/jovyan/.local/bin/claude ]; then \
    cp -L /home/jovyan/.local/bin/claude /opt/jovyan_defaults/.local/bin/claude; \
    else \
    cp -L /home/jovyan/.local/share/claude/versions/* /opt/jovyan_defaults/.local/bin/claude; \
    fi \
    && chmod +x /opt/jovyan_defaults/.local/bin/claude \
    && rm -rf /home/${NB_USER}/.cache \
    && rm -rf /home/${NB_USER}/.local

# Install OpenCode CLI (open source AI coding agent). OPENCODE_VERSION pins
# the release so the terminal wrapper and the default config are tested as a
# set; override at build time to bump it, or set it to an empty value to
# install the latest release. OpenCode 2 ships from its own installer: the
# original one refuses every 2.x version.
ARG OPENCODE_VERSION="2.2.5"
RUN retry bash -o pipefail -c 'curl -fsSL https://opencode.ai/v2/install | bash -s -- ${OPENCODE_VERSION:+--version "${OPENCODE_VERSION}"}' \
    && mv /home/jovyan/.opencode/bin/opencode /usr/bin/opencode \
    && rm -rf /home/${NB_USER}/.opencode /home/${NB_USER}/.cache /home/${NB_USER}/.local

# Install only the static Tailscale CLI and daemon; starting and authenticating
# the userspace daemon is an explicit user action. Do not install systemd units.
ARG TAILSCALE_VERSION="1.104.4"
ARG TAILSCALE_AMD64_SHA256="624ea093d47d62cf56f17b8332d74b8decda4a1faa610ebc60a1de334b2b3dc9"
ARG TAILSCALE_ARM64_SHA256="a1c249ce6bdebef62e1ae3b997595555bce2ae4709bf95a718e9ca7a129dad7e"
RUN set -eu; \
    tailscale_arch="$(dpkg --print-architecture)"; \
    case "${tailscale_arch}" in \
        amd64) tailscale_sha256="${TAILSCALE_AMD64_SHA256}" ;; \
        arm64) tailscale_sha256="${TAILSCALE_ARM64_SHA256}" ;; \
        *) echo "Unsupported Tailscale architecture: ${tailscale_arch}" >&2; exit 1 ;; \
    esac; \
    tailscale_archive="tailscale_${TAILSCALE_VERSION}_${tailscale_arch}"; \
    curl -fsSL --retry 5 --retry-all-errors --connect-timeout 20 --max-time 300 \
        "https://pkgs.tailscale.com/stable/${tailscale_archive}.tgz" -o /tmp/tailscale.tgz; \
    printf '%s  %s\n' "${tailscale_sha256}" /tmp/tailscale.tgz | sha256sum -c -; \
    tar -xzf /tmp/tailscale.tgz -C /tmp \
        "${tailscale_archive}/tailscale" "${tailscale_archive}/tailscaled"; \
    install -m 0755 "/tmp/${tailscale_archive}/tailscale" "/tmp/${tailscale_archive}/tailscaled" /usr/local/bin/; \
    test "$(tailscale version | head -n 1)" = "${TAILSCALE_VERSION}"; \
    test "$(tailscaled --version | head -n 1)" = "${TAILSCALE_VERSION}"; \
    rm -rf /tmp/tailscale.tgz "/tmp/${tailscale_archive}"

# Install the headless T3 Code server from its pinned, self-contained release
# build. Since 0.1.1 the `t3` npm package is only a launcher that downloads this
# same archive into each user's ~/.t3 on first run; install the archive itself
# so the image works offline and every user runs the verified build. Each
# archive bundles its web client, its native modules (including the node-pty
# prebuild) and libatomic, so this layer compiles nothing and runs no install
# script. Running the executable directly also keeps T3's npm self-update flow
# away from the image-owned server.
# Use a patched relay client through T3's executable override. Verify downloads before
# installing; keeping it on PATH avoids per-user downloads and install prompts.
ARG T3_CLOUDFLARED_VERSION="2026.10.7"
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) relay_arch=amd64; relay_sha=1f99fb518b83dec2ba8d870a7cc991d82a77e6196295a3d2754ba17ab9f91872 ;; \
      arm64) relay_arch=arm64; relay_sha=3df43aedc9ff291d1735b5cb576cb97e0b157488796db2e32b28aecabb445775 ;; \
      *) exit 1 ;; \
    esac; \
    curl -fsSL --retry 5 --retry-all-errors --connect-timeout 20 --max-time 300 \
      "https://github.com/cloudflare/cloudflared/releases/download/${T3_CLOUDFLARED_VERSION}/cloudflared-linux-${relay_arch}" \
      -o /tmp/t3-cloudflared; \
    echo "${relay_sha}  /tmp/t3-cloudflared" | sha256sum -c -; \
    install -m 0755 /tmp/t3-cloudflared /usr/local/bin/cloudflared; \
    cloudflared --version; \
    rm /tmp/t3-cloudflared

ARG T3_CODE_VERSION="0.1.16"
ARG T3_CODE_AMD64_SHA256="f1ba7ef3a640126cfdffd328e2ddbc3d634aa251189889f10b2242a481d413ca"
ARG T3_CODE_ARM64_SHA256="44663d582c950774ef9fb1507349d96102dd3e71f5b728a88e20acf67b447c04"
RUN --mount=type=bind,source=config/agents/t3-provider-bin,target=/tmp/t3-provider-bin,ro \
    set -eux; \
    node -e 'const [major, minor] = process.versions.node.split(".").map(Number); if (major < 24 || (major === 24 && minor < 10)) process.exit(1)'; \
    case "$(dpkg --print-architecture)" in \
        amd64) t3_arch=x64; t3_sha256="${T3_CODE_AMD64_SHA256}" ;; \
        arm64) t3_arch=arm64; t3_sha256="${T3_CODE_ARM64_SHA256}" ;; \
        *) echo "Unsupported T3 Code architecture" >&2; exit 1 ;; \
    esac; \
    t3_archive="t3-${T3_CODE_VERSION}-linux-${t3_arch}.tar.gz"; \
    curl -fsSL --retry 5 --retry-all-errors --connect-timeout 20 --max-time 600 \
        "https://github.com/pingdotgg/t3code/releases/download/v${T3_CODE_VERSION}/${t3_archive}" \
        -o /tmp/t3-code.tar.gz; \
    printf '%s  %s\n' "${t3_sha256}" /tmp/t3-code.tar.gz | sha256sum -c -; \
    install -d -m 0755 /opt/t3-code /opt/neurodesktop/t3-provider-bin; \
    tar -xzf /tmp/t3-code.tar.gz -C /opt/t3-code --strip-components=1 --no-same-owner; \
    rm /tmp/t3-code.tar.gz; \
    test -x /opt/t3-code/t3; \
    test -f /opt/t3-code/client/index.html; \
    test -f "/opt/t3-code/node_modules/node-pty/prebuilds/linux-${t3_arch}/pty.node"; \
    if ldd /opt/t3-code/t3 | grep "not found"; then exit 1; fi; \
    find /opt/t3-code -type f -name "*.map" -delete; \
    test "$(/opt/t3-code/t3 --version)" = "t3 v${T3_CODE_VERSION}"; \
    install -m 0755 /tmp/t3-provider-bin/codex /tmp/t3-provider-bin/claude \
        /tmp/t3-provider-bin/opencode /tmp/t3-provider-bin/hostnamectl /opt/neurodesktop/t3-provider-bin/; \
    ln -s /opt/t3-code/t3 /usr/local/bin/t3; \
    chown -R root:users /opt/t3-code /opt/neurodesktop/t3-provider-bin; \
    chmod -R a+rX /opt/t3-code /opt/neurodesktop/t3-provider-bin; \
    rm -rf /root/.t3

# Expose the installed agent families as Jupyter AI ACP personas. These
# adapters are runtime-only and deliberately live after the expensive
# third-party labextension rebuilds so adapter bumps never invalidate them.
#
# Each adapter vendors a full copy of its agent binary (~250 MB each) through
# an optionalDependency chain; npm ignores every omit-optional spelling for
# global installs, so the platform packages are deleted explicitly instead.
# The adapters drive home-first selectors via CODEX_PATH and
# CLAUDE_CODE_EXECUTABLE, exported in environment_variables.sh. Those selectors
# fall back to the image binaries; container tests exercise the adapter against
# CODEX_CLI_VERSION rather than its bundled dependency. The
# size assertion fails the build if a future adapter release relocates its
# vendored binary and reintroduces the duplicate.
ARG CODEX_ACP_VERSION="2.14.1"
# Set to the exact CODEX_CLI_VERSION only for a deliberate out-of-range
# pairing validated by the installed ACP and T3 initialization probes.
ARG CODEX_ACP_RANGE_EXCEPTION=""
ARG CLAUDE_AGENT_ACP_VERSION="0.99.1"
RUN --mount=type=bind,source=scripts/verify_codex_acp_compatibility.cjs,target=/tmp/verify_codex_acp_compatibility.cjs,ro \
    npm_config_cache=/tmp/npm-acp-cache retry npm install -g \
    "@agentclientprotocol/codex-acp@${CODEX_ACP_VERSION}" \
    "@agentclientprotocol/claude-agent-acp@${CLAUDE_AGENT_ACP_VERSION}" \
    && node /tmp/verify_codex_acp_compatibility.cjs \
    "$(npm root -g)/@agentclientprotocol/codex-acp/package.json" \
    "${CODEX_CLI_VERSION}" "$(npm root -g)/npm/node_modules/semver" \
    "${CODEX_ACP_RANGE_EXCEPTION}" \
    && rm -rf /root/.npm /tmp/npm-acp-cache /home/${NB_USER}/.npm \
    "$(npm root -g)"/@agentclientprotocol/*/node_modules/@openai/codex-* \
    "$(npm root -g)"/@agentclientprotocol/*/node_modules/@anthropic-ai/claude-agent-sdk-*-* \
    && find "$(npm root -g)/@agentclientprotocol" -type f \( -name "*.js.map" -o -name "*.css.map" \) -delete \
    && command -v codex-acp && command -v claude-agent-acp \
    && test "$(du -sm "$(npm root -g)/@agentclientprotocol" | cut -f1)" -lt 100

# Lightcone runs as a second isolated tool so its Dask dependency
# graph cannot perturb JupyterLab. Keep this after all frontend rebuilds: its
# dependency updates are runtime-only. Native compute catalogs name this
# environment's Python so the driver and workers share one runtime.
# ASTRA_SPEC_VERSION and ASTRA_TOOLS_VERSION are still in scope from their
# single declaration above; do not redeclare them here.
ARG LIGHTCONE_CLI_VERSION="0.6.0"
ARG LIGHTCONE_CLI_SHA256="52e70c3e16c7e7cc9602e05ca185b11bbd9afd699bc058c55a538636f26dbad7"
ARG LIGHTCONE_GIT_ANNEX_VERSION="10.20261208"
RUN --mount=type=bind,source=config/lightcone,target=/tmp/lightcone-adapter,ro \
    curl -fsSL --retry 5 --retry-all-errors --retry-delay 5 --connect-timeout 20 \
    "https://files.pythonhosted.org/packages/source/l/lightcone-cli/lightcone_cli-${LIGHTCONE_CLI_VERSION}.tar.gz" \
    -o /tmp/lightcone-cli.tar.gz \
    && echo "${LIGHTCONE_CLI_SHA256}  /tmp/lightcone-cli.tar.gz" | sha256sum -c - \
    && mkdir -p /tmp/lightcone-cli-src \
    && tar -xzf /tmp/lightcone-cli.tar.gz -C /tmp/lightcone-cli-src --strip-components=1 \
    && /opt/conda/bin/python /tmp/lightcone-adapter/patch_modules.py /tmp/lightcone-cli-src \
    # Keep lightcone-cli's console scripts in a private bin dir and link only `lc`
    # onto PATH so its pinned transitive git-annex wheel shims never shadow apt's
    # /usr/bin/git-annex (which must still satisfy Lightcone 0.6's >=10.20250721 floor).
    && UV_TOOL_DIR=/opt/uv/tools UV_TOOL_BIN_DIR=/opt/uv/bin \
    /opt/conda/bin/uv tool install /tmp/lightcone-cli-src \
    --with "astra-tools==${ASTRA_TOOLS_VERSION}" \
    --with "astra-spec==${ASTRA_SPEC_VERSION}" \
    --with "git-annex==${LIGHTCONE_GIT_ANNEX_VERSION}" \
    # --no-cache keeps uv's wheel cache out of this layer; without it the
    # Dask graph would be baked into the image a second time.
    --no-cache \
    --python /opt/conda/bin/python --no-python-downloads \
    && ln -sf /opt/uv/bin/lc /usr/local/bin/lc \
    && test "$(command -v git-annex)" = "/usr/bin/git-annex" \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' git-annex)" ge "10.20250721" \
    && test "$(lc --version)" = "lc, version ${LIGHTCONE_CLI_VERSION}" \
    && /opt/uv/tools/lightcone-cli/bin/python -c \
    "import importlib.metadata as m; assert m.version('astra-tools') == '${ASTRA_TOOLS_VERSION}'; assert m.version('astra-spec') == '${ASTRA_SPEC_VERSION}'; assert m.version('git-annex') == '${LIGHTCONE_GIT_ANNEX_VERSION}'" \
    && PATH=/opt/uv/tools/lightcone-cli/bin:${PATH} dask --version \
    && rm -rf /tmp/lightcone-cli-src /tmp/lightcone-cli.tar.gz

# Neurodesk's FreeBrowse fork supplies the optional authenticated document viewer.
# Build both the serverless app and federated extension from the same source.
ARG FREEBROWSE_REF="c5b3e6195fcc00ae901bdfb5592ea0e954da6f95"
RUN --mount=type=bind,source=config/jupyter/configure_freebrowse_defaults.py,target=/tmp/configure_freebrowse_defaults.py,ro \
    retry git clone https://github.com/neurodesk/freebrowse.git /tmp/freebrowse \
    && git -C /tmp/freebrowse checkout --detach "${FREEBROWSE_REF}" \
    && test "$(git -C /tmp/freebrowse rev-parse HEAD)" = "${FREEBROWSE_REF}" \
    && cd /tmp/freebrowse/frontend \
    && npm_config_cache=/tmp/freebrowse-npm-cache retry npm ci --no-audit --no-fund \
    && npm run build:jupyter \
    && /opt/conda/bin/python /tmp/configure_freebrowse_defaults.py /tmp/freebrowse/jupyter/src/index.ts \
    && cd /tmp/freebrowse/jupyter \
    && YARN_ENABLE_IMMUTABLE_INSTALLS=0 retry /opt/conda/bin/jlpm install \
    && /opt/conda/bin/jlpm build:lib \
    && /opt/conda/bin/jupyter-builder build \
    --core-package-file=/opt/conda/share/jupyter/lab/static/package.json . \
    && /opt/conda/bin/pip install --no-deps . \
    && /opt/conda/bin/jupyter server extension enable jupyterlab_freebrowse --sys-prefix \
    && /opt/conda/bin/python -c "from pathlib import Path; import jupyterlab_freebrowse as f; assert (Path(f.__file__).parent / 'static/freebrowse/index.html').is_file()" \
    && find /opt/conda/share/jupyter/labextensions/jupyterlab-freebrowse -name '*.map' -delete \
    && rm -rf /tmp/freebrowse /tmp/freebrowse-npm-cache /root/.cache /root/.npm /home/${NB_USER}/.cache /home/${NB_USER}/.yarn

# Build the local JupyterLab extensions here: their sources are the most
# frequently edited build inputs in the repository, so everything above this
# point must not depend on them, and everything below is cheap file
# installation. They need only nodejs and the pip layer (the builds are pure
# TypeScript/webpack, so the purged build-essential is not required).
USER ${NB_USER}

# Build and install neurodesk-launcher JupyterLab extension
RUN --mount=type=bind,source=extensions/neurodesk-launcher,target=/tmp/neurodesk-launcher-src,ro \
    --mount=type=bind,source=config/jupyter/build-constraints.txt,target=/tmp/build-constraints.txt,ro \
    rm -rf /tmp/neurodesk-launcher \
    && mkdir -p /tmp/neurodesk-launcher \
    && cp -R /tmp/neurodesk-launcher-src/. /tmp/neurodesk-launcher/ \
    && rm -rf /tmp/neurodesk-launcher/lib \
        /tmp/neurodesk-launcher/neurodesk_launcher/labextension \
        /tmp/neurodesk-launcher/tsconfig.tsbuildinfo \
    && cd /tmp/neurodesk-launcher \
    && npm_config_cache=/tmp/neurodesk-launcher-npm-cache /opt/conda/bin/pip install --build-constraint /tmp/build-constraints.txt . \
    && /opt/conda/bin/jupyter labextension disable --level=sys_prefix @jupyterhub/jupyter-server-proxy \
    && /opt/conda/bin/python -c 'import json; d = json.load(open("/opt/conda/etc/jupyter/labconfig/page_config.json")); assert d.get("disabledExtensions", {}).get("@jupyterhub/jupyter-server-proxy") is True, d' \
    && rm -rf /tmp/neurodesk-launcher /tmp/neurodesk-launcher-npm-cache /home/${NB_USER}/.cache

# Install the offline anywidget ASTRA viewer. The frontend is a
# self-contained SVG renderer, so this has no npm build and performs no
# runtime network fetch.
RUN --mount=type=bind,source=extensions/astra-viewer,target=/tmp/astra-viewer-src,ro \
    rm -rf /tmp/astra-viewer \
    && mkdir -p /tmp/astra-viewer \
    && cp -R /tmp/astra-viewer-src/. /tmp/astra-viewer/ \
    && /opt/conda/bin/pip install --no-deps /tmp/astra-viewer \
    && rm -rf /tmp/astra-viewer /home/${NB_USER}/.cache

# Install the server extension that owns the T3 process for exactly
# the lifetime of Jupyter Server. Its web view reuses Jupyter Server Proxy.
RUN --mount=type=bind,source=extensions/t3-code-server,target=/tmp/t3-code-server-src,ro \
    /opt/conda/bin/pip install --no-deps /tmp/t3-code-server-src \
    && rm -rf /home/${NB_USER}/.cache

USER root

# Patch both nested tar copies after all npm-based build steps. Updating
# code-server's top-level dependency graph does not reach either scanner path.
ARG NODE_TAR_VERSION="7.5.22"
RUN set -eux; \
    node_tar_package="$(npm pack --silent "tar@${NODE_TAR_VERSION}")"; \
    for node_tar_dir in \
        /opt/code-server/lib/vscode/node_modules/tar \
        "$(npm root -g)/npm/node_modules/tar"; do \
        rm -rf "${node_tar_dir}"; \
        mkdir -p "${node_tar_dir}"; \
        tar -xzf "${node_tar_package}" -C "${node_tar_dir}" --strip-components=1; \
        find "${node_tar_dir}" -type f \( -name "*.js.map" -o -name "*.css.map" \) -delete; \
    done; \
    rm -f "${node_tar_package}"; \
    test "$(node -p 'require("/opt/code-server/lib/vscode/node_modules/tar/package.json").version')" = "${NODE_TAR_VERSION}"; \
    test "$(node -p 'require("/usr/lib/node_modules/npm/node_modules/tar/package.json").version')" = "${NODE_TAR_VERSION}"; \
    npm cache clean --force

# The kernel-spec rewrite below embeds this path in every kernelspec. Keep this
# cache boundary narrow; bulky local runtime config is installed after
# neurocommand so webapp/link edits do not force the rest of the image to rebuild.
RUN --mount=type=bind,source=config/jupyter/kernel_wrapper.sh,target=/tmp/kernel_wrapper.sh,ro \
    install -D -m 0755 /tmp/kernel_wrapper.sh /opt/neurodesktop/kernel_wrapper.sh

# Create Guacamole configurations (user-mapping.xml gets filled in the startup.sh script)
RUN --mount=type=bind,source=config/guacamole,target=/tmp/guacamole,ro \
    mkdir -p /etc/guacamole \
    && install -m 0755 /tmp/guacamole/configure_tomcat.py /opt/neurodesktop/configure_tomcat.py \
    && echo -e "user-mapping: /etc/guacamole/user-mapping.xml\nguacd-hostname: 127.0.0.1" > /etc/guacamole/guacamole.properties \
    && echo -e "[server]\nbind_host = 127.0.0.1\nbind_port = 4822" > /etc/guacamole/guacd.conf \
    && install -m 0644 -o ${NB_UID} -g ${NB_GID} /tmp/guacamole/user-mapping-vnc.xml /etc/guacamole/user-mapping-vnc.xml \
    && install -m 0644 -o ${NB_UID} -g ${NB_GID} /tmp/guacamole/user-mapping-vnc-rdp.xml /etc/guacamole/user-mapping-vnc-rdp.xml \
    && ln -sf /etc/guacamole/user-mapping-vnc.xml /etc/guacamole/user-mapping.xml \
    # Safari has no persistable clipboard-read permission, so Guacamole's
    # focus-driven clipboard sync fails there. Inject a shim that reads the
    # clipboard inside the Cmd+V paste gesture instead (see the shim header).
    && install -m 0644 /tmp/guacamole/mac-clipboard-shim.js /usr/local/tomcat/webapps/ROOT/mac-clipboard-shim.js \
    # Content-hash cache buster: browsers cache the shim URL, so a changed
    # shim must get a changed URL or upgraded images serve stale scripts.
    && SHIM_V="$(sha256sum /usr/local/tomcat/webapps/ROOT/mac-clipboard-shim.js | cut -c1-10)" \
    && sed -i "s|</body>|<script src=\"mac-clipboard-shim.js?v=${SHIM_V}\"></script></body>|" /usr/local/tomcat/webapps/ROOT/index.html \
    && grep -q "mac-clipboard-shim.js?v=${SHIM_V}" /usr/local/tomcat/webapps/ROOT/index.html \
    && chown -R ${NB_UID}:${NB_GID} /etc/guacamole \
    # /usr/local/tomcat is chowned/chmodded by the layers that create it (a
    # whole-tree chown -R here would duplicate ~50 MB into this layer). Only
    # the two files this layer touches need their ownership and world-read
    # bits restored: the shim it installs and the index.html the sed rewrote.
    && chown ${NB_UID}:${NB_GID} \
    /usr/local/tomcat/webapps/ROOT/mac-clipboard-shim.js \
    /usr/local/tomcat/webapps/ROOT/index.html \
    && chmod a+r \
    /usr/local/tomcat/webapps/ROOT/mac-clipboard-shim.js \
    /usr/local/tomcat/webapps/ROOT/index.html \
    && chmod -R a+rX /etc/guacamole

# Configure NB_USER account defaults and JupyterLab settings
RUN passwd --lock ${NB_USER} \
    && usermod --shell /bin/bash ${NB_USER} \
    && sed -i 's/c.FileContentsManager.delete_to_trash = False/c.FileContentsManager.always_delete_dir = True/g' /etc/jupyter/jupyter_server_config.py \
    && printf '\n# Detect dead WebSocket clients quickly (tab closed/network gone)\nc.ServerApp.websocket_ping_interval = 30\nc.ServerApp.websocket_ping_timeout = 60\n' >> /etc/jupyter/jupyter_server_config.py

# Patch every installed kernel spec so each kernel spawn re-sources
# /opt/neurodesktop/environment_variables.sh. This is how notebook kernels
# pick up the correct MODULEPATH (including lazily-mounted CVMFS) even though
# the parent Jupyter server was launched before CVMFS was ready. Covers
# python3, bash, R, Julia, etc. - any kernelspec with a kernel.json on disk.
# Idempotent: re-running leaves already-wrapped argv untouched.
RUN python3 <<'PY'
import json
from pathlib import Path

WRAPPER = "/opt/neurodesktop/kernel_wrapper.sh"
search_roots = [
    Path("/opt/conda/share/jupyter/kernels"),
    Path("/usr/local/share/jupyter/kernels"),
    Path("/usr/share/jupyter/kernels"),
]

for root in search_roots:
    if not root.is_dir():
        continue
    for spec_file in root.glob("*/kernel.json"):
        try:
            spec = json.loads(spec_file.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[WARN] Skipping {spec_file}: {exc}")
            continue
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv:
            continue
        if argv[0] == WRAPPER:
            continue
        spec["argv"] = [WRAPPER] + argv
        spec_file.write_text(json.dumps(spec, indent=1))
        print(f"[INFO] Wrapped kernel spec: {spec_file}")
PY

# Source environment variables in global bashrc for Apptainer/Singularity (which mounts host home)
# Also configure durable shell history globally so JupyterHub terminals get it even when
# notebook startup hooks are bypassed.
RUN cat >> /etc/bash.bashrc <<'EOF'
source /opt/neurodesktop/environment_variables.sh

# Neurodesk persistent bash history
if [[ $- == *i* ]]; then
    shopt -s histappend

    if [ -d "${HOME}/neurodesktop-storage" ] && [ -w "${HOME}/neurodesktop-storage" ]; then
        export HISTFILE="${HOME}/neurodesktop-storage/.bash_history"
    elif [ -d "/neurodesktop-storage" ] && [ -w "/neurodesktop-storage" ]; then
        export HISTFILE="/neurodesktop-storage/.bash_history"
    else
        export HISTFILE="${HISTFILE:-$HOME/.bash_history}"
    fi

    export HISTSIZE=100000
    export HISTFILESIZE=200000
    export HISTCONTROL=ignoredups:erasedups

    # Persist history continuously so abrupt terminal/session closes do not lose commands.
    if [[ "${PROMPT_COMMAND:-}" != *"history -a"* ]]; then
        if [ -n "${PROMPT_COMMAND:-}" ]; then
            export PROMPT_COMMAND="history -a; history -n; ${PROMPT_COMMAND}"
        else
            export PROMPT_COMMAND="history -a; history -n"
        fi
    fi
fi
EOF

#========================================#
# Home directory defaults (stored in /opt/jovyan_defaults/)
# Files are restored to user home on startup if they don't exist
#========================================#

ENV DONT_PROMPT_WSL_INSTALL=1
ENV LMOD_CMD=/usr/share/lmod/lmod/libexec/lmod
# Lmod loads SitePackage.lua from here; it records Neurodesk module loads for
# neurodesk-cite.
ENV LMOD_PACKAGE_PATH=/opt/neurodesktop/lmod
# jupyter_server_mcp embeds FastMCP, whose startup banner (an ASCII box with a
# hosting ad) would otherwise land in the Jupyter server log on every boot.
ENV FASTMCP_SHOW_SERVER_BANNER=0
# Notebook Intelligence's 3-second disk-change watcher reloads open tabs
# whenever disk mtime advances past contentsModel.last_modified. Under
# jupyter-collaboration, server-side saves update the file on disk without
# refreshing that client timestamp, triggering reload toasts while cells run.
ENV NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY=force-off

# Create defaults directory structure and copy default home files.
# Mount individual files, not their directories: a whole-directory mount keys
# this layer (and everything after it) on every file in the directory, so an
# edit to an unrelated sibling would needlessly invalidate the cache.
RUN --mount=type=bind,source=config/itksnap/UserPreferences.xml,target=/tmp/itksnap/UserPreferences.xml,ro \
    --mount=type=bind,source=config/lxde/mimeapps.list,target=/tmp/lxde/mimeapps.list,ro \
    --mount=type=bind,source=config/lxde/panel,target=/tmp/lxde/panel,ro \
    --mount=type=bind,source=config/lxde/libfm.conf,target=/tmp/lxde/libfm.conf,ro \
    --mount=type=bind,source=config/lxde/xstartup,target=/tmp/lxde/xstartup,ro \
    --mount=type=bind,source=config/lxde/75neurodesk-clipboard-sync,target=/tmp/lxde/75neurodesk-clipboard-sync,ro \
    --mount=type=bind,source=config/lxde/.bashrc,target=/tmp/lxde/.bashrc,ro \
    --mount=type=bind,source=config/vscode/settings.json,target=/tmp/vscode/settings.json,ro \
    --mount=type=bind,source=config/conda/conda-readme.md,target=/tmp/conda/conda-readme.md,ro \
    --mount=type=bind,source=config/agents/claude_settings.json,target=/tmp/agents/claude_settings.json,ro \
    --mount=type=bind,source=config/agents/claude_settings.local.json,target=/tmp/agents/claude_settings.local.json,ro \
    --mount=type=bind,source=config/agents/claude_mcp_config.json,target=/tmp/agents/claude_mcp_config.json,ro \
    --mount=type=bind,source=config/agents/opencode_config.json,target=/tmp/agents/opencode_config.json,ro \
    --mount=type=bind,source=config/agents/opencode_ollama_config.js,target=/tmp/agents/opencode_ollama_config.js,ro \
    --mount=type=bind,source=config/agents/opencode_lightcone_hooks.js,target=/tmp/agents/opencode_lightcone_hooks.js,ro \
    --mount=type=bind,source=config/agents/codex_config.toml,target=/tmp/agents/codex_config.toml,ro \
    --mount=type=bind,source=config/agents/AGENTS_nbi.md,target=/tmp/agents/AGENTS_nbi.md,ro \
    --mount=type=bind,source=config/agents/nbi_config.json,target=/tmp/agents/nbi_config.json,ro \
    --mount=type=bind,source=config/agents/nbi_mcp.json,target=/tmp/agents/nbi_mcp.json,ro \
    --mount=type=bind,source=config/agents/nbi_tour_config.json,target=/tmp/agents/nbi_tour_config.json,ro \
    --mount=type=bind,source=config/agents/nbi_setup.sh,target=/tmp/agents/nbi_setup.sh,ro \
    --mount=type=bind,source=config/agents/provider_security.py,target=/tmp/agents/provider_security.py,ro \
    --mount=type=bind,source=config/agents/nbi_mirror_opencode.py,target=/tmp/agents/nbi_mirror_opencode.py,ro \
    --mount=type=bind,source=config/ssh/sshd_config,target=/tmp/sshd_config,ro \
    --mount=type=bind,source=config/jupyter/page_config.json,target=/tmp/page_config.json,ro \
    mkdir -p /opt/jovyan_defaults/.itksnap.org/ITK-SNAP \
    && mkdir -p /opt/jovyan_defaults/.config/lxpanel/LXDE/panels \
    && mkdir -p /opt/jovyan_defaults/.local/share/code-server/User \
    && mkdir -p /opt/jovyan_defaults/.config/libfm \
    && mkdir -p /opt/jovyan_defaults/.config/opencode \
    && mkdir -p /opt/jovyan_defaults/.local/bin \
    && mkdir -p /opt/jovyan_defaults/.vnc \
    && mkdir -p /opt/jovyan_defaults/.claude \
    && mkdir -p /opt/jovyan_defaults/.codex \
    && mkdir -p /opt/jovyan_defaults/.ssh \
    && mkdir -p /opt/jovyan_defaults/.jupyter/labconfig \
    && mkdir -p /opt/jovyan_defaults/.jupyter/nbi/rules \
    && install -m 0644 /tmp/itksnap/UserPreferences.xml /opt/jovyan_defaults/.itksnap.org/ITK-SNAP/UserPreferences.xml \
    && install -m 0644 /tmp/lxde/mimeapps.list /opt/jovyan_defaults/.config/mimeapps.list \
    && install -m 0644 /tmp/lxde/panel /opt/jovyan_defaults/.config/lxpanel/LXDE/panels/panel \
    && install -m 0644 /tmp/vscode/settings.json /opt/jovyan_defaults/.local/share/code-server/User/settings.json \
    && install -m 0644 /tmp/lxde/libfm.conf /opt/jovyan_defaults/.config/libfm/libfm.conf \
    && install -m 0755 /tmp/lxde/xstartup /opt/jovyan_defaults/.vnc/xstartup \
    && install -m 0644 /tmp/lxde/75neurodesk-clipboard-sync /etc/X11/Xsession.d/75neurodesk-clipboard-sync \
    && install -m 0644 /tmp/conda/conda-readme.md /opt/jovyan_defaults/conda-readme.md \
    # User-level Claude Code settings: seeds the default permission mode and
    # effort for the CLI and the Jupyter AI Claude persona, which resolves
    # them from ~/.claude/settings.json (permissions.defaultMode/effortLevel).
    && install -m 0644 /tmp/agents/claude_settings.json /opt/jovyan_defaults/.claude/settings.json \
    && install -m 0644 /tmp/agents/claude_settings.local.json /opt/jovyan_defaults/.claude/settings.local.json \
    && install -m 0644 /tmp/agents/claude_mcp_config.json /opt/jovyan_defaults/.claude/mcp_config.json \
    && install -m 0644 /tmp/agents/opencode_config.json /opt/jovyan_defaults/.config/opencode/opencode.json \
    && install -D -m 0644 /tmp/agents/opencode_ollama_config.js /opt/jovyan_defaults/.config/opencode/plugins/ollama-config.js \
    && install -D -m 0644 /tmp/agents/opencode_lightcone_hooks.js /opt/jovyan_defaults/.config/opencode/plugins/lightcone-hooks.js \
    && install -m 0644 /tmp/agents/codex_config.toml /opt/jovyan_defaults/.codex/config.toml \
    && install -m 0644 /tmp/sshd_config /opt/jovyan_defaults/.ssh/sshd_config \
    && install -m 0644 /tmp/page_config.json /opt/jovyan_defaults/.jupyter/labconfig/page_config.json \
    && install -m 0644 /tmp/agents/AGENTS_nbi.md /opt/jovyan_defaults/.jupyter/nbi/rules/neurodesk.md \
    && install -m 0644 /tmp/agents/nbi_config.json /opt/jovyan_defaults/.jupyter/nbi/config.json \
    && install -m 0644 /tmp/agents/nbi_mcp.json /opt/jovyan_defaults/.jupyter/nbi/mcp.json \
    && install -m 0644 /tmp/agents/nbi_tour_config.json /opt/jovyan_defaults/.jupyter/nbi/tour_config.json \
    && install -m 0755 /tmp/agents/nbi_setup.sh /opt/neurodesktop/nbi_setup.sh \
    && install -m 0644 /tmp/agents/provider_security.py /opt/neurodesktop/provider_security.py \
    && install -m 0755 /tmp/agents/nbi_mirror_opencode.py /opt/neurodesktop/nbi_mirror_opencode.py \
    && install -m 0644 /tmp/lxde/.bashrc /opt/jovyan_defaults/.bashrc_append \
    && /usr/bin/printf '%s\n%s\n%s\n' 'password' 'password' 'n' | vncpasswd /opt/jovyan_defaults/.vnc/passwd \
    && chown root:users /opt/jovyan_defaults/.vnc/passwd \
    && chmod 640 /opt/jovyan_defaults/.vnc/passwd

# Seed the Lightcone marketplace plugin for all three bundled coding agents.
# Register a fixed local checkout so image builds do not follow a moving
# marketplace branch and runtime use does not require a network fetch.
#
# The self-contained `lightcone` plugin bundles the `astra` skill and hooks
# alongside `lightcone`, `upgrade`, and `feedback`. Install it alone instead
# of installing `astra` beside it, which would duplicate ASTRA.
# Fetch the pinned commit directly rather than cloning a branch: GitHub
# serves any commit still reachable from a ref (including PR refs), so this
# keeps working after the source branch is merged and deleted, and pulls no
# history.
ARG AGENT_SKILLS_REF="f7fc9fa95d38014435073219d4bbc1bf88887d3e"
RUN --mount=type=bind,source=config/agents/patch_agent_skills.py,target=/tmp/patch_agent_skills.py,ro \
    git init -q /opt/neurodesktop/agent-skills \
    && git -C /opt/neurodesktop/agent-skills remote add origin https://github.com/LightconeResearch/agent-skills.git \
    && retry git -C /opt/neurodesktop/agent-skills fetch --depth 1 origin "${AGENT_SKILLS_REF}" \
    && git -C /opt/neurodesktop/agent-skills checkout --detach FETCH_HEAD \
    && test "$(git -C /opt/neurodesktop/agent-skills rev-parse HEAD)" = "${AGENT_SKILLS_REF}" \
    # Adapt the plugin for offline Neurodesktop use BEFORE registering it with
    # Codex and Claude (both copy the plugin into their caches on install).
    && /opt/conda/bin/python /tmp/patch_agent_skills.py /opt/neurodesktop/agent-skills \
        "${ASTRA_TOOLS_VERSION}" "${LIGHTCONE_CLI_VERSION}" \
    && HOME=/opt/jovyan_defaults CODEX_HOME=/opt/jovyan_defaults/.codex \
    /usr/bin/codex plugin marketplace add /opt/neurodesktop/agent-skills \
    && HOME=/opt/jovyan_defaults CODEX_HOME=/opt/jovyan_defaults/.codex \
    /usr/bin/codex plugin add lightcone@lightcone-research \
    && HOME=/opt/jovyan_defaults DISABLE_TELEMETRY=1 \
    /opt/jovyan_defaults/.local/bin/claude plugin marketplace add /opt/neurodesktop/agent-skills \
    && HOME=/opt/jovyan_defaults DISABLE_TELEMETRY=1 \
    /opt/jovyan_defaults/.local/bin/claude plugin install lightcone@lightcone-research \
    # OpenCode has no Lightcone marketplace client, but it discovers portable
    # skills from ~/.config/opencode/skills. Copy the lightcone plugin's
    # complete skill closure so all three agents read identical guidance.
    && install -d -m 0755 /opt/jovyan_defaults/.config/opencode/skills \
    && cp -a /opt/neurodesktop/agent-skills/plugins/lightcone/skills/. \
    /opt/jovyan_defaults/.config/opencode/skills/ \
    && for skill in astra lightcone upgrade feedback; do \
    test -f "/opt/jovyan_defaults/.config/opencode/skills/${skill}/SKILL.md"; \
    grep -qx "name: ${skill}" "/opt/jovyan_defaults/.config/opencode/skills/${skill}/SKILL.md"; \
    done \
    # Plugin registration creates machine-specific onboarding state that must
    # not be copied into every user's home.
    && rm -f /opt/jovyan_defaults/.claude.json \
    && rm -rf /opt/jovyan_defaults/.claude/backups \
    # The codex warm-up leaves root-only runtime tmp dirs (mode 0700) that
    # make restore_home_defaults' find print "Permission denied" at every
    # startup, and tightens config.toml to 0600, which only restores into
    # homes where the sudo fallback works (not unprivileged Apptainer).
    && rm -rf /opt/jovyan_defaults/.codex/tmp /opt/jovyan_defaults/.codex/.tmp \
    && chmod 0644 /opt/jovyan_defaults/.codex/config.toml \
    && sed -i '/^last_updated = /d' /opt/jovyan_defaults/.codex/config.toml \
    && sed -i -E \
    's/"(installedAt|lastUpdated)": "[^"]+"/"\1": "2026-07-29T15:19:38.000Z"/g' \
    /opt/jovyan_defaults/.claude/plugins/installed_plugins.json \
    /opt/jovyan_defaults/.claude/plugins/known_marketplaces.json \
    && chown -R root:users /opt/neurodesktop/agent-skills /opt/jovyan_defaults/.codex \
    /opt/jovyan_defaults/.claude /opt/jovyan_defaults/.config/opencode

# Copy restore scripts, agent metadata, and wrapper scripts.
# Individual file mounts for the same reason as the defaults layer above:
# config/agents holds frequently edited runtime scripts, and only the files
# actually installed here may key this layer's cache.
RUN --mount=type=bind,source=config/jupyter/restore_home_defaults.sh,target=/tmp/restore_home_defaults.sh,ro \
    --mount=type=bind,source=config/jupyter/update_page_config.py,target=/tmp/update_page_config.py,ro \
    --mount=type=bind,source=config/agents/AGENTS.md,target=/tmp/agents/AGENTS.md,ro \
    --mount=type=bind,source=config/agents/agents_previous_seeds.sha256,target=/tmp/agents/agents_previous_seeds.sha256,ro \
    --mount=type=bind,source=config/agents/seed_agents_guidance.sh,target=/tmp/agents/seed_agents_guidance.sh,ro \
    --mount=type=bind,source=config/agents/claude,target=/tmp/agents/claude,ro \
    --mount=type=bind,source=config/agents/claude_exec,target=/tmp/agents/claude_exec,ro \
    --mount=type=bind,source=config/agents/opencode,target=/tmp/agents/opencode,ro \
    --mount=type=bind,source=config/agents/agent_bash_env.sh,target=/tmp/agents/agent_bash_env.sh,ro \
    --mount=type=bind,source=config/agents/agent_shell_setup.sh,target=/tmp/agents/agent_shell_setup.sh,ro \
    --mount=type=bind,source=config/agents/agent_profile.sh,target=/tmp/agents/agent_profile.sh,ro \
    --mount=type=bind,source=config/agents/neurodesk-agent-preflight,target=/tmp/agents/neurodesk-agent-preflight,ro \
    --mount=type=bind,source=config/agents/neurodesk-astra-provenance,target=/tmp/agents/neurodesk-astra-provenance,ro \
    --mount=type=bind,source=config/agents/t3-agent-exec,target=/tmp/agents/t3-agent-exec,ro \
    --mount=type=bind,source=config/agents/codex,target=/tmp/agents/codex,ro \
    --mount=type=bind,source=config/agents/codex_exec,target=/tmp/agents/codex_exec,ro \
    --mount=type=bind,source=config/agents/opencode_prune_sessions.py,target=/tmp/agents/opencode_prune_sessions.py,ro \
    --mount=type=bind,source=config/agents/opencode_update_config.py,target=/tmp/agents/opencode_update_config.py,ro \
    --mount=type=bind,source=config/agents/migrate_lightcone_plugins.py,target=/tmp/agents/migrate_lightcone_plugins.py,ro \
    --mount=type=bind,source=config/agents/patch_nbi.py,target=/tmp/agents/patch_nbi.py,ro \
    --mount=type=bind,source=scripts/t3_neurodesk_setup.py,target=/tmp/t3_neurodesk_setup.py,ro \
    install -m 0755 -o root -g users /tmp/restore_home_defaults.sh /opt/neurodesktop/restore_home_defaults.sh \
    && install -m 0755 -o root -g users /tmp/update_page_config.py /opt/neurodesktop/update_page_config.py \
    && install -D -m 0644 /tmp/agents/AGENTS.md /opt/AGENTS.md \
    # Workspace guidance seeding: wrappers refresh only unedited copies of
    # the earlier revisions listed by digest.
    && install -m 0644 -o root -g users /tmp/agents/agents_previous_seeds.sha256 /opt/neurodesktop/agents_previous_seeds.sha256 \
    && install -m 0755 -o root -g users /tmp/agents/seed_agents_guidance.sh /opt/neurodesktop/seed_agents_guidance.sh \
    && install -m 0755 -o root -g root /tmp/agents/claude /usr/local/sbin/claude \
    && install -m 0755 -o root -g root /tmp/agents/claude_exec /opt/neurodesktop/claude-exec \
    && install -m 0755 -o root -g root /tmp/agents/opencode /usr/local/sbin/opencode \
    # Model refresh the OpenCode wrapper runs as the notebook user.
    && install -m 0755 -o root -g users /tmp/agents/opencode_update_config.py /opt/neurodesktop/opencode_update_config.py \
    && install -m 0644 -o root -g users /tmp/agents/agent_bash_env.sh /opt/neurodesktop/agent_bash_env.sh \
    && install -m 0644 -o root -g users /tmp/agents/agent_shell_setup.sh /opt/neurodesktop/agent_shell_setup.sh \
    && install -m 0644 -o root -g users /tmp/agents/agent_profile.sh /etc/profile.d/zz-neurodesk-agent.sh \
    && install -m 0755 -o root -g users /tmp/agents/neurodesk-agent-preflight /usr/local/bin/neurodesk-agent-preflight \
    # Execution-side half of the ASTRA record: `astra validate` never
    # compares a spec's container: with anything that ran, so publishing
    # through this helper is what makes the declaration checkable.
    && install -m 0755 -o root -g users /tmp/agents/neurodesk-astra-provenance /usr/local/bin/neurodesk-astra-provenance \
    && install -m 0755 -o root -g root /tmp/agents/t3-agent-exec /opt/neurodesktop/t3-agent-exec \
    && install -m 0755 -o root -g root /tmp/agents/codex /usr/local/sbin/codex \
    && install -m 0755 -o root -g root /tmp/agents/codex_exec /opt/neurodesktop/codex-exec \
    && install -m 0755 -o root -g users /tmp/t3_neurodesk_setup.py /opt/neurodesktop/t3_neurodesk_setup.py \
    && ln -s /opt/neurodesktop/t3_neurodesk_setup.py /usr/local/bin/t3_neurodesk_setup \
    # Startup cleanup: drop sessions whose working directory has been deleted.
    && install -m 0755 -o root -g users /tmp/agents/opencode_prune_sessions.py /opt/neurodesktop/opencode_prune_sessions.py \
    # Existing-home migration from retired Lightcone `reproduction` plugin to `lightcone`.
    && install -m 0755 -o root -g users /tmp/agents/migrate_lightcone_plugins.py /opt/neurodesktop/migrate_lightcone_plugins.py \
    # Anchored Notebook Intelligence patch (see patch_nbi.py): make the
    # settings panel fetch fresh capabilities on open instead of auto-saving
    # its stale client-side cache over the OpenCode model sync. The script
    # fails the build when the anchor no longer matches.
    && install -m 0755 -o root -g users /tmp/agents/patch_nbi.py /opt/neurodesktop/patch_nbi.py

#========================================#
# Finalise build
#========================================#

# Switch to root user
USER root

# Install Glass dependencies, and Xvfb and libyuv0 for voxl, before runtime
# configuration replaces apt-get with the package-only wrapper, which rejects
# build-time apt options.
RUN apt-install-retry systemd systemd-sysv xauth xserver-xorg-core \
    xserver-xorg-input-evdev x11-xserver-utils libx11-6 fonts-dejavu-core \
    xvfb libyuv0 virgl-server \
    && (getent group render >/dev/null || groupadd --system render) \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Install local runtime configuration late. This layer intentionally sits after
# neurocommand so launcher/webapp config edits do not invalidate Guacamole,
# defaults, CVMFS, or the neurocommand clone/install layer.
COPY --from=slurm-env-builder /opt/slurm-env/ /opt/neurodesktop/slurm-env/
RUN --mount=type=bind,source=config/jupyter,target=/tmp/jupyter,ro \
    --mount=type=bind,from=slurm-env-builder,source=/usr/bin/patchelf,target=/tmp/patchelf,ro \
    --mount=type=bind,source=config/guacamole,target=/tmp/guacamole,ro \
    --mount=type=bind,source=config/ssh,target=/tmp/ssh,ro \
    --mount=type=bind,source=config/slurm,target=/tmp/slurm,ro \
    --mount=type=bind,source=config/remote_jobs,target=/tmp/remote_jobs,ro \
    --mount=type=bind,source=config/lxde,target=/tmp/lxde,ro \
    --mount=type=bind,source=config/lmod,target=/tmp/lmod,ro \
    --mount=type=bind,source=scripts/generate_jupyter_config.py,target=/tmp/generate_jupyter_config.py,ro \
    # Only the container test tier and its fixtures ship in the image, so only
    # they may key this layer: mounting all of tests/ would rebuild everything
    # from here down on every unit-test edit.
    --mount=type=bind,source=tests/container,target=/tmp/tests/container,ro \
    --mount=type=bind,source=tests/conftest.py,target=/tmp/tests/conftest.py,ro \
    --mount=type=bind,source=tests/testlib.py,target=/tmp/tests/testlib.py,ro \
    --mount=type=bind,source=tests/pytest.ini,target=/tmp/tests/pytest.ini,ro \
    --mount=type=bind,source=tests/fixtures/astra-bet,target=/tmp/tests/fixtures/astra-bet,ro \
    install -D -m 0644 /tmp/jupyter/neurodesk_brain_logo.svg /opt/neurodesk_brain_logo.svg \
    && install -D -m 0644 /tmp/jupyter/neurodesk_brain_icon.svg /opt/neurodesk_brain_icon.svg \
    && install -D -m 0644 /tmp/jupyter/vscode_logo.svg /opt/vscode_logo.svg \
    && install -D -m 0644 /tmp/jupyter/webapp_links.json /opt/config/jupyter/webapp_links.json \
    && install -D -m 0644 /tmp/lxde/background.png /usr/share/lxde/wallpapers/desktop_wallpaper.png \
    && install -m 0755 /tmp/lxde/neurodesktop-gpu-check /usr/local/bin/neurodesktop-gpu-check \
    && ln -sf /opt/VirtualGL/bin/eglinfo /usr/local/bin/vgl-eglinfo \
    # Debian's TigerVNC Perl launcher searches its own directory before PATH
    # when locating Xtigervnc. Invoke it through /usr/local/bin so it selects
    # the adjacent Mesa-confined X-server wrapper below.
    && ln -sf /usr/bin/tigervncserver /usr/local/bin/vncserver \
    && install -m 0755 /tmp/lxde/Xtigervnc /usr/local/bin/Xtigervnc \
    && test -r /usr/share/glvnd/egl_vendor.d/50_mesa.json \
    && install -D -m 0644 /tmp/lxde/pcmanfm.conf /etc/xdg/pcmanfm/LXDE/pcmanfm.conf \
    && install -D -m 0644 /tmp/lxde/lxterminal.conf /usr/share/lxterminal/lxterminal.conf \
    && install -D -m 0644 /tmp/lmod/module.sh /usr/share/module.sh \
    && install -D -m 0644 /tmp/lmod/SitePackage.lua /opt/neurodesktop/lmod/SitePackage.lua \
    && install -D -m 0644 /tmp/lxde/rc.xml /etc/xdg/openbox/rc.xml \
    && sed -i 's/#user_allow_other/user_allow_other/g' /etc/fuse.conf \
    && rm -f /usr/bin/lxpolkit \
    && chmod +x /usr/bin/fusermount \
    && mkdir -p /usr/local/bin/start-notebook.d /usr/local/bin/before-notebook.d /opt/neurodesktop/scripts /opt/neurodesktop/webapp_wrapper \
    && install -m 0755 /tmp/jupyter/start_notebook.sh /usr/local/bin/start-notebook.d/start_notebook.sh \
    && install -m 0755 /tmp/jupyter/10activate-conda-env.sh /usr/local/bin/before-notebook.d/10activate-conda-env.sh \
    && install -m 0644 /tmp/jupyter/activate_conda_base.sh /opt/neurodesktop/activate_conda_base.sh \
    && install -m 0755 /tmp/jupyter/before_notebook.sh /usr/local/bin/before-notebook.d/before_notebook.sh \
    && install -m 0755 /tmp/jupyter/entrypoint.sh /opt/neurodesktop/entrypoint.sh \
    && install -m 0755 /tmp/jupyter/user_entrypoint.sh /opt/neurodesktop/user_entrypoint.sh \
    && install -m 0755 /tmp/jupyter/startup_security.py /opt/neurodesktop/startup_security.py \
    && install -m 0755 /tmp/jupyter/prepare_home.sh /opt/neurodesktop/prepare_home.sh \
    && install -m 0755 -o root -g root /tmp/jupyter/neurodesk_update.py /usr/local/bin/neurodesk-update \
    && /usr/bin/python3 -I -c 'import runpy; runpy.run_path("/usr/local/bin/neurodesk-update")["install_update_launcher"]()' \
    && install -m 0755 /tmp/jupyter/code_server_ready.py /opt/neurodesktop/code_server_ready.py \
    && install -m 0755 /tmp/jupyter/prepare_cpuinfo.sh /opt/neurodesktop/prepare_cpuinfo.sh \
    && install -m 0755 /tmp/jupyter/neurodesktop_apt.py /usr/local/bin/apt \
    && ln -sf apt /usr/local/bin/apt-get \
    && install -d -m 0755 -o root -g root /usr/local/libexec/neurodesktop/sudo-bin \
    && install -m 0755 -o root -g root /tmp/jupyter/neurodesktop_rm.py /usr/local/libexec/neurodesktop/sudo-bin/rm \
    && install -d -m 0700 /var/lib/neurodesktop/rdp \
    && install -d -m 0755 /run/neurodesktop/rdp \
    && install -m 0755 /tmp/jupyter/jupyterlab_startup.sh /opt/neurodesktop/jupyterlab_startup.sh \
    && install -m 0644 /tmp/jupyter/wait_for_jupyter.py /opt/neurodesktop/wait_for_jupyter.py \
    && install -m 0755 /tmp/jupyter/deferred_startup.sh /opt/neurodesktop/deferred_startup.sh \
    && install -m 0755 /tmp/jupyter/warm_module_cache.sh /opt/neurodesktop/warm_module_cache.sh \
    && install -m 0755 /tmp/jupyter/print_access_url.sh /opt/neurodesktop/print_access_url.sh \
    && install -m 0755 /tmp/jupyter/guard_ollama_host.sh /opt/neurodesktop/guard_ollama_host.sh \
    && install -m 0644 /tmp/jupyter/detect_resource_limits.sh /opt/neurodesktop/detect_resource_limits.sh \
    && install -m 0644 /tmp/jupyter/host_slurm_environment.sh /opt/neurodesktop/host_slurm_environment.sh \
    && install -m 0755 /tmp/jupyter/cvmfs_server_select.sh /opt/neurodesktop/cvmfs_server_select.sh \
    && install -m 0644 /tmp/jupyter/cvmfs_server_select.py /opt/neurodesktop/cvmfs_server_select.py \
    && install -m 0755 /tmp/guacamole/guacamole.sh /opt/neurodesktop/guacamole.sh \
    && install -m 0755 /tmp/guacamole/init_secrets.sh /opt/neurodesktop/init_secrets.sh \
    && install -m 0755 /tmp/guacamole/ensure_rdp_backend.sh /opt/neurodesktop/ensure_rdp_backend.sh \
    && install -m 0755 /tmp/jupyter/environment_variables.sh /opt/neurodesktop/environment_variables.sh \
    && install -m 0755 /tmp/jupyter/kernel_wrapper.sh /opt/neurodesktop/kernel_wrapper.sh \
    && install -m 0755 /tmp/jupyter/neurodesk_kernel.py /usr/local/bin/neurodesk-kernel \
    && install -m 0755 /tmp/jupyter/neurodesk_cite.py /usr/local/bin/neurodesk-cite \
    && install -m 0755 /tmp/jupyter/neurodesk_cli.py /usr/local/bin/neurodesk \
    && install -m 0755 /tmp/jupyter/uv_kernel_prototype.py /usr/local/bin/neurodesk-uv \
    && install -m 0755 /tmp/jupyter/jupyterlmod_modulepath.py /opt/neurodesktop/jupyterlmod_modulepath.py \
    && install -m 0644 /tmp/jupyter/jupyter_ai_workspace.py /opt/neurodesktop/jupyter_ai_workspace.py \
    && install -m 0755 /tmp/jupyter/external_webapp_redirect.py /opt/neurodesktop/external_webapp_redirect.py \
    && install -m 0755 /tmp/ssh/ensure_sftp_sshd.sh /opt/neurodesktop/ensure_sftp_sshd.sh \
    && install -m 0755 /tmp/ssh/ensure_ssh_keys.sh /opt/neurodesktop/ensure_ssh_keys.sh \
    && install -m 0755 /tmp/slurm/setup_and_start_slurm.sh /opt/neurodesktop/setup_and_start_slurm.sh \
    && bash /tmp/slurm/install_env_compat.sh /tmp/patchelf \
    && install -m 0755 /tmp/slurm/neurodesk-lc-materialize /usr/local/bin/neurodesk-lc-materialize \
    && install -m 0644 /tmp/slurm/lightcone_materialize.py /opt/neurodesktop/lightcone_materialize.py \
    && install -m 0644 /tmp/slurm/lightcone-compute.yaml /opt/neurodesktop/lightcone-compute.yaml \
    && cp -a /tmp/remote_jobs /tmp/neurodesk-jobs-build \
    && /opt/conda/bin/pip install --no-deps /tmp/neurodesk-jobs-build \
    && install -m 0755 /tmp/remote_jobs/neurodesk-jobs /usr/local/bin/neurodesk-jobs \
    && rm -rf /tmp/neurodesk-jobs-build \
    # Only the container tier ships: tests/unit/ asserts on repository sources
    # and runs in CI on a checkout, so it has nothing to say inside the image.
    && cp -a /tmp/tests/container /opt/tests \
    && install -m 0644 /tmp/tests/conftest.py /opt/tests/conftest.py \
    && install -m 0644 /tmp/tests/testlib.py /opt/tests/testlib.py \
    && install -m 0644 /tmp/tests/pytest.ini /opt/tests/pytest.ini \
    # Read-only worked ASTRA 0.1 example; users copy it out before editing.
    # ASTRA 0.1 requires a git repository with tracked inputs, and system
    # safe.directory lets the notebook user validate the root-owned copy.
    && install -d -m 0755 /opt/neurodesktop/examples \
    && cp -a /tmp/tests/fixtures/astra-bet /opt/neurodesktop/examples/ \
    && git -C /opt/neurodesktop/examples/astra-bet init -q \
    && git -C /opt/neurodesktop/examples/astra-bet add -A \
    && GIT_AUTHOR_DATE="2026-12-18T00:00:00Z" GIT_COMMITTER_DATE="2026-12-18T00:00:00Z" \
        git -C /opt/neurodesktop/examples/astra-bet \
        -c user.name="Neurodesk" -c user.email="neurodesk@example.invalid" \
        commit -qm "Initial ASTRA 0.1 BET example" \
    && git config --system --add safe.directory /opt/neurodesktop/examples/astra-bet \
    && chown -R root:users /opt/neurodesktop/examples \
    && install -m 0755 /tmp/generate_jupyter_config.py /opt/neurodesktop/scripts/generate_jupyter_config.py \
    && cp -a /tmp/jupyter/webapp_wrapper/. /opt/neurodesktop/webapp_wrapper/ \
    && install -m 0755 /tmp/jupyter/webapp_launcher.sh /opt/neurodesktop/webapp_launcher.sh \
    # Associate office documents with the Neurodesk LibreOffice menu entries
    # and drop xarchiver's claim on them; must run after neurocommand has
    # generated its .desktop files.
    && python3 /tmp/lxde/update_office_mimeapps.py \
    /opt/jovyan_defaults/.config/mimeapps.list \
    /usr/share/applications/neurodesk \
    && update-desktop-database /usr/share/applications \
    && install -m 0644 /tmp/jupyter/jupyter_notebook_config.py.template /opt/neurodesktop/jupyter_notebook_config.py.template \
    && install -m 0644 /neurocommand/neurodesk/webapps.json /opt/neurodesktop/webapps.json \
    && python3 /opt/neurodesktop/scripts/generate_jupyter_config.py \
    /opt/neurodesktop/webapps.json \
    /opt/neurodesktop/jupyter_notebook_config.py.template \
    /etc/jupyter/jupyter_notebook_config.py \
    --merged-webapps-output /opt/neurodesktop/webapps.json \
    /tmp/jupyter/webapp_links.json \
    # Single-load server config additions (e.g. the AGENTS.md seeding
    # post_save_hook, which must not be assigned once per shimmed legacy
    # config load; see the snippet's header comment).
    && cat /tmp/jupyter/jupyter_server_config_extra.py >> /etc/jupyter/jupyter_server_config.py \
    && chmod +rx /etc/jupyter/jupyter_notebook_config.py \
    /opt/neurodesktop/webapp_wrapper/webapp_wrapper.py \
    && chmod +r /opt/neurodesktop/webapp_wrapper/splash_template.html \
    /opt/neurodesktop/webapps.json \
    && chown -R root:users /opt/config /opt/neurodesktop /opt/tests \
    # Git checkout modes depend on the builder's umask. The examples and test
    # tier are read-only image assets, so normalize them for the jovyan user.
    && chmod -R a+rX /opt/neurodesktop/examples /opt/tests \
    && chown -R -h "${NB_UID}:${NB_GID}" /neurocommand


# jupyter-server-proxy 4.5.0 constructs SimpleAsyncHTTPClient directly for
# Unix-socket webapps, and JupyterHub later replaces AsyncHTTPClient's configured
# defaults. Keep this anchored workaround, which bounds both proxy constructors
# explicitly, until a fixed upstream release is pinned and validated.
RUN --mount=type=bind,source=config/jupyter/patch_jupyter_server_proxy.py,target=/tmp/patch_jupyter_server_proxy.py,ro \
    install -m 0755 -o root -g users /tmp/patch_jupyter_server_proxy.py /opt/neurodesktop/patch_jupyter_server_proxy.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_jupyter_server_proxy.py

# jupyter-server-documents 0.3.3 has pinned upstream defects: stale frames can
# terminate a room queue, a late SyncStep2 can trigger a destructive repeated
# divergent-history repair, server execution leaves cells untrusted, notebook
# rooms append non-CRDT outputs, and its per-connection kernel WebSocket
# bridge skips upstream jupyter_server's connection nudge, silently losing
# IOPub messages published before a fresh subscription joins. That bridge also
# gives every connection the kernel manager's ZMQ identity, so each new kernel
# WebSocket silently cuts off the previous one. Frontend
# workarounds publish new content-hashed assets because Jupyter serves bundles
# as immutable. Keep these anchored workarounds until a fixed release is
# pinned. The stream-coalescing and kernel-nudge logic live in
# neurodesktop_stream_output.py and neurodesktop_kernel_nudge.py, which the
# patcher installs into the package; the anchored splices only delegate.
RUN --mount=type=bind,source=config/jupyter/patch_jupyter_server_documents.py,target=/tmp/patch_jupyter_server_documents.py,ro \
    --mount=type=bind,source=config/jupyter/neurodesktop_stream_output.py,target=/tmp/neurodesktop_stream_output.py,ro \
    --mount=type=bind,source=config/jupyter/neurodesktop_kernel_nudge.py,target=/tmp/neurodesktop_kernel_nudge.py,ro \
    install -m 0755 -o root -g users /tmp/patch_jupyter_server_documents.py /opt/neurodesktop/patch_jupyter_server_documents.py \
    && install -m 0644 -o root -g users /tmp/neurodesktop_stream_output.py /opt/neurodesktop/neurodesktop_stream_output.py \
    && install -m 0644 -o root -g users /tmp/neurodesktop_kernel_nudge.py /opt/neurodesktop/neurodesktop_kernel_nudge.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_jupyter_server_documents.py

# ipywidgets 8.1.9 sends every control-state response through the most recently
# opened client comm, so overlapping widget-manager restores can steal each
# other's reply. Its frontend also waits only two seconds for a late model and
# only four seconds for bulk control state before entering a racy per-model
# fallback. Keep replies on their requesting comm, extend the bounded waits to
# ten and thirty seconds, and publish new hashed assets so caches cannot retain
# them.
RUN --mount=type=bind,source=config/jupyter/patch_ipywidgets_control_comm.py,target=/tmp/patch_ipywidgets_control_comm.py,ro \
    --mount=type=bind,source=config/jupyter/patch_jupyterlab_widgets.py,target=/tmp/patch_jupyterlab_widgets.py,ro \
    install -m 0755 -o root -g users /tmp/patch_ipywidgets_control_comm.py /opt/neurodesktop/patch_ipywidgets_control_comm.py \
    && install -m 0755 -o root -g users /tmp/patch_jupyterlab_widgets.py /opt/neurodesktop/patch_jupyterlab_widgets.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_ipywidgets_control_comm.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_jupyterlab_widgets.py

# RISE's standalone application has a smaller service set than JupyterLab.
# Loading every installed federated extension lets collaboration and chat
# disable or require services RISE does not provide, leaving a blank deck.
RUN --mount=type=bind,source=config/jupyter/patch_jupyterlab_rise.py,target=/tmp/patch_jupyterlab_rise.py,ro \
    install -m 0755 -o root -g users /tmp/patch_jupyterlab_rise.py /opt/neurodesktop/patch_jupyterlab_rise.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_jupyterlab_rise.py

# jupyter-server-mcp prints the FastMCP banner unconditionally (ignoring
# FASTMCP_SHOW_SERVER_BANNER=0) and imports/starts MCPServer synchronously
# during Jupyter startup. Keep this anchored patch until a release fixes both.
RUN --mount=type=bind,source=config/jupyter/patch_jupyter_server_mcp.py,target=/tmp/patch_jupyter_server_mcp.py,ro \
    install -m 0755 -o root -g users /tmp/patch_jupyter_server_mcp.py /opt/neurodesktop/patch_jupyter_server_mcp.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_jupyter_server_mcp.py

# The MCP extension writes a runtime record alongside Jupyter Server's own.
RUN --mount=type=bind,source=config/jupyter/patch_docker_healthcheck.py,target=/tmp/patch_docker_healthcheck.py,ro \
    /opt/conda/bin/python -I /tmp/patch_docker_healthcheck.py /etc/jupyter/docker_healthcheck.py

# jupyter-ai-acp-client logs every streamed chunk and tool-call tick at INFO,
# rejects OpenCode 2.x, and eagerly imports BaseAcpPersona (pulling acp.schema)
# at server boot. Keep these anchored workarounds until a fixed release is pinned.
RUN --mount=type=bind,source=config/jupyter/patch_jupyter_ai_acp_client.py,target=/tmp/patch_jupyter_ai_acp_client.py,ro \
    install -m 0755 -o root -g users /tmp/patch_jupyter_ai_acp_client.py /opt/neurodesktop/patch_jupyter_ai_acp_client.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_jupyter_ai_acp_client.py

# Snapshot the image-default /opt/conda/.condarc for activate_conda_base.sh
# and verify it defines no activation overrides. Any runtime edit to .condarc
# (or any user/system condarc) automatically falls back to `conda shell.bash hook`.
RUN /opt/conda/bin/python -c 'import pathlib, yaml; cfg = yaml.safe_load(pathlib.Path("/opt/conda/.condarc").read_text()) or {}; forbidden = {"auto_activate_base", "auto_activate", "default_activation_env", "changeps1", "env_prompt", "auto_stack"} & set(cfg); assert not forbidden, f"Unexpected activation keys in /opt/conda/.condarc: {forbidden}"' \
    && install -m 0644 -o root -g root /opt/conda/.condarc /opt/neurodesktop/default-condarc

# rfc3987-syntax 1.1.0 eagerly compiles 33 Lark Earley parsers at import time,
# and CondaKernelSpecManager.__init__ runs `conda info --json` synchronously
# just to log a kernel count before Jupyter binds its HTTP port. Defer both
# until first use with exact-anchor patches.
RUN --mount=type=bind,source=config/jupyter/patch_rfc3987_syntax.py,target=/tmp/patch_rfc3987_syntax.py,ro \
    --mount=type=bind,source=config/jupyter/patch_conda_kernel_discovery.py,target=/tmp/patch_conda_kernel_discovery.py,ro \
    install -m 0755 -o root -g users /tmp/patch_rfc3987_syntax.py /opt/neurodesktop/patch_rfc3987_syntax.py \
    && install -m 0755 -o root -g users /tmp/patch_conda_kernel_discovery.py /opt/neurodesktop/patch_conda_kernel_discovery.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_rfc3987_syntax.py \
    && /opt/conda/bin/python /opt/neurodesktop/patch_conda_kernel_discovery.py

COPY --from=builder /opt/glass/bin/ /usr/local/bin/
# voxl streams a dedicated Xvfb LXDE desktop as H.264 over one WebSocket; see
# docs/architecture/desktop.md#voxl-desktop-streaming. The xvfb package above
# supplies the libraries and XKB tools for voxl's patched Xvfb, which stays off
# PATH so Glass and xvfb-run keep the distro server.
COPY --from=voxl-builder /opt/voxl/bin/voxl /opt/voxl/bin/neurodesktop-shm-private /usr/local/bin/
COPY --from=voxl-builder /opt/voxl/libexec/Xvfb /usr/local/libexec/voxl/Xvfb
COPY --chmod=0755 config/voxl/voxl.sh /opt/neurodesktop/voxl.sh
COPY --chmod=0755 config/glass/ /opt/neurodesktop/glass/
RUN find /opt/neurodesktop/glass -type f -exec chmod 0644 {} + \
    && install -m 0644 /opt/neurodesktop/glass/neurodesktop-glass.service /etc/systemd/system/ \
    && install -m 0644 /opt/neurodesktop/glass/neurodesktop-prepare.service /etc/systemd/system/ \
    && install -m 0644 /opt/neurodesktop/glass/neurodesktop-jupyter.service /etc/systemd/system/ \
    && install -m 0644 /opt/neurodesktop/glass/glass.target /etc/systemd/system/ \
    && install -m 0644 /opt/neurodesktop/glass/neurodesktop-virgl.service /etc/systemd/system/ \
    # Older NeurodeskAppX binaries check that these two paths exist.
    && install -D -m 0644 /dev/null /etc/neurodesktop/gpu-containers.tsv \
    && install -D -m 0755 /opt/neurodesktop/glass/virgl.py /usr/local/libexec/neurodesktop-container-runtime \
    # Keep /usr/local/bin/{apptainer,singularity} pointing directly at Apptainer
    # for container and HPC runs; only Glass units and shells put glass/bin on PATH.
    && install -d -m 0755 /opt/neurodesktop/glass/bin \
    && ln -sfn /usr/local/libexec/neurodesktop-container-runtime /opt/neurodesktop/glass/bin/apptainer \
    && ln -sfn /usr/local/libexec/neurodesktop-container-runtime /opt/neurodesktop/glass/bin/singularity \
    && install -m 0755 /opt/neurodesktop/glass/neurodesktop-start-jupyter /usr/local/bin/

# Start the container as root so docker-stacks runs before-notebook hooks with
# the privileges needed to bootstrap local Slurm/CVMFS, then drops to NB_USER.
USER root

WORKDIR "/home/${NB_USER}"

ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/opt/neurodesktop/entrypoint.sh"]
CMD ["start-notebook.py"]

# Allow a slow cold first start (up to 5m) to remain "starting" instead of
# flipping to "unhealthy" (Docker 25+ polls every 5s by default during
# start-period without needing --start-interval, preserving compatibility with
# older OCI builders), and give docker_healthcheck.py enough timeout headroom
# under load.
HEALTHCHECK --interval=30s --timeout=10s --start-period=5m --retries=3 CMD /usr/bin/python3 -I /opt/neurodesktop/glass/healthcheck.py || exit 1

# Image metadata
ARG BASE_IMAGE_TAG
ARG NEURODESKTOP_VERSION="development"
ARG BUILD_DATE="unknown"
ARG VCS_REF="unknown"
ENV NEURODESKTOP_VERSION=${NEURODESKTOP_VERSION}
LABEL org.opencontainers.image.title="neurodesktop" \
      org.opencontainers.image.description="Complete virtual desktop environment with GUI applications, ready to use in your browser or locally." \
      org.opencontainers.image.vendor="Neurodesk" \
      org.opencontainers.image.url="https://www.neurodesk.org" \
      org.opencontainers.image.documentation="https://www.neurodesk.org" \
      org.opencontainers.image.source="https://github.com/neurodesk/neurodesktop" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${NEURODESKTOP_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.base.name="quay.io/jupyter/base-notebook:${BASE_IMAGE_TAG}"
