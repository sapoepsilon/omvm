#!/usr/bin/env python3
"""Install reviewed helpers; enable host prerequisites and launch VM helpers on demand.

    install-apple-helpers.py MANIFEST   install (or change) the root manifest and helpers
    install-apple-helpers.py --refresh  after a package update: copy this omvm's helper
                                        and units over the installed ones, then re-pin
                                        the UID1 module to the package-owned one
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

HERE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('helpers',HERE/'apple-helpers.py')
helpers=importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)

HELPER=Path('/usr/local/libexec/omvm-apple-helpers')
SUDOERS=Path('/etc/sudoers.d/omvm-apple-helpers')
BACKUPS=Path('/var/lib/omvm/apple-helpers/install-backups')
# Installed by this installer from share/, outside the package.
DESTINATIONS={
    HELPER:('apple-helpers.py',0o755),
    Path('/etc/systemd/system/omvm-uid1-provider.service'):('omvm-uid1-provider.service',0o644),
    Path('/etc/systemd/system/omvm-fairplay@.service'):('omvm-fairplay@.service',0o644),
}
# Installed from share/ by omarchy-mac-pkgs' apple-services import (the SEP
# signer): refreshed only where they are already installed.
SEP_DESTINATIONS={
    Path('/usr/local/libexec/omvm-sep-identity-provider.py'):('sep-identity-provider.py',0o755),
    Path('/etc/systemd/system/omvm-sep-identity.service'):('omvm-sep-identity.service',0o644),
}
# systemd is the running init (not a chroot or an image being built).
SYSTEMD_RUNNING=Path('/run/systemd/system')


def atomic(path,data,mode):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.'+path.name+'-',dir=path.parent)
    try:
        os.fchmod(fd,mode)
        with os.fdopen(fd,'wb') as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        os.replace(name,path)
        directory=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(name):os.unlink(name)


def sudoers(allow_uid):
    content=(f"#{allow_uid} ALL=(root) NOPASSWD: {HELPER} gate *, {HELPER} status *, {HELPER} check\n")
    with tempfile.NamedTemporaryFile(mode='w',prefix='omvm-sudoers-',delete=True) as f:
        f.write(content); f.flush()
        helpers.command(['/usr/bin/visudo','-cf',f.name])
    return content


def place(target,source,mode):
    """Copy SOURCE over TARGET, keeping a backup of different old contents. -> changed"""
    new=source.read_bytes()
    if target.exists():
        old=target.read_bytes()
        if old==new and (target.stat().st_mode&0o7777)==mode:
            return False
        if old!=new:
            BACKUPS.mkdir(parents=True,exist_ok=True,mode=0o700)
            atomic(BACKUPS/(target.name+'.'+helpers.hashlib.sha256(old).hexdigest()[:12]),old,0o600)
    atomic(target,new,mode)
    return True


def refresh():
    """Idempotent: run by the omvm pacman hook after omvm or the kernel package
    changes, and by `omarchy-macos-vm apple-services repin`. Only acts where the
    helpers are installed; never starts, stops or restarts a service."""
    helpers.require(os.geteuid()==0,'run installer as root')
    if not (helpers.CONFIG.exists() or HELPER.exists()):
        print('omvm Apple helpers are not installed here; nothing to refresh')
        return 0
    helpers.require_supported_board()
    # Read and check the manifest before anything is copied: a malformed one
    # fails here, with nothing changed, and never reaches the sudo rule.
    cfg=None
    if helpers.CONFIG.exists():
        cfg=helpers.config()
        helpers.require(isinstance(cfg,dict) and type(cfg.get('allow_uid')) is int and cfg['allow_uid']>0,
                        'invalid manifest: allow_uid')
    changed=[]
    for target,(source,mode) in DESTINATIONS.items():
        if place(target,HERE/source,mode):changed.append(str(target))
    for target,(source,mode) in SEP_DESTINATIONS.items():
        if target.exists() and place(target,HERE/source,mode):changed.append(str(target))
    if cfg is not None:
        content=sudoers(cfg['allow_uid']).encode()
        if not SUDOERS.exists() or SUDOERS.read_bytes()!=content:
            atomic(SUDOERS,content,0o440); changed.append(str(SUDOERS))
    if changed and SYSTEMD_RUNNING.is_dir():
        helpers.command(['/usr/bin/systemctl','daemon-reload'])
    print('Refreshed: '+', '.join(changed) if changed else 'Installed helpers already match this omvm.')
    status=0
    provider=cfg.get('provider') if cfg is not None else None
    module=provider.get('module') if isinstance(provider,dict) else None
    pinned=module.get('path') if isinstance(module,dict) else None
    if isinstance(pinned,str) and pinned!=str(helpers.PACKAGED_MODULE):
        # An imported (non-packaged) module is never re-pinned automatically;
        # that is the expected state of such a host, not a failed update.
        print(f'UID1 provider pins the imported module {pinned}, which kernel updates do not '
              'replace: not re-pinned (import the Apple services again to follow the kernel package)')
    elif cfg is not None:
        try:
            helpers.repin()
        except (helpers.Failure,OSError,ValueError,KeyError,subprocess.TimeoutExpired) as exc:
            print('UID1 provider not re-pinned: '+str(exc))
            status=1
    if changed:
        print('No service was started, stopped or restarted: running helpers use the new files '
              'from their next start (the UID1 provider and SEP signer at the next boot).')
    return status


def main():
    p=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('manifest',type=Path,nargs='?')
    p.add_argument('--refresh',action='store_true',
                   help='update installed helper copies from this omvm and re-pin the UID1 module')
    a=p.parse_args()
    if a.refresh:
        helpers.require(a.manifest is None,'--refresh takes no manifest')
        raise SystemExit(refresh())
    helpers.require(a.manifest is not None,'usage: install-apple-helpers.py MANIFEST | --refresh')
    helpers.require(os.geteuid()==0,'run installer as root')
    helpers.require_supported_board()
    data=helpers.secure_file(a.manifest,1024*1024)
    cfg=helpers.validate(json.loads(data))
    helpers.require(Path('/etc/systemd/system/omvm-sep-identity.service').is_file(),
                    'install the reviewed SEP identity service first')
    managed_names=set(cfg['vms'])
    if helpers.CONFIG.exists():
        old=helpers.config()
        managed_names.update(old['vms'])
        if helpers.secure_file(helpers.CONFIG)!=data:
            for name in managed_names:
                r=subprocess.run(['/usr/bin/systemctl','is-active','--quiet',helpers.unit(name)])
                helpers.require(r.returncode!=0,'stop persistent FairPlay services before changing their manifest')
    content=sudoers(cfg['allow_uid'])
    for target,(source,mode) in DESTINATIONS.items():
        place(target,HERE/source,mode)
    if helpers.CONFIG.exists() and helpers.secure_file(helpers.CONFIG)!=data:
        old=helpers.secure_file(helpers.CONFIG)
        BACKUPS.mkdir(parents=True,exist_ok=True,mode=0o700)
        atomic(BACKUPS/('manifest.'+helpers.hashlib.sha256(old).hexdigest()[:12]+'.json'),old,0o600)
    atomic(helpers.CONFIG,data,0o600)
    atomic(SUDOERS,content.encode(),0o440)
    for name in cfg['vms']:
        helpers.private_dir(helpers.paths(name)[1].parent)
    helpers.command(['/usr/bin/systemctl','daemon-reload'])
    helpers.command(['/usr/bin/systemctl','enable','omvm-uid1-provider.service','omvm-sep-identity.service'])
    # Eager sibling startup bypasses the configured admission/readiness gate.
    # The libvirt gate starts and checks each helper under its lifecycle lock.
    # Remove old boot links without --now: running helper state stays intact.
    helpers.command(['/usr/bin/systemctl','disable']+[helpers.unit(n) for n in sorted(managed_names)])
    print('Installed helpers. Host prerequisites enabled; VM helpers start at guest launch.')
    print('No service was started, stopped or restarted.')
    print('As the VM owner, run: omvm helpers install-hook')
    print('For each new helper state, explicitly enroll the stopped VM before starting its service.')


if __name__=='__main__':
    try:main()
    except (helpers.Failure,OSError,ValueError,KeyError,subprocess.TimeoutExpired) as exc:
        print('omvm helpers install: '+str(exc),file=helpers.sys.stderr)
        raise SystemExit(1)
