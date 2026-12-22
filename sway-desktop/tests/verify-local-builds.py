#!/usr/bin/env python3
"""Exercise version selection and fallback of the local builders.

Usage: verify-local-builds.py
Runs the real builder scripts against throwaway git repositories, patches and
tiny sources in a private HOME. Nothing is downloaded and nothing installed
outside the temporary directory.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

DESKTOP = Path(__file__).resolve().parents[1]
URLS = {
    'sway': 'https://github.com/swaywm/sway.git',
    'swayfx': 'https://github.com/wlrfx/swayfx.git',
    'wlroots': 'https://gitlab.freedesktop.org/wlroots/wlroots.git',
    'grim': 'https://github.com/DreamMaoMao/grimfreeze.git',
    'regreet': 'https://github.com/rharish101/ReGreet.git',
}
PASS = '#!/usr/bin/env python3\n'
# Fails unless the caller's environment is the one a builder must provide.
CHECK = '''#!/usr/bin/env python3
import os, shutil, sys
assert shutil.which('python') == '/usr/bin/python'
# The builder lock must not be inherited by anything a build starts.
try:
    os.fstat(9)
except OSError:
    pass
else:
    sys.exit('the lock descriptor leaked into the build')
'''


def new_file_patch(name):
    return (f'diff --git a/applied/{name} b/applied/{name}\nnew file mode 100644\n'
            f'--- /dev/null\n+++ b/applied/{name}\n@@ -0,0 +1 @@\n+applied\n')


def marker_patch(version_hunk=False):
    patch = ('diff --git a/marker.txt b/marker.txt\n--- a/marker.txt\n+++ b/marker.txt\n'
             '@@ -1 +1 @@\n-base\n+patched\n')
    if version_hunk:
        # Only fits 1.12, like the real patches; the builder must skip it.
        patch += ('diff --git a/meson.build b/meson.build\n--- a/meson.build\n+++ b/meson.build\n'
                  "@@ -1,3 +1,3 @@\n project('sway', 'c',\n-\tversion: '1.12',\n"
                  "+\tversion: '1.12-detached-fs',\n )\n")
    return patch


class Builders(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='local-builds-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'home'
        self.out = self.home / '.local/lib'
        self.state = self.home / '.local/state/local-builds'
        self.tree = self.root / 'desktop'
        (self.home / '.cache').mkdir(parents=True)
        shutil.copytree(DESKTOP / 'bin', self.tree / 'bin', ignore=shutil.ignore_patterns('__pycache__'))
        (self.tree / 'patches').mkdir()
        (self.tree / 'tests').mkdir()
        for patch in (DESKTOP / 'patches').glob('*.patch'):
            if patch.name == 'sway-1.12-detached-fullscreen.patch':
                text = marker_patch(version_hunk=True)
            elif patch.name in ('grimfreeze-hdr-color.patch', 'regreet-lock-layout.patch'):
                text = marker_patch()
            else:
                text = new_file_patch(patch.name)
            (self.tree / 'patches' / patch.name).write_text(text)
        for check in (DESKTOP / 'tests').glob('verify-*.py'):
            (self.tree / 'tests' / check.name).write_text(CHECK)
        config = ['[user]', 'name = test', 'email = test@example.invalid',
                  '[init]', 'defaultBranch = main']
        for name, url in URLS.items():
            config += [f'[url "file://{self.root}/remote/{name}"]', f'insteadOf = {url}']
        (self.home / '.gitconfig').write_text('\n'.join(config) + '\n')
        self.env = dict(HOME=str(self.home), PATH='/usr/bin:/bin', LC_ALL='C.UTF-8',
                        SWAY_TEST_RENDER_NODE='/dev/null')

    def git(self, repo, *args):
        return subprocess.check_output(['git', '-C', str(self.root / 'remote' / repo), *args],
                                       env=self.env, text=True).strip()

    def commit(self, repo, files, *tags):
        path = self.root / 'remote' / repo
        if not path.exists():
            path.mkdir(parents=True)
            self.git(repo, 'init', '-q')
        for name, text in files.items():
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            (path / name).write_text(text)
        self.git(repo, 'add', '-A')
        self.git(repo, 'commit', '-q', '--allow-empty', '-m', 'release')
        for tag in tags:
            self.git(repo, 'tag', '-f', '-a', '-m', tag, tag)
        return self.git(repo, 'rev-parse', 'HEAD')

    def sway(self, version, *tags, repo='sway', marker='base', check=PASS, extra=''):
        return self.commit(repo, {
            'marker.txt': marker + '\n',
            'tests/verify-detached.py': check,
            'meson.build': (f"project('sway', 'c',\n\tversion: '{version}',\n)\n"
                            f"wlroots_version = ['>=0.20.0', '<0.21.0']\n{extra}"
                            "if get_option('default_library') == 'static'\n"
                            "  subproject('wlroots')\nendif\nsubdir('sway')\n"),
            'meson_options.txt': ("option('default-wallpaper', type: 'boolean', value: true)\n"
                                  "option('man-pages', type: 'feature', value: 'auto')\n"),
            'sway/main.c': '#include <stdio.h>\nint main(void){puts(VERSION);return 0;}\n',
            'sway/meson.build': ("executable('sway', 'main.c', c_args: "
                                 "'-DVERSION=\"' + meson.project_version() + '\"')\n"),
        }, *tags)

    def wlroots(self, *tags, files={}):
        return self.commit('wlroots', {**files,
            'meson.build': "project('wlroots', 'c', version: '0.20.0')\n",
            'meson_options.txt': "option('renderers', type: 'array', choices: ['vulkan', 'gles2'])\n",
        }, *tags)

    def grim(self, *tags, marker='base', text='grim'):
        return self.commit('grim', {
            'marker.txt': marker + '\n',
            'meson.build': "project('grim', 'c')\nexecutable('grim', 'main.c')\n",
            'meson_options.txt': "option('man-pages', type: 'feature', value: 'auto')\n",
            'main.c': f'#include <stdio.h>\nint main(void){{puts("{text}");return 0;}}\n',
        }, *tags)

    def record(self, name, release, commit, **extra):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / f'{name}.json').write_text(
            json.dumps(dict(release=release, commit=commit, **extra)))

    def read_record(self, name):
        return json.loads((self.state / f'{name}.json').read_text())

    def build(self, script, *args, ok=True, **env):
        result = subprocess.run([str(self.tree / 'bin' / script), *args], env=dict(self.env, **env),
                                capture_output=True, text=True, timeout=60)
        log = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, ok, log)
        self.assertEqual(list((self.home / '.cache').glob('*/*.c')), [], log)
        self.assertEqual(list((self.home / '.cache').glob('*-detached.*')), [], log)
        self.assertEqual(list((self.home / '.cache').glob('grim-freeze.*')), [], log)
        return log

    def installed(self, name, binary='sway'):
        return subprocess.check_output([str(self.out / name / binary)], text=True).strip()

    def place_old_binary(self, name, binary='sway'):
        path = self.out / name / binary
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('previous binary\n')
        return path

    def test_newest_stable_release_is_installed_and_recorded(self):
        self.sway('1.12', '1.12', 'v1.5-rc2')
        newest = self.sway('1.13', '1.13')
        self.sway('1.14', '1.14-rc1', '1.14-beta')
        log = self.build('build-sway-detached')
        self.assertEqual(self.installed('sway-detached'), '1.13-detached-fs', log)
        record = self.read_record('sway-detached')
        self.assertEqual((record['release'], record['commit'], record['fallback']),
                         ('1.13', newest, False))
        self.assertEqual(record['fallback_reason'], '')
        self.assertEqual(record['binary_sha256'], hashlib.sha256(
            (self.out / 'sway-detached/sway').read_bytes()).hexdigest())
        self.assertRegex(record['built_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_patch_mismatch_or_failed_check_falls_back(self):
        good = self.sway('1.13', '1.13')
        self.record('sway-detached', '1.13', good)
        for version, broken, step in (
                ('1.14', dict(marker='changed upstream'), 'apply sway-1.12-detached-fullscreen.patch'),
                ('1.15', dict(check='raise SystemExit(1)\n'), 'verify-detached.py'),
                ('1.16', dict(extra="error('unbuildable')\n"), 'meson setup')):
            self.sway(version, version, **broken)
            log = self.build('build-sway-detached')
            record = self.read_record('sway-detached')
            self.assertEqual((record['release'], record['commit'], record['fallback']),
                             ('1.13', good, True), log)
            self.assertIn(f'{version} ', record['fallback_reason'])
            self.assertIn('failed at: ' + step, record['fallback_reason'])
            self.assertEqual(self.installed('sway-detached'), '1.13-detached-fs')

    def test_both_failing_keeps_the_previous_binary(self):
        bad = 'raise SystemExit(1)\n'
        good = self.sway('1.13', '1.13', check=bad)
        self.sway('1.14', '1.14', check=bad)
        self.record('sway-detached', '1.13', good)
        record = (self.state / 'sway-detached.json').read_text()
        binary = self.place_old_binary('sway-detached')
        log = self.build('build-sway-detached', ok=False)
        self.assertEqual(binary.read_text(), 'previous binary\n', log)
        self.assertEqual((self.state / 'sway-detached.json').read_text(), record)
        self.assertEqual(list(binary.parent.iterdir()), [binary])

    def test_initial_known_good_without_a_record(self):
        self.sway('1.13', '1.13', check='raise SystemExit(1)\n')
        binary = self.place_old_binary('sway-detached')
        log = self.build('build-sway-detached', ok=False)
        self.assertIn('known good 1.12 (8886939)', log)
        self.assertEqual(binary.read_text(), 'previous binary\n')

    def test_moved_tag_is_not_trusted(self):
        good = self.sway('1.13', '1.13')
        self.record('sway-detached', '1.13', good)
        self.sway('1.13-evil', '1.13')
        log = self.build('build-sway-detached')
        record = self.read_record('sway-detached')
        self.assertEqual((record['commit'], record['fallback']), (good, True), log)
        self.assertIn('tag 1.13 moved', record['fallback_reason'])
        self.assertEqual(self.installed('sway-detached'), '1.13-detached-fs')
        self.assertEqual(log.count('fetch sway 1.13'), 1, log)

    def test_known_good_is_never_downgraded(self):
        self.sway('1.13', '1.13')
        newer = self.sway('1.15')
        self.record('sway-detached', '1.15', newer)
        log = self.build('build-sway-detached')
        record = self.read_record('sway-detached')
        self.assertEqual((record['release'], record['commit'], record['fallback']),
                         ('1.15', newer, False), log)

    def test_failed_lookup_builds_the_known_good(self):
        good = self.sway('1.13', '1.13')
        self.record('sway-detached', '1.13', good)
        self.sway('1.14', '1.14')
        # The first connection (ls-remote) fails like a dropped network, later ones work.
        ssh = self.root / 'ssh'
        ssh.write_text(f'#!/bin/sh\nif [ -e {self.root}/offline ]; then rm {self.root}/offline; exit 255; fi\n'
                       'for last; do :; done\nexec sh -c "$last"\n')
        ssh.chmod(0o755)
        (self.root / 'offline').touch()
        with (self.home / '.gitconfig').open('a') as config:
            config.write(f'[url "ssh://fake{self.root}/remote/sway"]\n'
                         'insteadOf = https://github.com/swaywm/sway.git\n')
        text = (self.home / '.gitconfig').read_text().replace(
            f'[url "file://{self.root}/remote/sway"]\ninsteadOf = {URLS["sway"]}\n', '')
        (self.home / '.gitconfig').write_text(text)
        log = self.build('build-sway-detached', GIT_SSH=str(ssh), GIT_SSH_VARIANT='ssh')
        record = self.read_record('sway-detached')
        self.assertEqual((record['release'], record['fallback']), ('1.13', True), log)
        self.assertIn('release lookup failed', record['fallback_reason'])

    def test_output_override_leaves_the_record_alone(self):
        self.sway('1.13', '1.13')
        out = self.root / 'scratch'
        self.build('build-sway-detached', SWAY_BUILD_OUTPUT=str(out))
        self.assertTrue((out / 'sway').is_file())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.out.exists())

    def test_a_second_run_of_the_same_builder_waits(self):
        self.sway('1.13', '1.13')
        lock = self.home / '.cache/local-builds/sway-detached.lock'
        lock.parent.mkdir()
        with lock.open('w') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            process = subprocess.Popen([str(self.tree / 'bin/build-sway-detached')], env=self.env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            self.addCleanup(process.kill)
            self.assertIn('waiting for another sway-detached build', process.stderr.readline())
            time.sleep(.5)
            self.assertIsNone(process.poll())
            self.assertFalse(self.out.exists())
            self.assertEqual(list((self.home / '.cache').glob('sway-detached.*')), [])
        log = process.communicate(timeout=60)[1]
        self.assertEqual(process.returncode, 0, log)
        self.assertEqual(self.installed('sway-detached'), '1.13-detached-fs')

    def test_installation_stages_under_a_unique_name(self):
        self.sway('1.13', '1.13')
        # Somebody else's staging file under the old fixed name must survive.
        other = self.out / 'sway-detached/sway.new'
        other.parent.mkdir(parents=True)
        other.write_text('another run\n')
        self.build('build-sway-detached')
        self.assertEqual(other.read_text(), 'another run\n')
        self.assertEqual(sorted(path.name for path in other.parent.iterdir()), ['sway', 'sway.new'])
        self.assertEqual((other.parent / 'sway').stat().st_mode & 0o777, 0o755)

    def test_signal_removes_the_work_directory(self):
        ready = self.root / 'ready'
        self.sway('1.13', '1.13', check=f'import time\nopen({str(ready)!r}, "w").close()\ntime.sleep(60)\n')
        binary = self.place_old_binary('sway-detached')
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            ready.unlink(missing_ok=True)
            process = subprocess.Popen([str(self.tree / 'bin/build-sway-detached')], env=self.env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True,
                                       preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
            deadline = time.monotonic() + 30
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(ready.exists())
            os.killpg(process.pid, number)
            self.assertNotEqual(process.wait(timeout=10), 0)
            self.assertEqual(list((self.home / '.cache').glob('sway-detached.*')), [])
            self.assertEqual(binary.read_text(), 'previous binary\n')

    def test_hdr_picks_the_newest_compatible_wlroots(self):
        sway = self.sway('1.13', '1.13')
        old = self.wlroots('0.20.2')
        # 0.20.3 already contains the backported fix, which must then be skipped.
        fix = 'wlroots-0.20.2-hdr-min-luminance.patch'
        newest = self.wlroots('0.20.3', files={f'applied/{fix}': 'applied\n'})
        self.wlroots('0.20.4-rc1', '0.21.0')
        self.record('sway-hdr', '1.13', sway, wlroots_release='0.20.2', wlroots_commit=old)
        log = self.build('build-sway-detached', '--hdr')
        record = self.read_record('sway-hdr')
        self.assertEqual((record['wlroots_release'], record['wlroots_commit'], record['fallback']),
                         ('0.20.3', newest, False), log)
        self.assertEqual(self.installed('sway-hdr'), '1.13-detached-fs-hdr6')

    def test_swayfx_label_and_scenefx_requirement(self):
        pc = self.root / 'pc'
        pc.mkdir()
        (pc / 'scenefx-0.7.pc').write_text('Name: scenefx\nDescription: test\nVersion: 0.7.1\n')
        self.sway('0.8', '0.8', repo='swayfx', extra="# dependency('scenefx-0.7')\n")
        log = self.build('build-sway-detached', '--swayfx', PKG_CONFIG_PATH=str(pc))
        self.assertEqual(self.installed('swayfx-detached'), '0.8-detached-fs', log)
        self.sway('0.9', '0.9', repo='swayfx', extra="# dependency('scenefx-0.99')\n")
        log = self.build('build-sway-detached', '--swayfx', PKG_CONFIG_PATH=str(pc))
        record = self.read_record('swayfx-detached')
        self.assertEqual((record['release'], record['fallback']), ('0.8', True), log)
        self.assertIn('scenefx', record['fallback_reason'])

    def test_grim_follows_the_branch_until_it_has_tags(self):
        first = self.grim(text='first')
        self.record('grim-freeze', 'HEAD', first)
        second = self.grim(text='second')
        self.build('build-grim-freeze')
        record = self.read_record('grim-freeze')
        self.assertEqual((record['release'], record['commit']), ('HEAD', second))
        self.assertEqual(self.installed('grim-freeze', 'grim'), 'second')
        self.grim(marker='changed upstream', text='third')
        self.build('build-grim-freeze')
        self.assertEqual(self.read_record('grim-freeze')['commit'], second)
        self.assertEqual(self.installed('grim-freeze', 'grim'), 'second')
        tagged = self.grim('v1.0', text='tagged')
        self.grim(text='untagged')
        self.build('build-grim-freeze')
        record = self.read_record('grim-freeze')
        self.assertEqual((record['release'], record['commit']), ('v1.0', tagged))

    def test_regreet(self):
        commit = self.commit('regreet', {
            'marker.txt': 'base\n',
            'Cargo.toml': '[package]\nname = "regreet"\nversion = "0.6.0"\nedition = "2021"\n',
            'Cargo.lock': 'version = 4\n\n[[package]]\nname = "regreet"\nversion = "0.6.0"\n',
            'src/main.rs': 'fn main() { println!("greeter"); }\n',
        }, '0.6.0')
        log = self.build('build-regreet-yuru')
        self.assertEqual(self.installed('regreet-yuru', 'regreet'), 'greeter', log)
        self.assertEqual(self.read_record('regreet-yuru')['commit'], commit)


class Repository(unittest.TestCase):
    def test_skipped_sway_hunks_only_relabel(self):
        # The builder excludes meson.build from the Sway patches; keep it that way.
        for patch in (DESKTOP / 'patches').glob('sway-*.patch'):
            inside = False
            for line in patch.read_text().splitlines():
                if line.startswith('diff --git'):
                    inside = line == 'diff --git a/meson.build b/meson.build'
                elif inside and line[:1] in '+-' and not line.startswith(('+++', '---')):
                    self.assertRegex(line, r"^[+-]\tversion: '[^']*',$", patch.name)


class RenderNode(unittest.TestCase):
    def test_nvidia_node_is_found_by_driver(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for node, driver in (('renderD128', 'amdgpu'), ('renderD131', 'nvidia')):
                (root / 'drivers' / driver).mkdir(parents=True)
                (root / 'drm' / node / 'device').mkdir(parents=True)
                (root / 'drm' / node / 'device/driver').symlink_to(root / 'drivers' / driver)
            found = subprocess.check_output(
                ['sh', '-c', '. "$1"; lb_nvidia_node "$2"', 'sh',
                 str(DESKTOP / 'bin/local-build.sh'), str(root / 'drm')], text=True)
            self.assertEqual(found, '/dev/dri/renderD131\n')


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    unittest.main()
