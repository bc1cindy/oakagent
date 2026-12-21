# The image of oak's Capsem sessions: the toolchains of the built-in test runners. A repository that
# needs more builds its own image FROM this one. See docs/capsem.md.
#
# Every session runs as uid and gid 1000, which ubuntu:24.04 has, with a `PATH` of the system's
# folders and a new `HOME`. So each tool is under /usr/local and needs no variable set.
#
# A path that `sandbox.capsem_provided` names must sit at the same place as on the host, readable
# by uid 1000 and writable only by root, except that one under /home/<name> goes under
# /srv/home/<name>, whose folder uid 1000 owns: the guest end links /home/<name> there, off
# Capsem's slow shared /home.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential pkg-config cmake clang libclang-dev libssl-dev zlib1g-dev protobuf-compiler \
      ca-certificates curl git jq patch ripgrep file xz-utils zstd unzip \
      python3 python3-dev python3-venv python3-pytest \
 && rm -rf /var/lib/apt/lists/*
COPY tools.sha256 /tmp/
RUN set -eu; cd /tmp; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) rust=x86_64 node=x64 ;; \
      arm64) rust=aarch64 node=arm64 ;; \
    esac; \
    get() { \
      curl -fsSL --retry 3 -O "$1/$2"; \
      grep -F "  $2" tools.sha256 | sha256sum -c -; \
    }; \
    get https://static.rust-lang.org/dist "rust-1.100.1-$rust-unknown-linux-gnu.tar.xz"; \
    get https://go.dev/dl "go1.27.5.linux-$arch.tar.gz"; \
    get https://nodejs.org/dist/v26.15.1 "node-v26.15.1-linux-$node.tar.xz"; \
    get https://github.com/astral-sh/uv/releases/download/0.14.0 "uv-$rust-unknown-linux-gnu.tar.gz"; \
    get https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-0.9.154 \
      "cargo-nextest-0.9.154-$rust-unknown-linux-gnu.tar.gz"; \
    tar xf rust-*.tar.xz; \
    rust-*/install.sh --disable-ldconfig \
      --components="rustc,cargo,clippy-preview,rustfmt-preview,rust-std-$rust-unknown-linux-gnu"; \
    tar xf go*.tar.gz -C /usr/local; \
    ln -s ../go/bin/go ../go/bin/gofmt /usr/local/bin/; \
    tar xf node-*.tar.xz -C /usr/local --strip-components=1 --no-same-owner --wildcards \
      '*/bin' '*/lib' '*/include'; \
    tar xf uv-*.tar.gz -C /usr/local/bin --strip-components=1 --no-same-owner; \
    tar xf cargo-nextest-*.tar.gz -C /usr/local/bin --no-same-owner; \
    npm install -g --no-audit --no-fund pnpm@12.30.1; \
    rm -rf /tmp/* /root/.npm /root/.cache
CMD ["sleep", "infinity"]
