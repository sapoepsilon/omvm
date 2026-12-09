#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Print a libvirt (qemu:///session) domain for an omvm macOS guest, so it can be
started, stopped and viewed from virt-manager / virsh.

    libvirt-domain.py NAME VMDIR QEMU_BIN FIRMWARE ECID SSH_PORT [CPUS] [RAM_GIB]

VMDIR holds disk.img, aux.img.trimmed (and vm.json), plus optional switch files:
guest_major (e.g. 27; docs/graphics.md "macOS 27 updates"), apple_vendor_cap and
apple_services (the experimental Apple services below; off without it), and
mac_wifi0 / mac_wifi0.source (the NIC's MAC and where it came from; see
_resolve_mac: an owner's pin wins, an auto-chosen one follows the tier).

It only prints the domain: it writes into VMDIR (the MAC record) only when
OMVM_RECORD_MAC=1, which `omvm virt` sets (and undoes if `virsh define` fails).
OMVM_CFG_MAC_WIFI0=0 leaves out -global vmapple-cfg.mac-wifi0 (see there).
The vmapple machine and its devices are not modelled by libvirt, so they are
passed as QEMU arguments; libvirt owns the lifecycle, memory (memfd, shared),
vCPUs and the monitor. This prints the base remote/VNC XML; `omvm virt` converts
fresh desktop VMs to `local` mode (Wayland window + Wayland ICD) via
`libvirt-mode.py` by default unless `remote` mode is requested.
"""
import json, os, re, sys, uuid
from xml.sax.saxutils import escape, quoteattr

name, vmdir, qemu, fw, ecid, ssh_port = sys.argv[1:7]
if len(sys.argv) > 8:
    cpus, ram = sys.argv[7], sys.argv[8]
else:
    # No size given: the same host-derived default `omvm virt` uses (vm-size.py
    # explains it), never a fixed size that only a large host can afford.
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        "omvm_vm_size", os.path.join(os.path.dirname(os.path.abspath(__file__)), "vm-size.py"))
    _vm_size = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_vm_size)
    _cpus, _ram = _vm_size.default_size(_vm_size.host_mem_kib(), _vm_size.host_cpus())
    cpus = sys.argv[7] if len(sys.argv) > 7 else str(_cpus)
    ram = str(_ram)
# The same rule as omvm's valid_name: the name is also a path component, a
# systemd instance and a QEMU stream name, so refuse anything else outright.
if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
    sys.exit(f"libvirt-domain.py: invalid VM name {name!r} (letters, digits, '_' and '-', at most 32)")
for label, value in (("SSH_PORT", ssh_port), ("CPUS", cpus), ("RAM_GIB", ram)):
    if not re.fullmatch(r"[1-9][0-9]{0,4}", value):
        sys.exit(f"libvirt-domain.py: {label} must be a positive number, not {value!r}")
if int(ssh_port) > 65535:
    sys.exit(f"libvirt-domain.py: SSH_PORT must be 1-65535, not {ssh_port!r}")
qdir = os.path.dirname(qemu)
home = os.path.expanduser("~")
# macOS 27 guests (VMDIR/guest_major holds 27 or more): their virtio transport
# loops forever on QEMU's descending PCI capability list, so the disks, network
# and sound link their capabilities in address order (QEMU patches 0006, 0007).
try:
    major = int(open(f"{vmdir}/guest_major").read().strip() or 0)
except (OSError, ValueError):
    major = 0
asc = major >= 27
# Apple's vendor capability (VMDIR/apple_vendor_cap) also reorders, but it says
# "transport encryption disabled": only for images installed with it, never for a
# 26 image updated to 27 (its data-protected files become unreadable).
vcap = ",apple-vendor-cap=on" if os.path.exists(f"{vmdir}/apple_vendor_cap") else ""
blk = vcap or (",ascending-capabilities=on" if asc else "")
virtio_asc = ",x-ascending-capabilities=on" if asc else ""
# The Vulkan driver reims-vgpu renders with: omvm passes the configured one
# (OMVM_VK_ICD, or the VM's current one); the packaged Mesa otherwise.
icd = os.environ.get("VK_DRIVER_FILES") or "/usr/share/vulkan/icd.d/asahi_icd.aarch64.json"
aux, disk = f"{vmdir}/aux.img.trimmed", f"{vmdir}/disk.img"
# Stable libvirt UUID per VM name.
dom_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"omvm:{name}")

_MAC_RE = re.compile(r"^(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")


def _valid_mac(value):
    """A unicast, non-zero MAC (aa:bb:cc:dd:ee:ff). A multicast one (low bit of
    the first octet set) can't be a NIC's address."""
    if not isinstance(value, str) or not _MAC_RE.fullmatch(value.strip()):
        return False
    octets = [int(o, 16) for o in value.strip().split(":")]
    return not (octets[0] & 1) and any(octets)


MAC_SOURCES = ("user", "legacy", "derived", "vm.json")


def _vm_json_mac(vm_dir):
    """The first valid non-QEMU (non-52:54:00) MAC in VMDIR/vm.json, or None."""
    try:
        data = json.load(open(os.path.join(vm_dir, "vm.json")))
    except (OSError, ValueError):
        return None
    candidates = []
    if isinstance(data, dict):
        nets = data.get("networks")
        if isinstance(nets, list):
            for entry in nets:
                if isinstance(entry, dict):
                    candidates.extend((entry.get("mac"), entry.get("macAddress")))
        candidates.extend((data.get("mac_wifi0"), data.get("mac"), data.get("macAddress")))
    for cand in candidates:
        if _valid_mac(cand) and not cand.strip().lower().startswith("52:54:00:"):
            return cand.strip().lower()
    return None


def _resolve_mac(vm_dir, vm_uuid, from_vm_json, keep=""):
    """(mac, source, persist): the stable MAC shared by virtio-net-pci and
    vmapple-cfg.mac-wifi0, and where it came from.

    VMDIR/mac_wifi0 holds the MAC, VMDIR/mac_wifi0.source where it came from:
      user     the owner's pin (a mac_wifi0 without a .source file is one too,
               as are those written before the .source file existed)
      legacy   the MAC an existing definition had, kept on its first redefine
               (e.g. QEMU's 52:54:00 one from before the a2: scheme)
      derived  rule 3 below
      vm.json  rule 2 below
    user and legacy are pins, used as written in either tier. derived and
    vm.json are only a record: they are worked out again on every definition,
    so a tier switch follows the rules below in both directions. A mac_wifi0
    recorded as derived / vm.json that differs from the MAC recorded with it
    (or, in a one-line record from before, is neither rule's value) was
    written by hand: it is the owner's pin too, even when it equals the other
    rule's MAC, and its .source is rewritten to user.

    Priority:
      1. A pin (user / legacy) in VMDIR/mac_wifi0, if it holds a valid unicast MAC.
      2. keep (OMVM_KEEP_MAC, from `omvm virt`: the MAC of the existing definition
         of a VM that has no mac_wifi0 yet): kept as it is. Recorded as derived or
         vm.json when it is what that rule gives, else as a legacy pin.
      3. apple-services tier only (from_vm_json): the first valid non-QEMU
         (non-52:54:00) MAC in VMDIR/vm.json, the VM's own identity file. Never
         in basic tier, which carries no identity values.
      4. A deterministic locally administered unicast MAC, a2:<first 5 bytes of
         the domain UUID> (the UUID is per VM name, so clones differ).

    persist: whether VMDIR/mac_wifi0 (+ .source) should be written. The caller
    writes them only once the domain XML is complete, never on a run that stops
    with an error; `omvm virt` puts the old ones back if `virsh define` fails.
    """
    mac_path = os.path.join(vm_dir, "mac_wifi0")
    derived = "a2:%02x:%02x:%02x:%02x:%02x" % tuple(vm_uuid.bytes[:5])
    try:
        raw = open(mac_path).read().strip()
    except OSError:
        raw = None
    # .source: the source on its first line; for derived / vm.json, the MAC the
    # rule gave when it was recorded on the second (absent in older records).
    try:
        src_lines = open(mac_path + ".source").read().split("\n")
    except OSError:
        src_lines = None
    source = recorded = None
    if src_lines is not None:
        source = src_lines[0].strip()
        rest = [l.strip() for l in src_lines[1:] if l.strip()]
        if source not in MAC_SOURCES or len(rest) > 1 or (rest and source not in ("derived", "vm.json")):
            sys.exit(f"libvirt-domain.py: {mac_path}.source must be one of {', '.join(MAC_SOURCES)} "
                     f"(derived / vm.json may add the recorded MAC on a second line): {''.join(src_lines).strip()!r}")
        recorded = rest[0].lower() if rest else None
    json_mac = _vm_json_mac(vm_dir)
    if raw is not None and source in (None, "user", "legacy"):
        if _valid_mac(raw):
            return raw.lower(), source or "user", False
        sys.exit(f"libvirt-domain.py: {mac_path} is not a unicast MAC (aa:bb:cc:dd:ee:ff): {raw!r}")
    if raw is not None and recorded is not None and raw.lower() != recorded:
        # The record says which MAC its rule gave, and mac_wifi0 is no longer
        # that one: the owner wrote it, even when it happens to be the other
        # rule's MAC (vm.json's MAC written into a derived record is the most
        # likely pin anyone writes). Their MAC wins, as a user pin.
        if not _valid_mac(raw):
            sys.exit(f"libvirt-domain.py: {mac_path} is not a unicast MAC (aa:bb:cc:dd:ee:ff): {raw!r}")
        print(f"libvirt-domain.py: {mac_path} ({raw.lower()}) is not the recorded {source} MAC ({recorded}); "
              f"keeping it as the owner's pin ({mac_path}.source = user)", file=sys.stderr)
        return raw.lower(), "user", True
    if raw is not None and raw.lower() not in (derived, json_mac):
        if not _valid_mac(raw):
            sys.exit(f"libvirt-domain.py: {mac_path} is not a unicast MAC (aa:bb:cc:dd:ee:ff): {raw!r}")
        if recorded is not None and raw.lower() == recorded:
            # Untouched since it was recorded, but its rule now gives another
            # MAC (vm.json's MAC changed, or the VM was renamed, which changes
            # the derived one). An automatic MAC follows its rule: it is never
            # turned into a permanent pin behind the owner's back.
            print(f"libvirt-domain.py: {mac_path} ({raw.lower()}) was the {source} MAC, which has changed "
                  f"since: following the rules again (to keep the old one, write user to {mac_path}.source)",
                  file=sys.stderr)
            raw = None
        else:
            # Recorded as automatic, but no rule gives it and it is not what
            # was recorded (or an older record does not say): the owner edited
            # mac_wifi0 and left the old .source. Their MAC wins, as a user pin.
            print(f"libvirt-domain.py: {mac_path} ({raw.lower()}) is not the {source} MAC; "
                  f"keeping it as the owner's pin ({mac_path}.source = user)", file=sys.stderr)
            return raw.lower(), "user", True
    if raw is None and keep:
        if not _valid_mac(keep):
            sys.exit(f"libvirt-domain.py: OMVM_KEEP_MAC is not a unicast MAC: {keep!r}")
        keep = keep.strip().lower()
        # Recorded under a rule only when this tier's rule gives that MAC;
        # otherwise a later redefine would follow the rule away from it.
        if from_vm_json and json_mac:
            if keep == json_mac:
                return keep, "vm.json", True
        elif keep == derived:
            return keep, "derived", True
        return keep, "legacy", True

    if from_vm_json and json_mac:
        return json_mac, "vm.json", True
    return derived, "derived", True


xdg = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
AUDIODEV = f"pipewire,id=snd0,out.stream-name={name},in.stream-name={name}"

# Profile tier (OMVM_TIER):
#   basic          (default) KVM vmapple, host-passthrough CPU, reims-vgpu /
#                  metal2vulkan / Honeykrisp GPU, NAT networking, USB input,
#                  PipeWire audio; ZERO SEP, UID1, FairPlay, or Apple identity
#                  devices, properties, or environment variables.
#   apple-services experimental opt-in Apple-services alpha tier
#                  (docs/apple-services.md): QEMU's identity device
#                  (identity=on, serial/mlb), AVP config mailbox, ID_* payload
#                  switches, optional FairPlay relay and SEP identity provider.
# The tier: OMVM_TIER (what `omvm virt` always passes) decides; without it,
# OMVM_APPLE_SERVICES=1|0, else VMDIR/apple_services (written by `omvm virt NAME
# --experimental-apple-services`). An OMVM_APPLE_SERVICES that contradicts an
# explicit OMVM_TIER is an error, not a silent winner.
_tier_env = os.environ.get("OMVM_TIER", "").strip()
if _tier_env and _tier_env not in ("basic", "apple-services"):
    sys.exit(f"libvirt-domain.py: invalid OMVM_TIER={_tier_env!r} (expected 'basic' or 'apple-services')")
_apple_env = os.environ.get("OMVM_APPLE_SERVICES", "").strip()
if _apple_env not in ("", "0", "1"):
    sys.exit(f"libvirt-domain.py: invalid OMVM_APPLE_SERVICES={_apple_env!r} (expected 0 or 1)")
if _tier_env and _apple_env and (_tier_env == "apple-services") != (_apple_env == "1"):
    sys.exit(f"libvirt-domain.py: OMVM_TIER={_tier_env} contradicts OMVM_APPLE_SERVICES={_apple_env}")
if _tier_env:
    tier = _tier_env
elif _apple_env:
    tier = "apple-services" if _apple_env == "1" else "basic"
else:
    tier = "apple-services" if os.path.exists(f"{vmdir}/apple_services") else "basic"
apple = tier == "apple-services"


def _is_identity_qemu(path):
    """The identity-enabled QEMU: the packaged one, OMVM_APPLE_QEMU wherever it
    is, or a binary whose own directory is named omvm-apple-services (as the
    path was given, or once resolved). Whole directory names only: a QEMU
    under some other directory that merely contains the name is not it."""
    real = os.path.realpath(path)
    known = {os.path.realpath("/usr/lib/omvm-apple-services/qemu-system-aarch64")}
    if os.environ.get("OMVM_APPLE_QEMU"):
        known.add(os.path.realpath(os.environ["OMVM_APPLE_QEMU"]))
    parents = {os.path.basename(os.path.dirname(p)) for p in (real, os.path.normpath(os.path.abspath(path)))}
    return real in known or "omvm-apple-services" in parents


if not apple and _is_identity_qemu(qemu):
    sys.exit("libvirt-domain.py: basic tier must not use identity QEMU (omvm-apple-services / OMVM_APPLE_QEMU); "
             "use qemu-vmapple or OMVM_TIER=apple-services")
# The reverse: apple-services emits identity=on, which plain qemu-vmapple has no
# property for, so such a domain would only fail when it starts. OMVM_OWNER_QEMU=1
# (what `omvm virt` passes when an explicit OMVM_QEMU / OMVM_QEMU27, the owner's
# own build, wins in this tier) accepts a QEMU at any path.
if apple and not _is_identity_qemu(qemu) and os.environ.get("OMVM_OWNER_QEMU", "0") != "1":
    sys.exit("libvirt-domain.py: apple-services tier needs the identity QEMU "
             "(/usr/lib/omvm-apple-services/qemu-system-aarch64 or OMVM_APPLE_QEMU), not " + qemu)
mac, _mac_source, _persist_mac = _resolve_mac(vmdir, dom_uuid, apple, os.environ.get("OMVM_KEEP_MAC", "").strip())
apple_machine = ",identity=on" if apple else ""

# The SysCfg serial and MLB Apple personalised this VM with, if known. Both are
# machine properties of the identity-enabled QEMU only (plain qemu-vmapple has
# neither property, and basic tier emits zero Apple identity arguments).
identity_args = ""
if apple:
    # Serial: at most 20, the limit omvm's valid_serial and share/qemu-v2.sh
    # apply too (a SysCfg serial is 10-12; vz-serial.py's are 10).
    for prop, fname, most in (("serial", "serial", 20), ("mlb", "mlb", 32)):
        path = os.path.join(vmdir, fname)
        if os.path.isfile(path):
            value = open(path).read().strip()
            # Appended to -machine: a comma would inject machine properties.
            if value and not re.fullmatch(r"[A-Z0-9]{1,%d}" % most, value):
                sys.exit(f"libvirt-domain.py: {path} must be A-Z and 0-9 only, at most {most}, not {value!r}")
            if value:
                identity_args += f",{prop}={value}"

# These are the VM's only copy of its disks, so no cache=unsafe here (that one
# drops guest flushes and belongs to throwaway vm-run overlays): writeback
# honours the guest's flushes. OMVM_DISK_CACHE overrides it (none, writethrough,
# directsync; unsafe only if you accept losing the disk on a host crash).
cache = os.environ.get("OMVM_DISK_CACHE", "writeback")
if cache not in ("writeback", "none", "writethrough", "directsync", "unsafe"):
    sys.exit(f"libvirt-domain.py: OMVM_DISK_CACHE={cache!r} is not a QEMU cache mode")
# vmapple opens each image twice: once as a pflash unit (the boot path and the
# backdoor disk interface read it there) and once behind virtio-blk. Two opens
# of one file in one QEMU conflict on QEMU's image locks, so locking stays off
# on the pflash opens only. The virtio-blk opens keep locking, which stops a
# second QEMU or a qemu-img from writing a disk this VM has open.
# OMVM_DISK_LOCKING=0 turns it off there too (the behaviour before 2026-11).
lock = "" if os.environ.get("OMVM_DISK_LOCKING", "1") != "0" else ",file.locking=off"
args = [
    "-machine", f"uuid={ecid},aux-ram-share=on{apple_machine}{identity_args}",
    "-L", f"{qdir}/qemu-bundle/usr/local/share/qemu",
    "-drive", f"if=pflash,format=raw,file.filename={aux},file.locking=off",
    "-drive", f"if=pflash,format=raw,file.filename={disk},file.locking=off",
    "-drive", f"if=none,format=raw,file.filename={aux}{lock},cache={cache},id=aux",
    "-device", f"vmapple-virtio-blk-pci,variant=aux,drive=aux,share-rw=on{blk}",
    "-drive", f"if=none,format=raw,file.filename={disk}{lock},cache={cache},id=root",
    "-device", f"vmapple-virtio-blk-pci,variant=root,drive=root,share-rw=on{blk}",
    "-netdev", f"user,id=net0,ipv6=off,hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
    "-device", f"virtio-net-pci,netdev=net0,mac={mac}{virtio_asc}",
    # libvirt runs QEMU with -nodefaults, which drops vmapple's default USB
    # keyboard and tablet: add them back.
    "-device", "qemu-xhci,id=omvm-usb",
    "-device", "usb-kbd,bus=omvm-usb.0",
    "-device", "usb-vmapple-tablet,bus=omvm-usb.0",
    # Sound: virtio-snd (macOS's AppleVirtIOSound, "Apple Virtual Sound Device")
    # on the host's PipeWire. Stream 0 is output (the guest's speakers), stream 1
    # input (its microphone, the host's default source).
    "-audiodev", AUDIODEV,
    "-device", f"virtio-sound-pci,audiodev=snd0,streams=2{virtio_asc}",
]
# vmapple-cfg.mac-wifi0: the Wi-Fi MAC macOS reads from the machine's config
# (guest-visible, unlike libvirt's view of the NIC), set to the NIC's MAC. A new
# VM gets it. A VM whose current definition never had it (defined before this
# argument existed) keeps QEMU's default on a redefine in either tier: `omvm
# virt` passes OMVM_CFG_MAC_WIFI0=0 then, so a redefine never changes the Wi-Fi
# MAC an existing guest (basic, or an already registered apple-services one)
# sees. Only an explicit switch from basic to apple-services adds it.
if os.environ.get("OMVM_CFG_MAC_WIFI0", "1") != "0":
    nic = args.index(f"virtio-net-pci,netdev=net0,mac={mac}{virtio_asc}")
    args[nic + 1:nic + 1] = ["-global", f"vmapple-cfg.mac-wifi0={mac}"]
# The paravirtual M2 scaler (106b:1a0b, reims-vgpu's scaler on the host GPU), which
# a guest's VideoToolbox would use for pixel transfers instead of a Metal compute
# fallback. Opt-in (OMVM_M2SCALER=1): the host side starts (kernels made on the M1
# Max), but a macOS 27.2 guest's kernel collection has no AppleM2ScalerParavirtDriver,
# so nothing binds it there (docs/graphics.md, "The M2 scaler").
if os.environ.get("OMVM_M2SCALER", "0") == "1":
    args += ["-device", "apple-m2scaler-pci"]
# Second NIC on a UDP socket, for kdp. A userspace UDP <-> TUN terminator (not
# shipped with omvm) bridges it to a TUN peer: kdp's LLDB transport is
# guest-initiated and the user-mode net0 cannot carry it. Opt-in (OMVM_KDP=1).
# The guest UART (0x20010000) is wired to serial_hd(0). Capturing it gives the
# AVPBooter and XNU panic text, which is otherwise only on a console we do not
# have. Opt-in (OMVM_SERIAL=/path/to/log).
if os.environ.get("OMVM_SERIAL"):
    args += ["-serial", f"file:{os.environ['OMVM_SERIAL']}"]
if os.environ.get("OMVM_KDP", "0") == "1":
    args += ["-netdev", "socket,id=net1,udp=127.0.0.1:42001,localaddr=127.0.0.1:42002",
             "-device", f"virtio-net-pci,netdev=net1,mac=52:54:00:c4:07:47{virtio_asc}"]
env = {
    "VK_DRIVER_FILES": icd,
    "REIMS_VGPU_WINDOW": "0",
    "REIMS_VGPU_MAX_REFRESH_HZ": "60",
    "REIMS_VGPU_DRAW_LOG_PATH": "off",
    # reims-vgpu's own error lines (a refused dispatch it skips, say) in the
    # domain's log; silent otherwise.
    "REIMS_VGPU_LOG": "error",
    "TMPDIR": f"{home}/.cache/reims-vgpu",
    "XDG_RUNTIME_DIR": xdg,   # the user's PipeWire socket, for sound
}
if apple:
    # Maps the AVP config DMA mailbox at 0x4ffff8. The identity device is
    # useless without it: the platform expert fetches the host key (the UDID)
    # through that mailbox, and IdentityService asserts on it and never queues.
    env["OMVM_MAILBOX"] = "1"
    # Identity-payload experiments (docs/identity-issuance.md). ID_SELFDESC
    # serves the 4/4 and 4/6 payload as a serialised message; the 4/3 shape and
    # 32-byte body are what the guest accepts.
    # (ID_BLEN64, ID_BO4 and ID_NB0 are gone: the identity device no longer
    # reads them; the shapes they selected are its only ones, or were invalid.)
    env.update({"ID_SELFDESC": "1", "ID_S3": "1"})
    for _k in ("ID_S3", "ID_SELFDESC"):
        if os.environ.get(_k):
            env[_k] = os.environ[_k]
    # The Linux FairPlay helper (docs/apple-helpers.md): once the root helpers
    # are installed, the libvirt gate starts omvm-fairplay@NAME and refuses a
    # managed domain without exactly this device. OMVM_FAIRPLAY=0 leaves it out.
    if os.environ.get("OMVM_FAIRPLAY", "") != "0" and (
            os.environ.get("OMVM_FAIRPLAY") == "1"
            or os.path.exists("/usr/local/libexec/omvm-apple-helpers")):
        args += ["-device", f"apple-fairplay-pci,relay-socket=/run/omvm-fairplay-managed-{name}/relay.sock"]
# Experimental real-SEP identity bridge, explicitly enabled in apple-services
# tier only. Never read or emitted in basic tier. Without a per-VM provider, an
# opted-in VM uses the host's (one SEP key and certificate chain serve every VM
# on the machine), which `omarchy-macos-vm apple-services import` writes to
# $XDG_CONFIG_HOME/omvm/apple-services/identity-provider.json.
vmdir_provider = os.path.join(vmdir, "identity-provider.json")
if apple:
    provider_file = vmdir_provider
    host_provider = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"),
                                 "omvm", "apple-services", "identity-provider.json")
    if not os.path.exists(provider_file) and os.path.exists(host_provider):
        provider_file = host_provider
    if os.path.exists(provider_file):
        with open(provider_file) as provider_stream:
            provider = json.load(provider_stream)
        expected = {"certificate_chain", "public_key", "trust_root", "socket"}
        if not isinstance(provider, dict) or set(provider) != expected:
            raise SystemExit("identity-provider.json must contain exactly four provider paths")
        for key, variable in (("certificate_chain", "OMVM_IDENTITY_CERT_CHAIN"),
                              ("public_key", "OMVM_IDENTITY_PUBLIC_KEY"),
                              ("trust_root", "OMVM_IDENTITY_TRUST_ROOT")):
            value = provider[key]
            if not isinstance(value, str) or not value:
                raise SystemExit("identity provider file paths must be nonempty strings")
            path = os.path.abspath(os.path.join(os.path.dirname(provider_file), value))
            if not os.path.isfile(path):
                raise SystemExit("identity provider file is missing: " + key)
            env[variable] = path
        endpoint = provider["socket"]
        if not isinstance(endpoint, str) or not endpoint.startswith("/") or len(endpoint.encode()) >= 108:
            raise SystemExit("identity provider socket must be a valid absolute Unix path")
        env["OMVM_IDENTITY_SIGNER"] = endpoint
elif _tier_env != "basic" and _apple_env != "0" and os.path.exists(vmdir_provider):
    sys.exit("libvirt-domain.py: VMDIR/identity-provider.json needs the experimental Apple services: "
             "omvm virt NAME --experimental-apple-services (or set OMVM_TIER=basic / remove the provider file)")



def _persist(vm_dir, mac_value, source):
    """Write VMDIR/mac_wifi0.source, then VMDIR/mac_wifi0, each atomically
    (temp file + rename). .source goes first: a mac_wifi0 left without its
    .source would read as the owner's pin, while a .source without mac_wifi0
    is simply worked out again. Any failure is an error, with .source put back
    as it was, so a half-written record never outlives this run."""
    src_path = os.path.join(vm_dir, "mac_wifi0.source")
    try:
        old_source = open(src_path).read()
    except FileNotFoundError:
        old_source = None
    except OSError as e:
        sys.exit(f"libvirt-domain.py: cannot read {src_path}: {e}")
    done = []
    try:
        # An automatic source records the MAC its rule gave, so a later
        # change of that rule is told apart from an owner's edit.
        src_text = f"{source}\n{mac_value}" if source in ("derived", "vm.json") else source
        for fname, value in (("mac_wifi0.source", src_text), ("mac_wifi0", mac_value)):
            dest = os.path.join(vm_dir, fname)
            tmp = f"{dest}.tmp.{os.getpid()}"
            try:
                with open(tmp, "w") as f:
                    f.write(value + "\n")
                os.replace(tmp, dest)
            finally:
                if os.path.lexists(tmp):
                    os.unlink(tmp)
            done.append(fname)
    except OSError as e:
        if done == ["mac_wifi0.source"]:
            try:
                if old_source is None:
                    os.unlink(src_path)
                else:
                    with open(src_path, "w") as f:
                        f.write(old_source)
            except OSError:
                pass
        sys.exit(f"libvirt-domain.py: cannot record the network MAC in {vm_dir}/mac_wifi0: {e}")


# Everything checked: record the chosen MAC and its source for the next
# definition (a derived / vm.json one is worked out again then), only when the
# caller asked (`omvm virt`, which puts the old record back if the define
# fails); any other caller just gets the XML and VMDIR is left alone.
if _persist_mac and os.environ.get("OMVM_RECORD_MAC") == "1" and os.path.isdir(vmdir):
    _persist(vmdir, mac, _mac_source)

x = lambda s: quoteattr(str(s))
t = lambda s: escape(str(s))   # element text
print(f"""<domain type='kvm' xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>
  <name>{t(name)}</name>
  <uuid>{dom_uuid}</uuid>
  <title>macOS ({t(name)})</title>
  <description>omvm macOS guest. SSH: omvm ssh {t(name)} (port {t(ssh_port)}).</description>
  <metadata><omvm xmlns='urn:omvm:domain:1'><tier>{t(tier)}</tier><vmdir>{t(vmdir)}</vmdir><ssh>{t(ssh_port)}</ssh></omvm></metadata>
  <memory unit='GiB'>{t(ram)}</memory>
  <memoryBacking><source type='memfd'/><access mode='shared'/></memoryBacking>
  <vcpu>{t(cpus)}</vcpu>
  <os>
    <type arch='aarch64' machine='vmapple'>hvm</type>
    <loader type='rom' readonly='yes'>{t(fw)}</loader>
  </os>
  <cpu mode='host-passthrough'/>
  <on_reboot>restart</on_reboot>
  <devices>
    <emulator>{t(qemu)}</emulator>
    <graphics type='vnc' autoport='yes' listen='127.0.0.1'><listen type='address' address='127.0.0.1'/></graphics>
    <video><model type='none'/></video>
    <memballoon model='none'/>
  </devices>
  <qemu:commandline>""")
for a in args:
    print(f"    <qemu:arg value={x(a)}/>")
for k, v in env.items():
    print(f"    <qemu:env name={x(k)} value={x(v)}/>")
print("""  </qemu:commandline>
</domain>""")
