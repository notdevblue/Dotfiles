#!/usr/bin/env python3
"""Build Waybar for this user from the same upstream version as the installed package.

The package release and the source checksum are not install requirements. A newer
package version, or a binary whose shared libraries no longer resolve, is rebuilt.
Click handling comes from that upstream version. The local patch only passes the
clicked bar output to custom commands.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent
PATCH = ROOT / 'patches/waybar-clicks.patch'
LIB_ROOT = Path.home() / '.local/lib/yuru-waybar'
LINK = Path.home() / '.local/bin/waybar'
CACHE = Path.home() / '.cache/yuru-waybar'
# Optional modules this desktop does not load. Leaving them out keeps unrelated
# SONAME bumps (gpsd, sndio, and the same class of unused libraries) from
# stopping the bar.
MESON_ARGS = (
    '--prefix=/usr',
    '--buildtype=release',
    '--auto-features=enabled',
    '--wrap-mode=nodownload',
    '-Dexperimental=true',
    '-Dcava=disabled',
    '-Dtests=disabled',
    '-Dman-pages=disabled',
    '-Dgps=disabled',
    '-Dsndio=disabled',
    '-Djack=disabled',
    '-Dmpd=disabled',
)
OWNED_FILES = {'waybar', 'LICENSE', 'installation.json'}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_fingerprint():
    return hashlib.sha256(('\n'.join(MESON_ARGS) + '\n').encode()).hexdigest()


def upstream_from_package_version(package_version):
    version = package_version.split(':', 1)[-1]
    if '-' not in version:
        raise RuntimeError('Unrecognised waybar package version: ' + package_version)
    upstream, pkgrel = version.rsplit('-', 1)
    if upstream == '' or pkgrel == '' or not pkgrel[0].isdigit():
        raise RuntimeError('Unrecognised waybar package version: ' + package_version)
    return upstream


def system_upstream_version():
    output = subprocess.check_output(['pacman', '-Q', 'waybar'], text=True).split()
    if len(output) != 2 or output[0] != 'waybar':
        raise RuntimeError('pacman -Q waybar returned an unexpected result')
    return upstream_from_package_version(output[1])


def release_dir(version):
    return LIB_ROOT / f'{version}-yuru'


def launcher_script():
    return f'''#!/usr/bin/python3
import os
import sys

sys.path.insert(0, {str(ROOT)!r})
import install_waybar

try:
    binary = install_waybar.ensure_current()
except Exception as error:
    sys.stderr.write(f'yuru waybar: {{error}}\\nusing /usr/bin/waybar\\n')
    binary = '/usr/bin/waybar'
os.execv(binary, [binary, *sys.argv[1:]])
'''


def missing_libraries(binary):
    result = subprocess.run(['ldd', os.fspath(binary)], capture_output=True, text=True)
    return [line.strip() for line in result.stdout.splitlines() if 'not found' in line]


def needs_rebuild(record, binary):
    return (record.get('upstream_version') != system_upstream_version()
            or record.get('patch_sha256') != digest(PATCH)
            or record.get('build_sha256') != build_fingerprint()
            or bool(missing_libraries(binary)))


def load_owned(directory):
    if directory.is_symlink():
        raise RuntimeError('Refusing a symlink installation directory')
    if not directory.exists():
        return None
    if {path.name for path in directory.iterdir()} != OWNED_FILES:
        raise RuntimeError('Existing installation changed; inspect it before replacing/removing')
    record = json.loads((directory / 'installation.json').read_text())
    if (record.get('binary_sha256') != digest(directory / 'waybar')
            or record.get('license_sha256') != digest(directory / 'LICENSE')):
        raise RuntimeError('Existing installation changed; inspect it before replacing/removing')
    return record


def _absolute(link, target):
    return target if target.is_absolute() else link.parent / target


def linked_release():
    """Return the owned release this launcher currently selects, if any."""
    if not LINK.exists() and not LINK.is_symlink():
        return None
    if LINK.is_symlink():
        binary = _absolute(LINK, LINK.readlink())
        release = binary.parent
        if release.parent != LIB_ROOT or binary.name != 'waybar' or load_owned(release) is None:
            raise RuntimeError('Existing waybar link belongs to another installation')
        return release
    if not LINK.is_file() or LINK.read_text() != launcher_script():
        raise RuntimeError('Existing waybar executable belongs to another installation')
    current = LIB_ROOT / 'current'
    if not current.exists() and not current.is_symlink():
        return None
    if not current.is_symlink():
        raise RuntimeError('Existing installation changed; inspect it before replacing/removing')
    release = _absolute(current, current.readlink())
    if release.parent != LIB_ROOT or load_owned(release) is None:
        raise RuntimeError('Existing waybar link belongs to another installation')
    return release


def point_current(target):
    LIB_ROOT.mkdir(parents=True, exist_ok=True)
    temporary = LIB_ROOT / f'.current-{os.getpid()}'
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    temporary.symlink_to(target)
    os.replace(temporary, LIB_ROOT / 'current')


def write_launcher():
    LINK.parent.mkdir(parents=True, exist_ok=True)
    text = launcher_script()
    if LINK.is_file() and not LINK.is_symlink() and LINK.read_text() == text:
        return
    temporary = LINK.with_name(f'.waybar-{os.getpid()}')
    temporary.write_text(text)
    temporary.chmod(0o755)
    os.replace(temporary, LINK)


def retire_other_releases(keep):
    if not LIB_ROOT.exists():
        return
    for child in LIB_ROOT.iterdir():
        if child == keep or child.name == 'current' or child.name.startswith('.'):
            continue
        if child.is_symlink() or not child.is_dir():
            continue
        try:
            record = load_owned(child)
        except RuntimeError as error:
            print(f'Leaving {child}: {error}', file=sys.stderr)
            continue
        if record is not None:
            shutil.rmtree(child)


def install_binary(binary, license_file, version, source_sha, source_url):
    previous = linked_release()
    target = release_dir(version)
    if target.is_symlink():
        raise RuntimeError('Refusing a symlink installation directory')
    if target.exists() and previous != target:
        load_owned(target)
    LIB_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.install-', dir=LIB_ROOT) as name:
        staging = Path(name) / target.name
        staging.mkdir()
        shutil.copy2(binary, staging / 'waybar')
        (staging / 'waybar').chmod(0o755)
        shutil.copy2(license_file, staging / 'LICENSE')
        record = {
            'version': target.name,
            'upstream_version': version,
            'source_url': source_url,
            'source_sha256': source_sha,
            'patch_sha256': digest(PATCH),
            'build_sha256': build_fingerprint(),
            'binary_sha256': digest(staging / 'waybar'),
            'license_sha256': digest(staging / 'LICENSE'),
        }
        (staging / 'installation.json').write_text(json.dumps(record, indent=2) + '\n')
        held = LIB_ROOT / f'.{target.name}.new'
        if held.exists():
            shutil.rmtree(held)
        os.rename(staging, held)
    backup = None
    if target.exists():
        backup = LIB_ROOT / f'.{target.name}.old'
        if backup.exists():
            shutil.rmtree(backup)
        os.rename(target, backup)
    try:
        os.rename(held, target)
        point_current(target)
        write_launcher()
    except Exception:
        if target.exists() and backup is not None:
            shutil.rmtree(target)
        if backup is not None and backup.exists():
            os.rename(backup, target)
            point_current(target)
        raise
    if backup is not None and backup.exists():
        shutil.rmtree(backup)
    if previous is not None and previous != target and previous.exists() and load_owned(previous):
        shutil.rmtree(previous)
    retire_other_releases(target)
    return target / 'waybar'


def fetch_source(version):
    CACHE.mkdir(parents=True, exist_ok=True)
    archive = CACHE / f'Waybar-{version}.tar.gz'
    url = f'https://github.com/Alexays/Waybar/archive/refs/tags/{version}.tar.gz'
    if not archive.exists():
        with urllib.request.urlopen(url, timeout=60) as response:
            archive.write_bytes(response.read())
    return archive, digest(archive), url


def build_and_install(archive, version, source_sha, source_url, jobs):
    print(f'Rebuilding Waybar {version} against the current libraries', file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix='yuru-waybar-build-') as name:
        directory = Path(name)
        with tarfile.open(archive) as package:
            package.extractall(directory, filter='data')
        source = directory / f'Waybar-{version}'
        if not source.is_dir():
            raise RuntimeError(f'{archive} does not contain Waybar-{version}')
        subprocess.run(['patch', '-p1', '--input', str(PATCH)], cwd=source, check=True, timeout=10)
        output = directory / 'build'
        subprocess.run(['meson', 'setup', str(output), str(source), *MESON_ARGS],
                       check=True, timeout=120)
        subprocess.run(['meson', 'compile', '-C', str(output), '-j', str(jobs)],
                       check=True, timeout=900)
        binary = output / 'waybar'
        missing = missing_libraries(binary)
        if missing:
            raise RuntimeError('Built Waybar is missing libraries: ' + '; '.join(missing))
        return install_binary(binary, source / 'LICENSE', version, source_sha, source_url)


def _lock():
    CACHE.mkdir(parents=True, exist_ok=True)
    handle = open(CACHE / 'build.lock', 'a')
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def ensure_current(jobs=None):
    """Select the user binary, rebuilding when the package version or libraries changed."""
    if jobs is None:
        jobs = os.cpu_count() or 4
    with _lock():
        version = system_upstream_version()
        target = release_dir(version)
        release = linked_release()
        if release == target:
            record = load_owned(target)
            if record is not None and not needs_rebuild(record, target / 'waybar'):
                point_current(target)
                write_launcher()
                return str(target / 'waybar')
        archive, source_sha, source_url = fetch_source(version)
        return str(build_and_install(archive, version, source_sha, source_url, jobs))


def remove_installation():
    with _lock():
        linked_release()
        if not LIB_ROOT.exists():
            if LINK.is_symlink() or (LINK.is_file() and LINK.read_text() == launcher_script()):
                LINK.unlink()
            return
        owned = []
        unexpected = []
        for child in LIB_ROOT.iterdir():
            if child.name == 'current' or child.name.startswith('.'):
                continue
            try:
                record = load_owned(child)
            except RuntimeError:
                unexpected.append(child)
                continue
            if record is None:
                unexpected.append(child)
            else:
                owned.append(child)
        if unexpected:
            raise RuntimeError('Existing installation changed; inspect it before replacing/removing')
        if LINK.is_symlink() or (LINK.is_file() and LINK.read_text() == launcher_script()):
            LINK.unlink()
        elif LINK.exists():
            raise RuntimeError('Existing waybar executable belongs to another installation')
        current = LIB_ROOT / 'current'
        if current.is_symlink():
            current.unlink()
        for directory in owned:
            shutil.rmtree(directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 4)
    parser.add_argument('--remove', action='store_true',
                        help='Remove only this owned user installation')
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    for command in ['meson', 'ninja', 'patch', 'gdbus-codegen', 'c++', 'pkg-config']:
        if not args.remove and not shutil.which(command):
            raise RuntimeError('Missing build tool: ' + command)
    if args.remove:
        remove_installation()
        print('Removed the user Waybar override; the next start uses the system package.')
        return
    binary = ensure_current(args.jobs)
    print(f'Waybar {Path(binary).parent.name}: {LINK}')


if __name__ == '__main__':
    main()
