#!/bin/bash
# build_ingest.sh — build the native parser (Artifacts repo hl-ingest, main) into ~/.local/lib/hl-cloud.
# Equal build ids prove equal source: the aarch64 and x86_64 builds must report the same one.
# HL_CLOUD_LIB=<dir>: install there instead, and leave the publisher's container image alone (a proof build).
# Both processor types build from one tree in one Daytona sandbox, aarch64 as a cross build (2026-12-31: the container build
# here took a core of a 2-core host for minutes). The aarch64 one then has to run here and report its id, or nothing is installed.
set -euo pipefail
URL="https://370916317cb5ba9f1162c8e420fa86b4.artifacts.cloudflare.net/git/default/hl-ingest.git"
LIB="${HL_CLOUD_LIB:-$HOME/.local/lib/hl-cloud}"; DT="$HOME/tools/daytona-lane/dt"
ARM=aarch64-unknown-linux-gnu; X86=x86_64-unknown-linux-gnu
W="$(mktemp -d)"; export DT_STATE_DIR="$W/dt"
trap '[ -e "$DT_STATE_DIR" ] && { "$DT" delete >/dev/null 2>&1 || echo "sandbox not deleted; its timer removes it" >&2; }; rm -rf "$W"' EXIT
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="Authorization: Bearer $(cat "$HOME/.config/hl-artifacts/hl-ingest.token")" \
  git clone -q --depth 1 --branch main "$URL" "$W/src/hl-ingest"
rm -rf "$W/src/hl-ingest/.git"
mkdir -p "$LIB"

"$DT" create --lane hl-ingest-build --cpu 4 --mem 8 --reason "build: cargo release build of hl-ingest" --image rust:1.100.1-bookworm
tar czf "$W/clean.tgz" -C "$W/src" hl-ingest
"$DT" put "$W/clean.tgz" /tmp/src.tgz
"$DT" exec "set -e; apt-get update -qq; apt-get install -y -qq gcc-aarch64-linux-gnu libc6-dev-arm64-cross >/dev/null; rustup target add $ARM $X86" --timeout 600
"$DT" exec "set -e; mkdir -p /work; tar xzf /tmp/src.tgz -C /work; cd /work/hl-ingest; export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc CC_aarch64_unknown_linux_gnu=aarch64-linux-gnu-gcc; cargo build --release --locked --target $ARM --target $X86; ./target/$X86/release/hl-ingest --version > /tmp/version; sha256sum target/{$ARM,$X86}/release/hl-ingest > /tmp/sums" --timeout 1800
"$DT" get "/work/hl-ingest/target/$ARM/release/hl-ingest" "$W/hl-ingest"
"$DT" get "/work/hl-ingest/target/$X86/release/hl-ingest" "$W/hl-ingest.x86_64"
"$DT" get /tmp/version "$W/version.x86_64"; "$DT" get /tmp/sums "$W/sums"
[ "$(awk '{print $1}' "$W/sums")" = "$(sha256sum "$W/hl-ingest" "$W/hl-ingest.x86_64" | awk '{print $1}')" ] || { echo "a downloaded parser differs from the one built; nothing installed" >&2; exit 1; }

chmod 755 "$W/hl-ingest"
want="$("$W/hl-ingest" --version | awk '{print $NF}')"; other="$(awk '{print $NF}' "$W/version.x86_64")"
[[ "$want" =~ ^[0-9a-f]{16}$ && "$want" = "$other" ]] || { echo "build ids missing or different (aarch64 '$want', x86_64 '$other'); nothing installed" >&2; exit 1; }

# copy first, then rename: a batch that starts now packs a whole old file or a whole new one
for f in hl-ingest hl-ingest.x86_64; do install -m 755 "$W/$f" "$LIB/.$f.new"; done
for f in hl-ingest hl-ingest.x86_64; do mv -f "$LIB/.$f.new" "$LIB/$f"; done
[ -n "${HL_CLOUD_LIB:-}" ] || sudo -n docker build -q -t hlcloud:1 - < "$(dirname "$0")/Dockerfile.cloud"
echo "installed parser build $want"
