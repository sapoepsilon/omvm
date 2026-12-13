# Apple services: review and testing

This is the starting point for the experimental Linux-hosted Apple-services
work in omvm. It connects the preserved source, observed results, manual tests
and proposed upstream split.

**Current stage: owner testing and source review.** The existing development
installation has completed Apple Account sign-in, a two-way iMessage exchange,
and another exchange after a normal host reboot with automatic Linux helpers.
That is evidence for one installed configuration, not a clean build/install of
this branch or support for every Apple Silicon machine.

An opt-in [two-VM implementation](apple-services-concurrency.md) adds
transaction arbitration and separate launch reservations. Live two-guest cold
boots, correct slot accounting, third-slot refusal and a per-guest restart with
a running sibling passed. Overlapping fresh Apple Account requests also passed
in both guests, each with HTTP 200 and `cache_hit=false`. Messaging in both
guests and two-VM host-reboot recovery remain untested.

## Turning it on for a VM

By default `omvm` runs in the **basic tier** (`OMVM_TIER=basic`): KVM `vmapple`,
`host-passthrough` CPU, `reims-vgpu`/`metal2vulkan`/Honeykrisp GPU, NAT
networking, USB input, and PipeWire audio, using `qemu-vmapple` with zero SEP
signer, Apple certificate, `omvm-uid1-provider`, FairPlay helper, or
`OMVM_APPLE_QEMU` requirements.

The Apple-services alpha tier — QEMU's identity device (`identity=on`,
`serial=`, and `mlb=` when you put one in `VMDIR/mlb` yourself; omvm never
writes it), the AVP config mailbox (`OMVM_MAILBOX=1`), the `ID_*` payload
switches, `apple-fairplay-pci` and an `identity-provider.json` SEP provider — is
opt-in per VM. A VM's tier is its flag file `VMDIR/apple_services`:

    omvm virt NAME --experimental-apple-services      # or --tier apple-services; writes VMDIR/apple_services
    omvm virt NAME --no-experimental-apple-services   # or --tier basic; removes it
    omvm tier NAME apple-services|basic               # the same for a defined VM: stops it, redefines, starts it again

`OMVM_TIER` (environment or `gui.env`) only picks the tier of a VM `omvm virt`
defines for the first time, and of the throwaway guests of `omvm setup`, `run`
and `start NAME IMAGE`, which have no VM directory. It never changes an existing
VM's tier, and an invalid value stops every command instead of falling back.
`omvm gui` always runs the basic tier and says so.

**Per model.** Which Macs may use the tier is in
`share/apple-services-support.json`, keyed by the device tree's first
`compatible` entry: `supported`, `experimental` or `unsupported` (the default).
Today only the 14-inch MacBook Pro with M1 Max (J314c, `apple,j314c`) is
listed, as `experimental`: the UID1 AES provider is written for its T6001 AES
resources, and the SEP signer and FairPlay helpers have only been verified
there. On an unsupported board `omvm virt --tier apple-services`, `omvm setup
--tier apple-services`, `omvm tier NAME apple-services`, `omvm start NAME` of a
VM whose definition has `identity=on` (also one defined before the gate
existed), the root helpers (`omvm-apple-helpers provider`, the installer) and
the GUI's SEP card refuse with "not available on this Mac yet" and point back
to the basic tier. There is no override.

On linux-aurora 7.3 the kernel side is: the in-tree SEP driver plus the
`SEP_BIO_EXPORT_ATTESTATION` (0x11) and `SEP_BIO_SYSTEM_PUBLIC_KEY` (0x12)
ioctls (`feat/apple-sep-attestation`), and the in-tree AES device node with its
interrupt. 7.3's own AES driver (`apple-sio-aes-crypto`) does software keys
only and binds that node by default; `omvm-apple-helpers provider` reserves the
device for `omvm-uid1-provider` (`driver_override`), unbinds the in-tree driver
and then loads the provider, which still supplies the UID1-derived key that 7.3
does not. The helpers' other actions (`serve`, `ready`, `gate`,
`enroll`) don't check the board themselves; they exist only where the installer,
which does, put them.

An opted-in VM runs the identity-enabled QEMU at
`/usr/lib/omvm-apple-services/qemu-system-aarch64` (`OMVM_APPLE_QEMU`;
`qemu-vmapple` has no identity/FairPlay patches), gets the
`apple-fairplay-pci,relay-socket=/run/omvm-fairplay-managed-NAME/relay.sock`
device once the root helpers are installed (`OMVM_FAIRPLAY=0` leaves it out),
and, without its own `VMDIR/identity-provider.json`, uses the host's
`$XDG_CONFIG_HOME/omvm/apple-services/identity-provider.json`: one SEP key and
Apple-issued chain serve every VM on the Mac, while each VM keeps its own
FairPlay identifier (its IOPlatformUUID) and checkpoint.

On a fresh Omarchy install, the per-owner prerequisites (SEP keybag and
ref-key, certificate chain, reviewed provider/backend builds, Apple asset
cache, AES m1n1 image, that QEMU) come from another Linux install on the same
Mac: `omarchy-macos-vm apple-services import old-root|SRC`, then
`omarchy-macos-vm apple-services enable` per VM (omarchy-mac-pkgs
`omarchy-macos-vm/README.md`). They cannot ship in a package. A later
`linux-aurora`, `omvm-uid1-provider` or omvm update needs no other install:
omvm's pacman hook copies the new helpers over the installed ones and re-pins
the UID1 module to the one the `omvm-uid1-provider` package now installs (`sudo /usr/lib/omvm/share/install-apple-helpers.py
--refresh` by hand; [helper guide](apple-helpers.md#kernel-and-omvm-updates)).

A **factory-model restore** (the restore image's own `VZMacHardwareModel`,
DataRepresentationVersion 2, with its native serial) is supported in **both
tiers** and is not, by itself, enough for Apple Account sign-in. Make one with
`omarchy-macos-vm-restore run --hardware-model factory` (omarchy-mac-installer),
which writes the serial to the bundle's `guest/serial`.

Under QEMU a v2 guest has no Virtualization.framework keystore, so its data
volume stays unencrypted and its kernel panics with "unencrypted data volume is
not allowed", with or without the identity device. Booting it needs Apple's
vendor capability on both disks (`apple-vendor-cap=on`, transport encryption
off, implemented in basic-tier `qemu-vmapple` by
`patches/graphics/qemu/0004`):

- **Basic tier (`OMVM_TIER=basic`, default):** `omvm virt` writes
  `VMDIR/apple_vendor_cap` for a new v2 VM (and `omac init` copies it to a
  clone), and `omvm setup` / `run` / `start` wrap their basic-tier QEMU
  (`QEMU_BIN` if set, else an upstream qemu-fleet build, else `qemu-vmapple`)
  with [`share/qemu-v2.sh`](../share/qemu-v2.sh) (`OMVM_V2_IDENTITY=0`) to add
  only `apple-vendor-cap=on`; `omvm gui` does the same on its default stack and
  refuses a v2 guest on the out-of-process stack (`OMVM_GFX_STACK`), whose QEMU
  lacks the capability. No `OMVM_APPLE_QEMU`, `identity=on`, `serial=`,
  `OMVM_MAILBOX`, SEP signer, or UID1 helper is required or emitted.
- **Apple-services tier (`OMVM_TIER=apple-services` / `--experimental-apple-services`):**
  in addition to `apple-vendor-cap=on`, `omvm virt` records `VMDIR/serial` (from
  `guest/serial` or derived from the ECID via [`share/vz-serial.py`](../share/vz-serial.py)),
  selects `OMVM_APPLE_QEMU`, and emits `identity=on,serial=...`, `OMVM_MAILBOX=1`,
  `ID_*`, and the optional SEP/FairPlay configuration; `omvm setup --tier apple-services`
  runs [`share/qemu-v2.sh`](../share/qemu-v2.sh) with `OMVM_V2_IDENTITY=1`.

Never add `apple-vendor-cap=on` to a legacy (v1) guest that already booted
without it (its data-protected files become unreadable). omvm decides v1 or v2
from the bundle's `guest/vm.json` whenever there is one (a stray `guest/serial`
doesn't make a v1 bundle v2), and stops on a `vm.json` it can't read rather
than guess.

Tested 2026-11-21 on Omarchy Dev: a fresh 26.4 (25E246) factory restore,
`VirtualMac2,1` with its native serial, its own enrolled FairPlay helper
(READY), provisions anisette (non-empty `adi.pb`) and passes `VMHostBAASigning`,
but a fake `@example.com` sign-in still gets HTTP 403 at fetchAuthMode
(`AKAuthenticationError -7029`), the same as the forced v1 guest. The hardware
model and the serial are therefore not the cause of the 403.

A VM whose libvirt definition already has `identity=on` (defined before this
was opt-in) keeps it: on a board the support table lists, its next `omvm virt
NAME` writes the flag file for it; on any other board that redefine (and `omvm
start NAME`) stops with the unsupported-board error, and `omvm virt NAME --tier basic` turns it into a basic VM. The
root admission gate of the [Linux helpers](apple-helpers.md) runs only once those
helpers are installed; it sees every vmapple guest, so the guest limit also
covers VMs outside `$OMVM_IMAGES`.

## Next steps

1. Run the [manual checklist](apple-services-testing.md) on the existing lab.
   Begin with the desktop and messaging checks; retain the current account.
2. Record pass/fail results against the source revision and installed build.
   Keep raw logs, account details and machine state private.
3. Reconstruct and build the published source in separate checkouts, close the
   installation and runtime-policy gaps below, then test the resulting artifacts
   in a planned maintenance session with matched rollback state.
4. Prepare narrow changes for the destinations in the
   [upstream plan](apple-services-upstream.md). Complete manual testing before
   sending upstream changes. This branch is a review checkpoint, not a release.

## Status

| Capability | Existing development installation | Published-source acceptance |
| --- | --- | --- |
| Apple Account | Authenticated account and fresh service request observed | Fresh build/install not yet tested |
| iMessage | Outbound delivery and a new inbound reply observed | Owner manual pass pending |
| Normal host reboot | Shared Linux helpers auto-started; normal guest launch started its FairPlay helper; fresh messaging recovered | Owner manual pass and fresh-build reproduction pending |
| No Mac helper at runtime | Local Linux SEP/FairPlay sockets used | Verify installed artifacts/endpoints in each test |
| Two concurrent guests | Two live guests/helpers, third-slot refusal and overlapping uncached Apple Account requests passed | New helper binaries built and installed; simultaneous first-time sign-in, live AES contention, messaging in both guests and two-VM host reboot untested |
| Keychain / Contact Key Verification | Encrypted-data trust unresolved; work deferred | Not supported by current acceptance claims |
| First-attempt sign-in | Diagnostic added; cause/remedy and clean flow unproven | Saved-log replay is not a sign-in test |
| Desktop / suspend | Idle READY provider supports s2idle on J314c. Deep sleep and hibernation remain blocked after activation | Not ready for general desktop deployment |

The runtime result used the reviewed M1 Max/J314c configuration, the pinned
`7.2.11-15vmapple-1-ARCH` kernel and a macOS 27.3 development guest. Broader board,
kernel and guest-version compatibility remains untested. Macs may still be used
for the initial Apple restore and source preparation; the runtime claim concerns
identity signing and FairPlay service execution on Linux.

## Source map

| Component | Source / guide | Review boundary |
| --- | --- | --- |
| CLI, app and domain integration | [`bin/`](../bin), [`share/libvirt-domain.py`](../share/libvirt-domain.py), [application guide](omac.md) | Keep desktop/app behavior separate from kernel changes |
| Helper lifecycle and libvirt gate | [`share/apple-helpers.py`](../share/apple-helpers.py), [`share/install-apple-helpers.py`](../share/install-apple-helpers.py), [`share/apple-helpers-hook.py`](../share/apple-helpers-hook.py), [helper guide](apple-helpers.md), [concurrency guide](apple-services-concurrency.md) | Shared SEP/UID1 startup, one guest by default, experimental two-VM admission, on-demand per-VM FairPlay |
| Linux SEP signer | [`share/sep-identity-provider.py`](../share/sep-identity-provider.py), [`share/omvm-sep-identity.service`](../share/omvm-sep-identity.service) | Existing private signer configuration is an installation prerequisite |
| Kernel, QEMU and identity prerequisites | [reconstruction order](../contrib/apple-services/prerequisites/README.md) | Exact public baselines and dependent patches; separate kernel and QEMU reviews |
| Restore preparation | [upstream source delta](../contrib/apple-services/upstream-source-changes.patch), [auxiliary parser](../contrib/apple-services/scripts/extract-aux.py) | Factory-model defaults and auxiliary storage extraction; separate from Linux runtime helpers |
| Linux FairPlay adapter and UID1 provider | [source overlay](../contrib/apple-services/README.md) | Pinned dependencies, durable VM-bound state and board-specific hardware ownership |
| Sign-in phase diagnostic | [`share/omvm-auth-phase.py`](../share/omvm-auth-phase.py), [usage](auth-phase.md) | Read-only labels and timing; no automatic MFA retry or repair claim |
| Offline contracts | [`tests/`](../tests) | Fake services/signers and synthetic logs; no Apple account or hardware calls |
| Historical relay / AES diagnostics | [overlay component table](../contrib/apple-services/README.md#components-and-dependencies) | Research source, not required Mac runtime services or an activation recipe |

## What must be resolved before wider deployment

- **Fresh source builds:** reconstruction and syntax checks passed during source
  preservation; fresh QEMU configuration now also passes. A full clean kernel
  build and QEMU compile/link from this published chain remain untested.
- **Complete installation:** the helper installer expects an already installed
  SEP signer, its private configuration, reviewed Apple cache, per-VM identity
  and provider inputs. A clone alone does not supply a working stack.
- **Reviewed artifact pins:** lifecycle validation retains the reviewed
  kernel/module/seed pins and accepts reviewed diagnostic builds. Two-VM mode
  requires the new pinned backend and diagnostic capability probes. A new build
  needs an explicit artifact review; editing hashes to bypass a mismatch is not
  a deployment test.
- **Concurrent services:** two-VM mode serializes hardware transactions and
  refuses incompatible clients. Fresh existing-account requests passed in both
  running guests. Their UID1 operation counter stayed unchanged, so live AES
  contention and latency remain untested, as does full two-VM reboot recovery.
  Install only through the [all-guests-off migration](apple-services-concurrency.md#upgrade-and-rollback)
  with preserved identities and matching checkpoints; do not reenroll guests.
- **Kernel policy and diagnostics:** on 7.3 the machine ref-key is the
  kernel's own (`/var/lib/aurora-sep-refkey.bin`, loaded or created when Touch
  ID activates on the first `/dev/sep-bio` open) and has no attestation ACL;
  the export returns `ENOKEY` while no key is loaded, and whether the enclave
  attests an ACL-less key is unverified (a refusal is `EIO`, and the SEP signer
  then does not start). Review QEMU identity dump logging before general
  deployment.
  Published source contains no captured values, but prototype runtime logs may
  contain private material. See the [prerequisite caveats](../contrib/apple-services/prerequisites/README.md).
- **Host integration:** the provider retains hardware ownership until a normal
  platform reset. Only idle, fully initialized sessions may use s2idle. There is no supported hot-unload/reset path.
  Decide the supported desktop behavior before offering it as an ordinary
  Omarchy package.
- **Attribution and distribution:** retain [licensing boundaries](../LICENSING.md)
  and verify the permissions of every upstream dependency before packaging.
  Apple software and private identity/checkpoint material are not release assets.

## Validation record

At source checkpoint `90a7837`, the consolidated offline command discovered 42
tests: **34 passed, 8 skipped** because their Linux ownership checks require root.
Shell syntax checks for `bin/omvm` and `bin/omac` passed. The ten sign-in observer
tests are included in that total. Earlier source-reconstruction checks are
recorded in the [overlay provenance](../contrib/apple-services/provenance.json)
and [prerequisite provenance](../contrib/apple-services/prerequisites/provenance.json).

These checks do not establish fresh hardware activation, account sign-in or
reboot recovery for binaries rebuilt from this branch. Use the manual checklist
to record a new run without replacing the earlier evidence.

On 2026-11-14, source checkpoint `fd4794f` was reconstructed in a new detached
QEMU worktree from public base `1b41f5f5db4d1067d023973b9bd74c7b341e0d28` and
the published patch sequence. All 30 base integration files and the recorded
identity prerequisite hashes matched. A new out-of-tree configure with the
[graphics recipe](graphics.md#build-about-40-minutes) succeeded with KVM, Reims
graphics, GnuTLS and VNC enabled. The compile database includes all seven
reviewed identity/FairPlay-related C sources; a dry run of
`ninja -n qemu-system-aarch64` resolved 2,314 planned steps.

This used a newly created Python environment and the pinned public Meson
subprojects, with configure's default download policy. It reused the existing
Reims static development library. QEMU compilation/linking, a fresh Reims build,
kernel builds and deployment were not performed. Rutabaga is optional for this
path. A later Reims rebuild must use its pinned Rust 1.98.1 toolchain explicitly
if the system compiler differs; retain the documented sibling shader-translator
checkout and graphics patches.
