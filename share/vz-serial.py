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
                             guest was never given a native serial by omvm;
                             exit 1 for a vm.json it cannot read (callers must
                             not take that for either)
    vz-serial.py --ecid N    the serial for ECID N (ASCII decimal, or 0x hex;
                             1 to 2**64-1, no sign, no '_')

A hardware model with no integer DataRepresentationVersion, or a machineId
whose ECID is not an integer in that range, is unreadable (exit 1), not legacy.
"""
import base64
import json
import plistlib
import re
import sys
from xml.parsers.expat import ExpatError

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


def valid_ecid(value):
    """An ECID is a 64-bit unsigned chip ID: a non-zero int below 2**64."""
    return type(value) is int and 0 < value <= M


def parse_ecid(text):
    """An ECID as given: ASCII decimal (leading zeros allowed) or 0x hex, in
    1..2**64-1. int() alone would also take a sign, '_' separators and
    non-ASCII digits; ValueError for those and anything out of range."""
    text = text.strip()
    if re.fullmatch(r"0[xX][0-9A-Fa-f]+", text):
        value = int(text[2:], 16)
    elif re.fullmatch(r"[0-9]+", text):
        value = int(text, 10)
    else:
        raise ValueError(text)
    if not valid_ecid(value):
        raise ValueError(text)
    return value


def main(argv):
    if len(argv) == 2 and argv[0] == "--ecid":
        try:
            ecid = parse_ecid(argv[1])
        except ValueError:
            print(f"vz-serial.py: not an ECID: {argv[1]!r}", file=sys.stderr)
            return 64
        print(serial(ecid))
        return 0
    if len(argv) != 1:
        print(__doc__.strip(), file=sys.stderr)
        return 64
    try:
        with open(argv[0]) as f:
            vm = json.load(f)
        model = plistlib.loads(base64.b64decode(vm["hardwareModel"]))
        version = model["DataRepresentationVersion"]
        if type(version) is not int:
            raise TypeError(f"DataRepresentationVersion is not an integer: {version!r}")
        if version < 2:
            print("legacy (v1) hardware model: no native serial", file=sys.stderr)
            return 2
        ecid = plistlib.loads(base64.b64decode(vm["machineId"]))["ECID"]
        if not valid_ecid(ecid):
            raise ValueError(f"ECID is not an integer in 1..2**64-1: {ecid!r}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            ExpatError, plistlib.InvalidFileException) as e:
        print(f"vz-serial.py: cannot read {argv[0]}: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(serial(ecid))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
