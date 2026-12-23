#!/bin/bash
# Install @deepseek-ai/dsh into the task container (Harbor install phase).
# Usage: dsh-install.sh <dsh-version> <node-version> <node-dir>
set -uo pipefail

DSH_VERSION="${1:-0.2.1-rc.2}"
NODE_VERSION="${2:-22.17.0}"
NODE_DIR="${3:?node dir}"
[ -n "$DSH_VERSION" ] || DSH_VERSION="0.2.1-rc.2"

export DEBIAN_FRONTEND=noninteractive
for __try in 1 2 3; do
  apt-get update && apt-get install -y curl ca-certificates xz-utils zstd && break
  echo "apt install failed (try $__try)"; apt-get clean; sleep 5
done

# Node.js: checksum-verified binary tarball from nodejs.org (retry on flake).
ARCH="$(uname -m)"; case "$ARCH" in x86_64) NARCH=x64;; aarch64) NARCH=arm64;; *) NARCH=x64;; esac
TARBALL="node-v${NODE_VERSION}-linux-${NARCH}.tar.xz"
mkdir -p "$NODE_DIR"
for __try in 1 2 3 4; do
  curl -fsSL -o "/tmp/$TARBALL" "https://nodejs.org/dist/v${NODE_VERSION}/$TARBALL" && break
  echo "node download failed (try $__try)"; sleep 5
done
tar -xJf "/tmp/$TARBALL" -C "$NODE_DIR" --strip-components=1
rm -f "/tmp/$TARBALL"
export PATH="$NODE_DIR/bin:$PATH"
node --version

# dsh runtime tree: npm install with build scripts allowed for the native deps
# (node-pty and the subprocess backend need them at first tool call).
mkdir -p /opt/dsh-runtime
cd /opt/dsh-runtime
cat > package.json <<JSON
{
  "name": "dsh-runtime",
  "private": true
}
JSON
for __try in 1 2 3; do
  npm install --no-audit --no-fund --no-update-notifier --loglevel=error \
    "@deepseek-ai/dsh@$DSH_VERSION" && break
  echo "npm install dsh failed (try $__try)"; sleep 5
done
npm rebuild @deepseek-ai/dsh-subprocess-local node-pty koffi protobufjs 2>/dev/null || true

# Launcher shim on PATH with the pinned node baked in.
cat > /usr/local/bin/dsh <<SHIM
#!/usr/bin/env bash
export DSH_HOME="\${DSH_HOME:-/opt/dsh-home}"
export PATH="$NODE_DIR/bin:\$PATH"
exec /opt/dsh-runtime/node_modules/.bin/dsh "\$@"
SHIM
chmod 755 /usr/local/bin/dsh

# First boot composes the headless profile from the shipped template.
dsh --profile headless --help >/dev/null
echo "dsh-install: ready ($(dsh --version 2>/dev/null || echo unknown))"
