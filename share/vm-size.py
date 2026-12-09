#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Default vCPU count and RAM for a macOS guest, derived from this host.

    vm-size.py defaults [--meminfo PATH] [--cpus N]
        print "CPUS RAM_GIB": the default guest size for this host
    vm-size.py resolve [--meminfo PATH] [--cpus N] CPUS RAM RAM_GIB
        print "CPUS RAM RAM_GIB": the size to use, from the explicit settings
        (pass "" for unset ones) and the host default for the rest. RAM is what
        QEMU's -m gets, RAM_GIB the same in whole GiB (libvirt); one of the two
        given sets the other. Exits 1, with the reason on stderr, on a setting
        that is not a size, a RAM below 1 GiB (RAM=16 is 16 MiB: meant 16G?),
        or a RAM and RAM_GIB that disagree.
    vm-size.py check [--meminfo PATH] [--cpus N] CPUS RAM RAM_GIB
        print a warning line when an explicit CPUS, RAM (16G, 16384M, or a bare
        number of MiB, as QEMU's -m reads it) or RAM_GIB (whole GiB, 16) is more
        than the host has, below the macOS minimum, or not a size, when RAM and
        RAM_GIB disagree, or when the host is too small for the macOS minimum
        (pass "" for unset ones); always exits 0

omvm used to start every guest with 8 vCPUs and 16 GiB, sized for a 64 GB,
10-core M1 Max. On an 8 GB / 8-core M1 or M2 Air that overcommits RAM and the
host OOM-kills QEMU (or the desktop). The default is now:

  RAM:  half of the host's installed RAM (MemTotal rounded up to whole GiB,
        so a 16 GB Mac reporting 15.4 GiB gets 8), at least 4 GiB and at
        most 16 GiB. Half leaves the Linux desktop, the GPU (Honeykrisp and
        reims-vgpu allocate from the same unified memory) and the page cache
        that backs the guest's disk room to work. 4 GiB is the minimum current macOS
        restore images declare (VZMacOSConfigurationRequirements
        minimumSupportedMemorySize); an 8 GB host still gets it. The floor
        never takes more than the host minus 2 GiB, though: a host too small
        for it gets less (and `check` says macOS may not boot) rather than a
        guest that takes all of its RAM. 16 GiB is the old default, so larger
        hosts behave as before. The default is per guest and assumes one runs
        at a time: a second guest started alongside on a 16 GB host takes the
        other half, so size it down explicitly (RAM_GIB / RAM).
  CPUs: all online host CPUs but two (one for hosts with fewer than four), at
        most 8. The two keep the compositor, QEMU's own I/O and GPU threads and
        the host responsive while the guest is busy: on an 8-core Air the guest
        gets 6, on a 10-core M1 Pro/Max the old 8.

Explicit CPUS / RAM / RAM_GIB settings are never changed here; `check` only
warns when they exceed the host or are below the macOS minimum. An explicit RAM
below 1 GiB is refused outright: it is a GiB size read as MiB (RAM=16).
"""
import os
import re
import sys

RAM_FLOOR_GIB = 4
HOST_RESERVE_GIB = 2   # what the floor always leaves the host
RAM_CAP_GIB = 16
CPU_CAP = 8
KIB_PER_GIB = 1024 * 1024


def host_mem_kib(meminfo="/proc/meminfo"):
    """MemTotal in KiB, or None when it can't be read."""
    try:
        with open(meminfo) as f:
            for line in f:
                m = re.match(r"MemTotal:\s+(\d+)\s*kB", line)
                if m:
                    return int(m.group(1))
    except OSError:
        pass
    return None


def host_cpus():
    """The host's online CPUs (sysconf _SC_NPROCESSORS_ONLN, which
    os.cpu_count() reads). Not this process's affinity mask: omvm run under
    taskset or a systemd CPUAffinity= must not size the guest down, since QEMU
    and libvirt place the guest's vCPUs themselves."""
    return os.cpu_count() or 1


def host_mem_gib(mem_kib):
    """MemTotal rounded up to whole GiB: the kernel reports less than the
    installed RAM (firmware and GPU carve-outs), so an 8 GB Mac shows ~7.6 GiB
    and a 16 GB one ~15.4 GiB."""
    return -(-mem_kib // KIB_PER_GIB)


def default_ram_gib(mem_kib):
    if not mem_kib:
        return RAM_FLOOR_GIB   # unknown host: the smallest size that still boots
    host = host_mem_gib(mem_kib)
    half = min(RAM_CAP_GIB, host // 2)
    # The floor only up to what leaves the host HOST_RESERVE_GIB (and never
    # below half, nor below 1 GiB).
    return max(1, half, min(RAM_FLOOR_GIB, host - HOST_RESERVE_GIB))


def default_cpus(ncpu):
    ncpu = max(1, int(ncpu or 1))
    spare = 2 if ncpu >= 4 else 1
    return max(1, min(CPU_CAP, ncpu - spare))


def default_size(mem_kib, ncpu):
    """(cpus, ram_gib) for a host with mem_kib of RAM and ncpu online CPUs."""
    return default_cpus(ncpu), default_ram_gib(mem_kib)


_UNIT_GIB = {"k": 1 / (1024 * 1024), "m": 1 / 1024, "g": 1, "t": 1024}


def parse_ram_gib(value, bare="m"):
    """A RAM size in GiB, or None if it is not a positive size.

    RAM goes verbatim to QEMU's -m, so only forms -m reads the same way pass: a
    bare number is MiB (16384 = 16 GiB), or one K/M/G/T suffix in either case
    (16G, 16384M, 1.5g). No spaces, no "iB" / "B" (-m rejects 16GiB and reads
    16B as 16 bytes), no sign or hex. bare="g" reads a bare number as GiB."""
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KkMmGgTt]?)", str(value or ""))
    if not m:
        return None
    n = float(m.group(1)) * _UNIT_GIB[(m.group(2) or bare).lower()]
    return n if n > 0 else None


def parse_cpus(value):
    """A positive vCPU count, or None."""
    return int(value) if re.fullmatch(r"\s*[1-9]\d{0,4}\s*", str(value or "")) else None


def parse_ram_gib_whole(value):
    """RAM_GIB: a positive whole number of GiB, or None."""
    return int(value) if re.fullmatch(r"\s*[1-9]\d{0,4}\s*", str(value or "")) else None


def ram_whole_gib(g):
    """A RAM size in GiB rounded up to whole GiB, as libvirt gets it."""
    return max(1, -(-int(g * 1024) // 1024))


def ram_mismatch(ram, ram_gib):
    """A message when RAM and RAM_GIB are both valid and set but size the guest
    differently (RAM_GIB must be RAM rounded up to whole GiB), else None.

    An error rather than a warning: `omvm run` (QEMU -m RAM) and `omvm virt`
    (libvirt RAM_GIB) would otherwise silently start the same guest with
    different RAM, and neither setting is clearly the one meant."""
    if ram in (None, "") or ram_gib in (None, ""):
        return None
    g, whole = parse_ram_gib(ram), parse_ram_gib_whole(ram_gib)
    if g is None or whole is None or ram_whole_gib(g) == whole:
        return None
    return (f"RAM={ram} and RAM_GIB={ram_gib} disagree ({ram} is {ram_whole_gib(g)} GiB): "
            "set one of them, or both to the same size")


# An explicit RAM below this is refused, not just warned about: no macOS guest
# boots in it, and it is almost always a size meant in GiB but read as MiB
# (RAM=16 is 16 MiB, as for QEMU's -m).
RAM_MIN_GIB = 1


def _not_size(label, value):
    return f"{label}={value} is not a size " + (
        "(16G, 16384M, or a number of MiB)" if label == "RAM" else "(a whole number of GiB)")


def _too_small(ram, g):
    hint = f": did you mean {ram}G?" if re.fullmatch(r"[0-9]+", str(ram)) else ""
    return (f"RAM={ram} is {g * 1024:g} MiB, below {RAM_MIN_GIB} GiB (a bare number is MiB, as QEMU's -m "
            f"reads it){hint} macOS needs at least {RAM_FLOOR_GIB} GiB")


def resolve_reason(cpus, ram, ram_gib, mem_kib, ncpu):
    """(size, None) or (None, why): resolve, with the reason it failed."""
    dcpu, dram = default_size(mem_kib, ncpu)
    c = dcpu
    if cpus not in (None, ""):
        c = parse_cpus(cpus)
        if c is None:
            return None, f"CPUS={cpus} is not a positive number of vCPUs"
    if ram not in (None, ""):
        g = parse_ram_gib(ram)
        if g is None:
            return None, _not_size("RAM", ram)
        if g < RAM_MIN_GIB:
            return None, _too_small(ram, g)
        if ram_gib not in (None, ""):
            whole = parse_ram_gib_whole(ram_gib)
            if whole is None:
                return None, _not_size("RAM_GIB", ram_gib)
        else:
            whole = ram_whole_gib(g)
        mismatch = ram_mismatch(ram, ram_gib)
        if mismatch:
            return None, mismatch
        return (c, str(ram), whole), None
    if ram_gib not in (None, ""):
        whole = parse_ram_gib_whole(ram_gib)
        if whole is None:
            return None, _not_size("RAM_GIB", ram_gib)
        return (c, f"{whole}G", whole), None
    return (c, f"{dram}G", dram), None


def resolve(cpus, ram, ram_gib, mem_kib, ncpu):
    """(cpus, ram_for_qemu, ram_gib) from explicit settings ("" = unset) and the
    host default, or None when a setting is not a size, RAM is below
    RAM_MIN_GIB, or RAM and RAM_GIB disagree (ram_mismatch)."""
    return resolve_reason(cpus, ram, ram_gib, mem_kib, ncpu)[0]


def warnings(cpus, ram, mem_kib, ncpu, ram_gib=None):
    """Messages for explicit overrides larger than the host (empty if they fit)."""
    out = []
    if cpus not in (None, ""):
        c = parse_cpus(cpus)
        if c is None:
            out.append(f"CPUS={cpus} is not a positive number of vCPUs")
        elif ncpu and c > ncpu:
            out.append(f"CPUS={cpus} is more than this host's {ncpu} CPUs: "
                       f"the guest will overcommit the host (default here: {default_cpus(ncpu)})")
    for label, value in (("RAM", ram), ("RAM_GIB", ram_gib)):
        if value in (None, ""):
            continue
        g = parse_ram_gib(value) if label == "RAM" else parse_ram_gib_whole(value)
        if g is None:
            out.append(_not_size(label, value))
        elif label == "RAM" and g < RAM_MIN_GIB:
            out.append(_too_small(value, g))
        elif g < RAM_FLOOR_GIB:
            out.append(f"{label}={value} is below the {RAM_FLOOR_GIB} GiB macOS needs: it may not boot")
        elif mem_kib and g * KIB_PER_GIB > mem_kib:
            out.append(f"{label}={value} is more than this host's {mem_kib / KIB_PER_GIB:.1f} GiB: "
                       f"the host may run out of memory (default here: {default_ram_gib(mem_kib)} GiB)")
    mismatch = ram_mismatch(ram, ram_gib)
    if mismatch:
        out.append(mismatch)
    if ram in (None, "") and ram_gib in (None, "") and default_ram_gib(mem_kib) < RAM_FLOOR_GIB:
        out.append(f"this host's {mem_kib / KIB_PER_GIB:.1f} GiB leaves a guest {default_ram_gib(mem_kib)} GiB, "
                   f"below the {RAM_FLOOR_GIB} GiB macOS needs: it may not boot")
    return out


def main(argv):
    meminfo, ncpu, rest = "/proc/meminfo", None, []
    it = iter(argv[1:])
    for a in it:
        if a == "--meminfo":
            meminfo = next(it, meminfo)
        elif a == "--cpus":
            ncpu = parse_cpus(next(it, ""))
            if ncpu is None:
                print("vm-size.py: --cpus needs a positive number", file=sys.stderr)
                return 64
        else:
            rest.append(a)
    mem_kib = host_mem_kib(meminfo)
    ncpu = ncpu or host_cpus()
    if argv[:1] == ["defaults"] and not rest:
        print(*default_size(mem_kib, ncpu))
        return 0
    if argv[:1] == ["resolve"] and len(rest) <= 3:
        rest += [""] * (3 - len(rest))
        size, why = resolve_reason(rest[0], rest[1], rest[2], mem_kib, ncpu)
        if size is None:
            print(f"vm-size.py: {why}", file=sys.stderr)
            return 1
        print(*size)
        return 0
    if argv[:1] == ["check"] and len(rest) <= 3:
        rest += [""] * (3 - len(rest))
        for msg in warnings(rest[0], rest[1], mem_kib, ncpu, rest[2]):
            print(msg)
        return 0
    print(__doc__.strip().split("\n\n")[1], file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
