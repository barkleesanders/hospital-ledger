#!/bin/sh
# Stands where vm-run.sh expects "ssh to the Mini": writes the file locally,
# then copies it to R2 so each finished step is durable off this host.
sh -c "$1" || exit 1
f="${1##*> }"
[ -f "$f" ] && python3 "$HL_R2_CLOUD" "$f" "_pipeline/cloud/discovery/$(basename "$f")" >/dev/null
