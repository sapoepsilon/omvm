#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Which macOS-guest KVM capabilities the running kernel offers.

    kvm-caps.py [DEVICE]   one line per capability: NAME 0|1

QEMU's vmapple machine enables them per VM with KVM_ENABLE_CAP; this only
asks /dev/kvm (KVM_CHECK_EXTENSION), so it needs read access to it. Exit 2
when the device cannot be opened or queried.
"""
import fcntl
import os
import sys

KVM_CHECK_EXTENSION = 0xAE03
CAPS = (("nisv_ldst", 252), ("apple_pauth", 253))


def probe(device="/dev/kvm"):
    fd = os.open(device, os.O_RDWR | os.O_CLOEXEC)
    try:
        return {name: fcntl.ioctl(fd, KVM_CHECK_EXTENSION, number) > 0 for name, number in CAPS}
    finally:
        os.close(fd)


def main(argv):
    if len(argv) > 2:
        print("usage: kvm-caps.py [DEVICE]", file=sys.stderr)
        return 2
    try:
        caps = probe(*argv[1:])
    except OSError as exc:
        print(f"kvm-caps.py: {exc.strerror or exc}", file=sys.stderr)
        return 2
    for name, _number in CAPS:
        print(name, int(caps[name]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
