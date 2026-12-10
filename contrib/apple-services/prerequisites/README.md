# Identity source prerequisites

This directory supplies the missing QEMU development source beneath the
incremental identity patches and names the kernel base the SEP export patch
applies to. The patches change source only. They contain no machine data,
runtime configuration, compiled objects or activation commands.

## Linux SEP

The kernel base is [`omacom/linux-aurora`](https://github.com/omacom/linux-aurora)
branch `integration/aurora-7.3` at
`13297cb490f2f46f67ad17c74886578ffd456371`. That base already carries the
whole SEP driver stack (`drivers/soc/apple/` `der.rs`, `keybag.rs`,
`profile.rs`, `sep.rs`, `shim.rs`, `sks.rs`, `xart_guard.rs`, `bio.rs`,
`sbio.rs`, `refkey.rs`, `shim.h`, `store_shim.c`), so there is no Linux
prerequisite patch any more. Apply only
`../patches/identity-20261110/linux-sep-export/export-attestation.patch`
there, after checking the five input hashes in
`../patches/identity-20261110/linux-sep-export/baseline-sha256.json` and
running `git apply --check`. The result reproduces the 7 relevant source/tool
files recorded under `linux_sep_export` in [provenance.json](provenance.json).

The patch is generated from the kernel, not maintained by hand: it is
`git diff` from the base above to linux-aurora commit
`a0e14f3750e9cf1c563eb3e16d5d4a75d570dba8` (the head of the packager's branch
`feat/apple-sep-attestation`, recorded as `source_commit`). That commit is
local and unpublished: it is not on `omacom/linux-aurora` or any public fork,
so it cannot be fetched from the recorded repository (`source_commit_public`
is false in [provenance.json](provenance.json)). The public base plus the
patch is the reproducible source; the comparison with the source commit is
the packager's record. Preserve the per-file `GPL-2.0-only OR MIT` notices and
attribution from the kernel checkout.

The patch adds `SEP_BIO_EXPORT_ATTESTATION` (`0x11`, `0x9050b111`) and
`SEP_BIO_SYSTEM_PUBLIC_KEY` (`0x12`, `0xd010b112`) and the
`aurora-sep-export-attestation` tool. Both ioctls work on every Mac the SEP
driver binds to. The export uses the machine ref-key the driver has already
loaded and returns `ENOKEY` when none is loaded; the base kernel loads or
creates that key at Touch ID activation. The base creates it without an
attestation ACL, and whether the enclave attests such a key is unverified:
an enclave refusal is `EIO`. The
[export README](../patches/identity-20261110/linux-sep-export/README.md)
has the details.

The source files contain no captured values. That source-publication check is
not a claim that running this code is private or suitable for production.
Review the diagnostic logging and the base kernel's `xart_guard` policy
before any deployment.

These are the identity source prerequisites only. macOS guests also need the
two KVM features from the linux-aurora branches `feat/kvm-nisv-emulation` and
`feat/kvm-apple-pauth`, which are per-VM capabilities
(`KVM_CAP_ARM_NISV_LDST`, `0x1000`, and `KVM_CAP_ARM_APPLE_PAUTH`, `0x1001`) that QEMU's
`vmapple` machine enables; they are not in the 7.3 base. omvm builds no
kernel; see the repository [README "Kernel"](../../../README.md#kernel) and
[licensing notes](../../../LICENSING.md).

## QEMU

The recorded `760d1d0d29b07341409825eb55e760a52fd7d58f` revision is a local
integration result. Reconstruct its source from
[`steelbrain/qemu-reims-vgpu`](https://github.com/steelbrain/qemu-reims-vgpu)
commit `1b41f5f5db4d1067d023973b9bd74c7b341e0d28`, then apply the existing omvm
`patches/graphics/qemu/0001` through `0007` in order and
`patches/usb/0001-hw-usb-hcd-xhci-IOC-event-after-a-short-packet.patch`; these
two series paths are relative to the omvm repository root
([`../../../patches/`](../../../patches/)), not to this directory. The exact
filenames are recorded in [provenance.json](provenance.json) under
`qemu_public_base` (`patches_root`: repository root). All 30
touched files were checked against the recorded local integration revision.
The source result is reproducible without reproducing Git author metadata.

Then apply, in order (paths below are relative to this directory):

1. `qemu-identity-prerequisites.patch` from this directory.
2. `../patches/identity-20261110/cfg-host-identity.patch`.
3. `../patches/identity-20261110/qemu-aes-command-context.patch`.
4. `../patches/identity-20261110/virtio-qmp-backend-features.patch`.

Copy the preserved source snapshots into their QEMU destinations:

| Overlay source under `patches/identity-20261110/` | QEMU destination |
| --- | --- |
| `apple-identity.c` | `hw/vmapple/apple-identity.c` |
| `apple-identity.h` | `include/hw/vmapple/apple-identity.h` |
| `dma-mailbox.c` | `hw/vmapple/dma-mailbox.c` |
| `dma-mailbox.h` | `include/hw/vmapple/dma-mailbox.h` |
| `vmapple.c` | `hw/vmapple/vmapple.c` |
| `apple-fairplay.c` | `hw/vmapple/apple-fairplay.c` |

For the Linux backend, finish by applying
`../patches/standalone-fairplay/qemu-ofr2-completion.patch` in the QEMU checkout.
The prerequisite supplies the missing Kconfig/Meson wiring and earlier MLB
register support; the incremental host-register patch then applies exactly.
QEMU source remains GPL-2.0-or-later with existing notices preserved.

## Checks and limits

The checks below describe the source-preservation checkpoint. The
[validation record](../../../docs/apple-services.md#validation-record) also
records a fresh QEMU configure and a `ninja -n` dry-run build graph, but that
run was on 2026-11-14 at checkpoint `fd4794f`. It predates the 2026-12-08
rewrite of this patch's Kconfig and meson hunks (`depends on GNUTLS`,
`select VMAPPLE_IDENTITY if GNUTLS` and the `VMAPPLE_DMA_MAILBOX` and
`VMAPPLE_FAIRPLAY` symbols), so it does not cover the published chain: the
current Kconfig and meson text has not been through a configure.
`provenance.json` records this as `qemu_fresh_configure_current_chain`, not
performed. Full compilation, dependency rebuilds and runtime acceptance
remain separate.

The QEMU prerequisite patch applies to its exact baseline. The SEP export
patch applies to the 7.3 base, whose five input files match the recorded
baseline hashes, and reconstructs the source commit's files.
The complete QEMU source chain matches the preserved implementation before the
separate OFR2 extension. Seven QEMU C files pass syntax checks with the existing
configured compiler flags. Six also passed `-Werror` at packaging time, when
the preserved identity snapshot still had zero-length-array initializer,
parentheses, diagnostic format and unused-variable warnings. On 2026-12-08 the
revised `apple-identity.c`, `vmapple.c` and `dma-mailbox.c` compiled with
`-Werror` against the reconstructed tree. `qemu-identity-prerequisites.patch`
makes `VMAPPLE_IDENTITY` depend on gnutls (`select VMAPPLE_IDENTITY if GNUTLS`
in Kconfig, `when: [gnutls, 'CONFIG_VMAPPLE_IDENTITY']` in meson), so vmapple
still configures without gnutls; the identity device is then not built, and
the revised `vmapple.c` refuses `identity=on` with an error instead of
aborting. `dma-mailbox.c` and `apple-fairplay.c` build under their own
`VMAPPLE_DMA_MAILBOX` and `VMAPPLE_FAIRPLAY` symbols, which `VMAPPLE` implies:
a default build has both, and a `--without-default-devices` build leaves them
out unless its device config enables them (`OMVM_MAILBOX=1` then fails with
an error). That `--without-default-devices` behaviour follows from the Kconfig
text and was not built. Like upstream's `VMAPPLE_VIRTIO_BLK`, the new
`VMAPPLE_IDENTITY` and `VMAPPLE_FAIRPLAY` symbols register virtio-pci devices
without `depends on VIRTIO_PCI`, and `VMAPPLE` only implies `PCI_DEVICES`.
`VMAPPLE` selects `VMAPPLE_IDENTITY` whenever gnutls is found and implies
`VMAPPLE_FAIRPLAY`, so any device config with `CONFIG_VMAPPLE=y` and without
`VIRTIO_PCI` is expected to fail at link, not only one that enables these
symbols by hand; such a config must enable `VIRTIO_PCI`, as vmapple's own
virtio-blk already requires. No such config was built. The AES
command-context corrections are off unless
`-global apple-aes.x-command-context=on` is given; with it off, `aes.c`
produces upstream's cipher output.

The SEP export patch was regenerated on 2026-12-10 for the kernel 7.3
resync and checked by applying it to the base and comparing every resulting
file with the source commit. It was not compiled here, and the kernel
branch's build, KUnit and hardware rows are still pending; no Rust check
covers the published bytes. For the published QEMU chain, no configure, dry-run
build graph, full compile/link, guest run, hardware operation or reboot was
performed; the 2026-11-14 configure and dry run in the validation record
covered checkpoint `fd4794f` only. Source reconstruction is distinct from
those integration checks.

Unrelated KVM/PAC changes, display/power experiments, unreferenced driver drafts,
scratch copies and local toolchain settings are excluded from this directory.
