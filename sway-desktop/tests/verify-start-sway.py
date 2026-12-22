#!/usr/bin/env python3
"""Exercise start-sway's candidate selection with a private HOME.

Usage: verify-start-sway.py
Every candidate is a stub that prints what would have started. A broken build is
a real ELF whose library or symbol version the system loader cannot resolve.
No compositor, session or journal is touched.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

LAUNCHER = Path(__file__).resolve().parents[1] / 'bin/start-sway'
HDR, FX, DETACHED, STOCK = 'sway-hdr', 'swayfx-detached', 'sway-detached', 'system'
CONFIGS = {HDR: '.config/sway-hdr.conf', FX: '.config/sway/config.swayfx',
           DETACHED: '.config/sway/config.detached'}
RENDERERS = {HDR: 'vulkan', FX: 'gles2', DETACHED: 'vulkan', STOCK: 'vulkan'}


def build_broken(directory):
    """Return ELF files that need a missing library and a missing symbol version."""
    (directory / 'main.c').write_text('int fake(void); int main(void){return fake();}\n')
    (directory / 'fake.c').write_text('int fake(void){return 0;}\n')
    run = lambda *args: subprocess.run(['cc', *args], cwd=directory, check=True)
    run('-shared', '-fPIC', 'fake.c', '-Wl,-soname,libfakegone.so.9', '-o', 'libfakegone.so')
    run('main.c', '-L.', '-lfakegone', '-o', 'missing-library')
    (directory / 'libfakegone.so').unlink()
    (directory / 'new.map').write_text('FAKE_2.0 { global: fake; };\n')
    (directory / 'old.map').write_text('FAKE_1.0 { global: fake; };\n')
    link = ('-shared', '-fPIC', 'fake.c', '-Wl,-soname,libfakever.so.1', '-o', 'libfakever.so')
    run(*link, '-Wl,--version-script=new.map')
    run('main.c', '-L.', '-lfakever', '-Wl,-rpath,' + str(directory), '-o', 'missing-version')
    run(*link, '-Wl,--version-script=old.map')
    (directory / 'libfakever.so.1').symlink_to('libfakever.so')
    return directory / 'missing-library', directory / 'missing-version'


class StartSway(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix='start-sway-elf-')
        cls.addClassCleanup(temp.cleanup)
        cls.missing_library, cls.missing_version = build_broken(Path(temp.name))

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='start-sway-test-')
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.state = self.home / '.local/state/local-builds/session-fallback'
        self.log = self.home / 'logger.log'
        self.system = self.home / 'system-sway'
        self.stub(self.system, STOCK)
        self.stub(self.home / '.local/bin/logger', None,
                  f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{self.log}"\n')
        for name, config in CONFIGS.items():
            self.stub(self.binary(name), name)
            (self.home / config).parent.mkdir(parents=True, exist_ok=True)
            (self.home / config).write_text('')

    def binary(self, name):
        return self.home / '.local/lib' / name / 'sway'

    def stub(self, path, name, script=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(script or f'#!/bin/sh\necho "{name} $WLR_RENDERER $*"\n')
        path.chmod(0o755)

    def profile(self, value):
        (self.home / '.config/sway-session').write_text(value + '\n')

    def start(self, *args, launcher=LAUNCHER, **env):
        result = subprocess.run(
            [str(launcher), *args], capture_output=True, text=True, timeout=20,
            env=dict(HOME=str(self.home), PATH='/usr/bin:/bin', LC_ALL='C',
                     START_SWAY_SYSTEM_BINARY=str(self.system), **env))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.stderr = result.stderr
        return result.stdout.strip()

    def expect(self, name, *args, **env):
        output = self.start(*args, **env)
        expected = [name, RENDERERS[name], '--unsupported-gpu']
        if name != STOCK:
            expected += ['--config', str(self.home / CONFIGS[name])]
        self.assertEqual(output, ' '.join(expected + list(args)), self.stderr)

    def assert_fallback(self, *reasons):
        message = self.state.read_text()
        self.assertEqual(message.count('\n'), 1)
        for reason in reasons:
            self.assertIn(reason, message)
            self.assertIn(reason, self.stderr)
        self.assertIn(message.strip(), self.log.read_text())

    def assert_no_fallback(self):
        self.assertFalse(self.state.exists())
        self.assertEqual(self.stderr, '')

    def test_healthy_selections_and_overrides(self):
        self.expect(FX)
        self.profile('hdr')
        self.expect(HDR, '--validate', '-d')
        self.expect(FX, SWAYFX='1')
        self.expect(DETACHED, SWAYFX='0')
        self.expect(STOCK, SWAY_STOCK='1')
        self.expect(FX, SWAY_SESSION='swayfx')
        self.profile('swayfx')
        self.expect(HDR, SWAY_SESSION='hdr')
        self.assert_no_fallback()

    def test_broken_builds_fall_through_in_order(self):
        self.profile('hdr')
        shutil.copy2(self.missing_library, self.binary(HDR))
        self.expect(FX)
        self.assert_fallback('libfakegone.so.9 => not found')
        shutil.copy2(self.missing_version, self.binary(FX))
        self.expect(DETACHED)
        self.assert_fallback('libfakegone.so.9', "version `FAKE_2.0' not found")
        shutil.copy2(self.missing_library, self.binary(DETACHED))
        self.expect(STOCK)
        self.assert_fallback(str(self.binary(DETACHED)))
        self.stub(self.binary(HDR), HDR)
        self.expect(HDR)
        self.assert_no_fallback()

    def test_missing_hdr_files_use_the_same_order(self):
        self.profile('hdr')
        (self.home / CONFIGS[HDR]).unlink()
        self.expect(FX)
        self.assert_fallback('sway-hdr.conf is missing')
        self.binary(HDR).unlink()
        self.expect(FX)
        self.assert_fallback('sway-hdr/sway is missing')

    def test_overrides_fall_back_from_their_own_choice(self):
        self.profile('hdr')
        shutil.copy2(self.missing_library, self.binary(FX))
        self.expect(DETACHED, SWAYFX='1')
        self.assert_fallback('swayfx-detached')
        self.binary(DETACHED).unlink()
        self.expect(STOCK, SWAYFX='0')
        self.assert_fallback('sway-detached/sway is missing')
        self.expect(STOCK, SWAY_STOCK='1')
        self.assert_no_fallback()

    def test_default_order_ignores_builds_that_were_never_installed(self):
        self.binary(FX).unlink()
        self.expect(DETACHED)
        self.binary(DETACHED).unlink()
        self.expect(STOCK)
        self.assert_no_fallback()

    def test_queries_leave_the_session_record_alone(self):
        self.profile('hdr')
        queries = (['--validate'], ['-C'], ['-dC'], ['--version'], ['-v'], ['--help'],
                   ['-h'], ['--get-socketpath'], ['-d', '--validate'])
        shutil.copy2(self.missing_library, self.binary(HDR))
        for arguments in queries:
            self.expect(FX, *arguments)
            self.assertIn('libfakegone.so.9', self.stderr)
        self.assertFalse(self.state.exists())
        self.expect(FX, '-d', '-V', '-c/tmp/vCh')
        self.assert_fallback('libfakegone.so.9')
        record = self.state.read_text()
        self.stub(self.binary(HDR), HDR)
        for arguments in queries:
            self.expect(HDR, *arguments)
            self.assertEqual(self.state.read_text(), record)

    def test_unloadable_files_are_skipped(self):
        self.profile('hdr')
        program = Path('/usr/bin/setpriv').read_bytes()
        for content in (b'', program[:1000], bytes(range(256))):
            self.binary(HDR).write_bytes(content)
            self.expect(FX)
            self.assert_fallback('sway-hdr/sway is not a loadable executable')

    def test_an_unusable_ldd_rejects_nothing(self):
        broken = self.home / 'ldd'
        self.stub(broken, None, '#!/bin/sh\nexit 127\n')
        launcher = self.home / 'start-sway'
        self.stub(launcher, None, LAUNCHER.read_text().replace('/usr/bin/ldd', str(broken)))
        self.profile('hdr')
        shutil.copy2('/usr/bin/true', self.binary(HDR))
        self.assertEqual(self.start(launcher=launcher), '')
        self.assert_no_fallback()

    def test_reporting_failures_do_not_block_the_login(self):
        self.profile('hdr')
        shutil.copy2(self.missing_library, self.binary(HDR))
        (self.home / '.local/state').parent.mkdir(exist_ok=True)
        (self.home / '.local/state').write_text('not a directory\n')
        self.stub(self.home / '.local/bin/logger', None, '#!/bin/sh\nexit 1\n')
        self.expect(FX)
        self.assertIn('libfakegone.so.9', self.stderr)


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    unittest.main()
