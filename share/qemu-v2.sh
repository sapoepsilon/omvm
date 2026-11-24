#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# QEMU_BIN wrapper for headless/throwaway boots of a factory-model (v2) guest
# (omvm v2_setup_env). Upstream's launcher builds a plain vmapple command line;
# a v2 guest needs Apple's vendor capability (apple-vendor-cap=on, supported by
# basic-tier qemu-vmapple via patches/graphics/qemu/0004) on both
# vmapple-virtio-blk-pci disks, or its kernel panics with "unencrypted data
# volume is not allowed".
#
# Basic tier (OMVM_V2_IDENTITY=0, default): adds ONLY apple-vendor-cap=on on
# vmapple-virtio-blk-pci devices; emits no identity=on, serial=, or SEP env.
# Apple-services tier (OMVM_V2_IDENTITY=1): also appends identity=on and
# serial=$OMVM_V2_SERIAL to -machine for the identity-enabled QEMU.
set -euo pipefail
qemu="${OMVM_V2_QEMU:?set by omvm}"
identity="${OMVM_V2_IDENTITY:-0}"
if [ "$identity" = 1 ]; then
    serial="${OMVM_V2_SERIAL:?set by omvm for apple-services tier}"
fi
args=() machine=0 has_l=0
for a in "$@"; do
    if [ "$machine" = 1 ]; then
        if [ "$identity" = 1 ]; then
            a="$a,identity=on,serial=$serial"
        fi
        machine=0
    fi
    [ "$a" = -machine ] && machine=1
    [ "$a" = -L ] && has_l=1
    case "$a" in
    vmapple-virtio-blk-pci,*)
        case ",$a," in
        *,apple-vendor-cap=*) ;;
        *) a="$a,apple-vendor-cap=on" ;;
        esac
        ;;
    esac
    args+=("$a")
done
bundle_dir="$(dirname "$qemu")/qemu-bundle/usr/local/share/qemu"
if [ "$has_l" = 0 ] && [ -d "$bundle_dir" ]; then
    exec "$qemu" -L "$bundle_dir" "${args[@]}"
fi
exec "$qemu" "${args[@]}"
