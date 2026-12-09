#!/usr/bin/env python3
"""Lifecycle contracts with fake services, never SEP/AES operations or a guest.

Protects the root trust boundary, one/two-owner gates, provider poison/reuse and
socket-peer identity. Existing SEP wire tests do not cover orchestration.
"""
import contextlib
import fcntl
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import socket
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

TEST_TMP='/run' if os.geteuid()==0 else None
SRC=Path(__file__).resolve().parents[1]/'share/apple-helpers.py'
# The diagnostic build the multi-client provenance pins: what an operator stages.
MULTI_CLIENT=Path(__file__).resolve().parents[1]/'contrib/apple-services/patches/standalone-fairplay/multi-client-provenance.json'
PINNED_DIAGNOSTIC=json.loads(MULTI_CLIENT.read_text(encoding='utf-8'))['artifacts']['omvm-uid1-diagnostic']['sha256']
spec=importlib.util.spec_from_file_location('helpers',SRC)
h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
CFG={'allow_uid':1000,'vms':{'one':{'identifier':{}}},'provider':{'diagnostic':{'path':'/fake/diagnostic'}}}
TWO={**CFG,'max_active_vms':2,'backend':{'path':'/fake/backend'},
     'vms':{name:{'identifier':{'path':'/fake/'+name}} for name in ('one','two','three')}}


class OsProxy:
    """The os module as one module under test sees it, with a few functions
    replaced: patching h.os itself would change os.uname for everything else
    running in this process too."""

    def __init__(self, **overrides):
        self.__dict__.update(overrides)

    def __getattr__(self, name):
        return getattr(os, name)


def stat_ok(path):
    """secure_file's ancestor test, for this user as well as root."""
    st = os.lstat(path)
    return (stat.S_ISDIR(st.st_mode) and st.st_uid in (0, os.getuid())
            and not st.st_mode & 0o022)


def fake_uuid(name):
    return str(h.uuid.uuid5(h.uuid.NAMESPACE_DNS, 'omvm-test-'+name))


XML=('<domain xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0"><name>one</name><uuid>'+fake_uuid('one')+'</uuid><os><type machine="vmapple"/></os><qemu:commandline><qemu:arg value="-device"/><qemu:arg value="apple-fairplay-pci,relay-socket=/run/omvm-fairplay-managed-one/relay.sock"/><qemu:env name="OMVM_IDENTITY_SIGNER" value="/run/omvm-identity/sep.sock"/></qemu:commandline></domain>').encode()


def vm_xml(name, managed=True):
    if managed:
        return XML.replace(b'one',name.encode()).replace(fake_uuid('one').encode(),fake_uuid(name).encode())
    return f'<domain><name>{name}</name><uuid>{fake_uuid(name)}</uuid><os><type machine="vmapple"/></os></domain>'.encode()


def write_reservation(directory,name,pid=501,started=100,qemu_pid=None,qemu_start=300,legacy=False):
    directory.mkdir(parents=True,exist_ok=True)
    path=directory/(name+'.json')
    record={'version':2 if legacy else 3,'vm':name,'daemon_pid':pid,'daemon_start':started}
    if not legacy:
        record.update(uuid_sha256=h.uuid_digest(fake_uuid(name)),prepare_tick=max(200,started))
        if qemu_pid is not None:record.update(qemu_pid=qemu_pid,qemu_start=qemu_start)
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    return path


def fake_guest(name='one',pid=101,started=300):
    return {'pid':pid,'name':name,'start':started,'uuid_sha256':h.uuid_digest(fake_uuid(name)),
            'machine_verified':True}


@contextlib.contextmanager
def fake_binding(guest=None):
    guest=fake_guest() if guest is None else guest
    @contextlib.contextmanager
    def pidfile(cfg,name):yield guest['pid'],SimpleNamespace(st_dev=os.makedev(0,50),st_ino=900)
    with patch.object(h,'canonical_pid_file',side_effect=pidfile) as pidfile_call, \
         patch.object(h,'guest_process',return_value=guest) as process, \
         patch.object(h,'pid_file_locked',return_value=True) as kernel_lock, \
         patch.object(h,'verify_qemu_owner') as owner:
        yield SimpleNamespace(pidfile=pidfile_call,process=process,kernel_lock=kernel_lock,owner=owner)


@contextlib.contextmanager
def fake_two_gate(run,running=None,starts=None):
    """Only the trust primitives are replaced; admission/ledger code is real.

    No /proc, systemd, provider, or root-owned path is read by these tests.
    The process-shared fcntl lifecycle lock has separate root-only coverage.
    """
    running=[] if running is None else running
    starts={501:100} if starts is None else starts
    mutex=threading.Lock()
    @contextlib.contextmanager
    def locked(path,timeout=None):
        with mutex:yield
    def private_dir(path):path.mkdir(mode=0o700,parents=True,exist_ok=True)
    with contextlib.ExitStack() as stack:
        replacements={
            'RUN':run,'locked':locked,'private_dir':private_dir,
            'secure_file':lambda path,limit=None:Path(path).read_bytes(),
            'running_guest_processes':lambda:list(running),
            'process_start':lambda pid:starts.get(pid),
            'daemon_identity':lambda:{'daemon_pid':501,'daemon_start':100},
            'prepare_epoch':lambda:200,
            'validate':lambda cfg:cfg,'backend_executable':lambda cfg:(8,9),
            'verify_running_backends':lambda *args,**kwargs:set(),
            'provider_status':lambda cfg:{'state':2,'flags':6},
        }
        for name,value in replacements.items():stack.enter_context(patch.object(h,name,value))
        command=stack.enter_context(patch.object(h,'command',return_value=b''))
        ready=stack.enter_context(patch.object(h,'ready'))
        clock=stack.enter_context(patch.object(h,'wait_for_clock'))
        yield SimpleNamespace(command=command,ready=ready,clock=clock,starts=starts)


class GateTests(unittest.TestCase):
    def test_bad_domain_or_existing_guest_never_starts_helpers(self):
        for xml,guests,reason in [(XML.replace(b'<name>one',b'<name>two'),set(),'name mismatch'),
                                  (XML.replace(b'/run/omvm-identity/sep.sock',b'/tmp/wrong'),set(),'missing'),
                                  (XML,{'another'},'another macOS guest')]:
            with self.subTest(reason=reason),tempfile.TemporaryDirectory(dir=TEST_TMP) as d, \
                 patch.object(h,'RUN',Path(d)),patch.object(h,'locked',return_value=contextlib.nullcontext()), \
                 patch.object(h,'running_guests',return_value=guests),patch.object(h,'command') as command:
                with self.assertRaisesRegex(h.Failure,reason):h.gate(CFG,'one','prepare','begin',xml)
                command.assert_not_called()

    def test_socket_substring_cannot_mask_wrong_device_or_duplicate_signer(self):
        wrong=XML.replace(b'apple-fairplay-pci,relay-socket=/run/omvm-fairplay-managed-one/relay.sock',b'apple-fairplay-pci,relay-socket=/tmp/wrong,comment=/run/omvm-fairplay-managed-one/relay.sock')
        duplicate=XML.replace(b'</qemu:commandline>',b'<qemu:env name="OMVM_IDENTITY_SIGNER" value="/tmp/wrong"/></qemu:commandline>')
        for xml in [wrong,duplicate]:
            with self.subTest(xml=xml),self.assertRaises(h.Failure):h.check_domain('one',h.domain('one',xml))

    def test_double_dash_device_and_global_cannot_bypass_exact_socket_contract(self):
        h.check_domain('one',h.domain('one',XML.replace(b'-device',b'--device')))
        duplicate=XML.replace(b'</qemu:commandline>',
            b'<qemu:arg value="--device"/><qemu:arg value="apple-fairplay-pci,relay-socket=/tmp/wrong"/></qemu:commandline>')
        override=XML.replace(b'</qemu:commandline>',
            b'<qemu:arg value="--global"/><qemu:arg value="apple-fairplay-pci.relay-socket=/tmp/wrong"/></qemu:commandline>')
        for xml in (duplicate,override):
            with self.subTest(xml=xml),self.assertRaises(h.Failure):h.check_domain('one',h.domain('one',xml))

    def one_vm_start(self):
        """Run the one-VM prepare gate (non-root: RUN is a temp dir, the libvirt
        daemon ancestry is faked) -> the timeout its `systemctl start` used."""
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);original=Path.read_text;starts=[]
            def process_name(path,*args,**kwargs):
                if str(path)==f'/proc/{os.getppid()}/comm':return 'virtqemud\n'
                return original(path,*args,**kwargs)
            def command(argv,timeout=30):
                self.assertEqual(argv,['/usr/bin/systemctl','start',h.unit('one')])
                starts.append(timeout);return b''
            with patch.object(h,'RUN',run),patch.object(h,'running_guests',return_value=set()), \
                 patch.object(h,'locked',return_value=contextlib.nullcontext()), \
                 patch.object(h,'wait_for_clock') as clock,patch.object(h,'ready') as ready, \
                 patch.object(h,'command',side_effect=command),patch.object(Path,'read_text',process_name):
                h.gate(CFG,'one','prepare','begin',XML)
            clock.assert_called_once_with()
            ready.assert_called_once_with(CFG,'one',acl=True)
            self.assertEqual(json.loads((run/'active.json').read_text())['vm'],'one')
            self.assertEqual(len(starts),1)
            return starts[0]

    def test_guest_lock_wait_outlasts_a_slow_first_start(self):
        # The gate holding guest.lock waits for the clock, `systemctl start` and
        # the helpers' readiness; a second VM's gate must outwait all three as
        # the gate really runs them: wait_for_clock() and ready() with their
        # defaults, `systemctl start` with the timeout the one-VM gate passes.
        clock=inspect.signature(h.wait_for_clock).parameters['timeout'].default
        ready_wait=inspect.signature(h.ready).parameters['wait'].default
        start=self.one_vm_start()
        self.assertEqual((clock,start,ready_wait),(h.CLOCK_WAIT,h.SERVICE_START_TIMEOUT,h.READY_WAIT))
        self.assertGreater(h.GUEST_LOCK_WAIT, clock + start + ready_wait)
        xml=b'<domain><name>other</name><os><type machine="vmapple"/></os></domain>'
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d,patch.object(h,'RUN',Path(d)), \
             patch.object(h,'locked',return_value=contextlib.nullcontext()) as locked, \
             patch.object(h,'running_guests',return_value={'one'}):
            with self.assertRaisesRegex(h.Failure,'another macOS guest'):h.gate(CFG,'other','prepare','begin',xml)
        locked.assert_called_once_with(Path(d)/'guest.lock',timeout=h.GUEST_LOCK_WAIT)

    def test_wait_for_clock_waits_exactly_clock_wait_by_default(self):
        # Behaviour, not the signature: with the clock never synchronized, the
        # default call asks once at CLOCK_WAIT-1 s (1 s left), sleeps, and gives
        # up at CLOCK_WAIT. A longer default would ask again (the fake clock runs
        # out); a shorter one would give up before asking.
        t=h.CLOCK_WAIT
        with patch.object(h,'command',return_value=b'no\n') as command, \
             patch.object(h.time,'monotonic',side_effect=[0,t-1,t-1,t]), \
             patch.object(h.time,'sleep') as sleep:
            with self.assertRaisesRegex(h.Failure,'clock is not synchronized'):h.wait_for_clock()
        command.assert_called_once_with(['/usr/bin/timedatectl','show','-p','NTPSynchronized','--value'],timeout=1)
        sleep.assert_called_once_with(.25)

    def test_unmanaged_vmapple_guest_cannot_bypass_active_guest_guard(self):
        xml=b'<domain><name>other</name><os><type machine="vmapple"/></os></domain>'
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d,patch.object(h,'RUN',Path(d)), \
             patch.object(h,'locked',return_value=contextlib.nullcontext()),patch.object(h,'running_guests',return_value={'one'}):
            with self.assertRaisesRegex(h.Failure,'another macOS guest'):h.gate(CFG,'other','prepare','begin',xml)

    def test_foreign_user_or_unregistered_linux_helper_domain_fails(self):
        with patch.dict(os.environ,{'SUDO_UID':'1001'}):
            with self.assertRaisesRegex(h.Failure,'caller'):h.gate(CFG,'one','prepare','begin',XML)
        with patch.dict(os.environ,{'SUDO_UID':'1000'}):
            with self.assertRaisesRegex(h.Failure,'absent'):h.gate(CFG,'unknown','prepare','begin',XML.replace(b'<name>one',b'<name>unknown'))
            h.gate(CFG,'ordinary','prepare','begin',b'<domain><name>ordinary</name></domain>')

    @unittest.skipUnless(sys.platform=='linux','Linux /proc contract')
    def test_live_reservation_blocks_even_without_qemu_yet(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            root=Path(d);(root/'active.json').write_text('{}')
            with patch.object(h,'RUN',root),patch.object(h,'locked',return_value=contextlib.nullcontext()), \
                 patch.object(h,'running_guests',return_value=set()), \
                 patch.object(h,'secure_file',return_value=json.dumps({'vm':'other','daemon_pid':os.getpid()}).encode()), \
                 patch.object(h,'command') as command:
                with self.assertRaisesRegex(h.Failure,'reserved'):h.gate(CFG,'one','prepare','begin',XML)
                command.assert_not_called()


class ManifestTests(unittest.TestCase):
    @contextlib.contextmanager
    def manifest(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            cache=Path(d)/'cache';cache.mkdir();(cache/'asset').write_bytes(b'cache')
            hashes={
                'module':'ee1f7ab9f1a05d2c043bd13694a095e71bb3d4d372cdd0463ba65c741841d4da',
                'diagnostic':PINNED_DIAGNOSTIC,
                'seeds':'1c6a5cc41f941e0788e436148f280dd5a875caf57929811b802aadca9e253c8d',
                'boot':'0'*64,'update_m1n1':'1'*64,
            }
            cfg={'version':1,'allow_uid':1000,
                 'provider':{'kernel':'7.2.11-15vmapple-1-ARCH',
                             **{key:{'path':'/fake/'+key,'sha256':digest} for key,digest in hashes.items()}},
                 'backend':{'path':'/fake/backend','sha256':'2'*64},
                 'cache':{'path':str(cache),'files':{'asset':'3'*64}},
                 'vms':{'one':{'identifier':{'path':'/fake/one','sha256':'4'*64}},
                        'two':{'identifier':{'path':'/fake/two','sha256':'5'*64}}}}
            contents={'/fake/seeds':b's'*32,'/fake/one':b'a'*16,'/fake/two':b'b'*16}
            with patch.object(h,'artifact',side_effect=lambda record,limit=None:contents.get(record['path'],b'asset')) as artifact, \
                 patch.object(h,'backend_executable',return_value=(8,9)), \
                 patch.object(h,'executable_identity',return_value=(8,9)), \
                 patch.object(h,'command',return_value=b'{"schema_version":1,"device_aes_arbitration":"transaction-flock-v1"}') as command:
                yield cfg,contents,artifact,command

    def test_default_and_explicit_one_preserve_legacy_without_capability_probe(self):
        with self.manifest() as (cfg,contents,artifact,command):
            self.assertEqual(h.max_active_vms(h.validate(cfg)),1)
            cfg['max_active_vms']=1
            h.validate(cfg)
            command.assert_not_called()

    def test_limit_is_exact_integer_one_or_two(self):
        for invalid in (True,False,0,3,-1,1.0,2.0,'2',None):
            with self.subTest(invalid=invalid),self.manifest() as (cfg,contents,artifact,command):
                cfg['max_active_vms']=invalid
                with self.assertRaisesRegex(h.Failure,'must be 1 or 2'):h.validate(cfg)
                artifact.assert_not_called();command.assert_not_called()

    def test_two_validates_backend_pin_before_the_pure_capability_probe(self):
        with self.manifest() as (cfg,contents,artifact,command):
            cfg['max_active_vms']=2
            h.validate(cfg)
            self.assertIn(cfg['backend'],[call.args[0] for call in artifact.call_args_list])
            self.assertEqual([call.args[0] for call in command.call_args_list],
                             [['/fake/backend','-print-capabilities'],['/fake/diagnostic','-print-capabilities']])
            self.assertTrue(all(call.kwargs=={'timeout':5} for call in command.call_args_list))
            artifact.side_effect=h.Failure('artifact digest mismatch')
            command.reset_mock()
            with self.assertRaisesRegex(h.Failure,'digest'):h.validate(cfg)
            command.assert_not_called()

    def test_missing_malformed_or_wrong_capability_is_refused(self):
        answers=[b'',b'not json',b'[]',b'{}',b'{"schema_version":true,"device_aes_arbitration":"transaction-flock-v1"}',
                 b'{"schema_version":2,"device_aes_arbitration":"transaction-flock-v1"}',
                 b'{"schema_version":1,"device_aes_arbitration":"per-ioctl-lock"}']
        for answer in answers:
            with self.subTest(answer=answer),self.manifest() as (cfg,contents,artifact,command):
                cfg['max_active_vms']=2;command.return_value=answer
                with self.assertRaisesRegex(h.Failure,'transaction flock capability'):h.validate(cfg)
        with self.manifest() as (cfg,contents,artifact,command):
            cfg['max_active_vms']=2;command.side_effect=h.Failure('old flag parser')
            with self.assertRaisesRegex(h.Failure,'transaction flock capability'):h.validate(cfg)

    def test_diagnostic_also_requires_transaction_capability_and_reviewed_pin(self):
        with self.manifest() as (cfg,contents,artifact,command):
            cfg['max_active_vms']=2
            command.side_effect=[b'{"schema_version":1,"device_aes_arbitration":"transaction-flock-v1"}',b'{}']
            with self.assertRaisesRegex(h.Failure,'diagnostic with transaction flock capability'):h.validate(cfg)
            command.reset_mock()
            cfg['provider']['diagnostic']['sha256']='f'*64
            with self.assertRaisesRegex(h.Failure,'unreviewed UID1 diagnostic'):h.validate(cfg)
            command.assert_not_called()

    def test_duplicate_contents_are_private_even_with_distinct_paths_and_pins(self):
        with self.manifest() as (cfg,contents,artifact,command):
            cfg['max_active_vms']=2;contents['/fake/two']=contents['/fake/one']
            with self.assertRaises(h.Failure) as failure:h.validate(cfg)
            self.assertEqual(str(failure.exception),'two-VM mode requires distinct enrolled identifiers')
            command.assert_not_called()
            # Legacy manifests retain their existing one-at-a-time behavior.
            cfg.pop('max_active_vms');h.validate(cfg)

    def test_unified_kernel_auto_and_dynamic_module_hash_are_accepted(self):
        for kernel in ('7.2.11-15-4-ARCH', '7.2.11-15vmapple-1-ARCH', 'auto'):
            with self.subTest(kernel=kernel), self.manifest() as (cfg, contents, artifact, command):
                cfg['provider']['kernel'] = kernel
                cfg['provider']['module']['sha256'] = 'a' * 64
                h.validate(cfg)
                self.assertIn(cfg['provider']['module'], [c.args[0] for c in artifact.call_args_list])

    def test_invalid_kernel_values_are_rejected(self):
        for bad in ('', '   ', '7.2.11 bad', '../evil', None, 123, True):
            with self.subTest(kernel=bad), self.manifest() as (cfg, contents, artifact, command):
                cfg['provider']['kernel'] = bad
                with self.assertRaisesRegex(h.Failure, 'kernel'):
                    h.validate(cfg)

    def test_native_dt_makes_boot_and_update_m1n1_optional(self):
        variants = [
            ('omitted', lambda p: (p.pop('boot'), p.pop('update_m1n1'))),
            ('none', lambda p: (p.__setitem__('boot', None), p.__setitem__('update_m1n1', None))),
            ('native-dt', lambda p: (p.__setitem__('boot', {'mode': 'native-dt'}), p.pop('update_m1n1'))),
        ]
        for label, mutate in variants:
            for source in ('sysfs', 'dt'):
                with self.subTest(label=label, source=source), \
                     tempfile.TemporaryDirectory(dir=TEST_TMP) as d, \
                     self.manifest() as (cfg, contents, artifact, command):
                    root = Path(d)
                    board = root / 'sys/bus/platform/devices/39b060000.crypto'
                    dt = root / 'proc/device-tree'
                    if source == 'sysfs':
                        (board / 'of_node').mkdir(parents=True)
                        (board / 'of_node/status').write_bytes(b'okay\0')
                    else:
                        (dt / 'soc/crypto@39b060000').mkdir(parents=True)
                        (dt / 'soc/crypto@39b060000/status').write_bytes(b'okay\0')
                    cfg['provider']['kernel'] = '7.2.11-15-4-ARCH'
                    mutate(cfg['provider'])
                    with patch.object(h, 'BOARD', board), patch.object(h, 'DEVICE_TREE', dt):
                        h.validate(cfg)

    def test_native_dt_rejects_missing_or_disabled_aes_node(self):
        for state in ('absent', 'board-disabled', 'dt-disabled'):
            with self.subTest(state=state), \
                 tempfile.TemporaryDirectory(dir=TEST_TMP) as d, \
                 self.manifest() as (cfg, contents, artifact, command):
                root = Path(d)
                board = root / 'sys/bus/platform/devices/39b060000.crypto'
                dt = root / 'proc/device-tree'
                if state == 'board-disabled':
                    (board / 'of_node').mkdir(parents=True)
                    (board / 'of_node/status').write_bytes(b'disabled\0')
                elif state == 'dt-disabled':
                    (dt / 'soc/crypto@39b060000').mkdir(parents=True)
                    (dt / 'soc/crypto@39b060000/status').write_bytes(b'disabled\0')
                cfg['provider']['kernel'] = '7.2.11-15-4-ARCH'
                cfg['provider'].pop('boot')
                cfg['provider'].pop('update_m1n1')
                with patch.object(h, 'BOARD', board), patch.object(h, 'DEVICE_TREE', dt):
                    with self.assertRaisesRegex(h.Failure, 'live device tree'):
                        h.validate(cfg)

    def test_unknown_boot_mode_is_an_invalid_boot_artifact_not_native_dt(self):
        # Only {'mode': 'native-dt'} (or no boot record) selects the native
        # device tree; any other dict is a legacy boot artifact record, so a
        # bogus mode fails as an invalid record even with the AES node live,
        # and the device tree is never consulted for it.
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            root = Path(d)
            dt = root / 'proc/device-tree'
            (dt / 'soc/crypto@39b060000').mkdir(parents=True)
            (dt / 'soc/crypto@39b060000/status').write_bytes(b'okay\0')
            mod = root / 'uid1.ko'; mod.write_bytes(b'ko')
            diag = root / 'diagnostic'; diag.write_bytes(b'diag')
            seeds = root / 'seeds.bin'; seeds.write_bytes(b's' * 32)
            backend = root / 'backend'; backend.write_bytes(b'be')
            cache = root / 'cache'; cache.mkdir(); (cache / 'a').write_bytes(b'c')
            ident = root / 'one.id'; ident.write_bytes(b'x' * 16)
            digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
            cfg = {
                'version': 1, 'allow_uid': 1000,
                'provider': {
                    'kernel': 'auto',
                    'module': {'path': str(mod), 'sha256': digest(mod)},
                    'diagnostic': {'path': str(diag), 'sha256': digest(diag)},
                    'seeds': {'path': str(seeds), 'sha256': digest(seeds)},
                    'boot': {'mode': 'bogus'},
                },
                'backend': {'path': str(backend), 'sha256': digest(backend)},
                'cache': {'path': str(cache), 'files': {'a': digest(cache / 'a')}},
                'vms': {'one': {'identifier': {'path': str(ident), 'sha256': digest(ident)}}},
            }
            with patch.object(h, 'DEVICE_TREE', dt), patch.object(h, 'BOARD', root / 'no-board'), \
                 patch.object(h, 'REVIEWED_DIAGNOSTIC_SHA256', {digest(diag)}), \
                 patch.object(h, 'SEEDS_SHA256', digest(seeds)), \
                 patch.object(h, 'secure_file', side_effect=lambda p, limit=None: Path(p).read_bytes()), \
                 patch.object(h, 'native_aes_dt_present', wraps=h.native_aes_dt_present) as dt_check:
                self.assertTrue(h.native_aes_dt_present())
                dt_check.reset_mock()
                with self.assertRaisesRegex(h.Failure, 'invalid artifact record'):
                    h.validate(cfg)
                dt_check.assert_not_called()
                # The same manifest with the native-dt mode validates.
                cfg['provider']['boot'] = {'mode': 'native-dt'}
                h.validate(cfg)
                dt_check.assert_called()

    def dt_dirs(self, root, live):
        board = root / 'sys/bus/platform/devices/39b060000.crypto'
        dt = root / 'proc/device-tree'
        dt.mkdir(parents=True)
        if live:
            (dt / 'soc/crypto@39b060000').mkdir(parents=True)
            (dt / 'soc/crypto@39b060000/status').write_bytes(b'okay\0')
        return board, dt

    def test_legacy_boot_without_update_m1n1_needs_the_native_aes_node(self):
        for live in (True, False):
            with self.subTest(live=live), tempfile.TemporaryDirectory(dir=TEST_TMP) as d, \
                 self.manifest() as (cfg, contents, artifact, command):
                board, dt = self.dt_dirs(Path(d), live)
                cfg['provider'].pop('update_m1n1')
                with patch.object(h, 'BOARD', board), patch.object(h, 'DEVICE_TREE', dt):
                    if live:
                        h.validate(cfg)
                    else:
                        with self.assertRaisesRegex(h.Failure, 'missing update_m1n1 artifact and live device tree'):
                            h.validate(cfg)
                # The boot artifact itself is always checked.
                self.assertIn(cfg['provider']['boot'], [c.args[0] for c in artifact.call_args_list])

    def test_legacy_boot_with_update_m1n1_needs_no_native_node(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d, self.manifest() as (cfg, contents, artifact, command):
            board, dt = self.dt_dirs(Path(d), False)
            with patch.object(h, 'BOARD', board), patch.object(h, 'DEVICE_TREE', dt):
                h.validate(cfg)
            records = [c.args[0] for c in artifact.call_args_list]
            self.assertIn(cfg['provider']['boot'], records)
            self.assertIn(cfg['provider']['update_m1n1'], records)

    def test_native_dt_with_update_m1n1_checks_both(self):
        for live in (True, False):
            with self.subTest(live=live), tempfile.TemporaryDirectory(dir=TEST_TMP) as d, \
                 self.manifest() as (cfg, contents, artifact, command):
                board, dt = self.dt_dirs(Path(d), live)
                cfg['provider']['boot'] = {'mode': 'native-dt'}
                with patch.object(h, 'BOARD', board), patch.object(h, 'DEVICE_TREE', dt):
                    if not live:
                        with self.assertRaisesRegex(h.Failure, 'missing provider boot artifact and live device tree'):
                            h.validate(cfg)
                        continue
                    h.validate(cfg)
                    records = [c.args[0] for c in artifact.call_args_list]
                    self.assertIn(cfg['provider']['update_m1n1'], records)
                    self.assertNotIn({'mode': 'native-dt'}, records)
                    # A bad update_m1n1 pin still fails there.
                    bad = cfg['provider']['update_m1n1']
                    artifact.side_effect = (lambda record, limit=None:
                                            (_ for _ in ()).throw(h.Failure('artifact digest mismatch'))
                                            if record is bad else contents.get(record['path'], b'asset'))
                    with self.assertRaisesRegex(h.Failure, 'digest mismatch'):
                        h.validate(cfg)

    def test_seed_pin_is_still_enforced(self):
        with self.manifest() as (cfg, contents, artifact, command):
            cfg['provider']['seeds']['sha256'] = 'f' * 64
            with self.assertRaisesRegex(h.Failure, 'wrong seed bundle'):
                h.validate(cfg)

    def test_provider_fields_are_required_plus_optional_only(self):
        for label, mutate in (
            ('unknown', lambda p: p.__setitem__('extra', {'path': '/fake/extra', 'sha256': '6' * 64})),
            ('typo', lambda p: p.__setitem__('update_m1n2', p.pop('update_m1n1'))),
            *((f'missing {key}', lambda p, key=key: p.pop(key)) for key in ('kernel', 'module', 'diagnostic', 'seeds')),
            ('empty', lambda p: p.clear()),
        ):
            with self.subTest(label), self.manifest() as (cfg, contents, artifact, command):
                mutate(cfg['provider'])
                with self.assertRaisesRegex(h.Failure, 'invalid provider fields'):
                    h.validate(cfg)
                artifact.assert_not_called()
        for value in ([['kernel', 'module', 'diagnostic', 'seeds']], 'kernel module diagnostic seeds', None):
            with self.subTest(provider=value), self.manifest() as (cfg, contents, artifact, command):
                cfg['provider'] = value
                with self.assertRaisesRegex(h.Failure, 'invalid provider fields'):
                    h.validate(cfg)
                artifact.assert_not_called()
        # Both optional fields may go.
        with self.manifest() as (cfg, contents, artifact, command), \
             patch.object(h, 'native_aes_dt_present', return_value=True):
            cfg['provider'].pop('boot'); cfg['provider'].pop('update_m1n1')
            h.validate(cfg)

    def real_provider(self, root, seed_bytes):
        """A provider block on real files (artifact() and its digest checks run)."""
        files = {'module': b'ko', 'diagnostic': b'diag', 'seeds': seed_bytes}
        provider = {'kernel': 'auto'}
        for key, data in files.items():
            (root / key).write_bytes(data)
            provider[key] = {'path': str(root / key), 'sha256': hashlib.sha256(data).hexdigest()}
        provider['boot'] = {'mode': 'native-dt'}
        return provider

    def test_seed_bundle_must_be_exactly_32_bytes(self):
        def read(path, limit=None):
            data = Path(path).read_bytes()
            if limit is not None and len(data) > limit:
                raise h.Failure('artifact exceeds size limit')
            return data
        for size, error in ((31, 'wrong seed bundle size'), (0, 'wrong seed bundle size'),
                            (33, 'artifact exceeds size limit'), (32, None)):
            with self.subTest(size=size), tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                provider = self.real_provider(Path(d), b's' * size)
                with patch.object(h, 'secure_file', side_effect=read), \
                     patch.object(h, 'native_aes_dt_present', return_value=True), \
                     patch.object(h, 'REVIEWED_DIAGNOSTIC_SHA256', {provider['diagnostic']['sha256']}), \
                     patch.object(h, 'SEEDS_SHA256', provider['seeds']['sha256']):
                    if error is None:
                        h.validate_provider(provider)
                    else:
                        with self.assertRaisesRegex(h.Failure, error):
                            h.validate_provider(provider)

    def test_artifact_path_must_be_a_non_empty_string(self):
        for bad in ('', None, 123, b'/fake/x', ['/fake/x']):
            with self.subTest(path=bad), patch.object(h, 'secure_file', side_effect=AssertionError('read')):
                with self.assertRaisesRegex(h.Failure, 'invalid artifact path'):
                    h.artifact({'path': bad, 'sha256': 'a' * 64})
        for bad in ({'path': '/fake/x'}, {'path': '/fake/x', 'sha256': 'a' * 64, 'x': 1}, None, []):
            with self.subTest(record=bad):
                with self.assertRaisesRegex(h.Failure, 'invalid artifact record'):
                    h.artifact(bad)
        with patch.object(h, 'secure_file', return_value=b'x'):
            with self.assertRaisesRegex(h.Failure, 'invalid SHA256'):
                h.artifact({'path': '/fake/x', 'sha256': 'A' * 64})
            with self.assertRaisesRegex(h.Failure, 'artifact digest mismatch'):
                h.artifact({'path': '/fake/x', 'sha256': 'a' * 64})
            self.assertEqual(h.artifact({'path': '/fake/x', 'sha256': hashlib.sha256(b'x').hexdigest()}), b'x')


class NativeAesNodeTests(unittest.TestCase):
    """native_aes_dt_present: the sysfs board device first (its of_node/status,
    then its own status, then the device-tree nodes' status, else present), and
    without the board device only a device-tree node whose status is okay."""

    def check(self, *, board=None, board_status=None, dt_nodes=()):
        """board: None (absent) or 'dir'; board_status: {'of_node'|'own': bytes};
        dt_nodes: (relative node dir, status bytes or None)."""
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            root = Path(d)
            sysfs = root / 'sys/bus/platform/devices/39b060000.crypto'
            dt = root / 'proc/device-tree'
            dt.mkdir(parents=True)
            if board:
                sysfs.mkdir(parents=True)
                for where, value in (board_status or {}).items():
                    path = sysfs / 'of_node/status' if where == 'of_node' else sysfs / 'status'
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(value)
            for node, value in dt_nodes:
                (dt / node).mkdir(parents=True)
                if value is not None:
                    (dt / node / 'status').write_bytes(value)
            with patch.object(h, 'BOARD', sysfs), patch.object(h, 'DEVICE_TREE', dt):
                return h.native_aes_dt_present()

    def test_board_without_any_status_is_present(self):
        self.assertIs(self.check(board='dir'), True)
        # Device-tree nodes without a status file do not change that.
        self.assertIs(self.check(board='dir', dt_nodes=[('soc/crypto@39b060000', None)]), True)

    def test_board_status_file_fallback(self):
        self.assertIs(self.check(board='dir', board_status={'own': b'okay\0'}), True)
        self.assertIs(self.check(board='dir', board_status={'own': b'disabled\0'}), False)
        # of_node/status wins over the board's own status.
        self.assertIs(self.check(board='dir', board_status={'of_node': b'disabled\0', 'own': b'okay\0'}), False)
        self.assertIs(self.check(board='dir', board_status={'of_node': b'okay\0', 'own': b'disabled\0'}), True)
        # A board status settles it: the device-tree nodes are not consulted.
        self.assertIs(self.check(board='dir', board_status={'own': b'disabled\0'},
                                 dt_nodes=[('soc/crypto@39b060000', b'okay\0')]), False)

    def test_board_present_follows_the_device_tree_node_status(self):
        for status, expected in ((b'okay\0', True), (b'disabled\0', False), (b'fail\0', False)):
            with self.subTest(status=status):
                self.assertIs(self.check(board='dir', dt_nodes=[('soc/crypto@39b060000', status)]), expected)
        # Any okay node of several is enough.
        self.assertIs(self.check(board='dir', dt_nodes=[('soc/crypto@39b060000', b'disabled\0'),
                                                        ('crypto@39b060000', b'okay\0')]), True)

    def test_ok_and_okay_spellings_only(self):
        for status, expected in ((b'ok\0', True), (b'okay', True), (b'okay\n', True), (b'OKAY\0', False),
                                 (b'okayish\0', False), (b'\0', False), (b'\xff\0', False)):
            with self.subTest(status=status):
                self.assertIs(self.check(board='dir', board_status={'of_node': status}), expected)
                self.assertIs(self.check(dt_nodes=[('soc/crypto@39b060000', status)]), expected)

    def test_without_board_only_an_okay_node_counts(self):
        self.assertIs(self.check(), False)
        self.assertIs(self.check(dt_nodes=[('soc/crypto@39b060000', None)]), False)
        self.assertIs(self.check(dt_nodes=[('soc/crypto@39b060000', b'disabled\0')]), False)
        self.assertIs(self.check(dt_nodes=[('soc/crypto@39b060000', b'okay\0')]), True)
        self.assertIs(self.check(dt_nodes=[('arm-io/apple/crypto@39b060000', b'okay\0')]), True)
        self.assertIs(self.check(dt_nodes=[('soc/crypto@39b060001', b'okay\0')]), False)


class ProviderRuntimeContractTests(unittest.TestCase):
    @contextlib.contextmanager
    def provider_env(self, root: Path, *, running_release='7.2.11-15-4-ARCH', manifest_kernel='7.2.11-15-4-ARCH',
                     vermagic=None, loaded=False, snapshot=False, kexec='0', hwirqs=(42,),
                     loaded_note=b'BUILDID', insmod_note=b'BUILDID', pinned_note=b'BUILDID',
                     compatible=b'apple,j314c\0apple,t6001\0', real_secure_file=False):
        """compatible: the device tree's compatible property, None for no file.
        real_secure_file: run the real secure_file, trusting this user's uid as
        well as root's (root must be a directory secure_file accepts then)."""
        dt = root / 'proc/device-tree'
        (dt / 'soc/crypto@39b060000').mkdir(parents=True)
        (dt / 'soc/crypto@39b060000/status').write_bytes(b'okay\0')
        if compatible is not None:
            (dt / 'compatible').write_bytes(compatible)

        board = root / 'sys/bus/platform/devices/39b060000.crypto'
        (board / 'of_node').mkdir(parents=True)
        (board / 'of_node/status').write_bytes(b'okay\0')

        module_sysfs = root / 'sys/module/omvm_uid1_provider'
        if loaded:
            (module_sysfs / 'notes').mkdir(parents=True)
            (module_sysfs / 'notes/.note.gnu.build-id').write_bytes(loaded_note)
            (board / 'driver').symlink_to(root / 'sys/bus/platform/drivers/omvm-uid1-provider')

        snapshot_mod = root / 'sys/module/apple_sio_aes_snapshot'
        if snapshot:
            snapshot_mod.mkdir(parents=True)

        kexec_loaded = root / 'sys/kernel/kexec_loaded'
        kexec_loaded.parent.mkdir(parents=True, exist_ok=True)
        kexec_loaded.write_text(kexec + '\n')
        kexec_disable = root / 'proc/sys/kernel/kexec_load_disabled'
        kexec_disable.parent.mkdir(parents=True, exist_ok=True)
        kexec_disable.write_text('0\n')
        sys_irq = root / 'sys/kernel/irq'
        for n, hwirq in enumerate(hwirqs, start=10):
            (sys_irq / str(n)).mkdir(parents=True)
            (sys_irq / str(n) / 'hwirq').write_text(f'{hwirq}\n')

        pkg = root / 'usr/lib/omvm-apple-services'
        pkg.mkdir(parents=True)
        ko = pkg / 'omvm-uid1-provider.ko'
        ko.write_bytes(b'packaged-uid1-ko-v2')
        diag = root / 'diagnostic'
        diag.write_bytes(b'diag')
        seeds = root / 'seeds.bin'
        seeds.write_bytes(b's' * 32)
        backend = root / 'backend'
        backend.write_bytes(b'backend')
        cache = root / 'cache'
        cache.mkdir()
        (cache / 'asset').write_bytes(b'cache')
        ident = root / 'one.id'
        ident.write_bytes(b'i' * 16)

        ko_sha = hashlib.sha256(ko.read_bytes()).hexdigest()
        diag_sha = hashlib.sha256(diag.read_bytes()).hexdigest()
        seeds_sha = hashlib.sha256(seeds.read_bytes()).hexdigest()
        cfg = {
            'version': 1,
            'allow_uid': 1000,
            'provider': {
                'kernel': manifest_kernel,
                'module': {'path': str(ko), 'sha256': ko_sha},
                'diagnostic': {'path': str(diag), 'sha256': diag_sha},
                'seeds': {'path': str(seeds), 'sha256': seeds_sha},
            },
            'backend': {'path': str(backend), 'sha256': hashlib.sha256(backend.read_bytes()).hexdigest()},
            'cache': {'path': str(cache), 'files': {'asset': hashlib.sha256((cache / 'asset').read_bytes()).hexdigest()}},
            'vms': {'one': {'identifier': {'path': str(ident), 'sha256': hashlib.sha256(ident.read_bytes()).hexdigest()}}},
        }

        magic = f'{running_release} SMP preempt mod_unload aarch64\n'.encode() if vermagic is None else vermagic
        calls = []

        def fake_command(args, timeout=30):
            calls.append(list(args))
            if args[0] == '/usr/bin/modinfo':
                return magic
            if args[0] == '/usr/bin/insmod':
                (module_sysfs / 'notes').mkdir(parents=True, exist_ok=True)
                (module_sysfs / 'notes/.note.gnu.build-id').write_bytes(insmod_note)
                (board / 'driver').symlink_to(root / 'sys/bus/platform/drivers/omvm-uid1-provider')
                return b''
            if args[0] == '/usr/bin/objcopy':
                return pinned_note
            raise AssertionError(f'unexpected command: {args}')

        def fake_secure_file(path, limit=None):
            data = Path(path).read_bytes()
            if limit is not None and len(data) > limit:
                raise h.Failure('artifact exceeds size limit')
            return data

        self.module_sysfs, self.board, self.sys_irq = module_sysfs, board, sys_irq
        with patch.object(h, 'DEVICE_TREE', dt), \
             patch.object(h, 'BOARD', board), \
             patch.object(h, 'MODULE', module_sysfs), \
             patch.object(h, 'SNAPSHOT_MODULE', snapshot_mod), \
             patch.object(h, 'KEXEC_LOADED', kexec_loaded), \
             patch.object(h, 'KEXEC_DISABLE', kexec_disable), \
             patch.object(h, 'SYS_IRQ', sys_irq), \
             patch.object(h, 'RUN', root / 'run'), \
             patch.object(h, 'REVIEWED_DIAGNOSTIC_SHA256', {diag_sha}), \
             patch.object(h, 'SEEDS_SHA256', seeds_sha), \
             patch.object(h, 'locked', return_value=contextlib.nullcontext()), \
             (patch.object(h, 'TRUSTED_UIDS', frozenset({0, os.getuid()})) if real_secure_file
              else patch.object(h, 'secure_file', side_effect=fake_secure_file)), \
             patch.object(h, 'os', OsProxy(uname=lambda: SimpleNamespace(release=running_release))), \
             patch.object(h, 'command', side_effect=fake_command), \
             patch.object(h, 'initialize_provider') as init_prov:
            yield cfg, ko, calls, init_prov, kexec_disable

    def test_other_boards_are_refused_before_anything_is_loaded(self):
        for compatible in (
            b'apple,j314s\0apple,t6000\0', b'apple,j316c\0apple,t6001\0', b'apple,j413\0apple,t8112\0',
            # Near misses: only the exact compatible string counts.
            b'apple,j314c-foo\0apple,t6001\0', b'apple,j314cx\0', b'xapple,j314c\0', b'apple,j314\0',
            b'Apple,J314c\0', b'apple,j314c \0', b'apple,t6001\0apple,j314c-foo\0', b'apple,j314c\n',
            b'', b'\0', None,
        ):
            with self.subTest(compatible=compatible), tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                with self.provider_env(Path(d), compatible=compatible) as (cfg, _ko, calls, init_prov, kexec_disable), \
                     patch.object(h, 'validate', side_effect=AssertionError('manifest validated')), \
                     patch.object(h, 'sha256_file', side_effect=AssertionError('module read')):
                    with self.assertRaisesRegex(h.Failure, '(?s)unsupported board.*J314c'):
                        h.ensure_provider(cfg)
                    self.assertEqual(calls, [])   # no modinfo, insmod or objcopy
                    self.assertEqual(kexec_disable.read_text(), '0\n')
                    self.assertFalse((self.module_sysfs / 'notes').exists())
                    init_prov.assert_not_called()

    def test_j314c_anywhere_in_compatible_is_accepted(self):
        for compatible in (b'apple,j314c\0apple,t6001\0apple,arm-platform\0', b'apple,j314c',
                           b'apple,arm-platform\0apple,j314c\0'):
            with self.subTest(compatible=compatible), tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                with self.provider_env(Path(d), compatible=compatible) as (cfg, ko, calls, init_prov, kexec_disable):
                    h.ensure_provider(cfg)
                    self.assertIn(['/usr/bin/insmod', str(ko), 'j314c_irq_diagnostic=1'], calls)
                    init_prov.assert_called_once_with(cfg)

    def trusted_base(self):
        """A directory whose ancestors the real secure_file accepts once this
        user's uid is trusted (not group/world-writable, no symlinks), or skip."""
        for candidate in (TEST_TMP, tempfile.gettempdir(), str(Path.home())):
            if not candidate:
                continue
            base = Path(candidate).resolve()
            try:
                ok = all(stat_ok(p) for p in (base, *base.parents))
            except OSError:
                ok = False
            if ok:
                return str(base)
        self.skipTest('no directory with trusted, non-writable ancestors for the real secure_file')

    def test_only_root_is_trusted_by_default(self):
        # The unpatched module: tests widen TRUSTED_UIDS only inside patch blocks.
        self.assertEqual(h.TRUSTED_UIDS, frozenset({0}))

    def test_ensure_provider_and_check_validate_after_the_board_gate(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d)) as (cfg, _ko, calls, init_prov, kexec_disable), \
                 patch.object(h, 'validate', side_effect=h.Failure('manifest refused')) as validate:
                with self.assertRaisesRegex(h.Failure, 'manifest refused'):
                    h.ensure_provider(cfg)
                validate.assert_called_once_with(cfg)
                self.assertEqual(calls, [])
                init_prov.assert_not_called()
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), compatible=b'apple,j316c\0apple,t6001\0') as (cfg, *_), \
                 patch.object(h, 'validate', side_effect=AssertionError('manifest validated')):
                with self.assertRaisesRegex(h.Failure, 'unsupported board'):
                    h.check(cfg)

    def test_real_secure_file_pins_the_manifest_module(self):
        # The fixtures inherit the umask; group-writable ones (umask 002) would
        # be refused by the real secure_file for reasons this test is not about.
        self.addCleanup(os.umask, os.umask(0o022))
        base = self.trusted_base()
        with tempfile.TemporaryDirectory(dir=base, prefix='omvm-secure-') as d:
            root = Path(d)
            with self.provider_env(root, real_secure_file=True) as (cfg, ko, calls, init_prov, kexec_disable):
                self.assertEqual(h.sha256_file(ko), cfg['provider']['module']['sha256'])
                h.ensure_provider(cfg)
                self.assertIn(['/usr/bin/insmod', str(ko), 'j314c_irq_diagnostic=1'], calls)
                init_prov.assert_called_once_with(cfg)
            for label, tamper, error in (
                ('different bytes', lambda ko: ko.write_bytes(b'tampered-ko'), 'digest mismatch'),
                ('group-writable', lambda ko: ko.chmod(0o664), 'not a root-owned regular file'),
                ('symlink', lambda ko: (ko.rename(ko.with_name('real.ko')), ko.symlink_to(ko.with_name('real.ko'))),
                 None),
            ):
                with self.subTest(label), tempfile.TemporaryDirectory(dir=base, prefix='omvm-secure-') as d2:
                    with self.provider_env(Path(d2), real_secure_file=True) as (cfg, ko, calls, init_prov, kexec_disable):
                        tamper(ko)
                        if error is None:   # O_NOFOLLOW: the kernel refuses the symlink (ELOOP)
                            with self.assertRaises(OSError):
                                h.ensure_provider(cfg)
                        else:
                            with self.assertRaisesRegex(h.Failure, error):
                                h.ensure_provider(cfg)
                        self.assertEqual(calls, [])
                        self.assertEqual(kexec_disable.read_text(), '0\n')
                        init_prov.assert_not_called()
            # Ancestors, path shape and the size limit, on the real secure_file.
            with tempfile.TemporaryDirectory(dir=base, prefix='omvm-secure-') as d4, \
                 patch.object(h, 'TRUSTED_UIDS', frozenset({0, os.getuid()})):
                root = Path(d4)
                (root / 'sub').mkdir()
                f = root / 'sub' / 'file'
                f.write_bytes(b'12345')
                self.assertEqual(h.secure_file(f, 5), b'12345')
                with self.assertRaisesRegex(h.Failure, 'exceeds size limit'):
                    h.secure_file(f, 4)
                for bad in (Path(os.path.relpath(f)), root / 'sub' / '..' / 'sub' / 'file'):
                    with self.subTest(path=str(bad)), self.assertRaisesRegex(h.Failure, 'path must be absolute'):
                        h.secure_file(bad)
                for mode in (0o775, 0o757):
                    with self.subTest(ancestor=oct(mode)):
                        (root / 'sub').chmod(mode)
                        try:
                            with self.assertRaisesRegex(h.Failure, 'ancestor is not root-owned and immutable'):
                                h.secure_file(f)
                        finally:
                            (root / 'sub').chmod(0o755)
            # The owner check is live: with only root trusted, this user's files are refused.
            if os.geteuid() != 0:
                with tempfile.TemporaryDirectory(dir=base, prefix='omvm-secure-') as d3:
                    with self.provider_env(Path(d3), real_secure_file=True) as (cfg, ko, calls, _i, _k), \
                         patch.object(h, 'TRUSTED_UIDS', frozenset({0})):
                        with self.assertRaisesRegex(h.Failure, 'not root-owned'):
                            h.ensure_provider(cfg)
                        self.assertEqual(calls, [])

    def test_unified_kernel_and_auto_resolve_with_dynamic_ko_sha256(self):
        for manifest_kernel in ('7.2.11-15-4-ARCH', 'auto'):
            with self.subTest(kernel=manifest_kernel), tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                with self.provider_env(Path(d), running_release='7.2.11-15-4-ARCH',
                                       manifest_kernel=manifest_kernel) as (cfg, ko, calls, init_prov, kexec_disable):
                    h.ensure_provider(cfg)
                    self.assertEqual(kexec_disable.read_text(), '1\n')
                    self.assertIn(['/usr/bin/modinfo', '-F', 'vermagic', str(ko)], calls)
                    self.assertIn(['/usr/bin/insmod', str(ko), 'j314c_irq_diagnostic=1'], calls)
                    init_prov.assert_called_once_with(cfg)

    def test_kernel_release_mismatch_rejects_before_insmod(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), running_release='7.2.11-15-4-ARCH',
                                   manifest_kernel='7.2.11-15vmapple-1-ARCH') as (cfg, _ko, calls, init_prov, kexec_disable):
                with self.assertRaisesRegex(h.Failure, 'running kernel'):
                    h.ensure_provider(cfg)
                self.assertEqual(calls, [])
                self.assertEqual(kexec_disable.read_text(), '0\n')
                init_prov.assert_not_called()

    def test_vermagic_mismatch_and_prefix_trap_reject_before_insmod(self):
        for bad_magic in (
            b'7.2.11-15vmapple-1-ARCH SMP preempt mod_unload aarch64\n',
            b'7.2.11-15-4-ARCH-custom SMP preempt mod_unload aarch64\n',
            b'7.2.11-15-4-ARCH\n',
            b'',
        ):
            with self.subTest(vermagic=bad_magic), tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                with self.provider_env(Path(d), running_release='7.2.11-15-4-ARCH',
                                       manifest_kernel='auto', vermagic=bad_magic) as (cfg, _ko, calls, init_prov, kexec_disable):
                    with self.assertRaisesRegex(h.Failure, 'vermagic'):
                        h.ensure_provider(cfg)
                    self.assertFalse(any(c[0] == '/usr/bin/insmod' for c in calls))
                    self.assertEqual(kexec_disable.read_text(), '0\n')
                    init_prov.assert_not_called()

    def test_ko_hash_mismatch_before_insmod_fails_closed(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), running_release='7.2.11-15-4-ARCH',
                                   manifest_kernel='auto') as (cfg, ko, calls, init_prov, kexec_disable):
                with patch.object(h, 'sha256_file', return_value='0' * 64):
                    with self.assertRaisesRegex(h.Failure, 'digest mismatch'):
                        h.ensure_provider(cfg)
                self.assertEqual(calls, [])
                self.assertEqual(kexec_disable.read_text(), '0\n')
                init_prov.assert_not_called()

    def test_snapshot_module_or_bound_driver_still_blocks_provider(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), snapshot=True) as (cfg, _ko, calls, _init, _kd):
                with self.assertRaisesRegex(h.Failure, 'another AES provider'):
                    h.ensure_provider(cfg)
                self.assertEqual(calls, [])
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            root = Path(d)
            with self.provider_env(root, loaded=False) as (cfg, _ko, calls, _init, _kd):
                (root / 'sys/bus/platform/devices/39b060000.crypto/driver').symlink_to(
                    root / 'sys/bus/platform/drivers/wrong-driver')
                with self.assertRaisesRegex(h.Failure, 'owned or missing'):
                    h.ensure_provider(cfg)
                self.assertFalse(any(c[0] == '/usr/bin/insmod' for c in calls))

    def test_uname_patch_stays_inside_the_helpers_module(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), running_release='9.9.9-fake'):
                self.assertEqual(h.os.uname().release, '9.9.9-fake')
                self.assertNotEqual(os.uname().release, '9.9.9-fake')
                self.assertIs(h.os.path, os.path)

    def test_already_loaded_matching_provider_is_reused_without_insmod(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), loaded=True) as (cfg, ko, calls, init_prov, kexec_disable):
                # An already-mapped AES IRQ is expected once the provider runs.
                (self.sys_irq / '11').mkdir()
                (self.sys_irq / '11/hwirq').write_text(f'{0x1045d}\n')
                h.ensure_provider(cfg)
                self.assertFalse(any(c[0] == '/usr/bin/insmod' for c in calls), calls)
                self.assertIn(['/usr/bin/objcopy', '--dump-section', '.note.gnu.build-id=/dev/stdout',
                               str(ko), '/dev/null'], calls)
                self.assertEqual(kexec_disable.read_text(), '0\n')   # only written before an insmod
                init_prov.assert_called_once_with(cfg)

    def test_already_loaded_with_unexpected_aes_owner_fails(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            root = Path(d)
            with self.provider_env(root, loaded=True) as (cfg, _ko, calls, init_prov, _kd):
                (self.board / 'driver').unlink()
                (self.board / 'driver').symlink_to(root / 'sys/bus/platform/drivers/apple-sio-aes')
                with self.assertRaisesRegex(h.Failure, 'unexpected AES owner'):
                    h.ensure_provider(cfg)
                self.assertFalse(any(c[0] in ('/usr/bin/insmod', '/usr/bin/objcopy') for c in calls), calls)
                init_prov.assert_not_called()

    def test_already_loaded_with_another_build_id_fails(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), loaded=True, loaded_note=b'OLDBUILD') as (cfg, _ko, calls, init_prov, kd):
                with self.assertRaisesRegex(h.Failure, 'does not match the manifest-pinned module'):
                    h.ensure_provider(cfg)
                self.assertFalse(any(c[0] == '/usr/bin/insmod' for c in calls))
                init_prov.assert_not_called()
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            # An empty pinned note never matches, even an empty loaded one.
            with self.provider_env(Path(d), loaded=True, loaded_note=b'', pinned_note=b'') as (cfg, _ko, _c, init_prov, _kd):
                with self.assertRaisesRegex(h.Failure, 'manifest-pinned'):
                    h.ensure_provider(cfg)
                init_prov.assert_not_called()

    def test_build_id_mismatch_after_insmod_fails_closed(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), insmod_note=b'SOMETHING-ELSE') as (cfg, ko, calls, init_prov, kexec_disable):
                with self.assertRaisesRegex(h.Failure, 'does not match the manifest-pinned module'):
                    h.ensure_provider(cfg)
                self.assertIn(['/usr/bin/insmod', str(ko), 'j314c_irq_diagnostic=1'], calls)
                self.assertEqual(kexec_disable.read_text(), '1\n')
                init_prov.assert_not_called()

    def test_loaded_kexec_image_blocks_before_insmod(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), kexec='1') as (cfg, _ko, calls, init_prov, kexec_disable):
                with self.assertRaisesRegex(h.Failure, 'kexec image is loaded'):
                    h.ensure_provider(cfg)
                self.assertEqual(calls, [])
                self.assertEqual(kexec_disable.read_text(), '0\n')
                init_prov.assert_not_called()

    def test_already_mapped_aes_irq_blocks_insmod(self):
        for hwirqs in ((0x1045d,), (42, 0x1045d, 7)):
            with self.subTest(hwirqs=hwirqs), tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                with self.provider_env(Path(d), hwirqs=hwirqs) as (cfg, _ko, calls, init_prov, kexec_disable):
                    with self.assertRaisesRegex(h.Failure, 'AES IRQ already mapped; normal reboot required'):
                        h.ensure_provider(cfg)
                    self.assertFalse(any(c[0] == '/usr/bin/insmod' for c in calls))
                    self.assertEqual(kexec_disable.read_text(), '0\n')
                    init_prov.assert_not_called()
        # Neighbouring IRQ numbers are not the AES one.
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with self.provider_env(Path(d), hwirqs=(0x1045c, 0x1045e)) as (cfg, _ko, calls, init_prov, _kd):
                h.ensure_provider(cfg)
                init_prov.assert_called_once_with(cfg)

    @unittest.skipUnless(os.geteuid() == 0 and sys.platform == 'linux', 'Linux root manifest/ko ownership contract')
    def test_root_manifest_pins_dynamic_ko_sha256_with_real_secure_file(self):
        with tempfile.TemporaryDirectory(dir='/run') as d:
            root = Path(d)
            root.chmod(0o755)
            dt = root / 'proc-dt'
            (dt / 'soc/crypto@39b060000').mkdir(parents=True)
            (dt / 'soc/crypto@39b060000/status').write_bytes(b'okay\0')
            pkg = root / 'pkg'
            pkg.mkdir(mode=0o755)
            ko = pkg / 'omvm-uid1-provider.ko'; ko.write_bytes(b'real-root-ko-bytes'); ko.chmod(0o644)
            diag = pkg / 'diagnostic'; diag.write_bytes(b'diag'); diag.chmod(0o755)
            seeds = pkg / 'seeds.bin'; seeds.write_bytes(b's' * 32); seeds.chmod(0o644)
            backend = pkg / 'backend'; backend.write_bytes(b'be'); backend.chmod(0o755)
            cache = pkg / 'cache'; cache.mkdir(mode=0o755)
            asset = cache / 'asset'; asset.write_bytes(b'cache'); asset.chmod(0o644)
            ident = pkg / 'one.id'; ident.write_bytes(b'i' * 16); ident.chmod(0o600)
            digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
            cfg = {
                'version': 1, 'allow_uid': 1000,
                'provider': {
                    'kernel': '7.2.11-15-4-ARCH',
                    'module': {'path': str(ko), 'sha256': digest(ko)},
                    'diagnostic': {'path': str(diag), 'sha256': digest(diag)},
                    'seeds': {'path': str(seeds), 'sha256': digest(seeds)},
                },
                'backend': {'path': str(backend), 'sha256': digest(backend)},
                'cache': {'path': str(cache), 'files': {'asset': digest(asset)}},
                'vms': {'one': {'identifier': {'path': str(ident), 'sha256': digest(ident)}}},
            }
            with patch.object(h, 'DEVICE_TREE', dt), \
                 patch.object(h, 'BOARD', root / 'no-board'), \
                 patch.object(h, 'REVIEWED_DIAGNOSTIC_SHA256', {digest(diag)}), \
                 patch.object(h, 'SEEDS_SHA256', digest(seeds)):
                h.validate(cfg)
                self.assertEqual(h.sha256_file(ko), digest(ko))
                ko.write_bytes(b'tampered-ko')
                with self.assertRaisesRegex(h.Failure, 'digest mismatch'):
                    h.validate(cfg)


class InstallerBoardTests(unittest.TestCase):
    """share/install-apple-helpers.py refuses another board before it reads the
    manifest or touches anything (as root, as it always runs)."""

    def load_installer(self):
        spec = importlib.util.spec_from_file_location('omvm_install_helpers', SRC.parent / 'install-apple-helpers.py')
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)
        return inst

    def run_installer(self, compatible):
        inst = self.load_installer()
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            dt = Path(d) / 'dt'
            dt.mkdir()
            if compatible is not None:
                (dt / 'compatible').write_bytes(compatible)
            reached = inst.helpers.Failure('reached the manifest')
            with patch.object(inst, 'os', OsProxy(geteuid=lambda: 0)), \
                 patch.object(inst.helpers, 'DEVICE_TREE', dt), \
                 patch.object(inst.helpers, 'secure_file', side_effect=reached) as read, \
                 patch.object(inst.helpers, 'command', side_effect=AssertionError('command ran')), \
                 patch.object(inst, 'atomic', side_effect=AssertionError('wrote a file')), \
                 patch.object(sys, 'argv', ['install-apple-helpers.py', str(Path(d) / 'manifest.json')]):
                with self.assertRaises(inst.helpers.Failure) as failure:
                    inst.main()
            return str(failure.exception), read

    def test_other_boards_are_refused_before_the_manifest_is_read(self):
        for compatible in (b'apple,j413\0apple,t8112\0', b'apple,j314s\0apple,t6000\0', b'', None,
                           b'apple,j314c-foo\0', b'apple,j314cx\0', b'xapple,j314c\0'):
            with self.subTest(compatible=compatible):
                message, read = self.run_installer(compatible)
                self.assertIn('unsupported board', message)
                self.assertIn('J314c', message)
                read.assert_not_called()

    def test_j314c_goes_on_to_the_manifest(self):
        message, read = self.run_installer(b'apple,j314c\0apple,t6001\0')
        self.assertEqual(message, 'reached the manifest')
        read.assert_called_once()

    def test_non_root_is_refused_first(self):
        inst = self.load_installer()
        with patch.object(inst, 'os', OsProxy(geteuid=lambda: 1000)), \
             patch.object(inst.helpers, 'require_supported_board', side_effect=AssertionError('board read')), \
             patch.object(sys, 'argv', ['install-apple-helpers.py', '/nonexistent/manifest.json']):
            with self.assertRaisesRegex(inst.helpers.Failure, 'run installer as root'):
                inst.main()


class TwoGateTests(unittest.TestCase):
    def test_unmanaged_machine_aliases_cannot_bypass_two_pending_slots(self):
        for option,value in [('-machine','vmapple'),('--machine','vmapple'),('-M','type=vmapple'),
                             ('--M','type=vmapple'),('-machine','accel=kvm,type=vmapple'),
                             ('--machine=type=vmapple',None)]:
            with self.subTest(option=option,value=value),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d)
                for name in ('one','two'):write_reservation(run/'reservations',name)
                arguments=f'<qemu:arg value="{option}"/>'
                if value is not None:arguments+=f'<qemu:arg value="{value}"/>'
                xml=('<domain xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0"><name>unmanaged</name>'
                     f'<qemu:commandline>{arguments}</qemu:commandline></domain>').encode()
                with fake_two_gate(run) as fake:
                    with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                        h.gate(TWO,'unmanaged','prepare','begin',xml)
                    fake.command.assert_not_called()

    def test_two_pending_starts_are_admitted_and_third_is_refused(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d)
            with fake_two_gate(run) as fake:
                for name in ('one','two'):h.gate(TWO,name,'prepare','begin',vm_xml(name))
                with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                    h.gate(TWO,'three','prepare','begin',vm_xml('three'))
            self.assertEqual({path.stem for path in (run/'reservations').iterdir()},{'one','two'})
            self.assertEqual([call.args[0] for call in fake.command.call_args_list],
                             [['/usr/bin/systemctl','start',h.unit(name)] for name in ('one','two')])
            for path in (run/'reservations').iterdir():
                self.assertEqual(path.stat().st_mode&0o777,0o600)
                self.assertEqual(json.loads(path.read_text())['daemon_start'],100)

    def test_running_qemu_and_its_reservation_are_one_slot(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);running=[fake_guest()]
            write_reservation(run/'reservations','one',qemu_pid=101)
            with fake_two_gate(run,running) as fake:
                h.gate(TWO,'two','prepare','begin',vm_xml('two'))
                with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                    h.gate(TWO,'three','prepare','begin',vm_xml('three'))
            self.assertEqual(fake.command.call_count,1)

    def test_unbound_same_name_is_not_merged_even_with_matching_ancestry(self):
        for ancestry in ({},{'daemon_pid':502,'daemon_start':100},{'daemon_pid':501,'daemon_start':101}):
            with self.subTest(ancestry=ancestry),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);running=[{'pid':101,'name':'one',**ancestry}]
                write_reservation(run/'reservations','one')
                with fake_two_gate(run,running) as fake:
                    with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                        h.gate(TWO,'two','prepare','begin',vm_xml('two'))
                    fake.command.assert_not_called()

    def test_unmanaged_and_unnamed_qemu_processes_consume_slots(self):
        for running in ([{'pid':101,'name':'unmanaged'},{'pid':102,'name':None}],
                        [{'pid':101,'name':'one'},{'pid':102,'name':'unmanaged'}]):
            with self.subTest(running=running),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                with fake_two_gate(Path(d),running) as fake:
                    with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                        h.gate(TWO,'two','prepare','begin',vm_xml('two'))
                    fake.command.assert_not_called()

    def test_unmanaged_prepares_also_reserve_capacity(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d)
            with fake_two_gate(run) as fake:
                h.gate(TWO,'unmanaged','prepare','begin',vm_xml('unmanaged',False))
                h.gate(TWO,'one','prepare','begin',vm_xml('one'))
                with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                    h.gate(TWO,'two','prepare','begin',vm_xml('two'))
            self.assertTrue((run/'reservations/unmanaged.json').exists())
            self.assertEqual(fake.command.call_count,1)

    def test_duplicate_process_names_fail_without_collapsing_them(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            running=[{'pid':101,'name':'one'},{'pid':102,'name':'one'}]
            with fake_two_gate(Path(d),running) as fake:
                with self.assertRaisesRegex(h.Failure,'duplicate running guest names'):
                    h.gate(TWO,'two','prepare','begin',vm_xml('two'))
                fake.command.assert_not_called()

    def test_concurrent_prepares_reserve_exactly_two_slots(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);barrier=threading.Barrier(3);outcomes=[]
            def prepare(name):
                barrier.wait()
                try:
                    h.gate(TWO,name,'prepare','begin',vm_xml(name));outcomes.append(('ok',name))
                except h.Failure as failure:outcomes.append((str(failure),name))
            with fake_two_gate(run) as fake:
                threads=[threading.Thread(target=prepare,args=(name,)) for name in ('one','two','three')]
                for thread in threads:thread.start()
                for thread in threads:thread.join(timeout=5)
                self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(sum(result=='ok' for result,name in outcomes),2)
            self.assertEqual(sum('two-VM limit' in result for result,name in outcomes),1)
            self.assertEqual(len(list((run/'reservations').iterdir())),2)
            self.assertEqual(fake.command.call_count,2)

    def test_release_removes_only_its_own_absent_guest_reservation(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);one=write_reservation(run/'reservations','one');two=write_reservation(run/'reservations','two')
            running=[{'pid':101,'name':'one'}]
            with fake_two_gate(run,running) as fake:
                h.gate(TWO,'one','release','end',vm_xml('one'));self.assertTrue(one.exists())
                running.clear()
                h.gate(TWO,'one','release','end',vm_xml('one'))
                self.assertFalse(one.exists());self.assertTrue(two.exists())
                fake.command.assert_not_called();fake.ready.assert_not_called();fake.clock.assert_not_called()

    def test_dead_or_reused_daemon_pid_preserves_uncertain_orphan_slot(self):
        for starts in ({501:100},{501:100,700:201}):
            with self.subTest(starts=starts),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);stale=write_reservation(run/'reservations','old',pid=700,started=200)
                with fake_two_gate(run,starts=starts):
                    h.gate(TWO,'one','prepare','begin',vm_xml('one'))
                    with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                        h.gate(TWO,'two','prepare','begin',vm_xml('two'))
                self.assertTrue(stale.exists(),'one VM must not delete another VM reservation')

    def test_same_vm_cannot_replace_dead_or_reused_daemon_record(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);record=write_reservation(run/'reservations','one',pid=700,started=200)
            with fake_two_gate(run,starts={501:100,700:201}):
                with self.assertRaisesRegex(h.Failure,'explicit all-off cleanup'):
                    h.gate(TWO,'one','prepare','begin',vm_xml('one'))
            self.assertEqual(json.loads(record.read_text())['daemon_pid'],700)

    def test_foreign_or_reused_daemon_release_cannot_delete_live_prepare(self):
        for pid,started in [(700,100),(501,101)]:
            with self.subTest(pid=pid,started=started),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);record=write_reservation(run/'reservations','one',pid=pid,started=started)
                original=record.read_bytes()
                with fake_two_gate(run) as fake:
                    with self.assertRaisesRegex(h.Failure,'another libvirt daemon'):
                        h.gate(TWO,'one','release','end',XML)
                    self.assertEqual(record.read_bytes(),original)
                    fake.command.assert_not_called();fake.clock.assert_not_called()

    def test_live_or_uncertain_prepare_is_never_expired_by_age(self):
        for unavailable in (False,True):
            with self.subTest(unavailable=unavailable),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d)
                for name in ('one','two'):write_reservation(run/'reservations',name,pid=700,started=200)
                with fake_two_gate(run,starts={501:100,700:200}) as fake:
                    with patch.object(h,'process_start',side_effect=OSError('private test error')) if unavailable else contextlib.nullcontext():
                        with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                            h.gate(TWO,'three','prepare','begin',vm_xml('three'))
                    fake.command.assert_not_called()

    def test_same_live_pending_vm_cannot_prepare_twice(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);write_reservation(run/'reservations','one')
            with fake_two_gate(run) as fake:
                with self.assertRaisesRegex(h.Failure,'start is reserved'):
                    h.gate(TWO,'one','prepare','begin',vm_xml('one'))
                fake.command.assert_not_called()

    def test_legacy_ledger_is_never_deleted_or_silently_migrated(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);legacy=run/'active.json';legacy.write_text('{"vm":"one","daemon_pid":700}')
            original=legacy.read_bytes()
            with fake_two_gate(run) as fake:
                for operation,phase in [('prepare','begin'),('release','end')]:
                    with self.assertRaisesRegex(h.Failure,'explicitly migrate'):
                        h.gate(TWO,'two',operation,phase,vm_xml('two'))
                self.assertEqual(legacy.read_bytes(),original);fake.command.assert_not_called()

    def test_downgrade_does_not_ignore_new_pending_reservations(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);write_reservation(run/'reservations','two')
            with fake_two_gate(run),patch.object(h,'running_guests',return_value=set()):
                with self.assertRaisesRegex(h.Failure,'two-VM reservations block one-VM mode'):
                    h.gate(CFG,'one','prepare','begin',XML)

    def test_poison_or_unhealthy_sibling_never_starts_or_reinitializes_helpers(self):
        cases=[('provider_status',lambda cfg:{'state':3,'flags':6},'poisoned'),
               ('verify_running_backends',lambda *args:(_ for _ in ()).throw(h.Failure('unhealthy sibling')),'unhealthy')]
        for target,behavior,error in cases:
            with self.subTest(target=target),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d)
                with fake_two_gate(run) as fake,patch.object(h,target,side_effect=behavior):
                    with self.assertRaisesRegex(h.Failure,error):h.gate(TWO,'one','prepare','begin',XML)
                    fake.command.assert_not_called();fake.ready.assert_not_called()
                self.assertFalse(list((run/'reservations').iterdir()))

    def test_failed_start_is_not_retried_restarted_or_enrolled(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d)
            with fake_two_gate(run) as fake:
                fake.ready.side_effect=h.Failure('wrong peer')
                with self.assertRaisesRegex(h.Failure,'wrong peer'):h.gate(TWO,'one','prepare','begin',XML)
                fake.command.assert_called_once_with(['/usr/bin/systemctl','start',h.unit('one')],timeout=120)
            self.assertFalse(list((run/'reservations').iterdir()))

    def test_capacity_is_rechecked_after_helpers_become_ready(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);running=[]
            with fake_two_gate(run,running) as fake:
                fake.ready.side_effect=lambda *args,**kwargs:running.extend([
                    {'pid':101,'name':'unmanaged'},{'pid':102,'name':'another'}])
                with self.assertRaisesRegex(h.Failure,'two-VM limit'):h.gate(TWO,'one','prepare','begin',XML)
            self.assertFalse(list((run/'reservations').iterdir()))


class StartedGateTests(unittest.TestCase):
    def test_reparented_qemu_binding_admits_second_guest_and_refuses_third(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);running=[]
            with fake_two_gate(run,running) as fake:
                h.gate(TWO,'one','prepare','begin',XML)
                running.append(fake_guest());fake.starts[101]=300
                self.assertEqual(h.reservation_slots(run/'reservations',running)[0],2)
                with fake_binding():h.gate(TWO,'one','started','begin',XML)
                self.assertEqual(h.reservation_slots(run/'reservations',running)[0],1)
                record=json.loads((run/'reservations/one.json').read_text())
                self.assertEqual((record['version'],record['qemu_pid'],record['qemu_start']),(3,101,300))
                self.assertNotIn(fake_uuid('one'),(run/'reservations/one.json').read_text())
                h.gate(TWO,'two','prepare','begin',vm_xml('two'))
                with self.assertRaisesRegex(h.Failure,'two-VM limit'):
                    h.gate(TWO,'three','prepare','begin',vm_xml('three'))
                self.assertEqual(fake.command.call_count,2)

    def test_bound_process_remains_one_slot_when_original_daemon_has_exited(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);write_reservation(run/'reservations','one',qemu_pid=101)
            with fake_two_gate(run,starts={}),patch.object(h,'process_start',side_effect=AssertionError('not needed')):
                self.assertEqual(h.reservation_slots(run/'reservations',[fake_guest()]),(1,{'one'},set()))

    def test_binding_is_idempotent_and_cannot_move_to_another_pid(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);record=write_reservation(run/'reservations','one',qemu_pid=101)
            original=record.read_bytes()
            with fake_two_gate(run,[fake_guest()],starts={501:100,101:300}),fake_binding():
                h.gate(TWO,'one','started','begin',XML)
            self.assertEqual(record.read_bytes(),original)
            with fake_two_gate(run,[fake_guest(pid=102)],starts={501:100,102:300}),fake_binding(fake_guest(pid=102)):
                with self.assertRaisesRegex(h.Failure,'cannot replace'):h.gate(TWO,'one','started','begin',XML)
            self.assertEqual(record.read_bytes(),original)

    def test_foreign_daemon_or_uuid_cannot_complete_pending_reservation(self):
        for change in ('daemon','uuid','legacy'):
            with self.subTest(change=change),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);record=write_reservation(run/'reservations','one',legacy=change=='legacy')
                original=record.read_bytes()
                xml=XML.replace(fake_uuid('one').encode(),fake_uuid('other').encode()) if change=='uuid' else XML
                with fake_two_gate(run,[fake_guest()],starts={501:100,101:300}),fake_binding(),contextlib.ExitStack() as stack:
                    if change=='daemon':stack.enter_context(patch.object(h,'daemon_identity',return_value={'daemon_pid':700,'daemon_start':100}))
                    with self.assertRaises(h.Failure):h.gate(TWO,'one','started','begin',xml)
                self.assertEqual(record.read_bytes(),original)

    def test_stale_reused_wrong_uuid_or_wrong_machine_pid_preserves_pending(self):
        cases=[{**fake_guest(),'start':200},{**fake_guest(),'start':199},
               {**fake_guest(),'uuid_sha256':h.uuid_digest(fake_uuid('other'))},
               {**fake_guest(),'name':'other'},{**fake_guest(),'machine_verified':False},
               {'pid':101,'name':None}]
        for guest in cases:
            with self.subTest(guest=guest),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);record=write_reservation(run/'reservations','one');original=record.read_bytes()
                with fake_two_gate(run,[guest],starts={501:100,101:300}) as fake,fake_binding(guest):
                    with self.assertRaisesRegex(h.Failure,'canonical PID'):h.gate(TWO,'one','started','begin',XML)
                    fake.command.assert_not_called();fake.ready.assert_not_called()
                self.assertEqual(record.read_bytes(),original)

    def test_missing_kernel_lock_or_bad_process_owner_preserves_pending(self):
        for failure in ('lock','owner'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);record=write_reservation(run/'reservations','one');original=record.read_bytes()
                with fake_two_gate(run,[fake_guest()],starts={501:100,101:300}),fake_binding() as binding:
                    if failure=='lock':binding.kernel_lock.return_value=False
                    else:binding.owner.side_effect=h.Failure('wrong QEMU owner')
                    with self.assertRaises(h.Failure):h.gate(TWO,'one','started','begin',XML)
                self.assertEqual(record.read_bytes(),original)

    def test_pidfile_replacement_or_late_process_reuse_cannot_bind(self):
        for change in ('pidfile','qemu','daemon'):
            with self.subTest(change=change),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);record=write_reservation(run/'reservations','one');original=record.read_bytes()
                with fake_two_gate(run,[fake_guest()],starts={501:100,101:300}) as fake,fake_binding() as binding:
                    if change=='pidfile':
                        stats=iter([900,901])
                        @contextlib.contextmanager
                        def changed_file(cfg,name):yield 101,SimpleNamespace(st_dev=os.makedev(0,50),st_ino=next(stats))
                        binding.pidfile.side_effect=changed_file
                    else:fake.starts[101 if change=='qemu' else 501]+=1
                    with self.assertRaises(h.Failure):h.gate(TWO,'one','started','begin',XML)
                self.assertEqual(record.read_bytes(),original)

    def test_failed_atomic_binding_keeps_pending_and_cleans_its_temporary_file(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);record=write_reservation(run/'reservations','one');original=record.read_bytes()
            with fake_two_gate(run,[fake_guest()],starts={501:100,101:300}),fake_binding(), \
                 patch.object(h.os,'replace',side_effect=OSError('fake replace failure')):
                with self.assertRaises(OSError):h.gate(TWO,'one','started','begin',XML)
            self.assertEqual(record.read_bytes(),original)
            self.assertEqual(list((run/'reservations').iterdir()),[record])

    def test_new_daemon_releases_only_provably_completed_and_exited_binding(self):
        for current,release in [(None,True),(301,True),(300,False),(PermissionError('test'),False)]:
            with self.subTest(current=current),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);record=write_reservation(run/'reservations','one',qemu_pid=101)
                with fake_two_gate(run) as fake, \
                     patch.object(h,'daemon_identity',return_value={'daemon_pid':700,'daemon_start':600}), \
                     patch.object(h,'process_start',side_effect=current) if isinstance(current,Exception) else \
                     patch.object(h,'process_start',return_value=current):
                    if release:h.gate(TWO,'one','release','end',XML)
                    else:
                        with self.assertRaises(h.Failure):h.gate(TWO,'one','release','end',XML)
                    self.assertEqual(record.exists(),not release)
                    fake.command.assert_not_called();fake.ready.assert_not_called()

    def test_release_uuid_mismatch_cannot_clear_completed_binding(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            run=Path(d);record=write_reservation(run/'reservations','one',qemu_pid=101)
            with fake_two_gate(run):
                with self.assertRaisesRegex(h.Failure,'UUID'):
                    h.gate(TWO,'one','release','end',XML.replace(fake_uuid('one').encode(),fake_uuid('other').encode()))
            self.assertTrue(record.exists())

    def test_old_or_unbound_record_is_not_deduplicated_against_an_arbitrary_name(self):
        for legacy in (False,True):
            with self.subTest(legacy=legacy),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                run=Path(d);write_reservation(run/'reservations','one',legacy=legacy)
                with fake_two_gate(run):
                    self.assertEqual(h.reservation_slots(run/'reservations',[fake_guest()])[0],2)

    def test_started_without_prepare_fails_and_legacy_default_ignores_new_phase(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            with fake_two_gate(Path(d)) as fake:
                with self.assertRaisesRegex(h.Failure,'no launch reservation'):h.gate(TWO,'one','started','begin',XML)
                h.gate(CFG,'one','started','begin',b'not XML')
                fake.command.assert_not_called();fake.ready.assert_not_called()


@unittest.skipUnless(os.geteuid()==0 and sys.platform=='linux','Linux root two-VM ledger/lock contract')
class RootTwoGateTests(unittest.TestCase):
    def test_real_lifecycle_lock_and_root_private_ledgers_admit_exactly_two(self):
        real_locked,real_private_dir,real_secure_file=h.locked,h.private_dir,h.secure_file
        with tempfile.TemporaryDirectory(dir='/run') as d:
            run=Path(d);barrier=threading.Barrier(3);outcomes=[]
            def prepare(name):
                barrier.wait()
                try:
                    h.gate(TWO,name,'prepare','begin',vm_xml(name));outcomes.append('ok')
                except h.Failure as failure:outcomes.append(str(failure))
            with fake_two_gate(run),patch.object(h,'locked',real_locked), \
                 patch.object(h,'private_dir',real_private_dir),patch.object(h,'secure_file',real_secure_file):
                threads=[threading.Thread(target=prepare,args=(name,)) for name in ('one','two','three')]
                for thread in threads:thread.start()
                for thread in threads:thread.join(timeout=5)
                self.assertFalse(any(thread.is_alive() for thread in threads))
                self.assertEqual(outcomes.count('ok'),2)
                self.assertEqual(sum('two-VM limit' in result for result in outcomes),1)
                records=list((run/'reservations').iterdir());self.assertEqual(len(records),2)
                for path in records:
                    self.assertEqual(path.stat().st_uid,0)
                    self.assertEqual(path.stat().st_mode&0o777,0o600)
                    h.read_reservation(path)
                records[0].chmod(0o644)
                with self.assertRaisesRegex(h.Failure,'ownership/mode'):h.read_reservation(records[0])


@unittest.skipUnless(os.geteuid()==0 and sys.platform=='linux','Linux root libvirt gate contract')
class ClockGateTests(unittest.TestCase):
    def test_unsynchronized_clock_creates_no_reservation_or_helper_start(self):
        with tempfile.TemporaryDirectory(dir='/run') as d:
            run=Path(d)
            original=Path.read_text
            def process_name(path,*args,**kwargs):
                if str(path)==f'/proc/{os.getppid()}/comm':return 'virtqemud\n'
                return original(path,*args,**kwargs)
            with patch.object(h,'RUN',run),patch.object(h,'running_guests',return_value=set()), \
                 patch.object(h,'locked',return_value=contextlib.nullcontext()), \
                 patch.object(h,'command',return_value=b'no\n') as command, \
                 patch.object(h.time,'monotonic',side_effect=[0,0,30]), \
                 patch.object(Path,'read_text',process_name), \
                 patch.object(h,'ready') as ready:
                with self.assertRaisesRegex(h.Failure,'clock is not synchronized.*retry VM start'):
                    h.gate(CFG,'one','prepare','begin',XML)
                self.assertFalse((run/'active.json').exists())
                self.assertEqual([c.args[0][0] for c in command.call_args_list],['/usr/bin/timedatectl'])
                ready.assert_not_called()

    def test_launch_is_admitted_after_clock_synchronizes(self):
        with tempfile.TemporaryDirectory(dir='/run') as d:
            run=Path(d);events=[];answers=iter([b'no\n',b'yes\n'])
            original=Path.read_text
            def process_name(path,*args,**kwargs):
                if str(path)==f'/proc/{os.getppid()}/comm':return 'virtqemud\n'
                return original(path,*args,**kwargs)
            def command(argv,timeout=30):
                if argv[0]=='/usr/bin/timedatectl':
                    answer=next(answers);events.append(answer.strip().decode());return answer
                self.assertEqual(argv,['/usr/bin/systemctl','start','omvm-fairplay@one.service'])
                events.append('start');return b''
            with patch.object(h,'RUN',run),patch.object(h,'running_guests',return_value=set()), \
                 patch.object(h,'command',side_effect=command),patch.object(h,'ready'), \
                 patch.object(h.time,'sleep'),patch.object(Path,'read_text',process_name):
                h.gate(CFG,'one','prepare','begin',XML)
            self.assertEqual(events,['no','yes','start'])
            self.assertEqual(json.loads((run/'active.json').read_text())['vm'],'one')

    def test_unavailable_clock_query_fails_closed_within_deadline(self):
        with patch.object(h,'command',side_effect=subprocess.TimeoutExpired('timedatectl',5)) as command, \
             patch.object(h.time,'monotonic',side_effect=[0,0,30]):
            with self.assertRaisesRegex(h.Failure,'clock is not synchronized'):h.wait_for_clock()
            self.assertEqual(command.call_args.kwargs['timeout'],5)

    def test_release_does_not_wait_for_clock_or_touch_helpers(self):
        with tempfile.TemporaryDirectory(dir='/run') as d:
            run=Path(d);reservation=run/'active.json'
            reservation.write_text(json.dumps({'vm':'one','daemon_pid':os.getpid()}))
            with patch.object(h,'RUN',run),patch.object(h,'running_guests',return_value=set()), \
                 patch.object(h,'command') as command:
                h.gate(CFG,'one','release','end',XML)
                self.assertFalse(reservation.exists())
                command.assert_not_called()


class FilesAndSocketsTests(unittest.TestCase):
    def test_writable_ancestor_and_symlink_are_refused(self):
        # Root-private file under a world-writable ancestor is still not an
        # approved privileged executable/config location.
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            writable=Path(d)/'writable';writable.mkdir();writable.chmod(0o777)
            p=writable/'config';p.write_bytes(b'{}')
            with self.assertRaisesRegex(h.Failure,'ancestor'):h.secure_file(p)
            link=Path(d)/'link';link.symlink_to(p)
            with self.assertRaises((h.Failure,OSError)):h.secure_file(link)

    @unittest.skipUnless(os.geteuid()==0,'root peer ownership check needs root test process')
    def test_ready_socket_must_belong_to_expected_service_process(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            p=Path(d)/'sock';s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);s.bind(str(p));s.listen(3)
            try:
                h.peer(p,os.getpid())
                with self.assertRaisesRegex(h.Failure,'peer'):h.peer(p,os.getpid()+1)
            finally:s.close()

    @unittest.skipUnless(os.geteuid()==0 and sys.platform=='linux','Linux root/client socket-owner contract')
    def test_sep_client_owned_socket_still_requires_root_service_peer(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            p=Path(d)/'sep.sock';s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);s.bind(str(p));s.listen(4)
            os.chown(p,1000,-1);os.chmod(p,0o600)
            try:
                with self.assertRaisesRegex(h.Failure,'owner'):h.peer(p,os.getpid())
                h.peer(p,os.getpid(),owner_uid=1000)
                with self.assertRaisesRegex(h.Failure,'peer'):h.peer(p,os.getpid()+1,owner_uid=1000)
                with patch.object(h,'SEP',p),patch.object(h,'service_pid',return_value=os.getpid()):
                    h.sep_peer(CFG)
            finally:s.close()

    @unittest.skipUnless(os.geteuid()==0 and sys.platform=='linux','Linux root lock ownership contract')
    def test_lock_acquisition_is_bounded(self):
        with tempfile.TemporaryDirectory(dir='/run') as d:
            p=Path(d)/'gate.lock'
            with h.locked(p):
                with self.assertRaisesRegex(h.Failure,'still holds'):
                    with h.locked(p,timeout=.01):self.fail('second owner admitted')


class HookTests(unittest.TestCase):
    def test_existing_hook_keeps_environment_and_forwards_phase_xml(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            root=Path(d);hook=root/'libvirt/hooks/qemu';hook.parent.mkdir(parents=True)
            recorder=root/'recorder.py'
            recorder.write_text('import sys,json; print(json.dumps([sys.argv[1:],sys.stdin.read()]))\n')
            hook.write_text('#!/bin/sh\n[ -f "'+d+'/vms/$1/ssh_port" ] || exit 0\nexport OMVM_IMAGES="'+d+'"\nexec '+shlex.quote(sys.executable)+' '+shlex.quote(str(recorder))+' virt-hook "$1" "$2" >/dev/null 2>&1 </dev/null\n')
            hook.chmod(0o700)
            env={**os.environ,'XDG_CONFIG_HOME':d}
            installer=SRC.parent/'apple-helpers-hook.py'
            subprocess.run([sys.executable,str(installer)],env=env,check=True,capture_output=True)
            for operation,phase in [('prepare','begin'),('started','begin'),('release','end')]:
                output=subprocess.check_output([str(hook),'one',operation,phase],input=XML)
                args,xml=json.loads(output)
                self.assertEqual(args,['virt-hook','one',operation,phase])
                self.assertEqual(xml,XML.decode())
            before=hook.read_bytes()
            subprocess.run([sys.executable,str(installer)],env=env,check=True,capture_output=True)
            self.assertEqual(hook.read_bytes(),before)

    def test_phase_aware_hook_is_upgraded_to_forward_started_for_unmanaged_guests(self):
        with tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
            root=Path(d);hook=root/'libvirt/hooks/qemu';hook.parent.mkdir(parents=True)
            recorder=root/'recorder.py'
            recorder.write_text('import sys,json; print(json.dumps([sys.argv[1:],sys.stdin.read()]))\n')
            original=('#!/bin/sh\ncase "$2/$3" in prepare/begin|release/end) ;; *) [ -f "'+d+
                      '/vms/$1/ssh_port" ] || exit 0 ;; esac\nexport OMVM_IMAGES="'+d+'"\nexec '+
                      shlex.quote(sys.executable)+' '+shlex.quote(str(recorder))+' virt-hook "$1" "$2" "$3"\n')
            hook.write_text(original);hook.chmod(0o700)
            env={**os.environ,'XDG_CONFIG_HOME':d};installer=SRC.parent/'apple-helpers-hook.py'
            subprocess.run([sys.executable,str(installer)],env=env,check=True,capture_output=True)
            output=subprocess.check_output([str(hook),'unmanaged','started','begin'],input=vm_xml('unmanaged',False))
            args,xml=json.loads(output)
            self.assertEqual(args,['virt-hook','unmanaged','started','begin'])
            self.assertEqual(xml,vm_xml('unmanaged',False).decode())
            self.assertEqual(hook.with_name('qemu.before-apple-helpers').read_text(),original)
            before=hook.read_bytes()
            subprocess.run([sys.executable,str(installer)],env=env,check=True,capture_output=True)
            self.assertEqual(hook.read_bytes(),before)
            self.assertEqual(subprocess.check_output([str(hook),'unmanaged','stopped','end'],input=b''),b'')

    def test_cli_started_binding_precedes_preserved_managed_followups(self):
        # Execute only the real virt-hook case arm with fake commands, not the
        # CLI's host initialization or an installed privileged helper.
        source=(SRC.parent.parent/'bin/omvm').read_text()
        case=source.split('\nvirt-hook) shift\n',1)[1].split('\nssh) shift;',1)[0]
        for managed,fail in [(True,False),(False,False),(True,True)]:
            with self.subTest(managed=managed,fail=fail),tempfile.TemporaryDirectory(dir=TEST_TMP) as d:
                root=Path(d);trace=root/'trace';helper=root/'helper';sudo=root/'sudo'
                helper.write_text('#!'+sys.executable+'\nimport os,sys,json\n'
                                  'with open(os.environ["TRACE"],"a") as f: f.write(json.dumps(["gate",sys.argv[1:],sys.stdin.read()])+"\\n")\n'
                                  'sys.exit(int(os.environ["FAIL"]))\n')
                helper.chmod(0o700)
                sudo.write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n');sudo.chmod(0o700)
                if managed:
                    vm=root/'vms/one';vm.mkdir(parents=True);(vm/'ssh_port').write_text('1')
                script=root/'hook-case'
                functions='\n'.join(name+'() { echo '+value+' >> "$TRACE"; }' for name,value in
                                    [('clip_start','clip'),('follow_start','follow'),('governor_start','governor'),
                                     ('clip_stop','clip-stop'),('governor_stop','governor-stop')])
                # The real name check, which the case arm runs first.
                functions+='\n'+next(l for l in source.splitlines() if l.startswith('valid_name() {'))
                script.write_text('#!/bin/bash\nset -euo pipefail\n'+functions+'\ncase "$1" in\nvirt-hook) shift\n'+
                                  case.replace('/usr/local/libexec/omvm-apple-helpers',shlex.quote(str(helper)))+'\nesac\n')
                script.chmod(0o700)
                env={**os.environ,'PATH':d+':'+os.environ.get('PATH',''),'TRACE':str(trace),'IMAGES':d,'FAIL':'7' if fail else '0'}
                result=subprocess.run([str(script),'virt-hook','one','started','begin'],input=XML,env=env,capture_output=True)
                self.assertEqual(result.returncode,7 if fail else 0,result.stderr)
                lines=trace.read_text().splitlines()
                self.assertEqual(json.loads(lines[0]),['gate',['gate','one','started','begin'],XML.decode()])
                self.assertEqual(lines[1:],['clip','follow','governor'] if managed and not fail else [])


class ProcessIdentityTests(unittest.TestCase):
    def test_libvirt_machine_type_with_omvm_property_clause_keeps_exact_identity(self):
        base=(b'/fake/qemu-system-aarch64\0-machine\0vmapple,accel=kvm\0-name\0guest=one,debug-threads=on\0'
              b'-uuid\0'+fake_uuid('one').encode()+b'\0')
        properties=b'-machine\0uuid=1234,aux-ram-share=on,identity=on\0'
        for argv in (base+properties, properties+base):
            # The executable stays first even when options precede the type.
            if argv.startswith(properties):
                argv=base.split(b'\0',1)[0]+b'\0'+properties+base.split(b'\0',1)[1]
            with self.subTest(order=argv.startswith(base)),patch.object(Path,'read_bytes',return_value=argv), \
                 patch.object(h,'process_start',return_value=300):
                self.assertEqual(h.guest_process(Path('/fake/proc/101')),fake_guest())
        for extra in (b'--machine\0type=vmapple\0',b'-machine\0type=virt\0'):
            with self.subTest(conflict=extra),patch.object(Path,'read_bytes',return_value=base+properties+extra), \
                 patch.object(h,'process_start',return_value=300):
                self.assertFalse(h.guest_process(Path('/fake/proc/101'))['machine_verified'])

    def test_stable_reparented_qemu_has_uuid_and_start_without_daemon_ancestry(self):
        argv=(b'/fake/qemu-system-aarch64\0--machine\0type=vmapple\0--name\0guest=one,debug-threads=on\0'
              b'--uuid\0'+fake_uuid('one').encode()+b'\0')
        with patch.object(Path,'read_bytes',return_value=argv),patch.object(h,'process_start',return_value=300), \
             patch.object(h,'daemon_identity',side_effect=AssertionError('QEMU ancestry must not be required')):
            self.assertEqual(h.guest_process(Path('/fake/proc/101')),fake_guest())

    def test_ambiguous_uuid_name_or_machine_cannot_be_a_bound_identity(self):
        base=b'/fake/qemu-system-aarch64\0-machine\0vmapple\0-name\0one\0-uuid\0'+fake_uuid('one').encode()+b'\0'
        for extra,field in [(b'-uuid\0'+fake_uuid('other').encode()+b'\0','uuid_sha256'),
                            (b'--name\0two\0','name'),(b'--machine\0vmapple\0','machine_verified')]:
            with self.subTest(field=field),patch.object(Path,'read_bytes',return_value=base+extra), \
                 patch.object(h,'process_start',return_value=300):
                self.assertFalse(h.guest_process(Path('/fake/proc/101')).get(field))

    def test_prepare_epoch_crosses_tick_and_fails_closed_if_clock_does_not_advance(self):
        with patch.object(h.os,'sysconf',return_value=100), \
             patch.object(h.time,'clock_gettime_ns',side_effect=[2_000_000_000,2_000_000_000,2_010_000_000]), \
             patch.object(h.time,'monotonic',return_value=0),patch.object(h.time,'sleep') as sleep:
            self.assertEqual(h.prepare_epoch(),200);sleep.assert_called_once_with(.01)
        with patch.object(h.os,'sysconf',return_value=100), \
             patch.object(h.time,'clock_gettime_ns',return_value=2_000_000_000), \
             patch.object(h.time,'monotonic',side_effect=[0,2]):
            with self.assertRaisesRegex(h.Failure,'start ordering'):h.prepare_epoch()

    def test_proc_scan_counts_each_pid_including_duplicate_or_missing_names(self):
        processes={
            '/fake/proc/10/cmdline':b'/fake/qemu-system-aarch64\0-machine\0vmapple\0-name\0guest=one,debug-threads=on\0',
            '/fake/proc/11/cmdline':b'/fake/qemu-system-aarch64\0-machine\0vmapple\0-name\0guest=one\0',
            '/fake/proc/12/cmdline':b'/fake/qemu-system-aarch64\0-machine\0vmapple\0',
            '/fake/proc/13/cmdline':b'/fake/qemu-system-aarch64\0-machine\0virt\0-name\0linux\0',
            '/fake/proc/14/cmdline':b'/fake/other\0vmapple\0',
        }
        with patch.object(Path,'glob',return_value=[Path(path).parent for path in processes]), \
             patch.object(Path,'read_bytes',lambda path:processes[str(path)]), \
             patch.object(h,'process_start',return_value=1000):
            self.assertEqual(h.running_guest_processes(),
                             [{'pid':10,'name':'one','start':1000,'machine_verified':True},
                              {'pid':11,'name':'one','start':1000,'machine_verified':True},
                              {'pid':12,'name':None,'start':1000,'machine_verified':True}])

    def test_qemu_pid_reuse_or_unreadable_identity_cannot_merge_a_pending_slot(self):
        for starts in ([1000,1001],[1000,None],[None,1000],[PermissionError(),1000]):
            with self.subTest(starts=starts),patch.object(Path,'glob',return_value=[Path('/fake/proc/10')]), \
                 patch.object(Path,'read_bytes',return_value=b'/fake/qemu-system-aarch64\0-machine\0vmapple\0-name\0one\0'), \
                 patch.object(h,'process_start',side_effect=starts), \
                 patch.object(h,'daemon_identity',return_value={'daemon_pid':501,'daemon_start':100}):
                self.assertEqual(h.running_guest_processes(),[{'pid':10,'name':None}])

    def test_fairplay_proc_scan_finds_managed_and_untracked_device_backends(self):
        processes={
            '/fake/proc/10/cmdline':b'/fake/backend\0-device-aes\0/fake/device\0',
            '/fake/proc/11/cmdline':b'/fake/legacy\0-device-aes=/fake/device\0',
            '/fake/proc/12/cmdline':b'/fake/backend\0-print-capabilities\0',
            '/fake/proc/13/cmdline':b'/fake/other\0',
            '/fake/proc/14/cmdline':b'/fake/legacy\0--device-aes\0/fake/device\0',
            '/fake/proc/15/cmdline':b'/fake/legacy\0--device-aes=/fake/device\0',
        }
        with patch.object(Path,'glob',return_value=[Path(path).parent for path in processes]), \
             patch.object(Path,'read_bytes',lambda path:processes[str(path)]):
            self.assertEqual(h.running_fairplay_processes(),{10,11,14,15})

    def test_start_identity_handles_parentheses_and_missing_or_unreadable_proc(self):
        value='501 (odd (daemon) name) '+' '.join(['S','1']+['0']*17+['123456','0'])
        with patch.object(Path,'read_text',return_value=value):self.assertEqual(h.process_start(501),123456)
        with patch.object(Path,'read_text',side_effect=FileNotFoundError):self.assertIsNone(h.process_start(501))
        with patch.object(Path,'read_text',side_effect=PermissionError):
            with self.assertRaises(PermissionError):h.process_start(501)
        with patch.object(Path,'read_text',return_value='malformed'):
            with self.assertRaisesRegex(h.Failure,'identity'):h.process_start(501)

    def test_nearest_daemon_ancestry_and_pid_reuse_detection(self):
        values={'/proc/40/comm':'sudo\n','/proc/40/status':'Name:\tsudo\nPPid:\t50\n',
                '/proc/50/comm':'virtqemud\n'}
        with patch.object(h.os,'getppid',return_value=40),patch.object(Path,'read_text',lambda path:values[str(path)]), \
             patch.object(h,'process_start',side_effect=[400,400,500,500]):
            self.assertEqual(h.daemon_identity(),{'daemon_pid':50,'daemon_start':500})
        with patch.object(h.os,'getppid',return_value=50),patch.object(Path,'read_text',return_value='virtqemud\n'), \
             patch.object(h,'process_start',side_effect=[500,501]):
            with self.assertRaisesRegex(h.Failure,'daemon changed'):h.daemon_identity()


class PidMetadataTests(unittest.TestCase):
    def test_kernel_pidfile_lock_requires_granted_posix_write_owner_and_inode(self):
        st=SimpleNamespace(st_dev=os.makedev(1,2),st_ino=300)
        good='2: POSIX ADVISORY WRITE 101 01:02:300 0 0\n'
        cases=[(good,True),(good.replace(' 0 0\n',' 0 EOF\n'),True),
               (good.replace('2: ','2: -> '),False),(good.replace('101','102'),False),
               (good.replace(':300',':301'),False),(good.replace('WRITE','READ'),False),
               (good.replace('POSIX','OFDLCK'),False),(good.replace(' 0 0\n',' 1 1\n'),False),
               ('invalid private lock data\n',False)]
        for text,expected in cases:
            with self.subTest(text=text),patch.object(Path,'read_text',return_value=text):
                self.assertEqual(h.pid_file_locked(st,101),expected)

    def test_qemu_owner_and_real_executable_are_required(self):
        for owner,executable,accepted in [(1000,'/fake/qemu-system-aarch64',True),
                                        (0,'/fake/qemu-system-aarch64',False),(1000,'/fake/python',False)]:
            with self.subTest(owner=owner,executable=executable), \
                 patch.object(Path,'stat',return_value=SimpleNamespace(st_uid=owner)), \
                 patch.object(h.os,'readlink',return_value=executable):
                if accepted:h.verify_qemu_owner(TWO,101)
                else:
                    with self.assertRaisesRegex(h.Failure,'owner/executable'):h.verify_qemu_owner(TWO,101)

    @unittest.skipUnless(os.geteuid()==0 and sys.platform=='linux','Linux root canonical PID metadata contract')
    def test_canonical_pid_file_ownership_links_modes_types_and_bounded_content(self):
        for change in ('valid','symlink','fifo','owner','mode','size','contents','directory-link','directory-mode'):
            with self.subTest(change=change),tempfile.TemporaryDirectory(dir='/run') as d:
                users=Path(d)/'users';users.mkdir(mode=0o700)
                current=users
                for part in ('1000','libvirt','qemu','run'):
                    current=current/part;current.mkdir(mode=0o700);os.chown(current,1000,-1)
                path=current/'one.pid';path.write_text('101\n');path.chmod(0o644);os.chown(path,1000,-1)
                if change=='symlink':
                    target=current/'actual';path.rename(target);path.symlink_to(target)
                elif change=='fifo':path.unlink();os.mkfifo(path)
                elif change=='owner':os.chown(path,0,-1)
                elif change=='mode':path.chmod(0o666)
                elif change=='size':path.write_text('1'*33)
                elif change=='contents':path.write_text('private-not-a-pid')
                elif change=='directory-link':
                    target=current.with_name('actual-run');current.rename(target);current.symlink_to(target)
                elif change=='directory-mode':current.chmod(0o770)
                with patch.object(h,'PID_RUN',users):
                    if change=='valid':
                        with h.canonical_pid_file(TWO,'one') as (pid,st):
                            self.assertEqual(pid,101);self.assertEqual(st.st_uid,1000)
                    else:
                        with self.assertRaises((h.Failure,OSError)):
                            with h.canonical_pid_file(TWO,'one'):self.fail('untrusted metadata accepted')


class BackendGuardTests(unittest.TestCase):
    @contextlib.contextmanager
    def services(self,units=None,processes=None,identities=None):
        units={'omvm-fairplay@one.service':('active',101)} if units is None else units
        processes={101} if processes is None else processes
        identities={101:(8,9)} if identities is None else identities
        def command(args,timeout=30):
            if args[1]=='list-units':
                return '\n'.join(name+' loaded '+state+' running' for name,(state,pid) in units.items()).encode()
            self.assertEqual(args[1],'show')
            state,pid=units[args[2]]
            return f'ActiveState={state}\nMainPID={pid}\n'.encode()
        def process_exe(path,*args,**kwargs):
            pid=int(path.parent.name);device,inode=identities[pid]
            return SimpleNamespace(st_dev=device,st_ino=inode)
        with patch.object(h,'command',side_effect=command) as calls, \
             patch.object(Path,'stat',process_exe), \
             patch.object(h,'running_fairplay_processes',return_value=processes), \
             patch.object(h,'peer') as peer:
            yield calls,peer

    def test_every_service_executable_and_root_socket_peer_is_verified(self):
        units={h.unit('one'):('active',101),h.unit('two'):('active',102)}
        with self.services(units,{101,102},{101:(8,9),102:(8,9)}) as (command,peer):
            self.assertEqual(h.verify_running_backends(TWO,(8,9)),{101,102})
            self.assertEqual([call.args for call in peer.call_args_list],
                             [(h.paths('one')[0],101),(h.paths('two')[0],102)])
            self.assertTrue(all(call.args[0][1] in ('show','list-units') for call in command.call_args_list))

    def test_mixed_old_inode_legacy_unit_and_unmanaged_process_are_refused(self):
        cases=[({h.unit('one'):('active',101)},{101},{101:(8,10)},'pinned executable'),
               ({'omvm-fairplay-legacy.service':('active',101)},{101},{101:(8,9)},'legacy or unmanaged'),
               ({'omvm-fairplay-legacy.service':('activating',0)},set(),{},'legacy or unmanaged'),
               ({h.unit('one'):('active',101)},{101,999},{101:(8,9)},'unmanaged FairPlay hardware'),
               ({h.unit('one'):('deactivating',101)},{101},{101:(8,9)},'stopping')]
        for units,processes,identities,error in cases:
            with self.subTest(error=error),self.services(units,processes,identities):
                with self.assertRaisesRegex(h.Failure,error):h.verify_running_backends(TWO,(8,9))

    def test_only_own_canonical_starting_mainpid_may_be_pre_exec_wrapper(self):
        with self.services(identities={101:(8,10)}) as (command,peer):
            self.assertEqual(h.verify_running_backends(TWO,(8,9),starting=(h.unit('one'),101)),{101})
            peer.assert_not_called()
            with self.assertRaisesRegex(h.Failure,'pinned executable'):
                h.verify_running_backends(TWO,(8,9),starting=(h.unit('two'),101))

    def test_dependency_wait_without_process_is_not_a_running_backend(self):
        with self.services({h.unit('one'):('activating',0)},set(),{}) as (command,peer):
            self.assertEqual(h.verify_running_backends(TWO,(8,9)),set());peer.assert_not_called()

    def test_wrong_root_socket_peer_is_not_restarted(self):
        with self.services() as (command,peer):
            peer.side_effect=h.Failure('unexpected helper socket peer')
            with self.assertRaisesRegex(h.Failure,'socket peer'):h.verify_running_backends(TWO,(8,9))
            self.assertTrue(all(call.args[0][1] in ('show','list-units') for call in command.call_args_list))


class ProviderTests(unittest.TestCase):
    def status(self,state,flags=6):
        return {'status':{'state':state,'flags':flags,'completed_ops':5}}

    def test_status_refuses_busy_and_unknown(self):
        for state,flags,error in [(2,7,'busy'),(4,0,'unknown')]:
            with patch.object(h,'command',return_value=json.dumps(self.status(state,flags)).encode()):
                with self.assertRaisesRegex(h.Failure,error):h.provider_status(CFG)

    def test_two_vm_status_allows_only_ready_busy_snapshot(self):
        with patch.object(h,'command',return_value=json.dumps(self.status(2,7)).encode()):
            self.assertEqual(h.provider_status(TWO)['flags'],7)
        for state in (0,1,3):
            with self.subTest(state=state),patch.object(h,'command',return_value=json.dumps(self.status(state,7)).encode()):
                with self.assertRaisesRegex(h.Failure,'busy'):h.provider_status(TWO)

    def test_two_vm_ready_busy_initialization_reuses_provider_without_any_work(self):
        with patch.object(h,'provider_status',return_value=self.status(2,7)['status']),patch.object(h,'command') as command:
            h.initialize_provider(TWO);command.assert_not_called()

    def test_two_vm_ready_busy_startup_checks_pinned_service_and_both_peers(self):
        with patch.object(h,'validate'),patch.object(h,'backend_executable',return_value=(8,9)), \
             patch.object(h,'provider_status',return_value=self.status(2,7)['status']), \
             patch.object(h,'service_pid',return_value=101), \
             patch.object(h,'verify_running_backends',return_value={101}) as backends, \
             patch.object(h,'sep_peer') as sep,patch.object(h,'peer') as peer,patch.object(h,'command') as command:
            h.ready(TWO,'one')
            backends.assert_called_once_with(TWO,(8,9));sep.assert_called_once_with(TWO)
            peer.assert_called_once_with(h.paths('one')[0],101);command.assert_not_called()

    def test_two_vm_readiness_refuses_poison_or_missing_resources(self):
        for state,flags,error in [(3,6,'poisoned'),(2,1,'retained')]:
            with self.subTest(state=state),patch.object(h,'validate'),patch.object(h,'backend_executable',return_value=(8,9)), \
                 patch.object(h,'provider_status',return_value=self.status(state,flags)['status']), \
                 patch.object(h.time,'monotonic',side_effect=[0,0,10]),patch.object(h.time,'sleep'), \
                 patch.object(h,'command') as command,patch.object(h,'verify_running_backends') as backends:
                with self.assertRaisesRegex(h.Failure,error):h.ready(TWO,'one',wait=1)
                command.assert_not_called();backends.assert_not_called()

    def test_ready_reuse_and_poison_never_issue_hardware_work(self):
        for state in [2,3]:
            with self.subTest(state=state),patch.object(h,'provider_status',return_value=self.status(state)['status']),patch.object(h,'command') as command:
                if state==2:h.initialize_provider(CFG)
                else:
                    with self.assertRaisesRegex(h.Failure,'poisoned'):h.initialize_provider(CFG)
                command.assert_not_called()

    def test_selftest_failure_prevents_init_and_success_orders_it_once(self):
        cfg={**CFG,'provider':{**CFG['provider'],'seeds':{'path':'/fake/seeds'}}}
        untested={'state':0,'flags':0,'completed_ops':0}
        for after,success in [(untested,False),(self.status(1)['status'],True)]:
            with self.subTest(success=success),patch.object(h,'provider_status',side_effect=[untested,after,self.status(2)['status']]),patch.object(h,'command') as command:
                if success:h.initialize_provider(cfg)
                else:
                    with self.assertRaisesRegex(h.Failure,'self-test'):h.initialize_provider(cfg)
                actions=[c.args[0][4] for c in command.call_args_list]
                self.assertEqual(actions,['selftest','init'] if success else ['selftest'])

    def test_readiness_requires_live_sep_and_exact_fairplay_process(self):
        with patch.object(h,'provider_status',return_value={'state':2,'flags':6}), \
             patch.object(h,'command',return_value=b'ActiveState=active\nMainPID=1234\n'), \
             patch.object(h,'peer',side_effect=h.Failure('wrong peer')) as peer:
            with self.assertRaisesRegex(h.Failure,'wrong peer'):h.ready(CFG,'one',wait=.01)
            self.assertEqual(peer.call_args.args[0],h.SEP)


if __name__=='__main__':unittest.main()
