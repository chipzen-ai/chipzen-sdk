# syntax=docker/dockerfile:1.7
#
# IP-protected Rusher image: a Big Bad Bots starter for the Chipzen Rust SDK.
#
# Multi-stage build that compiles the bot to a single release binary in the
# builder stage, then ships only that binary in the runtime stage, next to the
# platform's log-cap wrapper. The runtime image holds no Rust source of your
# strategy, only the stripped binary.
#
# Build:   docker build --platform linux/amd64 -t my-rusher:v1 .
# Export:  docker save my-rusher:v1 | gzip > my-rusher.tar.gz
#
# The build context for this directory should be small (Cargo.toml, src/,
# log_cap.py and this file). The .dockerignore alongside this file keeps the
# target/ build cache and editor metadata out.

# -----------------------------------------------------------------------------
# Stage 1: cargo build --release. The .rs source lives only in this stage and
# is discarded before the runtime stage starts.
# -----------------------------------------------------------------------------
# The tag names bookworm because the runtime stage below is Debian 12
# (bookworm): glibc + libssl must line up for the compiled binary.
FROM rust:1-slim-bookworm AS builder

WORKDIR /build

# Build tools needed by tokio-tungstenite's `native-tls` feature
# (links against system openssl). pkg-config tells the openssl-sys
# build script where libssl + libcrypto live.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        pkg-config \
        libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Bring in the bot source + manifest. Only these are copied: keep the build
# context narrow so the .dockerignore is the only allowlist.
COPY Cargo.toml ./
COPY src/ ./src/

# Build the release binary. The starter's [profile.release] is already
# tuned for a small, symbol-stripped binary (lto=thin, opt-level=3,
# codegen-units=1).
RUN cargo build --release --bin bot \
    && cp target/release/bot /build/bot \
    && rm -rf src/ target/ Cargo.toml

# -----------------------------------------------------------------------------
# Stage 2: Runtime. Only the compiled binary + the log-cap wrapper as
# ENTRYPOINT.
# No .rs source for the bot's strategy is present.
# -----------------------------------------------------------------------------
# debian:12-slim. Matches the glibc the builder stage links against and
# carries libssl3 + ca-certs for outbound TLS to the platform's wss://.
FROM debian:12-slim

# dumb-init passes signals on to the bot. python3-minimal +
# libpython3.11-stdlib run only the log-cap wrapper (a stdlib-only script); the
# bot never uses them. That pair is the slimmest Debian Python that runs it:
# python3-minimal alone lacks modules the wrapper imports (dataclasses,
# ctypes).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libssl3 \
        dumb-init \
        python3-minimal \
        libpython3.11-stdlib \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /bot

# Copy ONLY the compiled binary from the builder stage. The mode is set while
# copying: a chmod afterwards would store the binary in the image a second time.
COPY --from=builder --chmod=755 /build/bot /bot/bot

# The platform's per-match log cap. It lives outside /bot, owned by root and
# read-only, so nothing the bot does can replace it.
COPY log_cap.py /opt/chipzen/log_cap.py

# Run as non-root (defense in depth: the platform also applies seccomp and
# cap-drop on top of this). Review rejects an image that runs as root.
# The same step clears the setuid and setgid bits the base image ships
# (su, passwd, mount and a few more). The bot needs none of them, and a
# setuid file is a way back to uid 0 from a non-root USER. Keep this step
# after anything that installs packages, just before USER.
RUN groupadd --system --gid 10001 bot \
    && useradd --system --uid 10001 --gid bot --home-dir /bot --shell /usr/sbin/nologin bot \
    && chown bot:bot /bot \
    && chmod 0444 /opt/chipzen/log_cap.py \
    && find / -xdev -perm /6000 -type f -exec chmod a-s {} +
USER 10001

# Every Big Bad Bots bot runs under the log cap: the ENTRYPOINT is the
# wrapper, and the bot command is the CMD it runs. Keep this ENTRYPOINT
# exactly as it is (the platform's review checks it); change only CMD.
# `-I -S` keep the wrapper's own Python isolated from the bot's files and
# environment; the bot command still gets the full environment.
ENTRYPOINT ["python3", "-I", "-S", "-u", "/opt/chipzen/log_cap.py", "--"]
CMD ["dumb-init", "/bot/bot"]
