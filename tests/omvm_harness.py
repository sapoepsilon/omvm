#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Shared offline harness for running bin/omvm with stubbed host tools.

Not a test module itself (no test_ prefix). Every path is built under a
temporary directory (TMPDIR included, so omvm's own mktemp stays there): the
libvirt domains, systemd units, Hyprland, the board's device tree and the
user's configuration are all fakes, and nothing reaches a privileged host tool.

The board is a host fact a test pins: `omvm_wrapper` (and `omvm_lib`) make a
copy of bin/omvm whose `dt_compatible_file` and `board_compatible` read
$OMVM_TEST_DT_COMPAT (a file holding a device-tree compatible property,
NUL-separated, read by omvm's own `has_compatible` and `compatible_words`)
instead of /proc/device-tree, and whose `hw_supported`
matches those same words against omvm's OMVM_SOCS instead of reading the device
tree or running omarchy-hw-match-device-tree. OmvmEnv pins a supported board
that is not J314c (DEFAULT_BOARD) unless a test asks for another, so need_hw
passes and the apple-services gate stays closed by default.

The KVM switches every guest start checks (/sys/module/kvm/parameters
emulate_nisv_ldst and apple_pauth) are redirected: OMVM_SYS_KVM_PARAMS is a
directory in the test tree with both reading Y (OmvmEnv.set_kvm changes or
removes one), OMVM_PROC_CMDLINE a fake running command line, and
OMVM_LIMINE_DROPIN the Limine drop-in `omvm kvm-params` writes (limine-update
is a stub that logs, and fails while OmvmEnv.limine_fails exists). The packaged
QEMU path (OMVM_PKG_QEMU) points at a file that does not exist, so a host with
qemu-vmapple installed answers like one without. Not every host fact is redirected. `omvm doctor` reads
/proc/device-tree and /sys/class/power_supply itself, and doctor and setup
look at `uname -m`, `getconf PAGESIZE` and /dev/kvm: a test of those paths gets
the answer of the host it runs on (an x86_64 CI box and the J314c laptop
differ), so assert only on what comes before them. The system Vulkan driver
path is redirected (OMVM_SYS_ICD), and so are the packaged Mesa ICD
(OMVM_PKG_MESA) and the installed Apple helpers (OMVM_HELPERS_ROOT, a prefix
for /usr/local/libexec/omvm-apple-helpers and its units, which doctor, the
start-time staleness warning and virt-hook's admission gate test): a host with
either installed answers like one without.

bin/omvm resets PATH to the system directories when it runs as root; the copy
the harness makes (wrapper and `omvm_lib`) has that reset removed, so the stubs
stay in front even when the suite runs as root (most CI containers). Because a
root run would then reach real sysfs, every `__priv_*` action (cpufreq
governors written through a shell redirect, USB ACLs) is replaced by a refusal
in both copies, and the wrapper refuses `omvm __priv`. OmvmEnv's PATH holds
only its stubs and symlinks to an allowlist of ordinary host tools
(HOST_TOOLS): the host's /usr/bin and /bin are not on it, a host tool that is
missing becomes a stub that says so (exit 127), and the privileged tools omvm
can call (DENIED_TOOLS) are stubs that log the call and fail.

Stub state: virsh keeps each domain as files (NAME.xml, NAME.state,
NAME.autostart) and models define, undefine, start, shutdown, destroy, suspend
and resume; systemctl keeps enabled units (enable/disable, is-enabled) apart
from active ones (start/stop/restart, is-active), with --user, -q and --now
accepted anywhere.
"""
import base64
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import textwrap

ROOT = Path(__file__).resolve().parents[1]
SHARE = ROOT / "share"
OMVM = ROOT / "bin" / "omvm"
BUNDLE = "tahoe-26.4-25E246-v1"

J314C = b"apple,j314c\0apple,t6001\0apple,arm-platform\0"
J413 = b"apple,j413\0apple,t8112\0apple,arm-platform\0"
# A supported M2 board that is not J314c: OmvmEnv's board unless a test picks one.
DEFAULT_BOARD = J413
_DEFAULT = object()

DISPATCH = '\ncase "${1:-help}" in\n'
# bin/omvm: `if ((EUID == 0)); then export PATH=/usr/bin:...; ...; fi`
ROOT_PATH_RESET = re.compile(r"(if \(\(EUID == 0\)\); then\n)([ \t]*)export PATH=[^\n]*\n")
ROOT_PATH_RESET_REPLACEMENT = r"\1\2: # omvm test harness: root PATH reset removed\n"

# Ordinary, unprivileged tools bin/omvm, share/ and the stubs use, resolved on
# the host once (wherever they live: /usr/bin, NixOS profiles, Homebrew, ...).
HOST_TOOLS = (
    "bash", "sh", "env", "python3", "awk", "base64", "basename", "cat", "chmod", "cmp",
    "comm", "cut", "date", "dd", "df", "dirname", "du", "fallocate", "false", "file",
    "find", "flock", "fmt", "getconf", "grep", "head", "id", "install", "jq", "join",
    "ln", "ls", "mkdir", "mktemp", "mv", "nohup", "od", "patch", "printf", "readlink",
    "realpath", "rm", "rmdir", "sed", "seq", "setsid", "sha256sum", "sleep", "sort",
    "split", "stat", "sync", "tac", "tail", "tar", "tee", "timeout", "touch", "tr",
    "true", "truncate", "uname", "uniq", "wc", "xargs",
)
HOST = {t: shutil.which(t) for t in HOST_TOOLS}
# The interpreter running the suite, not a pyenv/asdf shim found on PATH: a
# shim breaks under the stripped PATH and fake HOME.
HOST["python3"] = sys.executable or HOST["python3"]
REAL_CP = shutil.which("cp")
# Tools bin/omvm may run that act on the real host (root, packages, desktop,
# device tree). OmvmEnv stubs each one: it logs "DENIED <tool> <args>" and fails.
DENIED_TOOLS = (
    "sudo", "pkexec", "virt-manager", "notify-send", "pacman", "systemd-run",
    "systemd-inhibit", "omarchy-hw-match-device-tree", "pkill", "pgrep", "mount",
    "umount", "scp", "curl", "journalctl", "loginctl",
)


# A stub QEMU whose vmapple-virtio-blk-pci lists apple-vendor-cap.
VENDOR_CAP_QEMU = textwrap.dedent("""\
    #!/usr/bin/env bash
    if [ "$1 $2" = "-device vmapple-virtio-blk-pci,help" ]; then
        printf 'vmapple-virtio-blk-pci options:\\n  apple-vendor-cap=<bool>  (default: false)\\n'
    fi
    exit 0
""")


def q(path) -> str:
    """A path as one safe bash word."""
    return shlex.quote(str(path))


def write_executable(path: Path, body: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def make_vm_json(version=1, ecid=0x1122334455667788, **extra):
    """A vm.json as Virtualization.framework writes it: base64 plists."""
    hw = base64.b64encode(plistlib.dumps({"DataRepresentationVersion": version})).decode()
    mid = base64.b64encode(plistlib.dumps({"ECID": ecid})).decode()
    return json.dumps({"hardwareModel": hw, "machineId": mid, **extra})


def omvm_source() -> str:
    """bin/omvm's text with its root-only PATH reset removed, so stubs on the
    caller's PATH stay in front when the suite runs as root."""
    src, n = ROOT_PATH_RESET.subn(ROOT_PATH_RESET_REPLACEMENT, OMVM.read_text())
    if n != 1:
        raise RuntimeError(f"bin/omvm: expected one root PATH reset block to neutralise, found {n}")
    return src


def split_dispatch(src: str):
    """(definitions, marker, dispatch) of bin/omvm's text; raises if the
    command-dispatch marker is gone, so a renamed `case` line fails loudly
    instead of turning the "library" into the whole script."""
    head, sep, tail = src.partition(DISPATCH)
    if not sep:
        raise RuntimeError(f"bin/omvm has no command dispatch line {DISPATCH.strip()!r}")
    return head, sep, tail


def omvm_lib(base: Path, prelude: str = None) -> Path:
    """bin/omvm's definitions without its command dispatch, for `source`,
    followed by `prelude` (default: BOARD_OVERRIDE) and PRIV_GUARD."""
    lib = base / "omvm_lib.sh"
    lib.write_text(split_dispatch(omvm_source())[0] + "\n"
                   + (BOARD_OVERRIDE if prelude is None else prelude) + PRIV_GUARD)
    return lib


BOARD_OVERRIDE = textwrap.dedent("""\
    # test harness: the device tree is a file the test chose
    dt_compatible_file() {
        [ -n "${OMVM_TEST_DT_COMPAT:-}" ] && [ -r "$OMVM_TEST_DT_COMPAT" ] || return 1
        echo "$OMVM_TEST_DT_COMPAT"
    }
    board_compatible() {
        [ -n "${OMVM_TEST_DT_COMPAT:-}" ] && [ -r "$OMVM_TEST_DT_COMPAT" ] || return 1
        compatible_words "$OMVM_TEST_DT_COMPAT"
    }
    hw_supported() {
        local w wanted
        for w in $(board_compatible 2>/dev/null); do
            for wanted in "${OMVM_SOCS[@]}"; do
                [[ ${w,,} == "$wanted" ]] && return 0
            done
        done
        return 1
    }
""")


# Root actions act on real sysfs/devfs (a governor written through a shell
# redirect no PATH stub can catch): in the harness copies each one refuses, and
# `omvm __priv` itself stops before dispatch. PRIV_ACTIONS is bin/omvm's set of
# them; the guard lists the functions bash actually defined (declare -F) and
# stops the script (exit 1, before dispatch) unless exactly these exist and
# each now has the refusing body, so a missed or renamed action fails closed.
PRIV_ACTIONS = ("__priv_governors", "__priv_usb_grant", "__priv_usb_revoke")
PRIV_GUARD = textwrap.dedent("""\
    # test harness: no privileged action reaches the host
    __omvm_priv_refused() { echo "omvm test harness: ${FUNCNAME[1]} is not available in tests" >&2; return 1; }
    __omvm_priv_stub() { __omvm_priv_refused; }
    __omvm_priv_guard() {
        local want=" @PRIV_ACTIONS@ " have=" " inv f _a _b stub
        inv="$(declare -F)" && [ -n "$inv" ] || { echo "omvm test harness: cannot list bash functions" >&2; return 1; }
        while read -r _a _b f; do [[ $f != __priv_* ]] || have+="$f "; done <<< "$inv"
        for f in $want; do
            [[ $have == *" $f "* ]] || { echo "omvm test harness: bin/omvm defines no $f (update PRIV_ACTIONS)" >&2; return 1; }
        done
        for f in $have; do
            [[ $want == *" $f "* ]] || { echo "omvm test harness: unexpected $f in bin/omvm (add it to PRIV_ACTIONS)" >&2; return 1; }
        done
        stub="$(declare -f __omvm_priv_stub)" && stub="${stub#*$'\\n'}" || return 1
        for f in $want; do
            eval "$f() { __omvm_priv_refused; }" && inv="$(declare -f "$f")" && [ "${inv#*$'\\n'}" = "$stub" ] \\
                || { echo "omvm test harness: could not replace $f with a refusal" >&2; return 1; }
        done
    }
    __omvm_priv_guard || { echo "omvm test harness: privilege guard failed; refusing to run" >&2; exit 1; }
    unset -f __omvm_priv_guard __omvm_priv_stub
""").replace("@PRIV_ACTIONS@", " ".join(PRIV_ACTIONS))
PRIV_REFUSAL = textwrap.dedent("""\
    if [ "${1:-}" = __priv ]; then echo "omvm test harness: omvm __priv is not available in tests" >&2; exit 1; fi
""")


def omvm_wrapper(base: Path, prelude: str = BOARD_OVERRIDE) -> Path:
    """An executable copy of bin/omvm with `prelude` defined just before its
    command dispatch (run it with OMVM_SHARE set: its share/ is not beside it).
    PRIV_GUARD and PRIV_REFUSAL always follow the prelude."""
    head, sep, tail = split_dispatch(omvm_source())
    path = base / "omvm-under-test"
    write_executable(path, head + "\n" + prelude + PRIV_GUARD + PRIV_REFUSAL + sep + tail)
    return path


KVM_SWITCHES = ("emulate_nisv_ldst", "apple_pauth")


def fake_kvm_params(path: Path, value: str = "Y") -> Path:
    """A /sys/module/kvm/parameters stand-in with both macOS-guest switches
    reading VALUE, for OMVM_SYS_KVM_PARAMS."""
    path.mkdir(parents=True, exist_ok=True)
    for name in KVM_SWITCHES:
        (path / name).write_text(value + "\n")
    return path


def host_tools_dir(path: Path) -> Path:
    """A directory of symlinks to HOST_TOOLS found on this host; a tool this
    host lacks is a stub that names it (exit 127), not a bare "command not
    found" from somewhere inside omvm."""
    path.mkdir(parents=True, exist_ok=True)
    for name, target in HOST.items():
        if (path / name).exists():
            continue
        if target:
            (path / name).symlink_to(target)
        else:
            write_executable(path / name, textwrap.dedent(f"""\
                #!{HOST["bash"] or "/bin/sh"}
                echo "omvm test harness: host tool '{name}' is missing on this machine (install it to run this test)" >&2
                exit 127
            """))
    return path


def missing_host_tools():
    """HOST_TOOLS this host lacks (they become failing stubs)."""
    return sorted(n for n, t in HOST.items() if not t)


class OmvmEnv:
    """A fake host: data/upstream, images with one bundle, stub virsh (domains
    kept as files), systemctl, git, ssh, ssh-keygen, hyprctl (fails),
    vm-run.sh / vm-job.sh, and failing stubs for every DENIED_TOOLS entry.

    board: the device tree's compatible property (bytes); DEFAULT_BOARD unless
    given, None for a host with no device tree."""

    def __init__(self, base: Path, *, vm_json=None, bundle_serial=None, board=_DEFAULT):
        if board is _DEFAULT:
            board = DEFAULT_BOARD
        self.base = base
        self.bin = base / "bin"
        self.bin.mkdir()
        self.hostbin = host_tools_dir(base / "hostbin")
        self.data = base / "data"
        self.upstream = self.data / "upstream"
        self.images = self.data / "images"
        self.runtime = base / "run"
        self.runtime.mkdir()
        self.config = base / "config"
        self.domains = base / "libvirt-domains"
        self.domains.mkdir()
        self.log = base / "calls.log"
        self.log.write_text("")
        self.tmp = base / "tmp"
        self.tmp.mkdir()
        # systemctl: enabled units (enable/disable, is-enabled) and active ones
        # (start/stop, is-active), one name per line.
        self.enabled_timers = base / "enabled-timers"
        self.enabled_timers.write_text("")
        self.active_units = base / "active-units"
        self.active_units.write_text("")
        self.define_fails = base / "virsh-define-fails"
        log = q(self.log)

        self.bundle = self.images / BUNDLE
        g = self.bundle / "guest"
        g.mkdir(parents=True)
        (g / "disk.img").write_bytes(b"disk")
        (g / "aux.img.trimmed").write_bytes(b"aux")
        (g / "vm.json").write_text(make_vm_json(1) if vm_json is None else vm_json)
        if bundle_serial is not None:
            (g / "serial").write_text(bundle_serial + "\n")

        (self.upstream / ".git").mkdir(parents=True)
        fw = self.upstream / "artifacts" / "firmware"
        fw.mkdir(parents=True)
        (fw / "AVPBooter.vmapple2.26.4.bin").write_bytes(b"boot")
        (self.upstream / "artifacts" / "runs").mkdir(parents=True)
        scripts = self.upstream / "scripts"
        write_executable(scripts / "extract-ecid.py", "#!/usr/bin/env python3\nprint('1234567890')\n")
        runs = q(self.upstream / "artifacts" / "runs")
        for s in ("vm-run.sh", "vm-job.sh", "build-qemu.sh"):
            write_executable(scripts / s, textwrap.dedent(f"""\
                #!/usr/bin/env bash
                echo "{s} $* QEMU_BIN=${{QEMU_BIN:-}} OMVM_V2_QEMU=${{OMVM_V2_QEMU:-}} OMVM_V2_IDENTITY=${{OMVM_V2_IDENTITY:-}} OMVM_V2_SERIAL=${{OMVM_V2_SERIAL:-}} CPUS=${{CPUS:-}} RAM=${{RAM:-}}" >> {log}
                if [ {q(s)} = vm-run.sh ] && [ "${{1:-}}" = start ]; then mkdir -p {runs}/"$2"; fi
                exit 0
            """))

        # qemu-vmapple: its vmapple-virtio-blk-pci takes apple-vendor-cap
        # (patches/graphics/qemu/0004), which omvm probes before a v2 boot.
        self.qemu = base / "qemu-vmapple" / "qemu-system-aarch64"
        write_executable(self.qemu, VENDOR_CAP_QEMU)
        self.icd = base / "icd" / "asahi_icd.aarch64.json"
        self.icd.parent.mkdir(parents=True)
        self.icd.write_text("{}\n")

        # The running kernel's KVM switches (both on) and command line.
        self.kvm_params = fake_kvm_params(base / "sys-kvm-params")
        self.proc_cmdline = base / "proc-cmdline"
        self.proc_cmdline.write_text("root=UUID=0 rw kvm.emulate_nisv_ldst=1 kvm.apple_pauth=1\n")
        self.limine_dropin = base / "etc" / "limine-entry-tool.d" / "omvm-kvm.conf"

        self.dt = base / "dt-compatible"
        if board is not None:
            self.dt.write_bytes(board)

        for tool in DENIED_TOOLS:
            write_executable(self.bin / tool, textwrap.dedent(f"""\
                #!/usr/bin/env bash
                echo "DENIED {tool} $*" >> {log}
                echo "omvm test harness: {tool} is not available in tests" >&2
                exit 1
            """))
        write_executable(self.bin / "git", "#!/usr/bin/env bash\nexit 0\n")
        self.limine_fails = base / "limine-update-fails"
        write_executable(self.bin / "limine-update", textwrap.dedent(f"""\
            #!/usr/bin/env bash
            echo "limine-update $*" >> {log}
            [ ! -e {q(self.limine_fails)} ] || {{ echo "limine-update: failed (test)" >&2; exit 1; }}
            exit 0
        """))
        write_executable(self.bin / "gsettings", "#!/usr/bin/env bash\nexit 1\n")
        write_executable(self.bin / "hyprctl", "#!/usr/bin/env bash\nexit 1\n")
        write_executable(self.bin / "ss", "#!/usr/bin/env bash\nexit 0\n")
        write_executable(self.bin / "ssh", f'#!/usr/bin/env bash\necho "ssh $*" >> {log}\nexit 0\n')
        write_executable(self.bin / "ssh-keygen", textwrap.dedent(f"""\
            #!/usr/bin/env bash
            echo "ssh-keygen $*" >> {log}
            f=""
            while [ $# -gt 0 ]; do [ "$1" = -f ] && {{ f="$2"; shift; }}; shift; done
            [ -n "$f" ] || exit 1
            printf 'fake private key\\n' > "$f" && chmod 600 "$f"
            printf 'ssh-ed25519 AAAAomvmtestkey omvm\\n' > "$f.pub"
        """))
        if REAL_CP is None:
            raise RuntimeError("omvm test harness: no cp on this host")
        write_executable(
            self.bin / "cp",
            "#!/usr/bin/env bash\nargs=()\nfor a in \"$@\"; do [ \"$a\" = --reflink=auto ] && continue; "
            f"args+=(\"$a\"); done\nexec {q(REAL_CP)} \"${{args[@]}}\"\n")
        write_executable(self.bin / "systemctl", textwrap.dedent(f"""\
            #!/usr/bin/env bash
            echo "systemctl $*" >> {log}
            en={q(self.enabled_timers)} act={q(self.active_units)}
            verb="" now=0 units=()
            for a in "$@"; do
                case "$a" in
                --user|-q|--quiet|--no-block|--no-pager) ;;
                --now) now=1 ;;
                -*) ;;
                *) if [ -z "$verb" ]; then verb="$a"; else units+=("$a"); fi ;;
                esac
            done
            add() {{ grep -qxF -- "$2" "$1" || echo "$2" >> "$1"; }}
            del() {{ grep -vxF -- "$2" "$1" > "$1.new" || true; mv "$1.new" "$1"; }}
            case "$verb" in
            show-environment) exit 0 ;;
            is-enabled|is-active)
                f="$en"; [ "$verb" = is-active ] && f="$act"
                for u in "${{units[@]}}"; do grep -qxF -- "$u" "$f" || exit 1; done
                [ ${{#units[@]}} -gt 0 ] ;;
            enable)
                for u in "${{units[@]}}"; do add "$en" "$u"; [ "$now" = 0 ] || add "$act" "$u"; done ;;
            disable)
                for u in "${{units[@]}}"; do del "$en" "$u"; [ "$now" = 0 ] || del "$act" "$u"; done ;;
            start|restart)
                for u in "${{units[@]}}"; do add "$act" "$u"; done ;;
            stop)
                for u in "${{units[@]}}"; do del "$act" "$u"; done ;;
            esac
            exit 0
        """))
        # virsh: a domain is NAME.xml (its definition), NAME.state (running,
        # paused; none = shut off) and NAME.autostart. Lifecycle verbs change the
        # state as libvirt would (a guest shuts down at once) and fail where
        # libvirt fails (no such domain, start of a running one, ...).
        write_executable(self.bin / "virsh", textwrap.dedent(f"""\
            #!/usr/bin/env bash
            while [ $# -gt 0 ]; do case "$1" in -q) shift ;; -c) shift 2 ;; *) break ;; esac; done
            echo "virsh $*" >> {log}
            d={q(self.domains)}
            have() {{ [ -f "$d/$1.xml" ] || {{ echo "error: failed to get domain '$1'" >&2; exit 1; }}; }}
            state() {{ cat "$d/$1.state" 2>/dev/null || echo "shut off"; }}
            case "${{1:-}}" in
            define)
                [ -e {q(self.define_fails)} ] && {{ echo "error: define refused" >&2; exit 1; }}
                # libvirt refuses unparseable XML and a domain without a name;
                # the name is a plain file name here, never a path.
                n="$({q(HOST["python3"])} -c 'import sys,xml.etree.ElementTree as E; print(E.parse(sys.argv[1]).findtext("name") or "")' "$2")" \
                    || {{ echo "error: XML error in $2" >&2; exit 1; }}
                case "$n" in
                ""|.|..|*/*) echo "error: invalid domain name '$n'" >&2; exit 1 ;;
                esac
                cp "$2" "$d/$n.xml" ;;
            undefine)
                have "$2"; rm -f "$d/$2.xml" "$d/$2.autostart" ;;
            list)
                # --name output: every domain with --all, else the active ones.
                all=0; for a in "$@"; do [ "$a" = --all ] && all=1; done
                for f in "$d"/*.xml; do
                    [ -f "$f" ] || continue
                    n="$(basename "$f" .xml)"
                    [ "$all" = 1 ] || [ -f "$d/$n.state" ] && echo "$n"
                done
                exit 0 ;;
            dumpxml)
                shift; [ "${{1:-}}" = --inactive ] && shift
                have "$1"; cat "$d/$1.xml" ;;
            dominfo)
                have "$2"
                echo "Name:           $2"
                echo "State:          $(state "$2")"
                echo "Autostart:      $(cat "$d/$2.autostart" 2>/dev/null || echo disable)" ;;
            domstate)
                have "$2"; state "$2" ;;
            autostart)
                # --disable before or after the name, as virsh takes it.
                v=enable; n=; for a in "${{@:2}}"; do [ "$a" = --disable ] && v=disable || n="$a"; done
                have "$n"; echo "$v" > "$d/$n.autostart" ;;
            start)
                have "$2"
                [ "$(state "$2")" = "shut off" ] || {{ echo "error: Domain is already active" >&2; exit 1; }}
                echo running > "$d/$2.state" ;;
            shutdown|destroy)
                have "$2"
                [ "$(state "$2")" != "shut off" ] || {{ echo "error: domain is not running" >&2; exit 1; }}
                rm -f "$d/$2.state" ;;
            suspend)
                have "$2"
                [ "$(state "$2")" = running ] || {{ echo "error: domain is not running" >&2; exit 1; }}
                echo paused > "$d/$2.state" ;;
            resume)
                have "$2"
                [ "$(state "$2")" = paused ] || {{ echo "error: domain is not paused" >&2; exit 1; }}
                echo running > "$d/$2.state" ;;
            *) exit 0 ;;
            esac
        """))
        self.omvm = omvm_wrapper(base)

    def env(self, **extra):
        env = {
            "PATH": f"{self.bin}:{self.hostbin}",
            "HOME": str(self.base),
            "LANG": "C.UTF-8",
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "OMVM_DATA": str(self.data),
            "OMVM_UPSTREAM": str(self.upstream),
            "OMVM_IMAGES": str(self.images),
            "OMVM_SHARE": str(SHARE),
            "OMVM_KEY": str(self.base / "key"),
            "OMVM_GUEST_USER": "testuser",
            "OMVM_QEMU": str(self.qemu),
            # Never the host's packaged qemu-vmapple (/usr/lib/qemu-vmapple).
            "OMVM_PKG_QEMU": str(self.base / "no-pkg-qemu" / "qemu-system-aarch64"),
            "OMVM_APPLE_QEMU": str(self.base / "no-apple-qemu"),
            "OMVM_VK_ICD": str(self.icd),
            "OMVM_SYS_ICD": str(self.base / "no-system-icd" / "asahi_icd.aarch64.json"),
            # Never the host's packaged Mesa ICD (/usr/lib/mesa-honeykrisp-vmapple).
            "OMVM_PKG_MESA": str(self.base / "no-pkg-mesa"),
            # Never the host's installed Apple helpers (/usr/local/libexec,
            # /etc/systemd/system): doctor, start and virt-hook see none.
            "OMVM_HELPERS_ROOT": str(self.base / "no-helpers-root"),
            "TMPDIR": str(self.tmp),
            "OMVM_DISPLAY_FOLLOW": "0",
            "OMVM_TEST_DT_COMPAT": str(self.dt),
            "OMVM_SYS_KVM_PARAMS": str(self.kvm_params),
            "OMVM_PROC_CMDLINE": str(self.proc_cmdline),
            "OMVM_LIMINE_DROPIN": str(self.limine_dropin),
        }
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def run(self, *args, **env_extra):
        return subprocess.run([str(self.omvm), *args], env=self.env(**env_extra),
                              capture_output=True, text=True, timeout=120)

    def set_kvm(self, name, value):
        """The running kernel's kvm.NAME as sysfs shows it ("Y", "N"); None: the
        kernel has no such parameter."""
        f = self.kvm_params / name
        if value is None:
            f.unlink(missing_ok=True)
        else:
            f.write_text(value + "\n")

    def set_cfg(self, text):
        p = self.config / "omvm" / "gui.env"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def vmdir(self, name):
        return self.images / "vms" / name

    def domain_path(self, name):
        return self.domains / f"{name}.xml"

    def domain_xml(self, name):
        return self.domain_path(name).read_text()

    def state(self, name):
        """The stub domain's state, as `virsh domstate` prints it."""
        f = self.domains / f"{name}.state"
        return f.read_text().strip() if f.exists() else "shut off"

    def set_state(self, name, state):
        f = self.domains / f"{name}.state"
        if state == "shut off":
            f.unlink(missing_ok=True)
        else:
            f.write_text(state + "\n")

    def units(self, which="active"):
        """Active (start/stop) or enabled (enable/disable) systemd units."""
        f = self.active_units if which == "active" else self.enabled_timers
        return f.read_text().split()

    def calls(self):
        return self.log.read_text()
