#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Read-only readiness of the experimental apple-services tier for one VM.

Run by `omvm apple-services status NAME`, which passes what omvm itself
resolves (the tier `omvm_tier` picks for a new VM, the device tree's compatible strings, the VM directory, OMVM_APPLE_QEMU) and
the VM's inactive libvirt XML on stdin. Prints one JSON object: the tier the
next `omvm virt NAME` gives the VM (the same order of precedence as cmd_virt),
host and VM readiness, and the one next action the GUI's Apple Services card
offers. It never prompts: enrolment comes from the readable helpers manifest,
else from `omvm helpers status NAME` (sudo -n); any other failure of that is
"unknown", never "not enrolled".

Support is per model, from apple-services-support.json (keyed by the first
device-tree compatible entry): "unsupported" reports the basic tier with no
action and no error, "experimental" and "supported" offer the tier. Anything
unreadable or unknown counts as "unsupported".
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

SUPPORT_FILE = "apple-services-support.json"
SUPPORT_PATHS = (Path(__file__).resolve().parent / SUPPORT_FILE, Path("/usr/share/omvm") / SUPPORT_FILE)
SUPPORT_LEVELS = ("unsupported", "experimental", "supported")
SUPPORT_BADGES = {"unsupported": "Not available on this Mac yet", "experimental": "Experimental", "supported": ""}
TIERS = ("basic", "apple-services")
ACTIONABLE = ("enable", "disable", "enroll", "import")

DEFAULT_PATHS = {
    "sep_conf": "/etc/omvm/sep-identity.conf",
    "template_json": "/etc/omvm/apple-helpers.template.json",
    "manifest_json": "/etc/omvm/apple-helpers.json",
    "sep_sock": "/run/omvm-identity/sep.sock",
    "uid1_dev": "/dev/omvm-uid1-provider",
}


def run_cmd(argv, timeout):
    """-> (rc, stdout, stderr); 124 on timeout, 127 when argv[0] can't run."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as e:
        return 127, "", f"{argv[0]}: {e.strerror or e}"
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def last_line(*texts):
    for t in texts:
        lines = [l.strip() for l in (t or "").splitlines() if l.strip()]
        if lines:
            return lines[-1]
    return ""


def exists(path):
    """Path.exists that says False instead of raising when a parent is not
    traversable (Python <= 3.12 raises PermissionError there)."""
    try:
        return Path(path).exists()
    except OSError:
        return False


def is_file(path):
    try:
        return Path(path).is_file()
    except OSError:
        return False


def support_level(board, paths=SUPPORT_PATHS):
    """The apple-services support level of BOARD (first compatible entry) from the
    first readable support table; "unsupported" when there is none or it is invalid."""
    if not board:
        return "unsupported"
    for path in paths:
        try:
            table = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(table, dict) or table.get("schema") != 1 or not isinstance(table.get("models"), dict):
            return "unsupported"
        level = table["models"].get(board, table.get("default", "unsupported"))
        return level if level in SUPPORT_LEVELS else "unsupported"
    return "unsupported"


def next_tier(tier, flag, xml_identity, defined, has_disk):
    """The tier `omvm virt NAME` (no --tier) gives the VM, in cmd_virt's order: the VM's own
    flag file, else identity=on in its definition (legacy), else basic for an existing VM
    (a definition, or only its VMDIR/disk.img, as after `omvm virt rm`, which keeps the
    disk: cmd_virt's `[ -n "$old_xml" ] || [ "$fresh" = 0 ]`); only a new VM (no
    definition, no disk yet) takes OMVM_TIER (`omvm_tier`, passed as tier)."""
    if flag or xml_identity:
        return "apple-services"
    return "basic" if (defined or has_disk) else tier


def helpers_enrolment(vm, omvm, run):
    """`omvm helpers status VM` -> (enrolled True/False/None, ready True/False/None, why)."""
    rc, out, err = run([omvm, "helpers", "status", vm], 10)
    text = f"{out}\n{err}".lower()
    if rc == 0:
        return True, True, ""
    if "not configured for linux helpers" in text:
        return False, False, ""
    if "linux helpers unavailable" in text:
        return True, False, ""
    return None, None, last_line(err, out) or f"exit {rc}"


def status(vm, *, vm_dir, tier, board_compatible, xml, config_dir, apple_qemu,
           omvm="omvm", run=run_cmd, paths=None, support_paths=SUPPORT_PATHS):
    p = {k: Path(v) for k, v in DEFAULT_PATHS.items()}
    p.update({k: Path(v) for k, v in (paths or {}).items()})
    vm_dir = Path(vm_dir)

    compatible = board_compatible.split()
    support = support_level(compatible[0] if compatible else "", support_paths)
    board_ok = support != "unsupported"
    board = compatible[0] if compatible else "unknown board"

    flag = exists((vm_dir / "apple_services"))
    try:
        has_serial = (vm_dir / "serial").is_file() and (vm_dir / "serial").stat().st_size > 0
    except OSError:
        has_serial = False
    defined = bool(xml.strip())
    xml_identity = "identity=on" in xml
    xml_fairplay = "apple-fairplay-pci" in xml
    defined_tier = ("apple-services" if (xml_identity or xml_fairplay) else "basic") if defined else None
    has_disk = is_file(vm_dir / "disk.img")
    cur_tier = next_tier(tier if board_ok else "basic", flag, xml_identity, defined, has_disk)

    vm_provider = vm_dir / "identity-provider.json"
    host_provider = Path(config_dir) / "omvm" / "apple-services" / "identity-provider.json"
    provider = "vm" if exists(vm_provider) else "host" if exists(host_provider) else None

    has_sep_conf = exists(p["sep_conf"])
    has_template = exists(p["template_json"])
    has_qemu = is_file(apple_qemu) and os.access(apple_qemu, os.X_OK)
    has_sep_sock = exists(p["sep_sock"])
    has_uid1_dev = exists(p["uid1_dev"])

    def active(unit):
        rc, out, _ = run(["systemctl", "is-active", unit], 5)
        return rc == 0 and out.strip() == "active"
    sep_service = active("omvm-sep-identity.service")
    uid1_service = active("omvm-uid1-provider.service")

    enrolled, helpers_ready, enrol_why = False, None, ""
    if exists(p["manifest_json"]):
        parsed = False
        try:
            data = json.loads(p["manifest_json"].read_text())
            if isinstance(data, dict) and isinstance(data.get("vms"), dict):
                enrolled, parsed = vm in data["vms"], True
        except (OSError, ValueError):
            pass
        if not parsed:
            enrolled, helpers_ready, enrol_why = helpers_enrolment(vm, omvm, run)

    imported_ready = has_sep_conf and has_template and provider is not None and has_qemu
    sep_ready = has_sep_sock and sep_service
    uid1_ready = has_uid1_dev and uid1_service
    runtime_ready = sep_ready and uid1_ready
    host_ready = imported_ready and runtime_ready

    missing_import = [name for ok, name in ((has_sep_conf, "SEP identity"),
                                            (has_template, "helpers template"),
                                            (provider is not None, "identity cert"),
                                            (has_qemu, "identity QEMU")) if not ok]
    missing_runtime = [name for ok, name in ((sep_ready, "SEP signer"),
                                             (uid1_ready, "UID1 provider")) if not ok]
    missing = missing_import + missing_runtime
    pending = ""
    if defined_tier and defined_tier != cur_tier:
        pending = f" · defined as {defined_tier}, next `omvm virt` makes it {cur_tier}"

    on_apple = cur_tier == "apple-services" or defined_tier == "apple-services"
    if not board_ok and on_apple:
        action, button, badge, kind = "disable", "Disable SEP", "Apple Services (SEP)", "warning"
        subtitle = f"Apple services are not available on this Mac yet ({board}) · disable"
    elif not board_ok:
        action, button, badge, kind = "unsupported", "", SUPPORT_BADGES["unsupported"], "muted"
        subtitle = f"Apple services are not available on this Mac yet ({board}); the basic tier works as usual"
    elif cur_tier == "apple-services":
        action, button, badge = "disable", "Disable SEP", "Apple Services (SEP)"
        if host_ready and enrolled is True:
            kind = "success"
            subtitle = "Active · SEP & UID1 ready" + (" · serial ok" if has_serial else "") + " · blocks suspend"
        else:
            kind = "warning"
            issues = list(missing)
            if enrolled is None:
                issues.append(f"enrolment unknown ({enrol_why})")
            elif not enrolled:
                issues.append("VM not enrolled")
            subtitle = "Active · needs: " + (", ".join(issues) or "check helpers")
    else:
        badge = "Basic"
        if not imported_ready:
            action, button, kind = "import", "Import (Terminal)", "muted"
            subtitle = "Needs one-time import + reboot: " + ", ".join(missing)
        elif enrolled is None:
            action, button, kind = "unknown", "Enrolment unknown", "warning"
            subtitle = f"Can't tell if {vm} is enrolled: omvm helpers status {vm} failed ({enrol_why})"
        elif not enrolled:
            action, button, kind = "enroll", "Enroll & Enable", "muted"
            subtitle = ("Host ready · VM not enrolled yet" if runtime_ready else
                        "Imported · needs " + " & ".join(missing_runtime) + " / enroll")
        elif runtime_ready:
            action, button, kind = "enable", "Enable SEP", "muted"
            subtitle = "Ready to enable · restarts VM & blocks suspend"
        else:
            action, button, kind = "enable_blocked", "Enable SEP", "warning"
            subtitle = "Enrolled · inactive: " + ", ".join(missing_runtime)
    if action in ("enable", "disable") and not defined:
        action, kind = "not_defined", "warning"
        subtitle = f"{vm} is not a libvirt VM yet (omvm virt {vm})"
    subtitle += pending

    def mark(ok):
        return "ok" if ok else ("?" if ok is None else "no")
    details = (f"SEP {mark(sep_ready)} · UID1 {mark(uid1_ready)} · "
               f"QEMU {mark(has_qemu)} · Enrolled {mark(enrolled)}")
    return {
        "vm": vm,
        "tier": cur_tier,
        "defined_tier": defined_tier,
        "action": action,
        "actionable": action in ACTIONABLE,
        "button_visible": action != "unsupported",
        "button_label": button,
        "badge_text": badge,
        "badge_kind": kind,
        "subtitle": subtitle,
        "details": details,
        "board": board,
        "board_ok": board_ok,
        "support": support,
        "support_badge": SUPPORT_BADGES[support],
        "provider": provider,
        "has_flag_file": flag,
        "xml_identity": xml_identity,
        "xml_fairplay": xml_fairplay,
        "has_serial": has_serial,
        "has_disk": has_disk,
        "enrolled": enrolled,
        "imported_ready": imported_ready,
        "runtime_ready": runtime_ready,
        "host_ready": host_ready,
        "missing": missing,
        "checks": {
            "sep_conf": has_sep_conf, "template_json": has_template,
            "identity_provider": provider is not None, "apple_qemu": has_qemu,
            "sep_sock": has_sep_sock, "uid1_dev": has_uid1_dev,
            "sep_service": sep_service, "uid1_service": uid1_service,
            "enrolled": enrolled, "helpers_ready": helpers_ready, "serial": has_serial,
            "xml_identity": xml_identity, "xml_fairplay": xml_fairplay,
            "flag_file": flag, "board": board_ok,
        },
    }


def root_paths(root):
    """DEFAULT_PATHS under ROOT (tests: OMVM_APPLE_STATUS_ROOT), so a test never reads the
    host's /etc/omvm, /run/omvm-identity or /dev. Read-only, and only what this user could
    point the script at anyway; the privileged helpers never read it. "" -> the real paths."""
    if not root:
        return None
    return {k: Path(root) / v.lstrip("/") for k, v in DEFAULT_PATHS.items()}


def main(argv=None):
    ap = argparse.ArgumentParser(description="apple-services readiness of one VM (JSON)")
    ap.add_argument("--vm", required=True)
    ap.add_argument("--vm-dir", required=True)
    ap.add_argument("--tier", required=True, choices=TIERS,
                    help="omvm_tier (env, gui.env, default basic): a new VM's tier")
    ap.add_argument("--board", default="", help="device-tree compatible strings, space-separated")
    ap.add_argument("--config-dir", required=True, help="XDG_CONFIG_HOME")
    ap.add_argument("--apple-qemu", required=True)
    ap.add_argument("--omvm", default="omvm")
    a = ap.parse_args(argv)
    xml = sys.stdin.read() if not sys.stdin.isatty() else ""
    res = status(a.vm, vm_dir=a.vm_dir, tier=a.tier, board_compatible=a.board,
                 xml=xml, config_dir=a.config_dir, apple_qemu=a.apple_qemu, omvm=a.omvm,
                 run=run_cmd, paths=root_paths(os.environ.get("OMVM_APPLE_STATUS_ROOT", "")))
    json.dump(res, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
