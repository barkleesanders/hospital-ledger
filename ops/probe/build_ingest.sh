#!/bin/bash
# build_ingest.sh — build the native parser (Artifacts repo hl-ingest, main) into ~/.local/lib/hl-cloud.
# Equal build ids prove equal source: the aarch64 and x86_64 builds must report the same one.
# HL_CLOUD_LIB=<dir>: install there instead, and leave the publisher's container image alone (a proof build).
# aarch64 builds in a container on this host; x86_64 (the Daytona lane) builds in a Daytona sandbox.
set -euo pipefail
URL="https://370916317cb5ba9f1162c8e420fa86b4.artifacts.cloudflare.net/git/default/hl-ingest.git"
LIB="${HL_CLOUD_LIB:-$HOME/.local/lib/hl-cloud}"; DT="$HOME/tools/daytona-lane/dt"
W="$(mktemp -d)"; export DT_STATE_DIR="$W/dt"
trap 'sudo -n docker rm -f hlbuild >/dev/null 2>&1 || true; [ -e "$DT_STATE_DIR" ] && "$DT" delete >/dev/null 2>&1 || true; rm -rf "$W"' EXIT
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="Authorization: Bearer $(cat "$HOME/.config/hl-artifacts/hl-ingest.token")" \
  git clone -q --depth 1 --branch main "$URL" "$W/src/hl-ingest"
rm -rf "$W/src/hl-ingest/.git"
mkdir -p "$LIB"

sudo -n docker create --name hlbuild -w /s -e CARGO_TARGET_DIR=/t rust:1.100.1-bookworm cargo build --release --locked >/dev/null
sudo -n docker cp "$W/src/hl-ingest/." hlbuild:/s
sudo -n docker start -a hlbuild
sudo -n docker cp hlbuild:/t/release/hl-ingest "$W/hl-ingest"

sudo -n chown "$(id -u)" "$W/hl-ingest"
want="$("$W/hl-ingest" --version | awk '{print $NF}')"
"$DT" create --lane hl-ingest-build --cpu 4 --mem 8 --reason "build: cargo release build of hl-ingest" --image rust:1.100.1-bookworm
tar czf "$W/clean.tgz" -C "$W/src" hl-ingest
"$DT" put "$W/clean.tgz" /tmp/src.tgz
"$DT" exec "mkdir -p /work && tar xzf /tmp/src.tgz -C /work && cd /work/hl-ingest && cargo build --release --locked && ./target/release/hl-ingest --version | grep -q $want"
"$DT" get /work/hl-ingest/target/release/hl-ingest "$W/hl-ingest.x86_64"

install -m 755 "$W/hl-ingest" "$LIB/hl-ingest"; install -m 755 "$W/hl-ingest.x86_64" "$LIB/hl-ingest.x86_64"
[ -n "${HL_CLOUD_LIB:-}" ] || sudo -n docker build -q -t hlcloud:1 - < "$(dirname "$0")/Dockerfile.cloud"
echo "installed parser build $want"
