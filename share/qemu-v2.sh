#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
set -euo pipefail
qemu="${OMVM_V2_QEMU:?set by omvm}"
identity="${OMVM_V2_IDENTITY:-0}"
case "$identity" in
0) ;;
1)
    serial="${OMVM_V2_SERIAL:?set by omvm for apple-services tier}"
    [[ $serial =~ ^[A-Z0-9]{1,20}$ ]] || { echo "qemu-v2.sh: invalid OMVM_V2_SERIAL '$serial'" >&2; exit 64; }
    ;;
*) echo "qemu-v2.sh: OMVM_V2_IDENTITY must be 0 or 1" >&2; exit 64 ;;
esac
args=() machine=0 has_l=0 machined=0
for a in "$@"; do
    if [ "$machine" = 1 ]; then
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
