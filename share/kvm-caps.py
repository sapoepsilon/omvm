#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Which macOS-guest KVM capabilities the running kernel offers, and whether
macOS VMs are tested on this Mac's chip.

    kvm-caps.py [DEVICE]   one line per capability: NAME 0|1, then
                           chip NAME (M1, M2 Pro, M3, ... or unknown) and
                           chip_tested 0|1|unknown

QEMU's vmapple machine enables the capabilities per VM with KVM_ENABLE_CAP;
this only asks /dev/kvm (KVM_CHECK_EXTENSION), so it needs read access to it.
Exit 2 when the device cannot be opened or queried. The kernel decides
KVM_CAP_ARM_APPLE_PAUTH by probing the CPU's Apple PAuth registers, not by
chip; chip_tested only says whether macOS VMs were tested on this chip (M1
and M2 cores, their MIDR parts below).
"""
import fcntl
import glob
import os
import sys

KVM_CHECK_EXTENSION = 0xAE03
CAPS = (("nisv_ldst", 0x1000), ("apple_pauth", 0x1001))
APPLE = 0x61
TESTED_PARTS = {
    0x022: "M1", 0x023: "M1", 0x024: "M1 Pro", 0x025: "M1 Pro", 0x028: "M1 Max", 0x029: "M1 Max",
    0x032: "M2", 0x033: "M2", 0x034: "M2 Pro", 0x035: "M2 Pro", 0x038: "M2 Max", 0x039: "M2 Max",
}
SOCS = {
    "t8103": ("M1", True), "t6000": ("M1 Pro", True), "t6001": ("M1 Max", True),
    "t6002": ("M1 Ultra", True), "t8112": ("M2", True), "t6020": ("M2 Pro", True),
    "t6021": ("M2 Max", True), "t6022": ("M2 Ultra", True), "t8122": ("M3", False),
    "t6030": ("M3 Pro", False), "t6031": ("M3 Max", False), "t6032": ("M3 Ultra", False),
    "t6034": ("M3 Max", False), "t8132": ("M4", False), "t6040": ("M4 Pro", False),
    "t6041": ("M4 Max", False), "t8142": ("M5", False), "t6050": ("M5 Pro", False),
    "t6051": ("M5 Max", False),
}
MIDR_GLOB = "/sys/devices/system/cpu/cpu[0-9]*/regs/identification/midr_el1"
CPUINFO = "/proc/cpuinfo"
COMPATIBLE = ("/proc/device-tree/compatible", "/sys/firmware/devicetree/base/compatible")


def probe(device="/dev/kvm"):
    fd = os.open(device, os.O_RDWR | os.O_CLOEXEC)
    try:
        return {name: fcntl.ioctl(fd, KVM_CHECK_EXTENSION, number) > 0 for name, number in CAPS}
    finally:
        os.close(fd)


def read_text(path):
    try:
        with open(path, "rb") as f:
            return f.read(1 << 20).decode("ascii", "replace")
    except OSError:
        return None


def midr_cores():
    cores = []
    for path in sorted(glob.glob(MIDR_GLOB)):
        text = read_text(path)
        try:
            midr = int(text.strip(), 16)
        except (AttributeError, ValueError):
            continue
        cores.append(((midr >> 24) & 0xFF, (midr >> 4) & 0xFFF))
    if cores:
        return cores
    implementer = None
    for line in (read_text(CPUINFO) or "").splitlines():
        key, _, value = line.partition(":")
        try:
            if key.strip() == "CPU implementer":
                implementer = int(value.strip(), 0)
            elif key.strip() == "CPU part" and implementer is not None:
                cores.append((implementer, int(value.strip(), 0)))
        except ValueError:
            continue
    return cores


def soc():
    for path in COMPATIBLE:
        text = read_text(path)
        if text is None:
            continue
        for entry in text.split("\0"):
            vendor, _, model = entry.strip().lower().partition(",")
            if vendor == "apple" and model in SOCS:
                return SOCS[model]
        return None
    return None


def chip():
    board = soc()
    cores = midr_cores()
    if cores:
        tested = all(i == APPLE and p in TESTED_PARTS for i, p in cores)
        if board:
            name = board[0]
        elif tested:
            name = TESTED_PARTS[max(p for _, p in cores)]
        else:
            name = "unknown"
        return name, tested
    if board:
        return board
    return "unknown", None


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
    name, tested = chip()
    print("chip", name)
    print("chip_tested", "unknown" if tested is None else int(tested))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
