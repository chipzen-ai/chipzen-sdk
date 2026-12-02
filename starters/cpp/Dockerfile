# syntax=docker/dockerfile:1.7
#
# Chipzen C++ bot image.
#
# Multi-stage build: compile the bot in the builder stage, ship only the
# stripped binary in the runtime stage. The runtime image holds no C++
# source, no compiler and no Boost headers.
#
# Build:   docker build --platform linux/amd64 -t my-bot:v1 .
# Export:  docker save my-bot:v1 | gzip > my-bot.tar.gz
#
# Poker bots run with 0.25 vCPU and 512 MB (docs/DEV-MANUAL.md section 7.1).
# The starter idles at a few MB of memory; the limits matter once you add
# search or a model.

# -----------------------------------------------------------------------------
# Stage 1: build. Debian 12 ships Boost 1.74 (Beast is header-only, so only
# the headers are needed), OpenSSL 3 and CMake 3.25. CMake fetches
# nlohmann/json 3.11.3 and checks its SHA-256 (CMakeLists.txt).
# -----------------------------------------------------------------------------
# Base pinned by tag, matching the runtime stage so glibc and libssl line up.
FROM debian:12-slim AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        g++ \
        make \
        cmake \
        libboost-dev \
        libssl-dev \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY CMakeLists.txt ./
COPY src/ ./src/
COPY tests/ ./tests/

# Release build, unit test, then strip the symbols out of the binary.
RUN cmake -S . -B out -DCMAKE_BUILD_TYPE=Release \
    && cmake --build out --parallel \
    && ctest --test-dir out --output-on-failure \
    && strip out/bot \
    && cp out/bot /build/bot

# -----------------------------------------------------------------------------
# Stage 2: runtime. The binary, libssl3 + CA certificates for wss://, and
# dumb-init so the bot gets signals properly as PID 1.
# -----------------------------------------------------------------------------
FROM debian:12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libssl3 \
        dumb-init \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /bot
COPY --from=builder /build/bot /bot/bot

# Run as non-root: review rejects an image that runs as root.
# The same step clears the setuid and setgid bits the base image ships
# (su, passwd, mount and a few more). The bot needs none of them, and a
# setuid file is a way back to uid 0 from a non-root USER. Keep this step
# after anything that installs packages, just before USER.
RUN groupadd --system --gid 10001 bot \
    && useradd --system --uid 10001 --gid bot --home-dir /bot --shell /usr/sbin/nologin bot \
    && chown -R bot:bot /bot \
    && find / -xdev -perm /6000 -type f -exec chmod a-s {} +
USER 10001

ENTRYPOINT ["dumb-init", "/bot/bot"]
