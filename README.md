# omvm

Run macOS guest VMs under KVM on **Omarchy on Apple Silicon** (M1/M2), headless
over SSH, with Xcode, at near-native CPU speed.

`omvm` is a thin, Omarchy-specific wrapper around
[aquarat/apple-macos-arm64-vm-guest](https://github.com/aquarat/apple-macos-arm64-vm-guest),
which builds on
[steelbrain's original experiment](https://github.com/steelbrain/experiment-macOS-arm64-on-asahi-linux-arm64).
All the hard parts (the KVM patches, the `vmapple` QEMU fork, the boot hand-off)
are their work. omvm runs on a `linux-aurora` that carries aquarat's two
macOS-guest KVM patches (see [Requirements](#requirements)) and wraps the guest
lifecycle in a few commands.

> **Status: experimental.** One person has tested it on one machine: an M1 Max,
> Omarchy M, linux-aurora 7.2.11, with a macOS 26.4 guest and Xcode 27.2.

## What you get

**Apple-services development:** start with the
[status and source map](docs/apple-services.md), then the
[manual test checklist](docs/apple-services-testing.md) and
[Omarchy/Aurora upstream plan](docs/apple-services-upstream.md).

```console
$ omvm run -- 'sw_vers; xcodebuild -version'
ProductName:    macOS
ProductVersion: 26.4
Xcode 27.2
```

- A guest boots to SSH in about 25 s. Every `omvm run` starts from a clean,
  throwaway copy of the image. That's instant on btrfs because it uses reflinks.
- `omvm start NAME` / `omvm ssh NAME` / `omvm stop NAME` give you a longer-lived VM.
  For a libvirt VM (`omvm virt`), `omvm start|stop|restart|pause|resume NAME` power it;
  stop holds off the watchdog until the next start.
- CPU-bound work runs at 95–99% of the host's speed.
- At most **two** macOS guests can run at once. That's Apple's licence limit,
  and the QEMU fork enforces it.

- `omvm gui NAME` boots a guest with the paravirtual GPU, which translates Metal
  to Vulkan on the host's M1/M2 GPU, and serves its screen over **VNC**
  (`vncviewer 127.0.0.1:59xx`). With the upstream reims-vgpu stack built
  ([docs/graphics.md](docs/graphics.md)), the desktop draws without artifacts:
  wallpaper, Dock, icons, menus and System Settings. The first login takes about
  2 minutes while shaders compile. Without that stack, `omvm gui` falls back to
  the older fork, which leaves missing icons and ghost menus. Bake
  `share/70-desktop.sh` into the image first; it turns off display sleep, Setup
  Assistant and crash dialogs.

- `omvm virt NAME` registers a persistent VM in **virt-manager** (libvirt), so you can
  start, stop and view it from a GUI ([docs/virt-manager.md](docs/virt-manager.md)).
- `omvm mode local|remote` switches a virt VM between a window on the laptop screen (120 Hz,
  zero-copy) and VNC + Moonlight streaming (the default); `omvm mode` prints the current one
  ([docs/graphics.md](docs/graphics.md#local-window-omvm-mode-local)).
- `omvm perf always|ac|off` picks when a local-mode VM runs the CPU at the `performance`
  governor, which cuts pointer lag from ~51 to ~20 ms: always (the default), only on AC
  power (switching on plug/unplug), or never; `omvm perf` prints the setting and the
  governor now ([docs/graphics.md](docs/graphics.md#pointer-latency)).
- **Clipboard** (text) is shared both ways with the Wayland host, and the guest's
  **resolution follows the viewer window** (`RESOLUTION=WxH` sets the start size;
  `omvm res NAME 2560x1440` changes it from the shell).
- **Remote control:** `omvm remote start` runs Sunshine, so Moonlight on a phone, tablet
  or computer can drive the Omarchy desktop or any VM on a virtual monitor sized to the
  client, with the lid closed too ([docs/streaming.md](docs/streaming.md)).
- **GUI (optional):** `omvm-gui` is a small GTK4/libadwaita window over the same CLI:
  VM state and power (start, pause/resume, stop, restart, with progress and toasts),
  local/remote mode, CPU performance (`omvm perf`), resolution, Apple Services (SEP)
  status and toggle, USB passthrough, and a log of every command it runs (its
  shared-folders card stays disabled until the CLI has a share command). It follows the Omarchy theme and floats like other Omarchy tools. `omvm-gui
  --install` adds "macOS VM" to the app launcher and the Hyprland float rule (needs
  `python-gobject gtk4 libadwaita`; the CLI works without them); `--selftest` checks it.
- **Switching:** `share/hypr-macos-vm.lua` (append it to `~/.config/hypr/bindings.lua`)
  adds keys that work in both modes, even while the VM has the keyboard captured:

  | Keys | What it does |
  |---|---|
  | Ctrl+Alt+M | macOS ⇄ Omarchy: from the VM back to the window you came from; from anywhere else to the VM (`omvm show`: its window, or a VNC viewer in remote mode, starting the VM if it is off) |
  | Ctrl+Alt+1 … 5 | leave the VM for Omarchy workspace 1 … 5 |
  | Ctrl+Alt+Super | (local mode window) release the mouse and keyboard, stay on the VM |
  | Ctrl+Alt+Esc | (VNC viewer) give the keys back to Hyprland, stay on the VM |

  "macOS" in the app launcher (`share/omvm-macos.desktop`, copy it to
  `~/.local/share/applications/`) runs `omvm show` too.
- **macOS apps:** `omac run Foo.app` (or a `.dmg`) runs an arm64 macOS app in its own app VM,
  cloned from `macos27`; the whole guest desktop shows in one window ([docs/omac.md](docs/omac.md)).
- **Keyboard:** the same file makes Hyprland pass every key, Super = Cmd included, to a
  focused VNC viewer; the local-mode window captures keys itself after a click.
- **Sound:** the guest has a virtio-snd card ("Apple Virtual Sound Device") on the host's
  PipeWire: macOS output plays through the laptop's speakers (a stream named after the VM),
  and its input records from the host's default microphone.
- **Basic tier (default, `OMVM_TIER=basic`):** runs KVM `vmapple`,
  `host-passthrough` CPU, `reims-vgpu`/`metal2vulkan`/Honeykrisp GPU, NAT
  networking, USB input, and PipeWire audio with `qemu-vmapple`. Supports both
  legacy (v1) and factory-model (v2) restores with zero SEP signer, Apple
  certificate, `omvm-uid1-provider`, FairPlay, or `OMVM_APPLE_QEMU`
  dependencies. A v2 restore needs a QEMU with `apple-vendor-cap`: the
  packaged `qemu-vmapple` (`/usr/lib/qemu-vmapple`, the optional dependency of
  omvm's package) has it, while an `omvm qemu build` fleet QEMU lacks it unless
  it carries `patches/graphics/qemu/0004`, and omvm refuses a v2 restore then.
- **Apple Account sign-in (opt-in alpha tier, `OMVM_TIER=apple-services`,
  J314c only):** an isolated experimental Linux SEP/FairPlay bridge completed sign-in in the
  existing test VM and a newly restored VM with a new identity; opt a VM in with
  `omvm virt NAME --experimental-apple-services`. The bridge is not required for
  basic VMs and is not part of the default profile. It is only verified on the
  14-inch MacBook Pro with M1 Max (J314c), and `omvm` refuses it on any other
  board; see
  [docs/apple-services.md](docs/apple-services.md) and the [work log](docs/log.md).

## Requirements

- An Apple Silicon Mac running **Omarchy M** with a `linux-aurora` that carries
  the two macOS-guest KVM patches (NISV MMIO emulation and Apple PAuth under
  VHE): they are in `sapoepsilon/linux-aurora` (`vmapple/kvm-macos-guest`) and
  proposed for Omarchy's own `linux-aurora` ([LICENSING.md](LICENSING.md)).
  Stock `linux-aurora` doesn't carry them yet, so for now you need the extra
  kernel described in [Kernel](#kernel). `omvm doctor` checks the running kernel.
- **macOS still installed** on the same Mac, used once. Only real macOS can
  create the VM: Apple personalises the restore for each VM, and the VM boot ROM
  ships inside macOS. Plan on ~100 GB of free space in macOS, though the space
  can be freed afterwards.
- About 60 GB of free space in Linux per guest image.
- **8 GB of RAM or more.** Each guest gets half the host's RAM (at least 4 GiB,
  at most 16 GiB) and all CPUs but two (one below four CPUs; at most 8). RAM and
  vCPUs are worked out separately: an 8 GB, 8-core M1 or M2 Air gets 6 vCPUs /
  4 GiB, a 32 GB, 8-core M1 Pro 6 vCPUs / 16 GiB, a 64 GB, 10-core M1 Max 8 vCPUs /
  16 GiB. Two default-sized guests together take all of the RAM of a host with
  32 GB or less (an 8 GB host gives each 4 GiB, so 2 × 4 GiB is all 8 GB),
  leaving nothing for Linux: on such a host run one guest at a time. `CPUS=N`, and `RAM_GIB=N` or `RAM=NG` (QEMU's `-m`: `16G`, `16384M`, or a
  bare number of MiB), override it for every command; `omvm doctor` shows the
  size in use (policy in `share/vm-size.py`).

## Kernel

omvm needs a kernel with the two macOS-guest KVM patches. Stock `linux-aurora`
doesn't have them yet: they're proposed for it, and until they land there you
need a second, patched kernel next to the stock one. This is temporary; once
stock `linux-aurora` carries the patches, the extra kernel can go (see
[Upgrading](#upgrading-from-an-omvm-that-built-its-own-kernel)).

**If an older omvm already built `linux-aurora-vmapple` for you,** keep it
installed and boot it (pick it in the Limine menu). That's the tested setup.
`omvm doctor` should then report the macOS-guest KVM kernel. That kernel, like
the one the recipe below builds, predates the `kvm.apple_pauth` switch (it was
added later, default off, on a branch not yet public): its Apple PAuth handling
has no switch and is always on, so `omvm doctor` and `omvm kvm-params` warn
that the switch is not in this kernel, and guests start. Nothing needs
rebuilding.

**Otherwise, build it.** `sapoepsilon/linux-aurora` branch
`vmapple/kvm-macos-guest` is `linux-aurora` 7.2.11.aurora16 (`omacom/linux-aurora`
`bed544b`) plus the two KVM commits. Build it with Omarchy's PKGBUILD for that
release, renamed to `linux-aurora-vmapple` so it installs next to the stock
kernel, the way `omvm kernel build` used to.

First, before anything is installed, keep m1n1's device trees on the stock
kernel, as the old `omvm kernel install` did: a same-version
`…aurora16vmapple` sorts above the stock kernel, so `update-m1n1` would
otherwise take its device trees from the side kernel. Skip this if
`grep -qs dtb_overlays_kernel_modules /usr/lib/omarchy-mac/boot/dtb-overlays.sh`
succeeds (omarchy-mac-boot already takes them from `linux-aurora`). The block
adds nothing when the `omvm:` block is already there, and stops without adding
it if the backup exists already or can't be made:

```sh
f=/etc/default/update-m1n1
if grep -qs '^# omvm:' "$f"; then echo "$f already has the omvm block"
elif [ -e "$f.pre-omvm" ]; then echo "$f.pre-omvm exists: compare it with $f first" >&2; false
else sudo cp "$f" "$f.pre-omvm" && sudo tee -a "$f" >/dev/null <<'EOF'

# omvm: m1n1's device trees always come from the newest stock kernel, never
# linux-aurora-vmapple. Remove this block (and the kernel) to undo.
_stock_mods="$(/bin/ls -d /lib/modules/*-ARCH | grep -v vmapple | sort -rV | head -1)"
if [ -n "$_stock_mods" ]; then DTBS="$_stock_mods/dtbs/*.dtb"; fi
EOF
fi
```

Then build and install it. The recipe is one `&&` chain: it builds only in a
fresh clone checked out at `0d01c62212` (linux-aurora 7.2.11.aurora16), so a
failed clone or checkout, a leftover `~/omarchy-pkgs-vmapple` (the clone
refuses it: remove it to start again) or an unexpected PKGBUILD stops it before
`makepkg`, and `pacman -U` gets the one package file this build made (no
`.sig`, `-debug` or older package):

```sh
git clone https://github.com/omacom/omarchy-pkgs ~/omarchy-pkgs-vmapple &&
  cd ~/omarchy-pkgs-vmapple && git checkout --detach 0d01c62212 &&
  cd pkgbuilds/linux-aurora && grep -q '^_aurorarel=16$' PKGBUILD &&
  sed -i -e '/^_aurorarel=.*vmapple$/!s/^_aurorarel=\(.*\)$/_aurorarel=\1vmapple/' \
  -e 's/^pkgbase=linux-aurora$/pkgbase=linux-aurora-vmapple/' \
  -e 's|git+https://github.com/omacom/linux-aurora.git#commit=${_commit}|git+https://github.com/sapoepsilon/linux-aurora.git#commit=5cff73a46900a12ede1cea4404da899f21846963|' \
  -e 's/^  provides=(WIREGUARD-MODULE linux-asahi=${pkgver})$/  provides=(WIREGUARD-MODULE)/' \
  -e '/^  conflicts=(linux-asahi)$/d' \
  -e 's|"$pkgdir/usr/lib/linux-aurora/extract-mesa-calibration"|"$pkgdir/usr/lib/$pkgbase/extract-mesa-calibration"|' \
  -e 's/^pkgname=("$pkgbase" "$pkgbase-headers")$/pkgname=("$pkgbase")/' PKGBUILD &&
  grep -q 'sapoepsilon/linux-aurora.git#commit=5cff73a46900a12ede1cea4404da899f21846963' PKGBUILD &&
  grep -q '^pkgbase=linux-aurora-vmapple$' PKGBUILD && grep -q '^_aurorarel=16vmapple$' PKGBUILD &&
  grep -q '^pkgname=("$pkgbase")$' PKGBUILD && grep -q '^  provides=(WIREGUARD-MODULE)$' PKGBUILD &&
  ! grep -q -e '^  conflicts=(linux-asahi[) ]' -e '/usr/lib/linux-aurora/extract-mesa' PKGBUILD &&
  makepkg -s &&
  pkg="$(makepkg --packagelist | grep '/linux-aurora-vmapple-[0-9][^/]*\.pkg\.tar\.[^/]*$')" &&
  [ -f "$pkg" ] && sudo pacman -U "$pkg" &&
  sudo omarchy-apple-silicon-boot-check
```

Every `sed` substitution must have matched, or this would build an unpatched
kernel under the vmapple name: the `grep`s after it stop the chain otherwise.
`makepkg -s` takes 30-60 minutes.

The recipe drops the `-headers` package (as the old `omvm kernel build` did),
so no out-of-tree module can be built against this kernel: the apple-services tier's `uid1-provider` module
(`contrib/apple-services`) needs the running kernel's headers and can't be
built on it. The basic tier needs no module.

`5cff73a469` is the branch head at the time of writing (`git ls-remote
https://github.com/sapoepsilon/linux-aurora vmapple/kvm-macos-guest` shows the
current one). Then reboot, pick `linux-aurora-vmapple` in Limine and run
`omvm doctor`. Caveats: this recipe is not tested on hosts already moved to
the 7.3 kernel; if `makepkg` or `pacman` stops (a patch, the config check or a
dependency such as `m1n1`), keep the kernel you have and don't force it. The
two commits don't apply cleanly to the 7.3 tree, so don't add them to the
current stock PKGBUILD instead.

To boot it by default, put `linux-aurora-vmapple, ` at the front of
`BOOT_ORDER` in `/etc/default/limine` (copy the file to
`/etc/default/limine.pre-omvm` first) and run `sudo limine-update`; the stock
kernel stays in the menu. `omarchy update` updates only the stock
`linux-aurora`, which doesn't have the patches yet: run it booted into the
stock kernel (its boot check expects `linux-aurora`), then check that Limine
still defaults to `linux-aurora-vmapple` and that `omvm doctor` passes from it.

**Kernel command line.** A patched kernel with both switches keeps both KVM
behaviours off unless its command line turns them on: `kvm.emulate_nisv_ldst=1`
and `kvm.apple_pauth=1`. Without `kvm.apple_pauth` QEMU can't set the Apple
PAuth registers (`KVM_SET_ONE_REG` fails with ENOENT). The kernel the recipe
above builds (and an older omvm's side kernel) predates `kvm.apple_pauth`: only
the NISV switch applies there, and its PAuth handling is always on. Add both
once, then reboot:

```sh
omvm kvm-params apply   # writes /etc/limine-entry-tool.d/omvm-kvm.conf, runs limine-update (sudo)
omvm kvm-params         # after the reboot: each switch the kernel has should read Y
```

`omvm kvm-params` exits 0 when every switch the kernel has reads Y; on a kernel
that predates `kvm.apple_pauth` it warns that the switch is not in the kernel
and still exits 0.

The drop-in extends the default command line of every Limine entry (a
kernel's own `KERNEL_CMDLINE` key would replace its whole line); a kernel
without the patches ignores both. Rerunning `apply` adds nothing twice and
turns an existing `=0` into `=1`; `omvm kvm-params undo` takes out exactly
these two arguments. If `limine-update` fails, rerun the same command once
it's fixed: omvm remembers the boot entries are behind and runs it again, and
`omvm kvm-params` (status) exits 1 until then, or while a switch is off or
missing. `kvm.emulate_nisv_ldst` can also be turned on for the
current boot (`echo Y | sudo tee /sys/module/kvm/parameters/emulate_nisv_ldst`);
`kvm.apple_pauth` is read at boot only, and reads `N` when the kernel refused
it (`sudo dmesg | grep -i pauth` says why). `omvm doctor` checks both, and
every command that starts a guest stops early with the fix when either is off.

## Install

```sh
git clone https://github.com/sapoepsilon/omvm ~/.local/share/omvm-src
ln -s ~/.local/share/omvm-src/bin/omvm ~/.local/bin/omvm
omvm doctor
```

## Setup (once)

```sh
omvm qemu build        # the vmapple QEMU fork (~10 min; or install qemu-vmapple,
                       # which v2 restores need: it has apple-vendor-cap)
omvm macos-step        # prints the one-time macOS instructions and stages the script
```

`omvm macos-step` walks you through booting macOS **once**. There, one command
does the rest:

1. It shrinks the macOS container, after showing you the numbers and asking first.
2. It creates a shared exFAT partition, `VMXFER`.
3. It downloads Apple's restore image **from Apple** and restores the VM with
   Apple's Virtualization framework.
4. It copies your *installed* Xcode.app.
5. It reboots back into Omarchy.

Then, back in Omarchy, booted into the patched kernel ([Kernel](#kernel)):

```sh
omvm ingest            # imports the VM from VMXFER (checksummed)
omvm setup --xcode     # account + SSH, headless settings + CLT, Xcode
omvm run -- 'xcodebuild -version'
```

The guest account is `aquarat` (upstream's default). To use another name, set
`OMVM_GUEST_USER` before `omvm setup`, or after renaming the account in macOS,
and save it with `omvm-gui --install` (services read `~/.config/omvm/gui.env`).

The account's password is the first line of `~/.local/share/omvm/guest-password`
(0600): put one there before `omvm setup` (Omarchy's `omarchy-macos-vm` writes the
one chosen in its wizard), or setup generates a random one. The `-v1` layer also
logs that account in automatically (loginwindow `autoLoginUser` and an encoded
`/etc/kcpassword`, the way System Settings does it) and marks the post-login
Setup Assistant panes seen, including "Update Mac Automatically", so a VM
starts straight to the desktop; the password still works for sudo and the lock
screen. `OMVM_AUTOLOGIN=0` (environment or gui.env) leaves the login window.
`omvm autologin NAME` does the same in a running VM made before this, or after
a macOS update brings Setup Assistant back.

## How it works

| Piece | What it is | Where it comes from |
| --- | --- | --- |
| `linux-aurora` + KVM patches | Omarchy's kernel with the two macOS-guest KVM patches (Apple PAuth state under VHE, and emulating one MMIO store XNU makes) | `sapoepsilon/linux-aurora` (`vmapple/kvm-macos-guest`), built locally as `linux-aurora-vmapple` ([Kernel](#kernel)); proposed for Omarchy's standard kernel package |
| QEMU `vmapple` fork | QEMU's Apple VM machine type, made to work on KVM | `aquarat/qemu-reims-vgpu`, built locally |
| AVPBooter | The VM boot ROM | Copied from **your** macOS install, never distributed |
| Restore image (IPSW) | macOS itself | Downloaded from **Apple's CDN** by the macOS-side script |
| Xcode | Developer tools | Copied from **your** installed Xcode.app |

## Legal

- **This project contains no Apple software** and never downloads Apple files
  on your behalf from anywhere other than Apple. The boot ROM and Xcode come
  from your own Mac, and the restore image comes from Apple's servers.
- **Apple's macOS licence** allows up to two additional copies of macOS in
  virtual machines on Apple-branded hardware you own or control, for permitted
  purposes. Read the licence for your macOS version. Running the VMs with
  Linux as the host on that same Apple hardware is a setup Apple doesn't
  specifically address, so judge it for yourself. omvm enforces the two-guest
  limit; don't remove that.
- **Xcode** is subject to Apple's Xcode and SDK agreement. Use your own copy.
- **Never share** guest images, `vm.json` (the VM's identity), AVPBooter,
  restore images or Xcode images.
- **omvm** is GPL-2.0-or-later; [LICENSING.md](LICENSING.md) lists the
  patches and third-party code it carries and their licences. The upstream
  code it fetches has its own licences: see upstream's
  [LICENSING.md](https://github.com/aquarat/apple-macos-arm64-vm-guest/blob/master/LICENSING.md).
  The earlier PAC kernel patch licensing blocker is resolved: steelbrain placed
  his original work in the public domain on 2026-11-11
  ([steelbrain#1](https://github.com/steelbrain/experiment-macOS-arm64-on-asahi-linux-arm64/issues/1)),
  and the `linux-aurora` patch set uses aquarat's independent GPL-2.0-only VHE
  PAuth implementation alongside the GPL-2.0-only NISV MMIO patch.
- Apple's licence (§2K) forbids redistributing its boot ROM and firmware, and
  the Xcode agreement (§2.7) forbids redistributing Xcode. Never publish guest
  disk images.
- "macOS", "Xcode" and "Apple" are trademarks of Apple Inc. This project is
  not affiliated with or endorsed by Apple, Omarchy or 37signals.

## Upgrading from an omvm that built its own kernel

Older omvm versions built a side kernel (`omvm kernel build/install/default`).
That command is gone, but stock `linux-aurora` doesn't carry the KVM patches
yet, so **keep `linux-aurora-vmapple` installed**: it's still the kernel that
runs guests ([Kernel](#kernel)).

Undo the rest only once another `linux-aurora` that carries the patches (a
stock release that has them, or one you built under a package name other than
`linux-aurora-vmapple`) is installed, you've booted into it, and `omvm doctor`
passes there. The [Kernel](#kernel) recipe's kernel *is* `linux-aurora-vmapple`:
if that's the one you're running, keep it and stop here. Otherwise, from that
other kernel:

- if `omvm kernel default` changed the boot order, restore its backup and
  regenerate the menu: `sudo cp /etc/default/limine.pre-omvm
  /etc/default/limine && sudo limine-update` (or take `linux-aurora-vmapple, `
  off the front of `BOOT_ORDER` by hand if you've edited the file since)
- `sudo pacman -R linux-aurora-vmapple`
- keep the `omvm kvm-params apply` drop-in while any kernel you boot carries the
  patches (they stay off without it); `omvm kvm-params undo` removes both
  arguments and regenerates the Limine entries
- remove the block marked `omvm` from `/etc/default/update-m1n1` (the original
  is in `/etc/default/update-m1n1.pre-omvm`), then run `sudo update-m1n1`

## Troubleshooting

- `omvm doctor` shows what's missing.
- **Guest stops early in boot** with `failed to service VMApple PAC HVC`, or
  QEMU fails `KVM_SET_ONE_REG` with ENOENT: Apple PAuth isn't on in the
  running kernel. `omvm kvm-params` says whether the patch is missing (boot a
  kernel built as in [Kernel](#kernel)), the switch is off (`omvm kvm-params
  apply`, then reboot) or the kernel refused it (`sudo dmesg | grep -i pauth`).
- **macOS restore fails with "restore image does not exist":** the IPSW is a
  symlink. Copy it instead.
- **Logs** for each run are in `<data>/upstream/artifacts/runs/<name>/logs/`.

## Credits

- Anees Iqbal ([steelbrain](https://github.com/steelbrain)): the original
  macOS-on-Asahi KVM bring-up.
- [aquarat](https://github.com/aquarat): the production flow, the QEMU and
  Reims forks, the Tahoe fixes, and the kernel patch rebase.
- Asahi Linux, Aurora Silicon and Omarchy: the platform this runs on.
