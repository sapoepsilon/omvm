#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Following package updates with the opt-in Apple helpers (docs/apple-helpers.md).

- `apple-helpers.py repin` re-pins the manifest's (and the import template's)
  UID1 module and kernel after a kernel package update, only to the module the
  installed kernel package owns (pacman's local database: its file list and the
  sha256digest in its mtree), with the kernel release taken from the module's
  vermagic and installed by that same package. Anything else fails closed and
  leaves both files as they were; other boards are refused before anything is
  read. The `provider` action re-pins a stale packaged pin itself (a host whose
  hook did not run), and a digest mismatch of the packaged module names the fix.
- `apple-helpers.py check` (doctor): 0 pinned to the running kernel, 2 restart
  pending, 1 a manifest that does not validate.
- `install-apple-helpers.py --refresh` (the pacman hook, packaging/pacman):
  copies this omvm's helper and units over installed ones (the SEP signer's only
  where installed), backs up what it replaces, adds `check` to the sudo rule,
  reloads systemd only when it runs, then re-pins; a host without helpers is
  left alone.
- `omvm doctor` finds apple-services VMs by their own tier (flag file or an
  identity=on definition) like start and status do, even with OMVM_TIER=basic,
  and then runs the helper checks: installed copies against share/, and the pin
  check through sudo -n.
- Packaging: the hook's targets and command, the AUR recipe's epoch and hook,
  the SEP signer waiting for /dev/sep-bio.

Offline: fake pacman database, fake device tree, no root, no systemd.
"""
import contextlib
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SHARE = ROOT / 'share'
OLD_KVER = '7.2.11-15-5-ARCH'
NEW_KVER = '7.2.11-15-6-ARCH'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


h = load('omvm_helpers_repin', SHARE / 'apple-helpers.py')


class OsProxy:
    def __init__(self, **overrides):
        self.__dict__.update(overrides)

    def __getattr__(self, name):
        return getattr(os, name)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Host:
    """A fake host root: device tree, packaged module, pacman local database,
    manifest and template, all under ROOT."""

    def __init__(self, root: Path, *, board=b'apple,j314c\0apple,t6001\0', ko=b'uid1-ko-new',
                 kver=NEW_KVER, pkgver='7.2.11.aurora15-6'):
        self.root = root
        self.dt = root / 'proc/device-tree'
        self.dt.mkdir(parents=True)
        if board is not None:
            (self.dt / 'compatible').write_bytes(board)
        self.ko = root / 'usr/lib/omvm-apple-services/omvm-uid1-provider.ko'
        self.ko.parent.mkdir(parents=True)
        self.ko.write_bytes(ko)
        self.vermagic = f'{kver} SMP preempt mod_unload aarch64\n'
        self.local = root / 'var/lib/pacman/local'
        self.config = root / 'etc/omvm/apple-helpers.json'
        self.template = root / 'etc/omvm/apple-helpers.template.json'
        self.config.parent.mkdir(parents=True)
        self.backups = root / 'var/lib/omvm/apple-helpers/install-backups'
        self.package('linux-aurora', pkgver, kver, ko)
        self.package('linux-aurora-headers', pkgver, kver, None, files=[f'usr/lib/modules/{kver}/build/Makefile'])
        self.old_provider = {
            'kernel': OLD_KVER,
            'module': {'path': '/usr/lib/omvm-apple-services/omvm-uid1-provider.ko', 'sha256': sha(b'uid1-ko-old')},
            'diagnostic': {'path': '/var/lib/omvm/uid1-v3/diag', 'sha256': '1' * 64},
            'seeds': {'path': '/var/lib/omvm/uid1-v3/seeds.bin', 'sha256': '2' * 64},
            'boot': {'mode': 'native-dt'},
        }
        self.cfg = {'version': 1, 'allow_uid': 1000, 'provider': dict(self.old_provider),
                    'backend': {'path': '/var/lib/omvm/backend', 'sha256': '3' * 64},
                    'cache': {'path': '/var/lib/omvm/cache', 'files': {'a': '4' * 64}},
                    'vms': {'macos': {'identifier': {'path': '/var/lib/omvm/macos.id', 'sha256': '5' * 64}}}}
        self.config.write_text(json.dumps(self.cfg))
        self.template.write_text(json.dumps(dict(self.cfg, vms={}, max_active_vms=1)))

    def package(self, name, version, kver, ko, files=None, mtree_ko_sha=None, ko_type='file'):
        entry = self.local / f'{name}-{version}'
        entry.mkdir(parents=True)
        (entry / 'desc').write_text(f'%NAME%\n{name}\n\n%VERSION%\n{version}\n\n%ARCH%\naarch64\n\n')
        if files is None:
            files = ['usr/', 'usr/lib/', 'usr/lib/omvm-apple-services/',
                     'usr/lib/omvm-apple-services/omvm-uid1-provider.ko',
                     f'usr/lib/modules/{kver}/', f'usr/lib/modules/{kver}/vmlinuz']
        (entry / 'files').write_text('%FILES%\n' + '\n'.join(files) + '\n\n%BACKUP%\netc/x\tabc\n')
        lines = ['#mtree', '/set type=file uid=0 gid=0 mode=644']
        for f in files:
            if f.endswith('/'):
                lines.append(f'./{f.rstrip("/")} time=1.0 mode=755 type=dir')
            elif f.endswith('omvm-uid1-provider.ko') and ko is not None:
                digest = mtree_ko_sha or sha(ko)
                extra = '' if ko_type == 'file' else f' type={ko_type}'
                lines.append(f'./{f} time=1.0 size={len(ko)} md5digest={"0" * 32} sha256digest={digest}{extra}')
            else:
                lines.append(f'./{f} time=1.0 size=1 sha256digest={"9" * 64}')
        (entry / 'mtree').write_bytes(gzip.compress(('\n'.join(lines) + '\n').encode()))
        return entry

    def entry(self, name='linux-aurora'):
        return next(p for p in self.local.iterdir() if p.name.startswith(name + '-7'))


@contextlib.contextmanager
def patched(host: Host, *, running=NEW_KVER, validate=None):
    calls = []

    def fake_command(args, timeout=30):
        calls.append(list(args))
        if args[0] == '/usr/bin/modinfo':
            return host.vermagic.encode()
        raise AssertionError(f'unexpected command: {args}')

    def fake_validate(cfg):
        module = cfg['provider']['module']
        if sha(Path(module['path']).read_bytes()) != module['sha256']:
            raise h.Failure('artifact digest mismatch')
        return cfg

    dirs = []

    def private_dir(path):
        dirs.append(Path(path))
        Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)

    packaged = host.ko
    with patch.object(h, 'DEVICE_TREE', host.dt), \
         patch.object(h, 'PACKAGED_MODULE', packaged), \
         patch.object(h, 'PACMAN_LOCAL', host.local), \
         patch.object(h, 'CONFIG', host.config), \
         patch.object(h, 'TEMPLATE', host.template), \
         patch.object(h, 'BACKUPS', host.backups), \
         patch.object(h, 'RUN', host.root / 'run'), \
         patch.object(h, 'locked', return_value=contextlib.nullcontext()), \
         patch.object(h, 'private_dir', side_effect=private_dir), \
         patch.object(h, 'secure_file', side_effect=lambda path, limit=None: Path(path).read_bytes()), \
         patch.object(h, 'command', side_effect=fake_command), \
         patch.object(h, 'validate', side_effect=validate or fake_validate) as validated, \
         patch.object(h, 'os', OsProxy(uname=lambda: SimpleNamespace(release=running))):
        for path in (host.config, host.template):
            data = json.loads(path.read_text())
            if data['provider']['module']['path'] == '/usr/lib/omvm-apple-services/omvm-uid1-provider.ko':
                data['provider']['module']['path'] = str(packaged)
                path.write_text(json.dumps(data))
        yield SimpleNamespace(calls=calls, validate=validated, dirs=dirs)


def quiet(fn, *args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn(*args)
    return result, buf.getvalue()


class PackagedModuleTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_package_owned_module_gives_its_vermagic_kernel_and_mtree_digest(self):
        host = Host(self.root)
        with patched(host) as p:
            new = h.packaged_module()
        self.assertEqual(new['kernel'], NEW_KVER)
        self.assertEqual(new['module'], {'path': str(host.ko), 'sha256': sha(b'uid1-ko-new')})
        self.assertEqual(new['package'], 'linux-aurora 7.2.11.aurora15-6')
        self.assertIn(['/usr/bin/modinfo', '-F', 'vermagic', str(host.ko)], p.calls)

    def test_bytes_that_differ_from_the_package_record_are_refused(self):
        host = Host(self.root)
        host.ko.write_bytes(b'replaced-after-install')
        with patched(host), self.assertRaisesRegex(h.Failure, 'differs from what linux-aurora .* installed'):
            h.packaged_module()

    def test_module_not_in_the_package_file_list_is_refused(self):
        host = Host(self.root)
        files = (host.entry() / 'files').read_text().replace(
            'usr/lib/omvm-apple-services/omvm-uid1-provider.ko\n', '')
        (host.entry() / 'files').write_text(files)
        with patched(host), self.assertRaisesRegex(h.Failure, 'is not owned by linux-aurora'):
            h.packaged_module()

    def split(self, host, uid1ver='7.2.11.aurora15.6.1', kver=NEW_KVER, kernel=True):
        aurora = host.entry()
        for f in ('desc', 'files', 'mtree'):
            (aurora / f).unlink()
        aurora.rmdir()
        if kernel:
            host.package('linux-aurora', '7.2.11.aurora15-6', kver, None,
                         files=['usr/', f'usr/lib/modules/{kver}/', f'usr/lib/modules/{kver}/vmlinuz'])
        host.package('omvm-uid1-provider', uid1ver, kver, host.ko.read_bytes(),
                     files=['usr/', 'usr/lib/', 'usr/lib/omvm-apple-services/',
                            'usr/lib/omvm-apple-services/omvm-uid1-provider.ko'])

    def test_module_from_its_own_package_is_pinned_to_the_kernel_linux_aurora_installs(self):
        host = Host(self.root)
        self.split(host)
        with patched(host):
            new = h.packaged_module()
        self.assertEqual(new['kernel'], NEW_KVER)
        self.assertEqual(new['module'], {'path': str(host.ko), 'sha256': sha(b'uid1-ko-new')})
        self.assertEqual(new['package'], 'omvm-uid1-provider 7.2.11.aurora15.6.1')

    def test_own_package_module_for_a_kernel_linux_aurora_lacks_is_refused(self):
        host = Host(self.root)
        self.split(host)
        host.vermagic = '7.2.11-99-1-ARCH SMP preempt mod_unload aarch64\n'
        with patched(host), self.assertRaisesRegex(
                h.Failure, 'from omvm-uid1-provider .* built for kernel 7.2.11-99-1-ARCH, which linux-aurora '
                           '7.2.11.aurora15-6 does not install'):
            h.packaged_module()

    def test_own_package_without_linux_aurora_is_refused(self):
        host = Host(self.root)
        self.split(host, kernel=False)
        with patched(host), self.assertRaisesRegex(h.Failure, 'linux-aurora is not installed'):
            h.packaged_module()

    def test_own_package_bytes_that_differ_are_refused(self):
        host = Host(self.root)
        self.split(host)
        host.ko.write_bytes(b'replaced-after-install')
        with patched(host), self.assertRaisesRegex(h.Failure, 'differs from what omvm-uid1-provider .* installed'):
            h.packaged_module()

    def test_neither_package_owning_the_module_is_refused(self):
        host = Host(self.root)
        self.split(host)
        entry = host.entry('omvm-uid1-provider')
        for f in ('desc', 'files', 'mtree'):
            (entry / f).unlink()
        entry.rmdir()
        with patched(host), self.assertRaisesRegex(
                h.Failure, 'no package owns the UID1 module .*omvm-uid1-provider is not installed.*'
                           'is not owned by linux-aurora'):
            h.packaged_module()

    def test_module_for_a_kernel_the_package_does_not_install_is_refused(self):
        host = Host(self.root)
        host.vermagic = '7.2.11-99-1-ARCH SMP preempt mod_unload aarch64\n'
        with patched(host), self.assertRaisesRegex(h.Failure, 'built for kernel 7.2.11-99-1-ARCH'):
            h.packaged_module()

    def test_missing_package_missing_digest_or_non_file_entry_is_refused(self):
        for label, change, error in (
            ('not installed', lambda host: [p.joinpath(f).unlink() for p in [host.entry()] for f in ('desc',)],
             'no package owns the UID1 module'),
            ('no sha256', lambda host: (host.entry() / 'mtree').write_bytes(gzip.compress(
                gzip.decompress((host.entry() / 'mtree').read_bytes()).replace(b'sha256digest=', b'shaXdigest='))),
             'recorded no SHA256'),
            ('symlink entry', lambda host: (host.entry() / 'mtree').write_bytes(gzip.compress(
                gzip.decompress((host.entry() / 'mtree').read_bytes()).replace(
                    b'sha256digest=' + sha(b'uid1-ko-new').encode(),
                    b'sha256digest=' + sha(b'uid1-ko-new').encode() + b' type=link'))),
             'not a regular file'),
            ('bad vermagic', lambda host: setattr(host, 'vermagic', '\n'), 'no usable vermagic'),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as d:
                host = Host(Path(d))
                change(host)
                with patched(host), self.assertRaisesRegex(h.Failure, error):
                    h.packaged_module()


class RepinTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_repin_moves_only_the_module_and_kernel_pins_and_keeps_a_backup(self):
        host = Host(self.root)
        with patched(host, running=OLD_KVER) as p:
            before = host.config.read_bytes()
            changed, out = quiet(h.repin)
        self.assertTrue(changed)
        cfg = json.loads(host.config.read_text())
        self.assertEqual(cfg['provider']['kernel'], NEW_KVER)
        self.assertEqual(cfg['provider']['module'], {'path': str(host.ko), 'sha256': sha(b'uid1-ko-new')})
        for key in ('diagnostic', 'seeds', 'boot'):
            self.assertEqual(cfg['provider'][key], host.old_provider[key])
        for key in ('backend', 'cache', 'vms', 'allow_uid', 'version'):
            self.assertEqual(cfg[key], host.cfg[key])
        self.assertEqual(oct(host.config.stat().st_mode & 0o777), '0o600')
        self.assertEqual([b.read_bytes() for b in host.backups.iterdir()], [before])
        self.assertEqual(p.dirs, [host.backups])
        p.validate.assert_called_once()
        tpl = json.loads(host.template.read_text())
        self.assertEqual(tpl['provider']['kernel'], NEW_KVER)
        self.assertEqual(tpl['provider']['module']['sha256'], sha(b'uid1-ko-new'))
        self.assertEqual(tpl['vms'], {})
        self.assertIn('re-pinned to linux-aurora 7.2.11.aurora15-6 (kernel 7.2.11-15-6-ARCH)', out)
        self.assertIn(f'Restart into {NEW_KVER} (running {OLD_KVER})', out)

    def test_repin_is_idempotent(self):
        host = Host(self.root)
        with patched(host):
            quiet(h.repin)
            snapshot = (host.config.read_bytes(), host.template.read_bytes())
            changed, out = quiet(h.repin)
        self.assertFalse(changed)
        self.assertEqual((host.config.read_bytes(), host.template.read_bytes()), snapshot)
        self.assertEqual(len(list(host.backups.iterdir())), 1)
        self.assertIn('already pinned', out)
        self.assertNotIn('Restart into', out)

    def test_imported_legacy_module_is_never_repinned(self):
        host = Host(self.root)
        with patched(host):
            cfg = json.loads(host.config.read_text())
            cfg['provider']['module'] = {'path': '/var/lib/omvm/uid1-v3/omvm-uid1-provider.ko', 'sha256': '6' * 64}
            host.config.write_text(json.dumps(cfg))
            before = (host.config.read_bytes(), host.template.read_bytes())
            with self.assertRaisesRegex(h.Failure, 'only the package-owned module is re-pinned'):
                h.repin()
        self.assertEqual((host.config.read_bytes(), host.template.read_bytes()), before)

    def test_unverified_module_or_invalid_result_changes_nothing(self):
        for label, change, validate, error in (
            ('tampered', lambda host: host.ko.write_bytes(b'tampered'), None, 'differs from what'),
            ('invalid', lambda host: None, h.Failure('cache contains unpinned files'), 'cache contains unpinned'),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as d:
                host = Host(Path(d))
                change(host)
                with patched(host, validate=validate):
                    before = (host.config.read_bytes(), host.template.read_bytes())
                    with self.assertRaisesRegex(h.Failure, error):
                        h.repin()
                self.assertEqual((host.config.read_bytes(), host.template.read_bytes()), before)
                self.assertFalse(host.backups.exists())

    def test_other_boards_are_refused_before_anything_is_read(self):
        for board in (b'apple,j316c\0apple,t6001\0', None):
            with self.subTest(board=board), tempfile.TemporaryDirectory() as d:
                host = Host(Path(d), board=board)
                with patched(host) as p, \
                     patch.object(h, 'config', side_effect=AssertionError('manifest read')):
                    with self.assertRaisesRegex(h.Failure, 'unsupported board'):
                        h.repin()
                self.assertEqual(p.calls, [])

    def test_template_with_another_module_is_left_alone(self):
        host = Host(self.root)
        tpl = json.loads(host.template.read_text())
        tpl['provider']['module'] = {'path': '/var/lib/omvm/uid1-v3/omvm-uid1-provider.ko', 'sha256': '6' * 64}
        host.template.write_text(json.dumps(tpl))
        with patched(host):
            before = host.template.read_bytes()
            quiet(h.repin)
        self.assertEqual(host.template.read_bytes(), before)
        self.assertEqual(json.loads(host.config.read_text())['provider']['kernel'], NEW_KVER)

    def test_current_manifest_with_a_stale_template_rewrites_the_template(self):
        host = Host(self.root)
        with patched(host):
            quiet(h.repin)
            manifest = host.config.read_bytes()
            tpl = json.loads(host.template.read_text())
            tpl['provider'] = dict(tpl['provider'], kernel=OLD_KVER)
            host.template.write_text(json.dumps(tpl))
            os.chmod(host.template, 0o644)
            changed, out = quiet(h.repin)
        self.assertTrue(changed)
        self.assertIn('re-pinned', out)
        self.assertEqual(host.config.read_bytes(), manifest)
        self.assertEqual(json.loads(host.template.read_text())['provider']['kernel'], NEW_KVER)
        self.assertEqual(oct(host.template.stat().st_mode & 0o777), '0o644')

    def test_bad_template_leaves_the_manifest_as_it_was(self):
        host = Host(self.root)
        with patched(host):
            host.template.write_text('{not json')
            before = host.config.read_bytes()
            with self.assertRaises(ValueError):
                h.repin()
        self.assertEqual(host.config.read_bytes(), before)
        self.assertFalse(host.backups.exists())

    def test_truncated_mtree_is_a_clean_failure(self):
        for label, data in (('truncated', lambda b: b[:len(b) // 2]), ('not gzip', lambda b: b'garbage')):
            with self.subTest(label), tempfile.TemporaryDirectory() as d:
                host = Host(Path(d))
                mtree = host.entry() / 'mtree'
                mtree.write_bytes(data(mtree.read_bytes()))
                with patched(host), self.assertRaisesRegex(h.Failure, 'unreadable package mtree'):
                    h.packaged_module()

    def test_two_packages_named_linux_aurora_or_no_mtree_line_are_refused(self):
        host = Host(self.root)
        host.package('linux-aurora', '7.2.11.aurora15-7', NEW_KVER, b'uid1-ko-new')
        with patched(host), self.assertRaisesRegex(h.Failure, 'no package owns the UID1 module'):
            h.packaged_module()
        with tempfile.TemporaryDirectory() as d:
            host = Host(Path(d))
            mtree = host.entry() / 'mtree'
            mtree.write_bytes(gzip.compress(b'\n'.join(
                l for l in gzip.decompress(mtree.read_bytes()).splitlines() if b'uid1-provider.ko' not in l)))
            with patched(host), self.assertRaisesRegex(h.Failure, 'is not in its package mtree'):
                h.packaged_module()

    def test_real_pacman_entry_reads_through_secure_file(self):
        base = None
        try:
            p = Path.home().resolve()
            if (all(q.stat().st_uid in (0, os.getuid()) and not (q.stat().st_mode & 0o022)
                    for q in (p, *p.parents)) and os.access(p, os.W_OK)):
                base = p
        except (OSError, RuntimeError):
            pass
        if base is None:
            self.skipTest('no writable home without group/world-writable or foreign-owned ancestors')
        with tempfile.TemporaryDirectory(dir=base, prefix='omvm-repin-') as d:
            os.chmod(d, 0o755)
            host = Host(Path(d))
            for path in Path(d).rglob('*'):
                os.chmod(path, 0o755 if path.is_dir() else 0o644)
            with patch.object(h, 'PACMAN_LOCAL', host.local), \
                 patch.object(h, 'TRUSTED_UIDS', frozenset({0, os.getuid()})):
                version, entry, files = h.pacman_entry('linux-aurora')
                self.assertEqual(version, '7.2.11.aurora15-6')
                self.assertIn('usr/lib/omvm-apple-services/omvm-uid1-provider.ko', files)
                self.assertEqual(h.mtree_sha256(entry, 'usr/lib/omvm-apple-services/omvm-uid1-provider.ko'),
                                 sha(b'uid1-ko-new'))


class ProviderAndCheckTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_stale_packaged_pin_is_detected_and_named(self):
        host = Host(self.root)
        with patched(host):
            cfg = json.loads(host.config.read_text())
            self.assertTrue(h.provider_pin_stale(cfg))
            quiet(h.repin)
            self.assertFalse(h.provider_pin_stale(json.loads(host.config.read_text())))
            legacy = dict(cfg, provider=dict(cfg['provider'], module={'path': '/var/lib/x.ko', 'sha256': '0' * 64}))
            self.assertFalse(h.provider_pin_stale(legacy))
        with patch.object(h, 'PACKAGED_MODULE', host.ko), \
             patch.object(h, 'secure_file', side_effect=lambda path, limit=None: Path(path).read_bytes()):
            with self.assertRaisesRegex(h.Failure, r'UID1 module changed since it was pinned.*apple-services repin'):
                h.validate_provider(dict(host.old_provider, module={'path': str(host.ko), 'sha256': '0' * 64}))

    def test_provider_action_repins_a_stale_pin_before_loading(self):
        host = Host(self.root)
        with patched(host), \
             patch.object(h, 'ensure_provider') as ensure, \
             patch.object(sys, 'argv', ['apple-helpers.py', 'provider']):
            h.os.geteuid = lambda: 0
            _, out = quiet(h.main)
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args[0][0]['provider']['kernel'], NEW_KVER)
        self.assertIn('re-pinned', out)

    def test_check_reports_ok_pending_restart_or_failure(self):
        host = Host(self.root)
        with patched(host, running=NEW_KVER):
            cfg = json.loads(host.config.read_text())
            rc, out = quiet(h.check, cfg)
            self.assertEqual(rc, 1)
            self.assertIn('digest mismatch', out)
            quiet(h.repin)
            cfg = json.loads(host.config.read_text())
            rc, out = quiet(h.check, cfg)
            self.assertEqual(rc, 0, out)
            self.assertIn(f'kernel {NEW_KVER}', out)
        with patched(host, running=OLD_KVER):
            rc, out = quiet(h.check, cfg)
            self.assertEqual(rc, 2, out)
            self.assertIn(f'restart into {NEW_KVER}', out)


class RefreshTests(unittest.TestCase):
    """install-apple-helpers.py --refresh, as the pacman hook runs it."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.inst = load('omvm_install_refresh', SHARE / 'install-apple-helpers.py')
        r = self.root
        self.helper = r / 'usr/local/libexec/omvm-apple-helpers'
        self.units = r / 'etc/systemd/system'
        self.sep = r / 'usr/local/libexec/omvm-sep-identity-provider.py'
        self.sep_unit = self.units / 'omvm-sep-identity.service'
        self.sudoers = r / 'etc/sudoers.d/omvm-apple-helpers'
        self.systemd = r / 'run/systemd/system'
        self.calls = []

    def tearDown(self):
        self.td.cleanup()

    @contextlib.contextmanager
    def env(self, host=None, repin=None):
        inst, H = self.inst, self.inst.helpers
        destinations = {self.helper: ('apple-helpers.py', 0o755),
                        self.units / 'omvm-uid1-provider.service': ('omvm-uid1-provider.service', 0o644),
                        self.units / 'omvm-fairplay@.service': ('omvm-fairplay@.service', 0o644)}
        sep = {self.sep: ('sep-identity-provider.py', 0o755), self.sep_unit: ('omvm-sep-identity.service', 0o644)}

        def command(args, timeout=30):
            self.calls.append(list(args))
            return b''
        dt = self.root / 'dt'
        dt.mkdir(exist_ok=True)
        (dt / 'compatible').write_bytes(b'apple,j314c\0apple,t6001\0')
        with patch.object(inst, 'os', OsProxy(geteuid=lambda: 0)), \
             patch.object(inst, 'DESTINATIONS', destinations), \
             patch.object(inst, 'SEP_DESTINATIONS', sep), \
             patch.object(inst, 'HELPER', self.helper), \
             patch.object(inst, 'SUDOERS', self.sudoers), \
             patch.object(inst, 'BACKUPS', self.root / 'backups'), \
             patch.object(inst, 'SYSTEMD_RUNNING', self.systemd), \
             patch.object(H, 'CONFIG', self.root / 'etc/omvm/apple-helpers.json'), \
             patch.object(H, 'DEVICE_TREE', dt), \
             patch.object(H, 'secure_file', side_effect=lambda path, limit=None: Path(path).read_bytes()), \
             patch.object(H, 'command', side_effect=command), \
             patch.object(H, 'repin', side_effect=repin or (lambda: self.calls.append(['repin']))):
            yield

    def install_old(self, manifest=True):
        self.helper.parent.mkdir(parents=True)
        self.helper.write_text('old helper\n')
        self.units.mkdir(parents=True)
        (self.units / 'omvm-uid1-provider.service').write_text('old unit\n')
        if manifest:
            cfg = self.root / 'etc/omvm/apple-helpers.json'
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({'allow_uid': 1000}))

    def refresh(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.inst.refresh()
        return rc, buf.getvalue()

    def test_host_without_helpers_is_left_alone(self):
        with self.env():
            rc, out = self.refresh()
        self.assertEqual(rc, 0)
        self.assertIn('not installed here', out)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.helper.exists())

    def test_installed_copies_are_replaced_backed_up_and_repinned(self):
        self.install_old()
        self.systemd.mkdir(parents=True)
        with self.env():
            rc, out = self.refresh()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.helper.read_bytes(), (SHARE / 'apple-helpers.py').read_bytes())
        self.assertEqual(oct(self.helper.stat().st_mode & 0o777), '0o755')
        self.assertEqual((self.units / 'omvm-uid1-provider.service').read_bytes(),
                         (SHARE / 'omvm-uid1-provider.service').read_bytes())
        self.assertTrue((self.units / 'omvm-fairplay@.service').is_file())
        self.assertFalse(self.sep.exists())
        self.assertFalse(self.sep_unit.exists())
        backups = sorted(p.read_text() for p in (self.root / 'backups').iterdir())
        self.assertEqual(backups, ['old helper\n', 'old unit\n'])
        sudo = self.sudoers.read_text()
        self.assertEqual(sudo, f'#1000 ALL=(root) NOPASSWD: {self.helper} gate *, {self.helper} status *, '
                               f'{self.helper} check\n')
        self.assertEqual(oct(self.sudoers.stat().st_mode & 0o777), '0o440')
        self.assertIn(['/usr/bin/systemctl', 'daemon-reload'], self.calls)
        self.assertEqual(self.calls[-1], ['repin'])
        self.assertIn('No service was started, stopped or restarted', out)
        self.assertFalse(any(c[:2] == ['/usr/bin/systemctl', 'restart'] or c[:2] == ['/usr/bin/systemctl', 'start']
                             for c in self.calls))
        self.calls.clear()
        with self.env():
            rc, out = self.refresh()
        self.assertEqual(rc, 0)
        self.assertIn('already match', out)
        self.assertNotIn(['/usr/bin/systemctl', 'daemon-reload'], self.calls)
        self.assertEqual(self.calls[-1], ['repin'])

    def test_installed_sep_signer_is_refreshed_too(self):
        self.install_old()
        self.sep.write_text('old sep\n')
        self.sep_unit.write_text('old sep unit\n')
        with self.env():
            self.refresh()
        self.assertEqual(self.sep_unit.read_bytes(), (SHARE / 'omvm-sep-identity.service').read_bytes())
        self.assertEqual(self.sep.read_bytes(), (SHARE / 'sep-identity-provider.py').read_bytes())

    def test_helper_without_a_manifest_is_refreshed_but_not_repinned(self):
        self.install_old(manifest=False)
        with self.env():
            rc, out = self.refresh()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.helper.read_bytes(), (SHARE / 'apple-helpers.py').read_bytes())
        self.assertNotIn(['repin'], self.calls)
        self.assertFalse(self.sudoers.exists())

    def test_imported_module_manifest_is_noted_and_the_hook_succeeds(self):
        self.install_old()
        cfg = self.root / 'etc/omvm/apple-helpers.json'
        cfg.write_text(json.dumps({'allow_uid': 1000, 'provider': {
            'module': {'path': '/var/lib/omvm/uid1-v3/omvm-uid1-provider.ko', 'sha256': '6' * 64}}}))
        with self.env():
            rc, out = self.refresh()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(['repin'], self.calls)
        self.assertIn('pins the imported module /var/lib/omvm/uid1-v3/omvm-uid1-provider.ko', out)

    def test_malformed_manifest_fails_before_anything_is_copied(self):
        for content in ('{not json', json.dumps({'allow_uid': '1000; ALL'}), json.dumps([1000])):
            with self.subTest(content=content):
                if not self.helper.exists():
                    self.install_old()
                (self.root / 'etc/omvm/apple-helpers.json').write_text(content)
                with self.env():
                    with self.assertRaises((self.inst.helpers.Failure, ValueError)):
                        self.refresh()
                self.assertEqual(self.helper.read_text(), 'old helper\n')
                self.assertFalse(self.sudoers.exists())
                self.assertNotIn(['repin'], self.calls)

    def test_chroot_or_image_build_skips_daemon_reload(self):
        self.install_old()
        with self.env():
            self.refresh()
        self.assertNotIn(['/usr/bin/systemctl', 'daemon-reload'], self.calls)

    def test_failed_repin_is_reported_and_fails_the_hook(self):
        self.install_old()

        def fail():
            raise self.inst.helpers.Failure('UID1 module is built for kernel X')
        with self.env(repin=fail):
            rc, out = self.refresh()
        self.assertEqual(rc, 1)
        self.assertIn('UID1 provider not re-pinned: UID1 module is built for kernel X', out)
        self.assertEqual(self.helper.read_bytes(), (SHARE / 'apple-helpers.py').read_bytes())

    def test_other_boards_refuse_before_copying(self):
        self.install_old()
        with self.env():
            (self.root / 'dt' / 'compatible').write_bytes(b'apple,j316c\0apple,t6001\0')
            with self.assertRaisesRegex(self.inst.helpers.Failure, 'unsupported board'):
                self.refresh()
        self.assertEqual(self.helper.read_text(), 'old helper\n')

    def test_refresh_and_manifest_are_exclusive(self):
        with self.env(), patch.object(sys, 'argv', ['install-apple-helpers.py', '--refresh', '/x.json']):
            with self.assertRaisesRegex(self.inst.helpers.Failure, '--refresh takes no manifest'):
                self.inst.main()


class DoctorTierTests(unittest.TestCase):
    """`omvm doctor` checks the apple-services tier where start and status would."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def env(self, board=hz.J314C, sudo=None):
        h = hz.OmvmEnv(self.base, board=board)
        helpers_root = self.base / 'helpers-root'
        if sudo is not None:
            hz.write_executable(h.bin / 'sudo', '#!/usr/bin/env bash\n' + sudo)
        return h, helpers_root

    def install_helpers(self, root, stale=False):
        for dst, src in (('usr/local/libexec/omvm-apple-helpers', 'apple-helpers.py'),
                         ('etc/systemd/system/omvm-uid1-provider.service', 'omvm-uid1-provider.service'),
                         ('etc/systemd/system/omvm-fairplay@.service', 'omvm-fairplay@.service')):
            path = root / dst
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((SHARE / src).read_bytes() + (b'# old\n' if stale and src.endswith('.py') else b''))

    def test_flagged_vm_makes_a_basic_profile_check_the_apple_tier(self):
        h, root = self.env(board=hz.J413)
        h.vmdir('macos').mkdir(parents=True, exist_ok=True)
        (h.vmdir('macos') / 'apple_services').touch()
        r = h.run('doctor', OMVM_TIER='basic', OMVM_HELPERS_ROOT=str(root))
        self.assertIn('profile tier: basic for new VMs; apple-services (experimental opt-in) VMs: macos', r.stdout)
        self.assertTrue(any(l.lstrip().startswith('✗') and 'not available on this Mac yet' in l
                            for l in r.stdout.splitlines()), r.stdout)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_identity_definition_counts_as_apple_services(self):
        h, root = self.env(sudo='echo "UID1 provider pin: kernel X"; exit 0')
        h.domain_path('legacy').write_text(
            "<domain type='kvm'><name>legacy</name><qemu:commandline xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>"
            "<qemu:arg value='uuid=1,identity=on'/></qemu:commandline></domain>\n")
        h.domain_path('plain').write_text("<domain type='kvm'><name>plain</name></domain>\n")
        self.install_helpers(root)
        r = h.run('doctor', OMVM_TIER='basic', OMVM_HELPERS_ROOT=str(root))
        self.assertIn('apple-services (experimental opt-in) VMs: legacy', r.stdout)
        self.assertNotIn('plain', r.stdout.split('VMs:')[1].splitlines()[0])
        self.assertIn('apple-services board: apple,j314c (experimental)', r.stdout)
        self.assertIn('installed Apple helpers match omvm', r.stdout)
        self.assertIn('UID1 provider pin: kernel X', r.stdout)

    def test_basic_host_without_apple_vms_never_asks(self):
        h, root = self.env()
        r = h.run('doctor', OMVM_TIER='basic', OMVM_HELPERS_ROOT=str(root))
        self.assertIn('profile tier: basic (KVM vmapple', r.stdout)
        self.assertNotIn('Apple helpers', r.stdout)
        self.assertNotIn('DENIED sudo', h.calls())

    def test_stale_helpers_and_a_failed_pin_check_fail_doctor(self):
        h, root = self.env(sudo='echo "UID1 provider pin: UID1 module changed since it was pinned (kernel package update?)"; exit 1')
        (h.vmdir('macos')).mkdir(parents=True, exist_ok=True)
        (h.vmdir('macos') / 'apple_services').touch()
        self.install_helpers(root, stale=True)
        r = h.run('doctor', OMVM_TIER='basic', OMVM_HELPERS_ROOT=str(root))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertTrue(any(l.lstrip().startswith('✗') and 'installed Apple helpers differ from omvm' in l
                            for l in lines), r.stdout)
        self.assertTrue(any(l.lstrip().startswith('✗') and 'UID1 module changed since it was pinned' in l
                            for l in lines), r.stdout)
        self.assertIn('installed Apple helpers differ from omvm', r.stdout)
        self.assertIn('omvm-apple-helpers', r.stdout)
        self.assertIn('install-apple-helpers.py --refresh', r.stdout)
        self.assertIn('UID1 module changed since it was pinned', r.stdout)

    def test_pending_restart_warns_and_sudo_refusal_points_to_refresh(self):
        for sudo, expect in (
            ('echo "UID1 provider pinned to kernel B, running A: restart into B"; exit 2', 'restart into B'),
            ('echo "sudo: a password is required" >&2; exit 1', 'UID1 provider pin not checked (sudo -n refused'),
        ):
            with self.subTest(expect=expect), tempfile.TemporaryDirectory() as d:
                self.base = Path(d)
                h, root = self.env(sudo=sudo)
                h.vmdir('macos').mkdir(parents=True, exist_ok=True)
                (h.vmdir('macos') / 'apple_services').touch()
                self.install_helpers(root)
                r = h.run('doctor', OMVM_TIER='apple-services', OMVM_HELPERS_ROOT=str(root))
                self.assertIn(expect, r.stdout)
                self.assertNotIn('✗', '\n'.join(l for l in r.stdout.splitlines() if 'UID1' in l))

    def test_apple_tier_without_installed_helpers_only_warns(self):
        h, root = self.env()
        r = h.run('doctor', OMVM_TIER='apple-services', OMVM_HELPERS_ROOT=str(root))
        self.assertIn('Linux Apple helpers not installed', r.stdout)
        self.assertNotIn('DENIED sudo', h.calls())


class PackagingTests(unittest.TestCase):
    def test_pacman_hook_follows_kernel_and_helper_files_and_runs_refresh(self):
        text = (ROOT / 'packaging/pacman/omvm-apple-helpers.hook').read_text()
        targets = re.findall(r'^Target = (\S+)$', text, re.M)
        self.assertIn('usr/lib/omvm-apple-services/omvm-uid1-provider.ko', targets)
        for name in ('apple-helpers.py', 'omvm-uid1-provider.service', 'omvm-fairplay@.service',
                     'omvm-sep-identity.service', 'sep-identity-provider.py', 'install-apple-helpers.py'):
            self.assertIn('usr/lib/omvm/share/' + name, targets)
            self.assertTrue((SHARE / name).is_file(), name)
        self.assertRegex(text, r'(?m)^Type = Path$')
        self.assertRegex(text, r'(?m)^Operation = Install$')
        self.assertRegex(text, r'(?m)^Operation = Upgrade$')
        self.assertRegex(text, r'(?m)^When = PostTransaction$')
        self.assertRegex(text, r'(?m)^Exec = /usr/bin/python3 -I /usr/lib/omvm/share/install-apple-helpers.py --refresh$')

    def test_aur_recipe_has_an_epoch_and_installs_the_hook(self):
        text = (ROOT / 'packaging/aur/PKGBUILD').read_text()
        self.assertRegex(text, r'(?m)^epoch=1$')
        self.assertIn('install -Dm644 packaging/pacman/omvm-apple-helpers.hook '
                      '"$pkgdir/usr/share/libalpm/hooks/omvm-apple-helpers.hook"', text)

    def test_uid1_recipe_builds_the_contrib_module_for_one_exact_linux_aurora(self):
        text = (ROOT / 'packaging/omvm-uid1-provider/PKGBUILD').read_text()
        self.assertRegex(text, r'(?m)^pkgname=omvm-uid1-provider$')
        kernel = re.search(r'(?m)^_kernelpkgver=(\S+)$', text).group(1)
        self.assertRegex(kernel, r'^[0-9][^-\s]*-[0-9]+$')
        self.assertIn('depends=("linux-aurora=$_kernelpkgver")', text)
        self.assertIn('makedepends=("linux-aurora-headers=$_kernelpkgver"', text)
        self.assertIn('_src=contrib/apple-services/patches/standalone-fairplay/uid1-provider', text)
        self.assertTrue((ROOT / 'contrib/apple-services/patches/standalone-fairplay/uid1-provider/Makefile').is_file())
        self.assertIn('make -C "$kbuild" M="$srcdir/omvm/$_src" LLVM=1 modules', text)
        self.assertIn('"$pkgdir/' + h.PACKAGED_MODULE_IN_PACKAGE + '"', text)
        self.assertEqual(h.MODULE_PACKAGES[0], 'omvm-uid1-provider')

    def test_sep_signer_waits_for_its_device(self):
        text = (SHARE / 'omvm-sep-identity.service').read_text()
        pre = re.findall(r'^ExecStartPre=(.*)$', text, re.M)
        self.assertEqual(pre[0], '/usr/bin/modprobe apple_sep')
        wait = pre[1]
        self.assertTrue(wait.startswith("/bin/sh -c '"), wait)
        self.assertIn('/dev/sep-bio', wait)
        self.assertIn('--device /dev/sep-bio', text)
        script = wait[len("/bin/sh -c '"):-1].replace('$$', '$')
        self.assertIn('-le 120', script)
        self.assertIn('sleep 0.5', script)
        self.assertIn('wait up to 60 s', text)
        limits = dict(re.findall(r'^(StartLimitIntervalSec|StartLimitBurst|RestartSec)=(\d+)$', text, re.M))
        self.assertLess((60 + int(limits['RestartSec'])) * int(limits['StartLimitBurst']),
                        int(limits['StartLimitIntervalSec']))
        with tempfile.TemporaryDirectory() as d:
            ok = subprocess.run(['sh', '-c', script.replace('/dev/sep-bio', '/dev/null')],
                                capture_output=True, text=True, timeout=10)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            missing = subprocess.run(['sh', '-c', script.replace('/dev/sep-bio', str(Path(d) / 'none'))
                                      .replace('-le 120', '-le 1')], capture_output=True, text=True, timeout=10)
            self.assertEqual(missing.returncode, 1)
            self.assertIn('did not appear', missing.stderr)


if __name__ == '__main__':
    unittest.main()
