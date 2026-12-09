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
# vmapple-virtio-blk-pci devices (one, =on, whatever value or repeat the
# launcher gave); emits no identity=on, serial=, or SEP env.
# Apple-services tier (OMVM_V2_IDENTITY=1): also appends identity=on and
# serial=$OMVM_V2_SERIAL to the first -machine / -M / --machine for the
# identity-enabled QEMU, and refuses to start QEMU when there is none to patch
# (a guest booted without its identity is not what was asked for).
set -euo pipefail
qemu="${OMVM_V2_QEMU:?set by omvm}"
identity="${OMVM_V2_IDENTITY:-0}"
case "$identity" in
0) ;;
1)
    serial="${OMVM_V2_SERIAL:?set by omvm for apple-services tier}"
    # Appended to -machine: anything but A-Z/0-9 (a comma) would inject properties.
    [[ $serial =~ ^[A-Z0-9]{1,20}$ ]] || { echo "qemu-v2.sh: invalid OMVM_V2_SERIAL '$serial'" >&2; exit 64; }
    ;;
*) echo "qemu-v2.sh: OMVM_V2_IDENTITY must be 0 or 1" >&2; exit 64 ;;
esac
args=() machine=0 has_l=0 machined=0
for a in "$@"; do
    if [ "$machine" = 1 ]; then
        # Only the first -machine gets the identity properties.
        if [ "$identity" = 1 ] && [ "$machined" = 0 ]; then
            a="$a,identity=on,serial=$serial"
        fi
        machine=0 machined=1
    else
        case "$a" in -machine | --machine | -M) machine=1 ;; esac
    fi
    [ "$a" = -L ] && has_l=1
    case "$a" in
    vmapple-virtio-blk-pci | vmapple-virtio-blk-pci,*)
        # Exactly one apple-vendor-cap, and =on: any value already given takes
        # its place (=off would panic the guest), a repeat is dropped.
        IFS=, read -r -a props <<<"$a"
        out=() cap=0
        for p in "${props[@]}"; do
            case "$p" in
            apple-vendor-cap=*)
                [ "$p" = apple-vendor-cap=on ] || echo "qemu-v2.sh: $p replaced by apple-vendor-cap=on (a v2 guest needs it)" >&2
                [ "$cap" = 1 ] || out+=(apple-vendor-cap=on)
                cap=1 ;;
            *) out+=("$p") ;;
            esac
        done
        [ "$cap" = 1 ] || out+=(apple-vendor-cap=on)
        a="$(IFS=,; printf '%s' "${out[*]}")"
        ;;
    esac
    args+=("$a")
done
if [ "$identity" = 1 ] && [ "$machined" = 0 ]; then
    echo "qemu-v2.sh: OMVM_V2_IDENTITY=1 but no -machine argument to add identity=on,serial= to; not starting QEMU" >&2
    exit 70
fi
bundle_dir="$(dirname "$qemu")/qemu-bundle/usr/local/share/qemu"
if [ "$has_l" = 0 ] && [ -d "$bundle_dir" ]; then
    exec "$qemu" -L "$bundle_dir" "${args[@]}"
fi
exec "$qemu" "${args[@]}"
