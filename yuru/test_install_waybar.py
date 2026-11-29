"""Owned Waybar upgrades stay atomic and follow the installed package version."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import install_waybar as installer


class InstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='waybar-installer-test-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.lib = root / 'lib'
        self.link = root / 'bin/waybar'
        self.link.parent.mkdir()
        self.patch_file = root / 'output.patch'
        self.patch_file.write_text('output patch')
        self.binary = root / 'built-waybar'
        self.binary.write_bytes(b'new binary')
        self.license = root / 'source-LICENSE'
        self.license.write_text('license')
        for name, value in [('LIB_ROOT', self.lib), ('LINK', self.link), ('PATCH', self.patch_file)]:
            change = patch.object(installer, name, value)
            change.start()
            self.addCleanup(change.stop)

    def old_installation(self):
        old = self.lib / '0.15.0-yuru-actions2'
        old.mkdir(parents=True)
        (old / 'waybar').write_bytes(b'old binary')
        (old / 'LICENSE').write_text('license')
        record = {
            'version': old.name,
            'source_sha256': 'archived',
            'patch_sha256': 'archived-patch',
            'binary_sha256': installer.digest(old / 'waybar'),
            'license_sha256': installer.digest(old / 'LICENSE'),
        }
        (old / 'installation.json').write_text(json.dumps(record))
        self.link.symlink_to(old / 'waybar')
        return old

    def install_new(self):
        return installer.install_binary(self.binary, self.license, '0.16.0', 'source-sha', 'https://example.test/waybar')

    def test_upgrade_replaces_pinned_release_and_is_idempotent(self):
        old = self.old_installation()
        installed = self.install_new()
        self.assertEqual(installed, self.lib / '0.16.0-yuru/waybar')
        self.assertEqual(self.link.read_text(), installer.launcher_script())
        self.assertEqual((self.lib / 'current').readlink(), self.lib / '0.16.0-yuru')
        self.assertEqual(installed.read_bytes(), b'new binary')
        self.assertEqual(installed.stat().st_mode & 0o777, 0o755)
        self.assertFalse(old.exists())
        record = json.loads((installed.parent / 'installation.json').read_text())
        self.assertEqual(record['upstream_version'], '0.16.0')
        self.assertNotIn('pkgrel', record['version'])
        self.install_new()
        installer.linked_release()

    def test_failed_staging_keeps_working_launcher(self):
        old = self.old_installation()
        with patch.object(installer.shutil, 'copy2', side_effect=OSError('full disk')):
            with self.assertRaisesRegex(OSError, 'full disk'):
                self.install_new()
        self.assertEqual(self.link.readlink(), old / 'waybar')
        self.assertEqual(self.link.read_bytes(), b'old binary')
        self.assertFalse((self.lib / '0.16.0-yuru').exists())
        self.assertEqual(list(self.lib.iterdir()), [old])

    def test_edited_old_binary_or_extra_file_is_never_removed(self):
        old = self.old_installation()
        original = (old / 'waybar').read_bytes()
        (old / 'waybar').write_bytes(b'edited')
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            self.install_new()
        (old / 'waybar').write_bytes(original)
        (old / 'keep').write_text('user content')
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            self.install_new()
        self.assertTrue((old / 'keep').exists())
        self.assertFalse((self.lib / '0.16.0-yuru').exists())

    def test_foreign_launcher_and_symlink_directory_are_refused(self):
        foreign = self.link.parent / 'foreign'
        foreign.write_bytes(b'not ours')
        self.link.symlink_to(foreign)
        with self.assertRaisesRegex(RuntimeError, 'another installation'):
            self.install_new()
        self.link.unlink()
        self.lib.mkdir()
        (self.lib / '0.16.0-yuru').symlink_to(foreign)
        with self.assertRaisesRegex(RuntimeError, 'symlink installation'):
            self.install_new()
        self.assertEqual(foreign.read_bytes(), b'not ours')

    def test_remove_cleans_only_verified_installation(self):
        self.install_new()
        with patch('sys.argv', ['install_waybar.py', '--remove']):
            installer.main()
        self.assertFalse((self.lib / '0.16.0-yuru').exists())
        self.assertFalse(self.link.exists())
        self.assertEqual(self.binary.read_bytes(), b'new binary')

    def test_package_version_keeps_upstream_and_drops_pkgrel(self):
        self.assertEqual(installer.upstream_from_package_version('0.16.0-3'), '0.16.0')
        self.assertEqual(installer.upstream_from_package_version('1:0.16.0-3'), '0.16.0')
        with self.assertRaisesRegex(RuntimeError, 'Unrecognised'):
            installer.upstream_from_package_version('0.16.0')

    def test_missing_library_or_newer_upstream_requests_rebuild(self):
        record = {
            'upstream_version': '0.16.0',
            'patch_sha256': installer.digest(self.patch_file),
            'build_sha256': installer.build_fingerprint(),
        }
        binary = self.binary
        with patch.object(installer, 'system_upstream_version', return_value='0.16.0'), \
                patch.object(installer, 'missing_libraries', return_value=[]):
            self.assertFalse(installer.needs_rebuild(record, binary))
        with patch.object(installer, 'system_upstream_version', return_value='0.16.0'), \
                patch.object(installer, 'missing_libraries', return_value=['libgps.so.32 => not found']):
            self.assertTrue(installer.needs_rebuild(record, binary))
        with patch.object(installer, 'system_upstream_version', return_value='0.17.0'), \
                patch.object(installer, 'missing_libraries', return_value=[]):
            self.assertTrue(installer.needs_rebuild(record, binary))


if __name__ == '__main__':
    unittest.main()
