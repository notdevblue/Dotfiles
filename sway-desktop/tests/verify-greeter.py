#!/usr/bin/env python3
"""Exercise greeter.sh's choice between the local and the packaged ReGreet.

Usage: verify-greeter.py
Runs a copy of the script with swaymsg and both greeters replaced by stubs, so no
compositor, greeter, journal or PAM session is touched.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'greetd/greeter.sh'
CUSTOM, STOCK = '/usr/local/lib/regreet-yuru/regreet', '/usr/bin/regreet'


class Greeter(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='greeter-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = self.root / 'calls'
        self.custom, stock = self.root / 'custom', self.root / 'stock'
        swaymsg = self.root / 'swaymsg'
        text = SCRIPT.read_text()
        for real, fake in (('/usr/bin/swaymsg', swaymsg), (CUSTOM, self.custom), (STOCK, stock)):
            self.assertIn(real, text)
            text = text.replace(real, str(fake))
        self.script = self.root / 'greeter.sh'
        self.script.write_text(text)
        self.stub(swaymsg, f'[ "$1" != exit ] || echo exit >> "{self.calls}"')
        self.stub(self.root / 'bin/logger', f'echo "$*" >> "{self.root}/journal"')
        self.greeter(self.custom, 'custom', 0)
        self.greeter(stock, 'stock', 0)

    def stub(self, path, body):
        path.parent.mkdir(exist_ok=True)
        path.write_text(f'#!/bin/sh\n{body}\n')
        path.chmod(0o755)

    def greeter(self, path, name, status):
        self.stub(path, f'echo {name} >> "{self.calls}"; exit {status}')

    def run_greeter(self, *started, status=0):
        self.calls.unlink(missing_ok=True)
        result = subprocess.run(['/bin/sh', str(self.script)], capture_output=True, text=True,
                                timeout=20, env=dict(PATH=f'{self.root}/bin:/usr/bin', LC_ALL='C'))
        self.assertEqual(result.returncode, status, result.stderr)
        # The greeter compositor is closed exactly once, after the last greeter.
        self.assertEqual(self.calls.read_text().split(), [*started, 'exit'], result.stderr)
        return result.stderr

    def test_the_local_build_is_not_followed_by_a_second_greeter(self):
        for status in (0, 1, 101, 139):
            self.greeter(self.custom, 'custom', status)
            self.assertEqual(self.run_greeter('custom', status=status), '')
        self.assertFalse((self.root / 'journal').exists())

    def test_loader_failure_starts_the_packaged_greeter_once(self):
        self.greeter(self.custom, 'custom', 127)
        self.assertIn('exit 127', self.run_greeter('custom', 'stock'))
        self.assertIn('exit 127', (self.root / 'journal').read_text())
        self.greeter(self.root / 'stock', 'stock', 127)
        self.run_greeter('custom', 'stock', status=127)

    def test_missing_or_unloadable_build_uses_the_packaged_greeter(self):
        self.custom.unlink()
        self.assertIn('is missing', self.run_greeter('stock'))
        program = Path('/usr/bin/setpriv').read_bytes()
        for content in (b'', program[:1000]):
            self.custom.write_bytes(content)
            self.custom.chmod(0o755)
            self.assertIn('not a loadable executable', self.run_greeter('stock'))

    def test_unresolved_library_uses_the_packaged_greeter(self):
        (self.root / 'fake.c').write_text('int fake(void){return 0;}\n')
        (self.root / 'main.c').write_text('int fake(void); int main(void){return fake();}\n')
        cc = lambda *args: subprocess.run(['cc', *args], cwd=self.root, check=True)
        cc('-shared', '-fPIC', 'fake.c', '-Wl,-soname,libfakegone.so.9', '-o', 'libfakegone.so')
        cc('main.c', '-L.', '-lfakegone', '-o', 'broken')
        (self.root / 'libfakegone.so').unlink()
        shutil.copy2(self.root / 'broken', self.custom)
        self.assertIn('libfakegone.so.9 => not found', self.run_greeter('stock'))

    def test_a_failing_logger_is_ignored(self):
        self.custom.unlink()
        self.stub(self.root / 'bin/logger', 'exit 1')
        self.run_greeter('stock')


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    unittest.main()
