# Apple services source overlay

This directory preserves experimental identity, FairPlay and restore source for
macOS guests on Apple Silicon Linux. It is an overlay for
[`aquarat/apple-macos-arm64-vm-guest`](https://github.com/aquarat/apple-macos-arm64-vm-guest),
not a complete replacement checkout or a ready-to-install hardware package.
Operational journals, account histories, host configurations and machine
artifacts are excluded.

The exact upstream base is
`2ec3cb8745e81c368276852b0a2a8688875e5325`. The source checkpoint is
`10df598139348b3441e7748b78b13ae28cfaf4e7`; that checkpoint's private repository
history is not required to reconstruct the included code. [provenance.json](provenance.json)
records the source and published hash of every added file, the reconstructed
hashes of the upstream delta, the dependency revisions and every change made
after the checkpoint. The QEMU prerequisite patch, the SEP export patch's
kernel base and results, and the multi-client patch are hashed in their own
manifests, and provenance.json anchors those two
manifests and the licence file by hash (`hash_coverage.anchored_files`); this
README, the prerequisites README, `.gitattributes` and provenance.json itself
are not hashed (see `hash_coverage`).

The separate
[`multi-client-serialization.patch`](patches/standalone-fairplay/multi-client-serialization.patch)
extends that preserved baseline with userspace transaction arbitration for
experimental two-VM operation. Its
[provenance](patches/standalone-fairplay/multi-client-provenance.json) records the
incremental inputs and outputs. See the
[concurrency guide](../../docs/apple-services-concurrency.md) for admission,
upgrade and rollback requirements. The revised lifecycle gate passed live
two-guest cold boots, correct process-bound slot accounting and third-slot
refusal, and fresh authenticated Apple Account requests passed concurrently in
both running, already signed-in guests. Simultaneous first-time sign-in, live
AES contention, messaging in both guests and two-VM host-reboot recovery remain
untested; see the concurrency guide.

## Reconstruct the source

Use a fresh checkout of the upstream repository at the exact base. Set `OVERLAY`
to the absolute path of this directory and `UPSTREAM` to that fresh checkout:

```sh
git -C "$UPSTREAM" checkout --detach 2ec3cb8745e81c368276852b0a2a8688875e5325
git -C "$UPSTREAM" apply --check "$OVERLAY/upstream-source-changes.patch"
git -C "$UPSTREAM" apply "$OVERLAY/upstream-source-changes.patch"
cp -a "$OVERLAY/patches/." "$UPSTREAM/patches/"
cp -a "$OVERLAY/scripts/." "$UPSTREAM/scripts/"
```

`tests/test_upstream_source_changes.py` runs the patched restore scripts
against mocked macOS tools only when `OMVM_UPSTREAM_GUEST_TREE` names a clean
upstream checkout at that base; a default test run skips them. Run
`OMVM_UPSTREAM_GUEST_TREE="$UPSTREAM" python3 -m unittest tests.test_upstream_source_changes -v`
from the omvm repository before applying the patch; a checkout at another
commit fails instead of skipping.

The patch changes `images/host/macos-restore.sh` and
`scripts/provision-on-macos.sh` and documents the new options in upstream
`docs/IMAGES.md` and `docs/NOTES.md`. The latter script's unlicensed upstream
implementation is not copied wholesale. Both scripts need `python3` and the
copied `scripts/extract-aux.py`, and check for them before restoring; the
extractor keeps the complete native auxiliary file and writes only its flash
to `aux.img.trimmed`.

Tahoe restores keep upstream's version-1 hardware model by default, which
upstream's later steps expect but which cannot sign in to an Apple Account.
`MACOSVM_FACTORY_HWMODEL=1` keeps the restore image's factory (version-2)
model instead. That bundle boots under QEMU only with `apple-vendor-cap=on`,
which omvm's v2 path provides and upstream's steps do not (see
[docs/apple-services.md](../../docs/apple-services.md)). If the restore then
fails with `VZErrorDomain -9 … Failed to get current host key`, the host
cannot restore the factory model and the script says how to fall back. A
`MACOSVM_HWMODEL_B64` you pass is decode-checked before the restore and
cannot be combined with `MACOSVM_FACTORY_HWMODEL=1`.

The reconstructed tree is not the tested source checkpoint. Only 8 of the 24
added files still match the checkpoint byte for byte; provenance.json records
every other one as a variant with a change note. Four documents and a README
paragraph inside the cumulative ipatool patch were generalized for
publication. The 2026-12-08 audit then changed the QEMU identity snapshots
(`apple-identity.c`/`.h`, `dma-mailbox.c`/`.h`, `vmapple.c`),
`cfg-host-identity.patch`, `qemu-aes-command-context.patch`, the
`virtio-qmp-backend-features.patch` header, the export baseline manifest and
patch (regenerated from the kernel source commit, last on 2026-12-10 for the
kernel 7.3 resync) and both ipatool patches (queue-3 capacity pre-check,
non-locking reply-shape failures, initialization without a dirty marker,
retryable lock contention and added tests). No guest boot or sign-in has
exercised these fixes. The 2026-12-10 resync also removed the AES snapshot
series, the UID1 device-tree IRQ patch and the Linux SEP prerequisite patch,
which the 7.3 kernel base supersedes, and made the UID1 provider map its
register banks by index when the 7.3 node has no `reg-names`. Additional prerequisite deltas are
recorded separately. The source overlay does not
recreate the omitted operational documents. Historical comments in the source
snapshots still name research notes outside this overlay; those references are
intentionally unavailable and are not build inputs.

## Components and dependencies

| Path | Purpose and integration boundary |
| --- | --- |
| `patches/identity-20261110/` | QEMU identity/mailbox snapshots, host-register changes, the FairPlay frontend and QMP fix. |
| `prerequisites/` | Missing QEMU development delta, the kernel base for the SEP export, public baseline reconstruction instructions and per-file provenance. |
| `patches/identity-20261110/linux-sep-export/` | Public attestation export for the linux-aurora 7.3 base (which already has the SEP stack); requires the exact input file hashes. |
| `patches/standalone-fairplay/ipatool-linux-experiment.patch` | Complete cumulative Linux adapter through v23, device-provider client, durable-state implementation and tests. Applies to ipatool `3e84853e2e5d60540a5022b64895d496910144eb`. |
| `patches/standalone-fairplay/multi-client-serialization.patch` | Incremental userspace transaction locking and pure backend/diagnostic capability probes. Apply after the cumulative ipatool patch. |
| `patches/standalone-fairplay/multi-client-provenance.json` | Incremental patch order, source/result hashes and reviewed Linux ARM64 build artifacts. |
| `patches/standalone-fairplay/qemu-ofr2-completion.patch` | Queue-0 completion semantics required by the Linux adapter; applies to the included `apple-fairplay.c` frontend. |
| `patches/standalone-fairplay/uid1-provider/` | T6001/J314c-specific out-of-tree kernel provider, fixed UAPI and build file; binds the 7.3 kernel's in-tree AES device node after the in-tree driver is unbound. |
| `scripts/debug/fairplay-relay.c` and `fairplay-relay-socket.py` | Historical macOS IOKit relay and private Unix transport. This backend requires macOS and restricted driver access; it is separate from the Linux adapter. |
| `scripts/extract-aux.py` | Read-only auxiliary-storage parser used by the restore patch. |

To reconstruct the Linux adapter with two-VM support, apply the cumulative patch
and then the incremental patch to a clean checkout of the pinned ipatool revision.
Set `IPATOOL` to that fresh checkout:

```sh
git -C "$IPATOOL" checkout --detach 3e84853e2e5d60540a5022b64895d496910144eb
git -C "$IPATOOL" apply --check "$OVERLAY/patches/standalone-fairplay/ipatool-linux-experiment.patch"
git -C "$IPATOOL" apply "$OVERLAY/patches/standalone-fairplay/ipatool-linux-experiment.patch"
git -C "$IPATOOL" apply --check "$OVERLAY/patches/standalone-fairplay/multi-client-serialization.patch"
git -C "$IPATOOL" apply "$OVERLAY/patches/standalone-fairplay/multi-client-serialization.patch"
```

Omitting the incremental patch gives the one-VM v23 adapter with the audit
fixes. Build and protocol details are in the resulting
`tools/omvm-fairplay-linux/README.md`.

The patched tree exists only to build `tools/omvm-fairplay-linux` and
`tools/omvm-uid1-diagnostic`. It removes the stock ModernADI inline fairplayd
startup, the Mach-RPC path, the selector-26 daemon fallback and the software AES
key from shared `internal/sap` code, so an `ipatool` binary built from it can
lose stock Store/FairPlay functionality. Build the stock ipatool command from an
unpatched checkout. The Linux runtime uses explicit Linux SEP/device-AES providers and the OFR2-capable QEMU frontend. Its Apple asset
cache, per-VM identity and private provider inputs must be supplied separately;
none are included in this overlay.

`patches/standalone-fairplay/qemu-ofr2-completion.patch` makes the QEMU
frontend accept an `OFR2` reply only for a queue-0 request, with stage 0, a
nonempty request and a reply exactly as long as the request; `OFR1` keeps its
rule (stage and status both 0), and either is refused past the buffer
capacity. The frontend does not read the `OFR2` status word (bytes 8-11 of
the reply header): a nonzero core status reaches the guest only through the
returned buffer, and QEMU neither logs nor traces it, although the adapter
README says the status is "reported independently" of that buffer.

The QEMU frontend/QMP checks use the local Reims integration revision
`760d1d0d29b07341409825eb55e760a52fd7d58f`, whose source is public commit
`1b41f5f5db4d1067d023973b9bd74c7b341e0d28` plus the omvm QEMU/USB patch series.
The missing identity prerequisites
are now included under [prerequisites/](prerequisites/README.md), with exact
public-baseline and patch-order instructions. They reconstruct the earlier
QEMU register/build wiring required by the incremental patches and name the
linux-aurora 7.3 base the SEP export applies to. Kernel platform/KVM support
remains part of the separate omvm build flow; excluded unlicensed upstream
patches are not redistributed here.

## State and hardware limitations

V23 adds explicit, identity-bound ADI checkpoints with private-file validation,
atomic replacement, commit-before-reply and crash markers. It does not persist
every transient emulator or guest session. Missing, mismatched or uncertain
state fails closed; integration must not silently enroll or roll back state.
Recovery with newly rebuilt artifacts still requires lifecycle testing. The
[review hub](../../docs/apple-services.md) records the earlier installed one-VM
service and normal-host-reboot baseline; two-VM recovery remains untested.

The incremental patch leaves those identities and checkpoints intact. Each
device session holds its local mutex and a device-descriptor `flock` around a
complete synchronous transaction. A contended backend client waits in the
kernel's `flock` for the remaining request time − 3 s, capped at 10 s (9 s at
the default 12 s `-timeout`). With less time left it still waits up to 1 s,
ending at least 250 ms before the deadline (750 ms at `-timeout 1s`), so two
VMs touching the device at once do not fail a request; only inside the last
250 ms is the lock one non-blocking try. The deadline is cleared when the
request ends. The diagnostic tool, which has no request deadline, waits at most
ten seconds. An expired wait is a retryable busy error that does not disable the
session and does not match `ETIMEDOUT` (the kernel's poisoning request timeout),
although the backend still exits, without retrying, if it occurs inside a
native call. Work ioctls are never retried, and no timeout releases the
lock during an outstanding ioctl. Both backend and diagnostic offer a pure
`-print-capabilities` query; Linux ARM64 reports schema `1` and
`device_aes_arbitration: transaction-flock-v1`. These capabilities establish
compiled coordination, not hardware or account acceptance. Older/unmanaged
clients cannot safely participate because the lock is advisory. Two-VM helper
admission therefore requires pinned compatible binaries, distinct identifier
contents and verified managed processes. The shared SEP signer remains
sequential; fake clients do not establish live latency.

The kernel provider targets the documented T6001/J314c resources. After a
hardware session it retains the module, power, DMA and IRQ ownership until a
full platform reset. Only an idle READY session can suspend to idle.
Deep sleep and hibernation remain blocked. There is no supported unload
or reset/abort path. Do not generalize it to another board or interpret source
checks as hardware activation approval. No installation, service activation,
VM start or hardware operation is part of applying this overlay.

Apple Services support is decided per Mac model by
[`share/apple-services-support.json`](../../share/apple-services-support.json)
(J314c is `experimental`); the UID1 provider itself stays T6001/J314c-specific.
The SEP driver and its `xart_guard` policy are the 7.3 base kernel's own; the
export patch does not change them. Both export ioctls work on every Mac the
SEP driver binds to; the export returns `ENOKEY` until Touch ID activation
has loaded the machine ref-key, and since the base creates that key without
an attestation ACL, whether the enclave attests it is unverified (a refusal
is `EIO`). Read the
[runtime caveats](prerequisites/README.md) before deployment: absence of
private values in published source does not guarantee private runtime logs.

The preserved macOS relay compiles with the macOS SDK and IOKit. Stock-policy
execution may reject its restricted entitlement. Its successful framing is
not evidence of successful account authentication.

## Licenses and excluded material

New project source is GPL-2.0-or-later under the repository [LICENSE](../../LICENSE).
Existing notices and per-file SPDX identifiers take precedence for derived
code: QEMU remains GPL-2.0-or-later, the kernel provider is GPL-2.0-only, the UAPI
retains its Linux syscall note, and the SEP export patch keeps the kernel's
per-file `GPL-2.0-only OR MIT` notices. The ipatool changes use upstream's MIT license, whose copyright and
permission notice is preserved in [licenses/ipatool-MIT.txt](licenses/ipatool-MIT.txt).
No license is granted to excluded, unlicensed upstream implementations.

There are no Apple binaries, firmware, restore images, VM disks, identity
manifests, certificates, credentials, captured requests, private constants or
generated cryptographic keys in this directory. Obtain required Apple assets
through the applicable Apple or owner-provided source. Preserve all third-party
attribution when integrating the code.

## Packaging checks

The upstream delta applies to the pinned base and reproduces the two script
hashes in provenance.json. Every added file matches its published hash; 13
also match the source checkpoint and the rest are the variants above. Both
ipatool patches apply to the pinned dependency. Restored shell/Python syntax
checks and strict compilation of the OFR2-patched QEMU frontend passed at
packaging. On 2026-12-08 the revised QEMU identity files compiled with
`-Werror` against the reconstructed tree, and the ipatool patches were built
and tested. On 2026-12-10 the SEP export patch was regenerated from the kernel
source commit on the 7.3 base and checked against it byte for byte, not
compiled here. The manifest records these checks. Darwin compilation,
kernel installs, guest boots and runtime/hardware tests were not repeated.

Fresh public-base reconstruction of both ipatool patches matched all 14 recorded
incremental output files. The full Go SAP/backend/diagnostic test suite passed
across eight packages. The incremental tests cover complete transaction locking,
contention/failure handling and pure capability probes.
Helper tests cover two-VM admission, pending/orphan reservations and incompatible
clients; a fake two-client SEP test checks reply isolation. These checks use no
live SEP/AES hardware or Apple account and do not replace the historical one-VM
service evidence or the live concurrent signed-in-guest run recorded in the
concurrency guide.
