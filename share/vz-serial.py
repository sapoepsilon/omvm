#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Print the serial number Virtualization.framework gives a macOS VM.

A VZMacMachineIdentifier made by `VZMacMachineIdentifier()` has no serial of
its own; Apple's VM service derives one from its ECID: std::mt19937_64 seeded
with the ECID, its first 43-bit output below 27**9, as nine base-27 digits
(least significant first) after a "Z". Checked against the serials natively
restored guests reported. QEMU's vmapple machine has no such default (its
placeholder is "1234"), so omvm passes this as `serial=` (VMDIR/serial).

    vz-serial.py VM_JSON     the serial for a factory-model (v2) restore's
                             vm.json; exit 2 for a legacy (v1) one, whose
                             guest was never given a native serial by omvm
    vz-serial.py --ecid N    the serial for ECID N
"""
import base64
import json
import plistlib
import sys

M = (1 << 64) - 1
ALPHABET = "012345679CDFGHJKLMNPQRTVWXY"


def mt19937_64(seed):
    mt = [seed & M]
    for i in range(1, 312):
        mt.append((6364136223846793005 * (mt[-1] ^ (mt[-1] >> 62)) + i) & M)
    i = 0
    while True:
        j = (i + 1) % 312
        y = (mt[i] & 0xFFFFFFFF80000000) | (mt[j] & 0x7FFFFFFF)
        mt[i] = mt[(i + 156) % 312] ^ (y >> 1) ^ (0xB5026F5AA96619E9 if mt[j] & 1 else 0)
        y = mt[i]
        y ^= (y >> 29) & 0x5555555555555555
        y ^= (y << 17) & 0x71D67FFFEDA60000
        y ^= (y << 37) & 0xFFF7EEE000000000
        y ^= y >> 43
        yield y
        i = j


def serial(ecid):
    for value in mt19937_64(ecid):
        value &= (1 << 43) - 1
        if value < 27 ** 9:
            break
    return "Z" + "".join(ALPHABET[(value // 27 ** k) % 27] for k in range(9))


def main(argv):
    if len(argv) == 2 and argv[0] == "--ecid":
        print(serial(int(argv[1], 0)))
        return 0
    if len(argv) != 1:
        print(__doc__.strip(), file=sys.stderr)
        return 64
    with open(argv[0]) as f:
        vm = json.load(f)
    model = plistlib.loads(base64.b64decode(vm["hardwareModel"]))
    if model.get("DataRepresentationVersion", 1) < 2:
        print("legacy (v1) hardware model: no native serial", file=sys.stderr)
        return 2
    print(serial(plistlib.loads(base64.b64decode(vm["machineId"]))["ECID"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
