#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Display-mode contract tests for omvm:
- Fresh desktop `omvm virt` defaults to `local` (native Reims Wayland window +
  packaged `wayland` ICD, preserving `headless` ICD in OMVM_REMOTE_VK_DRIVER_FILES).
- Systemd user service environment resolution (omarchy-macos-vm-creating.service):
  resolves WAYLAND_DISPLAY and HYPRLAND_INSTANCE_SIGNATURE from
  `systemctl --user show-environment` and `$XDG_RUNTIME_DIR` sockets/dirs when
  absent from the process environment.
- Explicit `remote` mode (`--mode remote`, `--remote`, `OMVM_MODE=remote`,
  `omvm mode remote`) continues to work and restores the headless ICD cleanly.
- Existing VM redefines preserve their current mode (and a local VM its own
  Wayland ICD) and fail closed if an explicit or existing `local` VM lacks a
  Wayland session, screen or Wayland ICD; the error says where the mode came
  from (the definition, --mode, or OMVM_MODE).
- Back from local to remote, libvirt autostart comes on again only for a
  keepalive VM (its omvm-vm@NAME.timer enabled).
- Fresh headless `omvm virt` with no explicit mode warns and falls back to `remote`.
- A redefine keeps libvirt autostart on when it was on (remote mode).
- `omvm mode local` checks the session, screen and Wayland ICD before the VM is
  shut down: a failure leaves it running and its definition as it was.

- The screen local mode sizes the guest for: the built-in eDP panel over an
  external monitor, PPI from physicalWidth (else 110 x scale), and the
  OMVM_LOCAL_RESOLUTION / OMVM_LOCAL_REFRESH overrides.

Hermetic: the packaged Mesa (OMVM_PKG_MESA) and the system Asahi ICD
(OMVM_SYS_ICD) point into the test directory, so a host with the real Asahi
Vulkan driver installed gives the same answers. bin/omvm runs as the
omvm_harness wrapper (its root-only PATH reset removed, privileged actions
refused, the board pinned by OMVM_TEST_DT_COMPAT), with a PATH of only the
stubs and the harness's allowlist of ordinary host tools: run as root, no real
virsh, systemctl or hyprctl is reached, and the privileged tools omvm may call
are stubs that log and fail (each test asserts none was called). The Wayland
sockets live under a short temporary directory, since an AF_UNIX path is
limited to about 104 bytes.
"""
import base64
import json
import os
from pathlib import Path
import plistlib
import shutil
import socket
import stat
import subprocess
import tempfile
import textwrap
import time
import unittest
import xml.etree.ElementTree as ET

import omvm_harness as hz

ROOT = Path(__file__).resolve().parents[1]
QEMU_NS = "http://libvirt.org/schemas/domain/qemu/1.0"
Q = f"{{{QEMU_NS}}}"


def make_vm_json(version=2, ecid=0x1122334455667788):
    hw = base64.b64encode(plistlib.dumps({"DataRepresentationVersion": version})).decode()
    mid = base64.b64encode(plistlib.dumps({"ECID": ecid})).decode()
    return json.dumps({"hardwareModel": hw, "machineId": mid})


def write_executable(path: Path, body: str):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


# sun_path is 108 bytes on Linux, 104 on the BSDs and macOS (NUL included).
SUN_PATH_MAX = 103
# The longest path below the test's base directory that is a socket
# ("run/wayland-NN" plus slack for a longer name).
SOCKET_SUFFIX_MAX = 32


def short_tmpdir(prefix="omvm-dm-"):
    """A new temporary directory short enough for AF_UNIX sockets below it:
    under $TMPDIR when that is short, else under /tmp (a long TMPDIR, as macOS
    and some CI runners set, would make every bind fail)."""
    d = tempfile.mkdtemp(prefix=prefix)
    if len(os.fsencode(d)) + SOCKET_SUFFIX_MAX <= SUN_PATH_MAX:
        return d
    os.rmdir(d)
    if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK | os.X_OK):
        return tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    return tempfile.mkdtemp(prefix=prefix)   # make_unix_socket skips if still too long


def make_unix_socket(path: Path):
    """Create a listening Unix domain socket at `path` and return it (caller
    closes). A path too long for sun_path skips the test instead of failing it."""
    if len(os.fsencode(str(path))) > SUN_PATH_MAX:
        raise unittest.SkipTest(f"socket path too long for AF_UNIX ({len(str(path))} bytes): {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    return srv


def parse_domain_xml(xml_text: str):
    root = ET.fromstring(xml_text)
    cmdline = root.find(f"{Q}commandline")
    args = [el.attrib["value"] for el in cmdline.findall(f"{Q}arg")] if cmdline is not None else []
    envs = {el.attrib["name"]: el.attrib["value"] for el in cmdline.findall(f"{Q}env")} if cmdline is not None else {}
    return root, args, envs


class DisplayModeHarness:
    """Offline harness for `omvm virt` and `omvm mode` with stubbed virsh/hyprctl/systemctl."""

    def __init__(self, base: Path):
        self.base = base
        self.sockets = []
        self.stub_bin = base / "bin"
        self.stub_bin.mkdir()
        # Ordinary host tools by symlink (no /usr/bin or /bin on PATH).
        self.hostbin = hz.host_tools_dir(base / "hostbin")
        self.calls_log = base / "calls.log"
        self.calls_log.write_text("")
        self.dt = base / "dt-compatible"
        self.dt.write_bytes(hz.DEFAULT_BOARD)
        self.data = base / "data"
        self.upstream = self.data / "upstream"
        self.images = self.data / "images"
        self.runtime = base / "run"
        self.runtime.mkdir()
        self.pkg_mesa = base / "pkg-mesa"
        self.headless_icd = self.pkg_mesa / "headless" / "share" / "vulkan" / "icd.d" / "asahi_icd.aarch64.json"
        self.wayland_icd = self.pkg_mesa / "wayland" / "share" / "vulkan" / "icd.d" / "asahi_icd.aarch64.json"
        self.headless_icd.parent.mkdir(parents=True)
        self.wayland_icd.parent.mkdir(parents=True)
        self.headless_icd.write_text('{"file_format_version":"1.0.0","ICD":{"library_path":"headless"}}\n')
        self.wayland_icd.write_text('{"file_format_version":"1.0.0","ICD":{"library_path":"wayland"}}\n')

        bundle = self.images / "tahoe-26.4-25E246-v1"
        (bundle / "guest").mkdir(parents=True)
        (bundle / "guest" / "disk.img").write_bytes(b"disk")
        (bundle / "guest" / "aux.img.trimmed").write_bytes(b"aux")
        (bundle / "guest" / "vm.json").write_text(make_vm_json(version=2))
        (self.upstream / ".git").mkdir(parents=True)
        (self.upstream / "artifacts" / "firmware").mkdir(parents=True)
        (self.upstream / "artifacts" / "firmware" / "AVPBooter.vmapple2.26.4.bin").write_bytes(b"boot")
        (self.upstream / "scripts").mkdir(parents=True)
        write_executable(self.upstream / "scripts" / "extract-ecid.py", "#!/usr/bin/env python3\nprint('1234567890')\n")

        self.basic_qemu = base / "qemu-vmapple" / "qemu-system-aarch64"
        self.basic_qemu.parent.mkdir(parents=True)
        # qemu-vmapple's vmapple-virtio-blk-pci takes apple-vendor-cap, which
        # `omvm virt` checks before defining a v2 VM.
        write_executable(self.basic_qemu, "#!/usr/bin/env bash\n"
                         "[ \"$1 $2\" = \"-device vmapple-virtio-blk-pci,help\" ] && echo '  apple-vendor-cap=<bool>'\n"
                         "exit 0\n")

        self.domains_dir = base / "libvirt-domains"
        self.domains_dir.mkdir()
        self.virsh_log = base / "virsh.log"
        self.tmp = base / "tmp"
        self.tmp.mkdir()
        self.systemctl_env_file = base / "systemd-user.env"
        self.systemctl_env_file.write_text("")
        self.enabled_units = base / "enabled-units"
        self.enabled_units.write_text("")
        self.hypr_monitors_json = json.dumps([
            {
                "name": "eDP-1",
                "width": 3024,
                "height": 1964,
                "physicalWidth": 302,
                "refreshRate": 120.0,
                "scale": 2.0,
            }
        ])
        self.hypr_sig_required = ""

        log = hz.q(self.calls_log)
        for tool in hz.DENIED_TOOLS:
            write_executable(self.stub_bin / tool, textwrap.dedent(f"""\
                #!/usr/bin/env bash
                echo "DENIED {tool} $*" >> {log}
                echo "omvm test harness: {tool} is not available in tests" >&2
                exit 1
            """))
        write_executable(self.stub_bin / "git", "#!/usr/bin/env bash\nexit 0\n")
        write_executable(self.stub_bin / "gsettings", "#!/usr/bin/env bash\nexit 1\n")
        write_executable(self.stub_bin / "ss", "#!/usr/bin/env bash\nexit 0\n")
        write_executable(self.stub_bin / "ssh", f'#!/usr/bin/env bash\necho "ssh $*" >> {log}\nexit 0\n')
        if hz.REAL_CP is None:
            raise RuntimeError("omvm test harness: no cp on this host")
        write_executable(
            self.stub_bin / "cp",
            "#!/usr/bin/env bash\nargs=()\nfor a in \"$@\"; do [ \"$a\" = --reflink=auto ] && continue; "
            f"args+=(\"$a\"); done\nexec {hz.q(hz.REAL_CP)} \"${{args[@]}}\"\n",
        )
        write_executable(
            self.stub_bin / "systemctl",
            textwrap.dedent(f"""\
                #!/usr/bin/env bash
                if [ "${{1:-}}" = --user ] && [ "${{2:-}}" = show-environment ]; then
                    cat "{self.systemctl_env_file}"
                    exit 0
                fi
                if [ "${{1:-}}" = --user ] && [ "${{2:-}}" = is-enabled ]; then
                    for a in "$@"; do grep -qxF -- "$a" "{self.enabled_units}" && exit 0; done
                    exit 1
                fi
                exit 0
            """),
        )
        write_executable(
            self.stub_bin / "virsh",
            textwrap.dedent(f"""\
                #!/usr/bin/env bash
                while [ $# -gt 0 ]; do
                    case "$1" in
                    -q) shift ;;
                    -c) shift 2 ;;
                    *) break ;;
                    esac
                done
                echo "$*" >> "{self.virsh_log}"
                cmd="${{1:-}}"
                case "$cmd" in
                define)
                    name="$(python3 -c 'import sys,xml.etree.ElementTree as ET; print(ET.parse(sys.argv[1]).findtext("name"))' "$2")"
                    cp "$2" "{self.domains_dir}/$name.xml"
                    ;;
                dumpxml)
                    shift
                    [ "${{1:-}}" = --inactive ] && shift
                    f="{self.domains_dir}/$1.xml"
                    [ -f "$f" ] || exit 1
                    cat "$f"
                    ;;
                dominfo)
                    f="{self.domains_dir}/$2.xml"
                    [ -f "$f" ] || exit 1
                    echo "Name:           $2"
                    echo "Autostart:      $(cat "{self.domains_dir}/$2.autostart" 2>/dev/null || echo disable)"
                    ;;
                domstate)
                    f="{self.domains_dir}/$2.xml"
                    [ -f "$f" ] || exit 1
                    cat "{self.domains_dir}/$2.state" 2>/dev/null || echo "shut off"
                    ;;
                vncdisplay)
                    echo "127.0.0.1:0"
                    ;;
                autostart)
                    if [ "${{2:-}}" = --disable ]; then echo disable > "{self.domains_dir}/$3.autostart"
                    else echo enable > "{self.domains_dir}/$2.autostart"; fi
                    ;;
                start)
                    echo running > "{self.domains_dir}/$2.state"
                    ;;
                shutdown|destroy)
                    rm -f "{self.domains_dir}/$2.state"
                    ;;
                resume|undefine)
                    exit 0
                    ;;
                *)
                    exit 0
                    ;;
                esac
            """),
        )
        self.write_hyprctl(enabled=True)
        # bin/omvm with its root PATH reset removed and __priv refused.
        self.omvm = hz.omvm_wrapper(base)

    def set_monitors(self, monitors, require_sig=""):
        """What `hyprctl monitors -j` reports (a list of monitor dicts)."""
        self.hypr_monitors_json = json.dumps(monitors)
        self.write_hyprctl(enabled=True, require_sig=require_sig)

    def denied_calls(self):
        return [l for l in self.calls_log.read_text().splitlines() if l.startswith("DENIED ")]

    def write_hyprctl(self, enabled=True, require_sig=""):
        self.hypr_sig_required = require_sig
        if not enabled:
            write_executable(self.stub_bin / "hyprctl", "#!/usr/bin/env bash\nexit 1\n")
            return
        monitors_file = self.base / "hypr-monitors.json"
        monitors_file.write_text(self.hypr_monitors_json)
        write_executable(
            self.stub_bin / "hyprctl",
            textwrap.dedent(f"""\
                #!/usr/bin/env bash
                req="{require_sig}"
                if [ -n "$req" ] && [ "${{HYPRLAND_INSTANCE_SIGNATURE:-}}" != "$req" ]; then
                    exit 1
                fi
                if [ "${{1:-}}" = monitors ] && [ "${{2:-}}" = -j ]; then
                    cat "{monitors_file}"
                    exit 0
                fi
                exit 1
            """),
        )

    def add_wayland_socket(self, name="wayland-1"):
        srv = make_unix_socket(self.runtime / name)
        self.sockets.append(srv)
        return self.runtime / name

    def add_hypr_instance(self, sig="sig-test-123"):
        d = self.runtime / "hypr" / sig
        d.mkdir(parents=True, exist_ok=True)
        return sig

    def age(self, path, seconds_ago):
        """Set a socket's or directory's mtime: `ls -t` picks the newest."""
        t = time.time() - seconds_ago
        os.utime(path, (t, t))

    def close(self):
        for s in self.sockets:
            try:
                s.close()
            except OSError:
                pass
        self.sockets.clear()

    def base_env(self, extra=None):
        env = {
            # Only the stubs and the allowlisted host tools: no /usr/bin, /bin.
            "PATH": f"{self.stub_bin}:{self.hostbin}",
            "HOME": str(self.base),
            "LANG": "C.UTF-8",
            "XDG_CONFIG_HOME": str(self.base / "config"),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "OMVM_DATA": str(self.data),
            "OMVM_UPSTREAM": str(self.upstream),
            "OMVM_IMAGES": str(self.images),
            "OMVM_SHARE": str(ROOT / "share"),
            "OMVM_KEY": str(self.base / "key"),
            "OMVM_GUEST_USER": "testuser",
            "OMVM_QEMU": str(self.basic_qemu),
            "OMVM_PKG_MESA": str(self.pkg_mesa),
            # Never the host's own Asahi ICD (/usr/share/vulkan/icd.d).
            "OMVM_SYS_ICD": str(self.base / "no-system-icd" / "asahi_icd.aarch64.json"),
            # Never the host's own KVM switches: both read Y here.
            "OMVM_SYS_KVM_PARAMS": str(hz.fake_kvm_params(self.base / "sys-kvm-params")),
            "TMPDIR": str(self.tmp),
            # A supported board that is not J314c, read from this file (not
            # /proc/device-tree) by the wrapper.
            "OMVM_TEST_DT_COMPAT": str(self.dt),
        }
        if extra:
            env.update(extra)
        return env

    def run_omvm(self, *args, env_extra=None):
        return subprocess.run(
            [str(self.omvm), *args],
            env=self.base_env(env_extra),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def domain_xml(self, name="macos"):
        return (self.domains_dir / f"{name}.xml").read_text()

    def state(self, name="macos"):
        f = self.domains_dir / f"{name}.state"
        return f.read_text().strip() if f.exists() else "shut off"


def setUpModule():
    # jq reads hyprctl's monitors: without it every local-mode test would fail
    # with a misleading "screen unknown".
    missing = [t for t in ("jq", "python3", "bash") if t in hz.missing_host_tools()]
    if missing:
        raise unittest.SkipTest(f"host tools missing: {', '.join(missing)}")


class DefaultLocalDisplayModeTests(unittest.TestCase):
    def setUp(self):
        self._td = short_tmpdir()
        self.addCleanup(shutil.rmtree, self._td, ignore_errors=True)
        self.h = DisplayModeHarness(Path(self._td))
        self.addCleanup(self.h.close)

    def tearDown(self):
        # No test here may reach a privileged host tool (sudo, pkill, ...).
        self.assertEqual(self.h.denied_calls(), [])

    def assert_local_xml(self, xml_text: str, expect_wl="wayland-1", remote_icd=None,
                         res="3024x1964@254", refresh="120"):
        root, args, envs = parse_domain_xml(xml_text)
        self.assertIsNone(root.find("devices/graphics[@type='vnc']"), "local mode must omit VNC graphics")
        self.assertEqual(envs["REIMS_VGPU_WINDOW"], "1")
        self.assertEqual(envs["REIMS_VGPU_WINDOW_BORDERLESS"], "1")
        self.assertEqual(envs["REIMS_VGPU_WINDOW_REFRESH"], refresh)
        self.assertEqual(envs["REIMS_VGPU_MAX_REFRESH_HZ"], refresh)
        self.assertEqual(envs["WAYLAND_DISPLAY"], expect_wl)
        self.assertEqual(envs["XDG_RUNTIME_DIR"], str(self.h.runtime))
        self.assertEqual(envs["VK_DRIVER_FILES"], str(self.h.wayland_icd))
        self.assertEqual(envs["OMVM_REMOTE_VK_DRIVER_FILES"], str(remote_icd or self.h.headless_icd))
        res = f"apple-gfx-mmio.resolution={res}"
        self.assertEqual(sum(a.startswith("apple-gfx-mmio.resolution=") for a in args), 1, args)
        self.assertEqual(args.count(res), 1)
        self.assertEqual(args[args.index(res) - 1], "-global")

    def assert_remote_xml(self, xml_text: str, icd=None):
        root, args, envs = parse_domain_xml(xml_text)
        self.assertIsNotNone(root.find("devices/graphics[@type='vnc']"), "remote mode must have VNC graphics")
        self.assertEqual(envs["REIMS_VGPU_WINDOW"], "0")
        self.assertEqual(envs["REIMS_VGPU_MAX_REFRESH_HZ"], "60")
        self.assertEqual(envs["VK_DRIVER_FILES"], str(icd or self.h.headless_icd))
        self.assertNotIn("OMVM_REMOTE_VK_DRIVER_FILES", envs)
        self.assertNotIn("WAYLAND_DISPLAY", envs)
        self.assertFalse(any(a.startswith("apple-gfx-mmio.resolution=") for a in args))

    def test_fresh_desktop_virt_defaults_to_local_with_wayland_icd(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-sig-1")
        self.h.write_hyprctl(enabled=True, require_sig=sig)

        res = self.h.run_omvm(
            "virt", "macos", "tahoe-26.4-25E246-v1",
            env_extra={"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("local mode", res.stdout)
        self.assert_local_xml(self.h.domain_xml("macos"), expect_wl="wayland-1")
        # domain.xml saved on disk also reflects the defined local domain.
        self.assert_local_xml((self.h.images / "vms" / "macos" / "domain.xml").read_text(), expect_wl="wayland-1")
        self.assertIn("autostart --disable macos", self.h.virsh_log.read_text())
        # `omvm mode macos` reports local.
        m = self.h.run_omvm("mode", "macos")
        self.assertEqual(m.returncode, 0, m.stderr)
        self.assertEqual(m.stdout.strip(), "local")

    def test_systemd_service_env_resolves_wayland_and_hyprland_via_systemctl(self):
        # Simulates omarchy-macos-vm-creating.service where WAYLAND_DISPLAY and
        # HYPRLAND_INSTANCE_SIGNATURE are absent from the process env, but exported
        # in `systemctl --user show-environment`. A newer socket and a newer hypr
        # directory (a second, stale session) are there too: only the systemctl
        # lookup gives the right pair (the newest-first fallback would not).
        live = self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-systemd-sig")
        self.h.age(live, 600)
        self.h.age(self.h.runtime / "hypr" / sig, 600)
        self.h.add_wayland_socket("wayland-3")
        self.h.add_hypr_instance("hypr-stale-newer")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        self.h.systemctl_env_file.write_text(
            f"WAYLAND_DISPLAY=wayland-1\nHYPRLAND_INSTANCE_SIGNATURE={sig}\n"
        )

        res = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_local_xml(self.h.domain_xml("macos"), expect_wl="wayland-1")

        # The control: without the systemd environment the newest pair is
        # taken, and hyprctl (which wants the live signature) cannot answer.
        self.h.systemctl_env_file.write_text("")
        res = self.h.run_omvm("virt", "other", "tahoe-26.4-25E246-v1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("local display unavailable (screen unknown", res.stdout)
        self.assert_remote_xml(self.h.domain_xml("other"))

    def test_systemd_service_falls_back_to_runtime_dir_sockets_and_hypr_dir(self):
        # Even if `systemctl --user show-environment` has neither variable,
        # wl_display and hypr_env resolve them from $XDG_RUNTIME_DIR: the
        # newest wayland-N socket and hypr/ directory.
        self.h.age(self.h.add_wayland_socket("wayland-1"), 600)
        self.h.age(self.h.runtime / "hypr" / self.h.add_hypr_instance("hypr-old-sig"), 600)
        self.h.add_wayland_socket("wayland-2")
        sig = self.h.add_hypr_instance("hypr-runtime-sig")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        self.h.systemctl_env_file.write_text("")

        res = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_local_xml(self.h.domain_xml("macos"), expect_wl="wayland-2")

    def test_stale_wayland_display_env_falls_through_to_live_socket(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-sig-live")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        self.h.systemctl_env_file.write_text(f"WAYLAND_DISPLAY=wayland-1\nHYPRLAND_INSTANCE_SIGNATURE={sig}\n")

        res = self.h.run_omvm(
            "virt", "macos", "tahoe-26.4-25E246-v1",
            env_extra={"WAYLAND_DISPLAY": "wayland-99"},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_local_xml(self.h.domain_xml("macos"), expect_wl="wayland-1")

    def test_explicit_remote_mode_flags_and_env_override_local_default(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-sig-rem")
        self.h.write_hyprctl(enabled=True, require_sig=sig)

        cases = [
            ("rem1", ("virt", "rem1", "tahoe-26.4-25E246-v1", "--mode", "remote"), {}),
            ("rem2", ("virt", "rem2", "tahoe-26.4-25E246-v1", "--mode=remote"), {}),
            ("rem3", ("virt", "rem3", "tahoe-26.4-25E246-v1", "--remote"), {}),
            ("rem4", ("virt", "rem4", "tahoe-26.4-25E246-v1"), {"OMVM_MODE": "remote"}),
        ]
        for vm, argv, extra in cases:
            with self.subTest(vm=vm):
                env_extra = {"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig}
                env_extra.update(extra)
                res = self.h.run_omvm(*argv, env_extra=env_extra)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assert_remote_xml(self.h.domain_xml(vm))

        # gui.env OMVM_MODE=remote also overrides the default for new VMs.
        cfg = self.h.base / "config" / "omvm" / "gui.env"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("OMVM_MODE=remote\n")
        res = self.h.run_omvm(
            "virt", "rem5", "tahoe-26.4-25E246-v1",
            env_extra={"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_remote_xml(self.h.domain_xml("rem5"))

    def test_omvm_mode_remote_and_back_to_local_round_trips_icds(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-sig-rt")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        self.h.systemctl_env_file.write_text(
            f"WAYLAND_DISPLAY=wayland-1\nHYPRLAND_INSTANCE_SIGNATURE={sig}\n"
        )

        # Fresh VM starts in local mode. Its remote ICD is a custom one (not
        # the packaged headless default icd_for sb would give back), so the
        # round trip shows OMVM_REMOTE_VK_DRIVER_FILES is what restores it.
        custom = self.h.base / "custom-sb" / "asahi_icd.aarch64.json"
        custom.parent.mkdir()
        custom.write_text("{}\n")
        r1 = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1", env_extra={"OMVM_VK_ICD": str(custom)})
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assert_local_xml(self.h.domain_xml("macos"), expect_wl="wayland-1", remote_icd=custom)

        # Switch explicitly to remote via `omvm mode remote macos` (no
        # OMVM_VK_ICD now): the saved remote ICD comes back.
        r2 = self.h.run_omvm("mode", "remote", "macos")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assert_remote_xml(self.h.domain_xml("macos"), icd=custom)
        self.assertEqual(self.h.run_omvm("mode", "macos").stdout.strip(), "remote")

        # Switch back to local via `omvm mode local macos` with neither
        # WAYLAND_DISPLAY nor HYPRLAND_INSTANCE_SIGNATURE in the environment:
        # both come from systemd's user environment (a newer, stale hypr
        # directory is there too, and hyprctl only answers the live signature).
        self.h.age(self.h.runtime / "hypr" / sig, 600)
        self.h.add_hypr_instance("hypr-stale-newer")
        (self.h.domains_dir / "macos.autostart").write_text("enable\n")
        self.h.virsh_log.write_text("")
        r3 = self.h.run_omvm("mode", "local", "macos")
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        self.assert_local_xml(self.h.domain_xml("macos"), expect_wl="wayland-1", remote_icd=custom)
        # Local mode turns libvirt autostart off (omvm-vm@NAME starts it once
        # the session is up), even when it was on.
        log = self.h.virsh_log.read_text().splitlines()
        self.assertIn("autostart --disable macos", log)
        self.assertEqual((self.h.domains_dir / "macos.autostart").read_text().strip(), "disable")
        self.assertEqual(self.h.run_omvm("mode", "macos").stdout.strip(), "local")

    def test_redefine_preserves_existing_mode_and_switches_cleanly_when_requested(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-sig-redef")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        self.h.systemctl_env_file.write_text(
            f"WAYLAND_DISPLAY=wayland-1\nHYPRLAND_INSTANCE_SIGNATURE={sig}\n"
        )

        # Define explicitly in remote mode.
        r1 = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1", "--mode", "remote")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assert_remote_xml(self.h.domain_xml("macos"))

        # Plain redefine preserves remote mode (does not flip back to local).
        r2 = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assert_remote_xml(self.h.domain_xml("macos"))

        # Explicit `--mode local` on existing remote VM switches to local with the
        # WAYLAND ICD (must NOT steal the remote headless ICD into OMVM_LOCAL_ICD).
        r3 = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1", "--mode", "local")
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        self.assert_local_xml(self.h.domain_xml("macos"), expect_wl="wayland-1")

        # Redefining an existing local VM without a Wayland session fails closed
        # and leaves the existing local definition untouched.
        self.h.close()
        (self.h.runtime / "wayland-1").unlink()
        before = self.h.domain_xml("macos")
        r4 = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1")
        self.assertNotEqual(r4.returncode, 0)
        self.assertIn("definition left as it was", r4.stderr)
        self.assertEqual(self.h.domain_xml("macos"), before)

    def test_headless_default_falls_back_to_remote_while_explicit_local_fails_closed(self):
        self.h.write_hyprctl(enabled=False)

        # Explicit `--mode local` without Wayland fails closed.
        r_exp = self.h.run_omvm("virt", "explocal", "tahoe-26.4-25E246-v1", "--mode", "local")
        self.assertNotEqual(r_exp.returncode, 0)
        self.assertIn("explocal: local mode requested (no Wayland session in", r_exp.stderr)
        self.assertFalse((self.h.domains_dir / "explocal.xml").exists())
        self.assertFalse((self.h.images / "vms" / "explocal").exists())

        # Default (no explicit mode) on headless host warns and falls back to remote.
        r_def = self.h.run_omvm("virt", "headlessvm", "tahoe-26.4-25E246-v1")
        self.assertEqual(r_def.returncode, 0, r_def.stdout + r_def.stderr)
        self.assertIn("local display unavailable (no Wayland session", r_def.stdout)
        self.assertIn("defining in remote (VNC) mode", r_def.stdout)
        self.assert_remote_xml(self.h.domain_xml("headlessvm"))

    def test_explicit_local_fails_closed_without_a_screen_or_wayland_icd(self):
        # A Wayland socket is there, so the screen check is what stops it.
        self.h.add_wayland_socket("wayland-1")
        self.h.write_hyprctl(enabled=False)
        r = self.h.run_omvm("virt", "noscreen", "tahoe-26.4-25E246-v1", "--mode", "local")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("noscreen: local mode requested (screen unknown from hyprctl", r.stderr)
        self.assertFalse((self.h.images / "vms" / "noscreen").exists())
        r = self.h.run_omvm("virt", "noscreen", "tahoe-26.4-25E246-v1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("local display unavailable (screen unknown", r.stdout)
        self.assert_remote_xml(self.h.domain_xml("noscreen"))

        # Socket and screen, but no Wayland-capable ICD.
        sig = self.h.add_hypr_instance("hypr-icd")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        self.h.wayland_icd.unlink()
        env = {"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig}
        r = self.h.run_omvm("virt", "noicd", "tahoe-26.4-25E246-v1", "--mode", "local", env_extra=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("noicd: local mode requested (no Mesa with Wayland WSI at", r.stderr)
        self.assertFalse((self.h.images / "vms" / "noicd").exists())
        r = self.h.run_omvm("virt", "noicd", "tahoe-26.4-25E246-v1", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("local display unavailable (no Mesa with Wayland WSI", r.stdout)
        self.assert_remote_xml(self.h.domain_xml("noicd"))

    def test_local_mode_error_wording_names_where_the_mode_came_from(self):
        self.h.write_hyprctl(enabled=False)
        # OMVM_MODE (environment or gui.env) for a new VM.
        r = self.h.run_omvm("virt", "cfgvm", "tahoe-26.4-25E246-v1", env_extra={"OMVM_MODE": "local"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cfgvm: local mode requested by OMVM_MODE (no Wayland session", r.stderr)
        cfg = self.h.base / "config" / "omvm" / "gui.env"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("OMVM_MODE=local\n")
        r = self.h.run_omvm("virt", "cfgvm", "tahoe-26.4-25E246-v1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cfgvm: local mode requested by OMVM_MODE (", r.stderr)
        self.assertFalse((self.h.images / "vms" / "cfgvm").exists())
        cfg.write_text("")

        # --mode local on an existing remote VM: "requested", definition kept.
        r = self.h.run_omvm("virt", "vm1", "tahoe-26.4-25E246-v1", "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        before = self.h.domain_xml("vm1")
        r = self.h.run_omvm("virt", "vm1", "--mode", "local")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("vm1: local mode requested (no Wayland session", r.stderr)
        self.assertIn(": definition left as it was", r.stderr)
        self.assertNotIn("vm1 is in local mode", r.stderr)
        self.assertEqual(self.h.domain_xml("vm1"), before)

        # An existing local VM ("is in local mode": the mode came from its
        # definition). OMVM_MODE never changes an existing VM's mode.
        self.h.close()
        sock = self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-wording")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        env = {"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig}
        r = self.h.run_omvm("virt", "vm2", "tahoe-26.4-25E246-v1", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.h.close()
        sock.unlink()
        before = self.h.domain_xml("vm2")
        r = self.h.run_omvm("virt", "vm2", env_extra={"OMVM_MODE": "remote"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("vm2 is in local mode (no Wayland session", r.stderr)
        self.assertIn("definition left as it was (or: omvm virt vm2 --mode remote)", r.stderr)
        self.assertEqual(self.h.domain_xml("vm2"), before)
        # As the message says: --mode remote works without a session.
        r = self.h.run_omvm("virt", "vm2", "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_remote_xml(self.h.domain_xml("vm2"))

    def test_local_flag_defines_a_local_vm(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-local-flag")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        env = {"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig, "OMVM_MODE": "remote"}
        # --local beats OMVM_MODE=remote.
        r = self.h.run_omvm("virt", "lvm", "tahoe-26.4-25E246-v1", "--local", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_local_xml(self.h.domain_xml("lvm"))
        self.assertIn("autostart --disable lvm", self.h.virsh_log.read_text())

    def test_local_to_local_redefine_keeps_its_wayland_icd(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-l2l")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        env = {"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig}
        custom = self.h.base / "custom-wl" / "asahi_icd.aarch64.json"
        custom.parent.mkdir()
        custom.write_text("{}\n")
        # A custom remote ICD too, unlike the packaged headless default, so the
        # way back to remote below shows the saved one is used.
        remote = self.h.base / "custom-sb" / "asahi_icd.aarch64.json"
        remote.parent.mkdir()
        remote.write_text("{}\n")
        r = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1",
                            env_extra={**env, "OMVM_LOCAL_ICD": str(custom), "OMVM_VK_ICD": str(remote)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        _, _, envs = parse_domain_xml(self.h.domain_xml("macos"))
        self.assertEqual(envs["VK_DRIVER_FILES"], str(custom))
        self.assertEqual(envs["OMVM_REMOTE_VK_DRIVER_FILES"], str(remote))
        # A plain redefine (no OMVM_LOCAL_ICD now) keeps the VM's own local ICD
        # and its saved remote one; it is not reset to the packaged Wayland ICD.
        r = self.h.run_omvm("virt", "macos", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        _, _, envs = parse_domain_xml(self.h.domain_xml("macos"))
        self.assertEqual(envs["VK_DRIVER_FILES"], str(custom))
        self.assertEqual(envs["OMVM_REMOTE_VK_DRIVER_FILES"], str(remote))
        # Its local ICD gone: the redefine fails closed, definition kept.
        before = self.h.domain_xml("macos")
        custom.unlink()
        r = self.h.run_omvm("virt", "macos", env_extra=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"macos is in local mode (no Mesa with Wayland WSI at {custom}", r.stderr)
        self.assertEqual(self.h.domain_xml("macos"), before)
        # Back to remote: exactly the remote ICD it had (OMVM_VK_ICD unset now).
        r = self.h.run_omvm("virt", "macos", "--mode", "remote", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_remote_xml(self.h.domain_xml("macos"), icd=remote)

    def test_local_to_remote_autostart_only_for_a_keepalive_vm(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-auto")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        env = {"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig}
        for vm, keepalive in (("keep", True), ("plain", False)):
            with self.subTest(vm=vm):
                try:
                    r = self.h.run_omvm("virt", vm, "tahoe-26.4-25E246-v1", env_extra=env)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assert_local_xml(self.h.domain_xml(vm))
                    if keepalive:
                        self.h.enabled_units.write_text(f"omvm-vm@{vm}.timer\n")
                    self.h.virsh_log.write_text("")
                    r = self.h.run_omvm("virt", vm, "--mode", "remote", env_extra=env)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assert_remote_xml(self.h.domain_xml(vm))
                    log = self.h.virsh_log.read_text().splitlines()
                    self.assertEqual(f"autostart {vm}" in log, keepalive, log)
                    self.assertNotIn(f"autostart --disable {vm}", log)
                finally:   # a failed `keep` must not leak its timer into `plain`
                    self.h.enabled_units.write_text("")

    def test_omvm_mode_remote_turns_autostart_on_only_for_a_keepalive_vm(self):
        self.h.add_wayland_socket("wayland-1")
        sig = self.h.add_hypr_instance("hypr-mode-auto")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        env = {"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig}
        for vm, keepalive in (("mkeep", True), ("mplain", False)):
            with self.subTest(vm=vm):
                try:
                    r = self.h.run_omvm("virt", vm, "tahoe-26.4-25E246-v1", env_extra=env)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assert_local_xml(self.h.domain_xml(vm))
                    if keepalive:
                        self.h.enabled_units.write_text(f"omvm-vm@{vm}.timer\n")
                    self.h.virsh_log.write_text("")
                    r = self.h.run_omvm("mode", "remote", vm, env_extra=env)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assert_remote_xml(self.h.domain_xml(vm))
                    log = self.h.virsh_log.read_text().splitlines()
                    self.assertEqual(f"autostart {vm}" in log, keepalive, log)
                    self.assertNotIn(f"autostart --disable {vm}", log)
                finally:
                    self.h.enabled_units.write_text("")

    def test_redefine_keeps_autostart_on(self):
        r = self.h.run_omvm("virt", "auto", "tahoe-26.4-25E246-v1", "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (self.h.domains_dir / "auto.autostart").write_text("enable\n")   # omvm remote keepalive did this
        self.h.virsh_log.write_text("")
        r = self.h.run_omvm("virt", "auto")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = self.h.virsh_log.read_text().splitlines()
        self.assertIn("autostart auto", log)
        self.assertNotIn("autostart --disable auto", log)
        self.assertEqual((self.h.domains_dir / "auto.autostart").read_text().strip(), "enable")

    def test_omvm_mode_local_fails_closed_before_the_shutdown(self):
        r = self.h.run_omvm("virt", "mvm", "tahoe-26.4-25E246-v1", "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (self.h.domains_dir / "mvm.state").write_text("running\n")
        before = self.h.domain_xml("mvm")
        vmdir = self.h.images / "vms" / "mvm"

        def check(r, msg):
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(msg, r.stderr)
            self.assertEqual(self.h.domain_xml("mvm"), before)
            self.assertEqual(self.h.state("mvm"), "running")
            log = self.h.virsh_log.read_text().splitlines()
            for verb in ("shutdown mvm", "define", "start mvm"):
                self.assertFalse(any(l.startswith(verb) for l in log), log)
            self.assertEqual(list(vmdir.glob("domain-remote-*.xml")), [])

        # No Wayland socket.
        self.h.write_hyprctl(enabled=False)
        self.h.virsh_log.write_text("")
        check(self.h.run_omvm("mode", "local", "mvm"), "no Wayland session")
        # A socket, but no screen from hyprctl.
        self.h.add_wayland_socket("wayland-1")
        self.h.virsh_log.write_text("")
        check(self.h.run_omvm("mode", "local", "mvm", env_extra={"WAYLAND_DISPLAY": "wayland-1"}),
              "mvm: screen unknown")
        # Socket and screen, but no Wayland ICD (and no system one either).
        sig = self.h.add_hypr_instance("hypr-mode-icd")
        self.h.write_hyprctl(enabled=True, require_sig=sig)
        self.h.wayland_icd.unlink()
        self.h.virsh_log.write_text("")
        check(self.h.run_omvm("mode", "local", "mvm",
                              env_extra={"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig}),
              "no Mesa with Wayland WSI")

    # ---- the screen local mode sizes the guest for (local_screen)

    EDP = {"name": "eDP-1", "width": 3024, "height": 1964, "physicalWidth": 302,
           "refreshRate": 120.0, "scale": 2.0}
    EXTERNAL = {"name": "DP-1", "width": 3840, "height": 2160, "physicalWidth": 600,
                "refreshRate": 60.0, "scale": 1.5}

    def local_session(self, sig, monitors=None):
        self.h.add_wayland_socket("wayland-1")
        self.h.add_hypr_instance(sig)
        if monitors is None:
            self.h.write_hyprctl(enabled=False)
        else:
            self.h.set_monitors(monitors, require_sig=sig)
        return {"WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": sig}

    def test_builtin_edp_is_preferred_over_an_external_monitor(self):
        # The external monitor is listed first; the eDP panel is the one used.
        env = self.local_session("hypr-edp", [self.EXTERNAL, self.EDP])
        r = self.h.run_omvm("virt", "edp", "tahoe-26.4-25E246-v1", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_local_xml(self.h.domain_xml("edp"), res="3024x1964@254", refresh="120")

    def test_without_an_edp_panel_the_first_monitor_is_used(self):
        second = dict(self.EXTERNAL, name="HDMI-A-1", width=1920, height=1080, physicalWidth=530)
        env = self.local_session("hypr-ext", [self.EXTERNAL, second])
        r = self.h.run_omvm("virt", "ext", "tahoe-26.4-25E246-v1", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # 3840 * 25.4 / 600 = 162.56 -> 162 PPI.
        self.assert_local_xml(self.h.domain_xml("ext"), res="3840x2160@162", refresh="60")

    def test_unknown_physical_width_falls_back_to_110_ppi_times_scale(self):
        # physicalWidth 0 (a projector, some EDIDs): PPI = floor(110 * scale),
        # and a fractional refresh rate is rounded.
        mon = {"name": "eDP-1", "width": 2560, "height": 1600, "physicalWidth": 0,
               "refreshRate": 59.951, "scale": 1.5}
        env = self.local_session("hypr-nophys", [mon])
        r = self.h.run_omvm("virt", "nophys", "tahoe-26.4-25E246-v1", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_local_xml(self.h.domain_xml("nophys"), res="2560x1600@165", refresh="60")

    def test_local_resolution_and_refresh_overrides(self):
        # Both set: no Hyprland is needed at all (hyprctl fails here), which is
        # what every "screen unknown" message recommends.
        env = self.local_session("hypr-ovr", None)
        over = {"OMVM_LOCAL_RESOLUTION": "2560x1600@200", "OMVM_LOCAL_REFRESH": "90"}
        r = self.h.run_omvm("virt", "ovr", "tahoe-26.4-25E246-v1", "--mode", "local", env_extra={**env, **over})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_local_xml(self.h.domain_xml("ovr"), res="2560x1600@200", refresh="90")

        # `omvm mode local` takes them too.
        r = self.h.run_omvm("virt", "ovr2", "tahoe-26.4-25E246-v1", "--mode", "remote", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.h.run_omvm("mode", "local", "ovr2", env_extra={**env, **over})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_local_xml(self.h.domain_xml("ovr2"), res="2560x1600@200", refresh="90")

        # One override alone: the other value still comes from Hyprland.
        self.h.set_monitors([self.EDP], require_sig="hypr-ovr")
        r = self.h.run_omvm("virt", "half1", "tahoe-26.4-25E246-v1",
                            env_extra={**env, "OMVM_LOCAL_REFRESH": "60"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_local_xml(self.h.domain_xml("half1"), res="3024x1964@254", refresh="60")
        r = self.h.run_omvm("virt", "half2", "tahoe-26.4-25E246-v1",
                            env_extra={**env, "OMVM_LOCAL_RESOLUTION": "1512x982@127"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_local_xml(self.h.domain_xml("half2"), res="1512x982@127", refresh="120")

    def test_bad_local_overrides_are_refused(self):
        env = self.local_session("hypr-bad", None)
        r = self.h.run_omvm("virt", "badvm", "tahoe-26.4-25E246-v1", "--mode", "remote", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        before = self.h.domain_xml("badvm")
        for over, msg in (
            ({"OMVM_LOCAL_RESOLUTION": "2560x1600", "OMVM_LOCAL_REFRESH": "60"},
             "bad screen size '2560x1600' (OMVM_LOCAL_RESOLUTION is WxH@PPI)"),
            ({"OMVM_LOCAL_RESOLUTION": "2560x1600@200", "OMVM_LOCAL_REFRESH": "0"},
             "bad refresh rate '0' (OMVM_LOCAL_REFRESH is HZ)"),
            ({"OMVM_LOCAL_RESOLUTION": "2560x1600@200", "OMVM_LOCAL_REFRESH": "59.9"},
             "bad refresh rate '59.9' (OMVM_LOCAL_REFRESH is HZ)"),
        ):
            with self.subTest(over=over):
                r = self.h.run_omvm("mode", "local", "badvm", env_extra={**env, **over})
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(msg, r.stderr)
                self.assertEqual(self.h.domain_xml("badvm"), before)
                # A new VM asking for local mode with them fails closed too.
                r = self.h.run_omvm("virt", "badnew", "tahoe-26.4-25E246-v1", "--mode", "local",
                                    env_extra={**env, **over})
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("badnew: local mode requested (screen unknown", r.stderr)
                self.assertFalse((self.h.domains_dir / "badnew.xml").exists())

    def test_conflicting_and_invalid_mode_arguments_are_rejected(self):
        r1 = self.h.run_omvm("virt", "macos", "--local", "--remote")
        self.assertNotEqual(r1.returncode, 0)
        self.assertIn("conflicting display modes", r1.stderr)

        r2 = self.h.run_omvm("virt", "macos", "--mode", "bogus")
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("invalid --mode", r2.stderr)

        r3 = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1", env_extra={"OMVM_MODE": "bogus"})
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn("invalid OMVM_MODE='bogus'", r3.stderr)
        self.assertFalse((self.h.images / "vms" / "macos").exists())

        # The same in gui.env, for a new VM.
        cfg = self.h.base / "config" / "omvm" / "gui.env"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("OMVM_MODE=window\n")
        r4 = self.h.run_omvm("virt", "macos", "tahoe-26.4-25E246-v1")
        self.assertNotEqual(r4.returncode, 0)
        self.assertIn(f"invalid OMVM_MODE='window' (environment or {cfg}; expected 'local' or 'remote')", r4.stderr)
        self.assertFalse((self.h.images / "vms" / "macos").exists())
        self.assertFalse((self.h.domains_dir / "macos.xml").exists())


class HarnessSafetyTests(unittest.TestCase):
    """The guard behind every test above: run as root, bin/omvm would reset
    PATH to the system directories (dropping the stubs for the host's real
    virsh and systemctl); the wrapper has that reset removed, and the PATH it
    gets holds no system directory."""

    def test_omvm_runs_as_the_harness_wrapper_with_a_stub_only_path(self):
        td = short_tmpdir()
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        h = DisplayModeHarness(Path(td))
        src = h.omvm.read_text()
        self.assertIn("if ((EUID == 0)); then", src)
        self.assertNotRegex(src, r"(?m)^\s*export PATH=")
        self.assertIn("omvm test harness: root PATH reset removed", src)
        self.assertIn("omvm __priv is not available in tests", src)
        path = h.base_env()["PATH"].split(":")
        self.assertEqual(path, [str(h.stub_bin), str(h.hostbin)])
        for d in path:
            for tool in ("virsh", "systemctl", "hyprctl", "sudo", "pkill"):
                p = Path(d) / tool
                if p.exists():
                    self.assertEqual(d, str(h.stub_bin), p)
        for tool in ("virsh", "systemctl", "hyprctl", "git", "cp", *hz.DENIED_TOOLS):
            self.assertTrue((h.stub_bin / tool).is_file(), tool)
        # The command line is the wrapper itself, not `bash bin/omvm`.
        r = h.run_omvm("mode", "nosuchvm")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no libvirt VM 'nosuchvm'", r.stderr)
        # ... and asked the stub virsh, not a real one.
        self.assertIn("dumpxml --inactive nosuchvm", h.virsh_log.read_text())

    def test_short_tmpdir_avoids_a_long_tmpdir(self):
        long_parent = tempfile.mkdtemp(prefix="omvm-dm-long-")
        self.addCleanup(shutil.rmtree, long_parent, ignore_errors=True)
        deep = Path(long_parent) / ("x" * 60) / ("y" * 60)
        deep.mkdir(parents=True)
        saved = tempfile.tempdir
        tempfile.tempdir = str(deep)
        try:
            d = short_tmpdir()
        finally:
            tempfile.tempdir = saved
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.assertFalse(d.startswith(str(deep)), d)
        self.assertLessEqual(len(os.fsencode(d)) + SOCKET_SUFFIX_MAX, SUN_PATH_MAX)
        # And a socket path that is still too long is a skip, not an error.
        with self.assertRaises(unittest.SkipTest):
            make_unix_socket(deep / ("z" * 40) / "wayland-1")


if __name__ == "__main__":
    unittest.main()
