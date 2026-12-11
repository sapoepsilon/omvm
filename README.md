# omvm

Run macOS guest VMs under KVM on **Omarchy on Apple Silicon** (M1/M2 tested), headless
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
- **Apple Account sign-in (opt-in alpha tier, `OMVM_TIER=apple-services`):**
  an isolated experimental Linux SEP/FairPlay bridge completed sign-in in the
  existing test VM and a newly restored VM with a new identity; opt a VM in with
  `omvm virt NAME --experimental-apple-services`. The bridge is not required for
  basic VMs and is not part of the default profile. Which Macs may use it is
  per model, in `share/apple-services-support.json`: the 14-inch MacBook Pro
  with M1 Max (J314c) is `experimental`, every other model `unsupported`, and
  `omvm` refuses the tier on an unsupported board; see
  [docs/apple-services.md](docs/apple-services.md) and the [work log](docs/log.md).

## Requirements

- An **M1 or M2** Mac (any M1/M2 model, including Pro, Max and Ultra; M3 is
  untested and may fail, M4 and later are not expected to work) running
  **Omarchy M** with a `linux-aurora` 7.3 that offers the two macOS-guest KVM
  capabilities, `KVM_CAP_ARM_NISV_LDST` (NISV MMIO emulation) and
  `KVM_CAP_ARM_APPLE_PAUTH` (Apple PAuth under VHE); see [Kernel](#kernel) and
  [LICENSING.md](LICENSING.md). `omvm doctor` checks the chip and the running
  kernel.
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

> **M1/M2 tested; M3 untested and may fail; M4 and later not expected to
> work.** Every macOS guest needs Apple's pointer-authentication registers.
> The kernel offers them to VMs only when a probe of the CPU's registers
> succeeds, so whether a chip gets them is the kernel's call, not a list of
> models: M4 and later are expected to report the capability as absent. When
> the kernel offers both capabilities on a chip other than M1 or M2, omvm
> warns that macOS VMs are untested on it and will most likely fail, and goes
> on (`omvm doctor` shows a warning, not a failure). When it doesn't offer
> Apple PAuth there, `omvm doctor` and every start say the chip doesn't give
> VMs those registers instead of blaming the kernel.

## Kernel

omvm needs a `linux-aurora` 7.3 with the macOS-guest KVM support: the
`omacom/linux-aurora` branches `feat/kvm-nisv-emulation` and
`feat/kvm-apple-pauth` (stacked on it), on `integration/aurora-7.3`. They are
proposed for Omarchy's own `linux-aurora` and not in a stock release yet.

The kernel offers two per-VM capabilities and QEMU's vmapple machine (the
packaged `qemu-vmapple`) turns them on for each guest it starts:

- `KVM_CAP_ARM_NISV_LDST` (`0x1000`): KVM emulates the writeback MMIO loads and
  stores macOS makes, which trap without an instruction syndrome.
- `KVM_CAP_ARM_APPLE_PAUTH` (`0x1001`): KVM switches Apple's pointer-authentication
  registers for the guest. The kernel offers it only with KVM in VHE mode on
  bare metal and only when its probe of the CPU's Apple PAuth registers
  succeeds (M1 and M2 tested, M3 untested); elsewhere it reports the
  capability as absent.

Both numbers are placeholders until the KVM maintainers assign real ones; the
kernel, `qemu-vmapple` and omvm have to agree on them.

Nothing goes on the kernel command line, and other VMs are unaffected. QEMU
stops with an error naming the missing capability when the kernel lacks one,
and `omvm doctor` and `omvm kvm-params` show what the running kernel offers
(they ask `/dev/kvm`, through `share/kvm-caps.py`). Every command that starts a
guest checks the same first and stops with the fix.

The 7.2 side kernel an older omvm built or described (`linux-aurora-vmapple`,
`sapoepsilon/linux-aurora` `vmapple/kvm-macos-guest`) has no capabilities: the
current `qemu-vmapple` refuses to start guests on it. An older omvm also kept
`kvm.emulate_nisv_ldst=1 kvm.apple_pauth=1` in
`/etc/limine-entry-tool.d/omvm-kvm.conf`; 7.3 kernels have no such switches,
and `omvm kvm-params undo` takes them out (see
[Upgrading](#upgrading-from-an-omvm-that-built-its-own-kernel)).

The apple-services tier's `uid1-provider` module (`contrib/apple-services`) is
built against the running kernel: the `omvm-uid1-provider` package
(`packaging/omvm-uid1-provider/PKGBUILD`) builds it against
`linux-aurora-headers` and depends on that exact `linux-aurora`. Only Apple
Services install it; the basic tier needs no module.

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
| `linux-aurora` 7.3 + KVM capabilities | Omarchy's kernel with the two per-VM macOS-guest KVM capabilities (Apple PAuth state under VHE, and emulating the MMIO stores XNU makes) | `omacom/linux-aurora` `feat/kvm-nisv-emulation` and `feat/kvm-apple-pauth` ([Kernel](#kernel)); proposed for Omarchy's standard kernel package |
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

Older omvm versions built a side kernel (`omvm kernel build/install/default`)
or described one (`linux-aurora-vmapple`, 7.2). The current `qemu-vmapple`
needs the 7.3 capabilities instead ([Kernel](#kernel)), so once a
`linux-aurora` that offers both is installed, you've booted into it and
`omvm doctor` passes there:

- `omvm kvm-params undo` removes the old `kvm.emulate_nisv_ldst=1
  kvm.apple_pauth=1` arguments from `/etc/limine-entry-tool.d/omvm-kvm.conf`
  (the file goes when nothing else is left) and regenerates the Limine entries;
  `omvm kvm-params` and `omvm doctor` warn while they are still there
- if `omvm kernel default` changed the boot order, restore its backup and
  regenerate the menu: `sudo cp /etc/default/limine.pre-omvm
  /etc/default/limine && sudo limine-update` (or take `linux-aurora-vmapple, `
  off the front of `BOOT_ORDER` by hand if you've edited the file since)
- `sudo pacman -R linux-aurora-vmapple`
- remove the block marked `omvm` from `/etc/default/update-m1n1` (the original
  is in `/etc/default/update-m1n1.pre-omvm`), then run `sudo update-m1n1`

## Troubleshooting

- `omvm doctor` shows what's missing.
- **QEMU stops at start** naming `KVM_CAP_ARM_NISV_LDST` or
  `KVM_CAP_ARM_APPLE_PAUTH`: the running kernel doesn't offer it. `omvm
  kvm-params` shows both; boot a kernel as in [Kernel](#kernel). Apple PAuth
  also needs KVM in VHE mode, not nested, and a chip whose registers pass the
  kernel's probe: on a Mac other than M1 or M2 `omvm kvm-params` says the
  chip, not the kernel, is the problem.
- **"macOS VMs are untested on this Mac's chip"**: the kernel offers both
  capabilities on a chip other than M1 or M2 (an M3, say). omvm goes on, but
  the guest will most likely fail.
- **macOS restore fails with "restore image does not exist":** the IPSW is a
  symlink. Copy it instead.
- **Logs** for each run are in `<data>/upstream/artifacts/runs/<name>/logs/`.

## Credits

- Anees Iqbal ([steelbrain](https://github.com/steelbrain)): the original
  macOS-on-Asahi KVM bring-up.
- [aquarat](https://github.com/aquarat): the production flow, the QEMU and
  Reims forks, the Tahoe fixes, and the kernel patch rebase.
- Asahi Linux, Aurora Silicon and Omarchy: the platform this runs on.
