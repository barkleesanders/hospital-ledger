#!/bin/bash
# build_ingest.sh — build the Mini's native parser for Linux (no source edits) into ~/.local/lib/hl-cloud.
# The source lives only on the Mini (tools/hl-ingest, not committed). Equal build ids prove equal source.
# aarch64 builds in a container on this host; x86_64 (the Daytona lane) builds in a Daytona sandbox.
set -euo pipefail
MINI="${HL_MINI_SSH:-barkleesanders@100.93.165.20}"
LIB="$HOME/.local/lib/hl-cloud"; DT="$HOME/tools/daytona-lane/dt"
W="$(mktemp -d)"; export DT_STATE_DIR="$W/dt"
trap 'sudo -n docker rm -f hlbuild >/dev/null 2>&1 || true; [ -e "$DT_STATE_DIR" ] && "$DT" delete >/dev/null 2>&1 || true; rm -rf "$W"' EXIT
want="$(ssh -o BatchMode=yes "$MINI" '$HOME/.local/bin/hl-ingest --version' | awk '{print $NF}')"
ssh -o BatchMode=yes "$MINI" 'cd $HOME/projects/hospital-ledger/tools && COPYFILE_DISABLE=1 tar czf - --no-xattrs --exclude target --exclude "._*" hl-ingest' > "$W/src.tgz"
mkdir -p "$W/src" "$LIB" && tar xzf "$W/src.tgz" -C "$W/src" && find "$W/src" -name '._*' -delete

sudo -n docker create --name hlbuild -w /s -e CARGO_TARGET_DIR=/t rust:1.100.1-bookworm cargo build --release --locked >/dev/null
sudo -n docker cp "$W/src/hl-ingest/." hlbuild:/s
sudo -n docker start -a hlbuild
sudo -n docker cp hlbuild:/t/release/hl-ingest "$W/hl-ingest"

"$DT" create --lane hl-ingest-build --cpu 4 --mem 8 --reason "build: cargo release build of hl-ingest" --image rust:1.100.1-bookworm
tar czf "$W/clean.tgz" -C "$W/src" hl-ingest
"$DT" put "$W/clean.tgz" /tmp/src.tgz
"$DT" exec "mkdir -p /work && tar xzf /tmp/src.tgz -C /work && cd /work/hl-ingest && cargo build --release --locked && ./target/release/hl-ingest --version | grep -q $want"
"$DT" get /work/hl-ingest/target/release/hl-ingest "$W/hl-ingest.x86_64"

sudo -n chown "$(id -u)" "$W/hl-ingest"
got="$("$W/hl-ingest" --version | awk '{print $NF}')"
[ "$got" = "$want" ] || { echo "build id $got != Mini $want: source differs from the installed binary" >&2; exit 1; }
install -m 755 "$W/hl-ingest" "$LIB/hl-ingest"; install -m 755 "$W/hl-ingest.x86_64" "$LIB/hl-ingest.x86_64"
sudo -n docker build -q -t hlcloud:1 - < "$(dirname "$0")/Dockerfile.cloud"
echo "installed parser build $want"
