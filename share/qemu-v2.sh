#!/usr/bin/env bash
# QEMU_BIN for omvm setup's headless boots of a factory-model (v2) guest
# (omvm v2_setup_env). Upstream's launcher builds a plain vmapple command line;
# a v2 guest also needs the identity device with its native serial on -machine
# and Apple's vendor capability on both vmapple-virtio-blk disks, or its kernel
# panics with "unencrypted data volume is not allowed". The identity-payload
# and provider settings come from the environment v2_setup_env exports.
set -euo pipefail
qemu="${OMVM_V2_QEMU:?set by omvm setup}"
serial="${OMVM_V2_SERIAL:?set by omvm setup}"
args=() machine=0
for a in "$@"; do
    if [ "$machine" = 1 ]; then a="$a,identity=on,serial=$serial"; machine=0; fi
    [ "$a" = -machine ] && machine=1
    case "$a" in vmapple-virtio-blk-pci,*) a="$a,apple-vendor-cap=on" ;; esac
    args+=("$a")
done
exec "$qemu" -L "$(dirname "$qemu")/qemu-bundle/usr/local/share/qemu" "${args[@]}"
