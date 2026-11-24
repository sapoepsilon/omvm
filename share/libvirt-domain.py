#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Print a libvirt (qemu:///session) domain for an omvm macOS guest, so it can be
started, stopped and viewed from virt-manager / virsh.

    libvirt-domain.py NAME VMDIR QEMU_BIN FIRMWARE ECID SSH_PORT [CPUS] [RAM_GIB]

VMDIR holds disk.img, aux.img.trimmed (and vm.json), plus optional switch files:
guest_major (e.g. 27; docs/graphics.md "macOS 27 updates"), apple_vendor_cap and
apple_services (the experimental Apple services below; off without it).
The vmapple machine and its devices are not modelled by libvirt, so they are
passed as QEMU arguments; libvirt owns the lifecycle, memory (memfd, shared), vCPUs, the VNC console and the monitor.
"""
import json, os, re, sys, uuid
from xml.sax.saxutils import escape, quoteattr

name, vmdir, qemu, fw, ecid, ssh_port = sys.argv[1:7]
cpus = sys.argv[7] if len(sys.argv) > 7 else "8"
ram = sys.argv[8] if len(sys.argv) > 8 else "16"
# The same rule as omvm's valid_name: the name is also a path component, a
# systemd instance and a QEMU stream name, so refuse anything else outright.
if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
    sys.exit(f"libvirt-domain.py: invalid VM name {name!r} (letters, digits, '_' and '-', at most 32)")
for label, value in (("SSH_PORT", ssh_port), ("CPUS", cpus), ("RAM_GIB", ram)):
    if not re.fullmatch(r"[0-9]{1,5}", value):
        sys.exit(f"libvirt-domain.py: {label} must be a number, not {value!r}")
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
mac = "52:54:00:%02x:%02x:%02x" % tuple(dom_uuid.bytes[:3])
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
# Opt-in: OMVM_TIER=apple-services, OMVM_APPLE_SERVICES=1, or VMDIR/apple_services
# (written by `omvm virt NAME --experimental-apple-services`). Explicit
# OMVM_TIER=basic or OMVM_APPLE_SERVICES=0 always forces basic tier.
_tier_env = os.environ.get("OMVM_TIER", "").strip()
if _tier_env and _tier_env not in ("basic", "apple-services"):
    sys.exit(f"libvirt-domain.py: invalid OMVM_TIER={_tier_env!r} (expected 'basic' or 'apple-services')")
_apple_env = os.environ.get("OMVM_APPLE_SERVICES", "").strip()
if _tier_env == "basic" or _apple_env == "0":
    tier = "basic"
elif _tier_env == "apple-services" or _apple_env == "1" or os.path.exists(f"{vmdir}/apple_services"):
    tier = "apple-services"
else:
    tier = "basic"
apple = tier == "apple-services"
if not apple and "omvm-apple-services" in qemu:
    sys.exit("libvirt-domain.py: basic tier must not use identity QEMU (omvm-apple-services); "
             "use qemu-vmapple or OMVM_TIER=apple-services")
apple_machine = ",identity=on" if apple else ""

# The SysCfg serial and MLB Apple personalised this VM with, if known. Both are
# machine properties of the identity-enabled QEMU only (plain qemu-vmapple has
# neither property, and basic tier emits zero Apple identity arguments).
identity_args = ""
if apple:
    for prop, fname in (("serial", "serial"), ("mlb", "mlb")):
        path = os.path.join(vmdir, fname)
        if os.path.isfile(path):
            value = open(path).read().strip()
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
    env.update({"ID_SELFDESC": "1", "ID_S3": "1", "ID_BLEN64": "1", "ID_BO4": "1"})
    for _k in ("ID_BLEN64", "ID_S3", "ID_SELFDESC", "ID_NB0", "ID_BO4"):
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
