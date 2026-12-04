"""Opt-in, focus-scoped screen lighting for the existing Yeelight daemon."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time

from yeelight import PROPERTIES, validate_command

LOG = logging.getLogger(__name__)
FIELDS = (*PROPERTIES, 'music_on')
SIZE = 320, 134
PORT_MIN = 1024
CAPTURE_UNIT = 'yuru-yeelight-capture.service'


def atomic_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
            os.replace(tmp, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Profile:
    interface: str
    port: int
    output: dict
    application: str | None
    lamps: dict
    hdr_ambient_white: float

    @classmethod
    def read(cls, path):
        data = json.loads(path.read_text())
        interface, port = data['interface'], data['port']
        output, application, lamps = data['output'], data.get('application'), data['lamps']
        hdr_ambient_white = data.get('hdr_ambient_white', 180)
        if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', interface) or type(port) is not int or not PORT_MIN <= port < 65536:
            raise ValueError('잘못된 LAN 인터페이스 또는 포트')
        if (set(output) != {'make', 'model', 'serial'} or not all(isinstance(v, str) and v for v in output.values())
                or (application is not None and (not isinstance(application, str) or not application))
                or not 1 <= len(lamps) <= 4):
            raise ValueError('잘못된 출력·앱·조명 설정')
        if type(hdr_ambient_white) not in (int, float) or not 80 <= hdr_ambient_white <= 400:
            raise ValueError('잘못된 HDR 동기화 기준 밝기')
        for mac, values in lamps.items():
            cap, saturation, decay = values
            if (not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac)
                    or type(cap) is not int or not 1 <= cap <= 40
                    or not 0 <= saturation <= 1 or not .2 <= decay <= 2):
                raise ValueError('잘못된 조명 밝기 또는 색 설정')
        return cls(interface, port, output, application.casefold() if application else None, lamps, hdr_ambient_white)

    def network(self):
        if not (Path('/sys/class/net') / self.interface / 'device').exists():
            raise ValueError('화면 동기화용 물리 LAN이 없습니다')
        interfaces = json_cmd('ip', '-j', '-4', 'address', 'show', 'dev', self.interface)
        addresses = [ipaddress.IPv4Interface(f"{a['local']}/{a['prefixlen']}")
                     for dev in interfaces if 'UP' in dev.get('flags', [])
                     for a in dev.get('addr_info', [])]
        private = [ipaddress.IPv4Network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]
        nets = [a for a in addresses if any(a.network.subnet_of(n) for n in private)]
        if len(nets) != 1:
            raise ValueError('화면 동기화용 사설 IPv4 주소를 확인할 수 없습니다')
        network = nets[0]
        peers = {n['lladdr'].lower(): n['dst'] for n in json_cmd('ip', '-j', '-4', 'neighbor', 'show', 'dev', self.interface)
                 if n.get('lladdr') and ipaddress.IPv4Address(n['dst']) in network.network
                 and not {'FAILED', 'INCOMPLETE'}.intersection(n.get('state', []))}
        return str(network.ip), peers


def json_cmd(*command, env=None):
    return json.loads(subprocess.check_output(command, env=env, stderr=subprocess.DEVNULL, timeout=2))


def eligible(tree, outputs, profile):
    names = [o['name'] for o in outputs if o.get('active') and o.get('power', True)
             and all(o.get(k) == v for k, v in profile.output.items())]
    if len(names) != 1:
        return None
    name = names[0]
    if profile.application is None:
        return name, None

    def walk(node, output=None):
        if node.get('type') == 'output':
            output = node['name']
        if (output == name and node.get('focused')
                and (node.get('app_id') or '').casefold() == profile.application):
            return output, node['id']
        for child in node.get('nodes', []) + node.get('floating_nodes', []):
            if result := walk(child, output):
                return result
        return None
    return walk(tree)


class Focus:
    def __init__(self, profile):
        self.profile = profile
        self.env = {}
        self.read_at = -10.

    def current(self):
        try:
            if time.monotonic() - self.read_at >= 3:
                self.read_at = time.monotonic()
                keys = {'WAYLAND_DISPLAY', 'SWAYSOCK', 'XDG_RUNTIME_DIR'}
                items = subprocess.check_output(['systemctl', '--user', 'show-environment'], text=True,
                                                stderr=subprocess.DEVNULL, timeout=2)
                self.env = {key: value for line in items.splitlines() if '=' in line
                            for key, value in (line.split('=', 1),) if key in keys}
            if len(self.env) != 3 or not Path(self.env['SWAYSOCK']).is_socket():
                return None
            if subprocess.run(['pgrep', '-xu', str(os.getuid()), 'gtklock|swaylock'],
                              capture_output=True, timeout=1).returncode == 0:
                return None
            env = dict(os.environ, **self.env)
            outputs = json_cmd('swaymsg', '-t', 'get_outputs', '-r', env=env)
            tree = json_cmd('swaymsg', '-t', 'get_tree', '-r', env=env) if self.profile.application else None
            match = eligible(tree, outputs, self.profile)
            if match:
                output = next(o for o in outputs if o['name'] == match[0])
                white = float(output.get('sdr_white_level') or 203) if output.get('hdr') else None
                # Restart the stream if HDR or the compositor reference changes.
                return (*match, white if white and 1 <= white <= 10000 else None)
            return None
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return None


def terminate(process):
    if process is not None and process.poll() is None:
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@contextmanager
def capture(output, environment):
    width, height = SIZE
    local = Path.home() / '.local/bin/gpu-screen-recorder'
    gsr = str(local) if os.access(local, os.X_OK) else shutil.which('gpu-screen-recorder')
    if not gsr or not shutil.which('ffmpeg'):
        raise ValueError('GPU Screen Recorder와 FFmpeg가 필요합니다')
    # KMS uses its packaged helper's file capability. Let the user service manager
    # start the capture unit; the ordinary network daemon keeps NoNewPrivileges.
    command = ['systemd-run', '--user', '--quiet', '--wait', '--pipe', '--collect', '--unit', CAPTURE_UNIT,
               '--property=BindsTo=yuru-yeelight.service', '--property=After=yuru-yeelight.service',
               '--property=TimeoutStopSec=2s', '--property=KillSignal=SIGINT']
    command += [f'--setenv={key}={value}' for key, value in environment.items()]
    command += [gsr, '-w', output, '-f', '10', '-s', f'{width}x{height}', '-c', 'mpegts', '-k', 'h264',
                '-q', 'medium', '-keyint', '1', '-fm', 'cfr', '-df', 'no', '-cursor', 'no',
                '-ffmpeg-opts', 'flush_packets=1', '-v', 'no', '-o', '/dev/stdout']
    source = decoder = None
    try:
        source = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        decoder = subprocess.Popen(
            ['ffmpeg', '-nostdin', '-loglevel', 'error', '-probesize', '16384', '-analyzeduration', '60000',
             '-fflags', 'nobuffer', '-threads', '1', '-flags', 'low_delay', '-i', 'pipe:0', '-an',
             '-vf', f'scale={width}:{height}', '-pix_fmt', 'rgb24', '-fps_mode', 'passthrough',
             '-f', 'rawvideo', 'pipe:1'], stdin=source.stdout, stdout=subprocess.PIPE, bufsize=0)
        source.stdout.close()
        fd = decoder.stdout.fileno()
        buf = bytearray()
        wanted = width * height * 3

        def frame(timeout):
            deadline = time.monotonic() + timeout
            while len(buf) < wanted:
                if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                    raise TimeoutError('대상 출력의 다음 화면을 받지 못했습니다')
                part = os.read(fd, wanted - len(buf))
                if not part:
                    raise OSError('화면 캡처가 종료됐습니다')
                buf.extend(part)
            out = bytes(buf)
            buf.clear()
            return out
        yield frame
    finally:
        if source:
            try:
                subprocess.run(['systemctl', '--user', 'stop', CAPTURE_UNIT], capture_output=True, timeout=4)
            except (OSError, subprocess.TimeoutExpired):
                pass
        terminate(source)
        terminate(decoder)
        for proc in (source, decoder):
            if proc and proc.stdout:
                proc.stdout.close()


LUT = [x / 255 / 12.92 if x / 255 <= .04045 else ((x / 255 + .055) / 1.055)**2.4 for x in range(256)]
GSR_HDR_LUT = [(x / 255)**2.2 for x in range(256)]


def foreground_tiles(tiles, exposure):
    """Find a broad picture surrounded by light, neutral page chrome."""
    rows, columns = 5, 8
    rim = {i for i in range(len(tiles))
           if i // columns in (0, rows - 1) or i % columns in (0, columns - 1)}
    white = {i for i, (_, (luminance, *rgb)) in enumerate(tiles)
             if luminance >= .60 * exposure and min(rgb) >= .84 * max(rgb)}
    if len(white & rim) < len(rim) / 2:
        return tiles

    # A contrast region has to be connected and substantial. Small dark controls
    # on a white page should still leave the normal full-screen lighting in effect.
    remaining = set(range(len(tiles))) - white
    regions = []
    while remaining:
        seed = remaining.pop()
        region = [seed]
        for i in region:
            row, column = divmod(i, columns)
            for y, x in ((row - 1, column), (row + 1, column), (row, column - 1), (row, column + 1)):
                neighbor = y * columns + x
                if 0 <= y < rows and 0 <= x < columns and neighbor in remaining:
                    remaining.remove(neighbor)
                    region.append(neighbor)
        if len(region) >= 5:
            regions.append((sum(tiles[i][0] for i in region), region))
    if regions:
        weight, picture = max(regions, key=lambda item: item[0])
        if weight >= .18 * sum(weight for weight, _ in tiles):
            return [tiles[i] for i in picture]
    return tiles


def scene(frame, hdr_white=None, ambient_white=180):
    from PIL import Image
    image = Image.frombytes('RGB', SIZE, frame).resize((56, 25), Image.Resampling.BOX)
    # GSR's HDR->SDR path encodes pow(display nits / compositor SDR white, 1/2.2)
    # below its highlight knee. Restore the brightness scale in linear space
    # before applying the lamp's independent room-light exposure. This does
    # not try to undo the recording's clipped or compressed highlights.
    exposure = 1.0 if hdr_white is None else hdr_white / ambient_white
    decode = LUT if hdr_white is None else [value * exposure for value in GSR_HDR_LUT]
    tiles = []
    for row in range(5):
        for column in range(8):
            weight = (1 if row in (1, 2) else .5 if row in (0, 3) else .2) * (1 if 1 <= column <= 6 else .35)
            pixels = []
            for y in range(row * 5, row * 5 + 5):
                for x in range(column * 7, column * 7 + 7):
                    r, g, b = (decode[k] for k in image.getpixel((x, y)))
                    pixels.append((.2126*r + .7152*g + .0722*b, r, g, b))
            core = sorted(pixels)[7:27]  # Discard tiny HUD/flare highlights and deepest local blacks.
            tiles.append((weight, tuple(sum(p[k] for p in core) / len(core) for k in range(4))))
    ordered = sorted(foreground_tiles(tiles, exposure), key=lambda tile: tile[1][0])
    total = sum(w for w, _ in ordered)

    def percentile(fraction):
        threshold = fraction * total
        for weight, values in ordered:
            threshold -= weight
            if threshold <= 0:
                return values[0]
        return ordered[-1][1][0]

    base, highlight = percentile(.70), percentile(.86)
    # A broad illuminated canopy or horizon can still be a minority of a
    # dark cockpit. Give it a vote without following one flare or HUD pixel.
    light = max(base, .52 * highlight)
    level = min(1, max(0, (light - .006) / .19))**.63
    if light <= .006:
        return (.83, .83, .83), 0
    selected = [(w, p) for w, p in ordered if p[0] >= max(.006, light*.40)]
    rgb = [sum(w * min(1, 4*p[0]+.1) * p[k] / max(.001, max(p[1:])) for w, p in selected) for k in (1, 2, 3)]
    top = max(rgb)
    rgb = [v / top if top else .66 for v in rgb]
    return tuple(v * 12.92 if v <= .0031308 else 1.055 * v**(1/2.4) - .055 for v in rgb), level


class Lamp:
    def __init__(self, manager, device, limits, resolve_peer=None):
        self.manager, self.device = manager, device
        self.mac, self.address = device.mac, device.address
        self.cap, self.saturation, self.decay = limits
        self.sequence = 0
        self.rgb, self.brightness = None, 1
        self.filtered_color, self.filtered_level = (.83,) * 3, 1.
        self.music = None
        self.resolve_peer = resolve_peer

    @contextmanager
    def control(self):
        if self.resolve_peer is not None and self.resolve_peer(self.mac) != self.address[0]:
            raise ConnectionError('조명의 주소가 바뀌어 LAN 재검색을 기다립니다')
        with socket.create_connection(self.address, 2) as connection:
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            yield connection

    def send(self, connection, method, params):
        self.sequence += 1
        connection.sendall((json.dumps(dict(id=self.sequence, method=method, params=params)) + '\r\n').encode())
        return self.sequence

    def lan(self, connection, method, params):
        with self.manager.lock:
            if not self.manager.allow_send(self.device, time.monotonic()):
                raise ValueError('조명 일반 요청 한도에 도달했습니다')
        return self.send(connection, method, params)

    @staticmethod
    def replies(connection, buffer):
        data = connection.recv(8192)
        if not data:
            raise OSError('조명 LAN 연결이 종료됐습니다')
        buffer.extend(data)
        if len(buffer) > 16384:
            raise ValueError('잘못된 조명 LAN 응답')
        while (end := buffer.find(b'\n')) != -1:
            line = bytes(buffer[:end])
            del buffer[:end + 1]
            row = json.loads(line)
            if isinstance(row, dict):
                yield row

    def rpc(self, connection, method, params):
        own = {self.lan(connection, method, params)}
        start = time.monotonic()
        nudge, end = start + .35, start + 2.7
        buffer = bytearray()
        while (now := time.monotonic()) < end:
            if now >= nudge:
                probe = self.lan(connection, 'get_prop', list(FIELDS))
                if method == 'get_prop':
                    own.add(probe)
                nudge = now + 1
            if not select.select([connection], [], [], max(0, min(nudge, end) - now))[0]:
                continue
            for row in self.replies(connection, buffer):
                if row.get('id') in own:
                    if 'error' in row:
                        raise ValueError(f'{method}: {row["error"]}')
                    return row['result']
        raise TimeoutError(f'{method} 응답 없음')

    def read(self, connection):
        values = self.rpc(connection, 'get_prop', list(FIELDS))
        return checked_state(dict(zip(FIELDS, values, strict=True)))

    def write(self, connection, method, params):
        if self.rpc(connection, method, params) != ['ok']:
            raise ValueError(f'{method} 적용 확인 실패')

    def prime(self, remember):
        with self.control() as lan:
            state = self.read(lan)
            if state['power'] != 'on' or state['music_on'] != '0':
                raise ValueError('켜져 있고 일반 제어 중인 조명만 동기화할 수 있습니다')
            remember(self.mac, state)
            self.write(lan, 'set_bright', [1, 'smooth', 180])
            if self.read(lan)['bright'] != '1':
                raise ValueError('초기 밝기 제한을 확인하지 못했습니다')

    def attach(self, listener, host, port, keep_running):
        with self.control() as lan:
            key = self.lan(lan, 'set_music', [1, host, port])
            start, did_nudge = time.monotonic(), False
            buffer = bytearray()
            while time.monotonic() - start < 3.5 and keep_running():
                if not did_nudge and time.monotonic() - start >= .5:
                    self.lan(lan, 'get_prop', ['music_on', 'power'])
                    did_nudge = True
                readable = select.select([listener, lan], [], [], .12)[0]
                if listener in readable:
                    conn, addr = listener.accept()
                    if addr[0] == self.address[0]:
                        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        conn.settimeout(.25)
                        self.music = conn
                        return
                    conn.close()
                if lan in readable:
                    for row in self.replies(lan, buffer):
                        if row.get('id') == key and 'error' in row:
                            raise ValueError(f'Music Mode: {row["error"]}')
            if keep_running():
                raise TimeoutError('Music Mode 역연결 없음')

    def render(self, frame, elapsed):
        color, light = frame
        target = 1 + (self.cap - 1) * light
        gain = 1 - math.exp(-elapsed / (.23 if target >= self.filtered_level else self.decay))
        resting = (1 - self.saturation) * .83
        self.filtered_color = tuple(old + (resting + new*self.saturation - old)*gain
                                    for old, new in zip(self.filtered_color, color))
        self.filtered_level += (target - self.filtered_level) * gain
        rgb = sum(round(val*255) << shift for val, shift in zip(self.filtered_color, (16, 8, 0)))
        bright = max(1, min(self.cap, round(self.filtered_level)))
        # A lamp can miss one of two adjacent writes. Verify the initial floor first,
        # then put brightness and color on separate ticks throughout Music Mode.
        if bright != self.brightness:
            self.send(self.music, 'set_bright', [bright, 'smooth', 240])
            self.brightness = bright
        elif rgb != self.rgb:
            self.send(self.music, 'set_rgb', [rgb, 'smooth', 180])
            self.rgb = rgb

    def close(self):
        if self.music:
            self.music.close()
            self.music = None

    def restore(self, original):
        with self.control() as lan:
            actual = self.read(lan)
            if actual['music_on'] == '1':
                self.write(lan, 'set_music', [0])
            if actual['power'] != original['power']:
                # An explicit external power-off must not be undone automatically.
                if actual['power'] == 'off':
                    return self.read(lan)
                self.write(lan, 'set_power', ['off', 'smooth', 180])
            if actual['rgb'] != original['rgb']:
                self.write(lan, 'set_rgb', [int(original['rgb']), 'smooth', 180])
            if original['color_mode'] == '2' and (actual['color_mode'] != '2' or actual['ct'] != original['ct']
                                                  or actual['rgb'] != original['rgb']):
                self.write(lan, 'set_ct_abx', [int(original['ct']), 'smooth', 180])
            elif original['color_mode'] == '3' and (actual['color_mode'] != '3' or actual['hue'] != original['hue']
                                                    or actual['sat'] != original['sat'] or actual['rgb'] != original['rgb']):
                self.write(lan, 'set_hsv', [int(original['hue']), int(original['sat']), 'smooth', 180])
            if actual['bright'] != original['bright']:
                self.write(lan, 'set_bright', [int(original['bright']), 'smooth', 240])
            check = self.read(lan)
            keys = ['power', 'bright', 'color_mode', 'music_on']
            keys += {'1': ['rgb'], '2': ['ct', 'rgb'], '3': ['hue', 'sat']}[original['color_mode']]
            if any(check[k] != original[k] for k in keys):
                raise ValueError('이전 조명 상태와 복원 결과가 다릅니다')
            return check


def checked_state(state):
    if set(state) != set(FIELDS):
        raise ValueError('조명 상태가 불완전합니다')
    state = {k: str(v) for k, v in state.items()}
    if (state['power'] not in ('on', 'off') or state['music_on'] not in ('0', '1')
            or state['color_mode'] not in ('1', '2', '3')):
        raise ValueError('조명 제어 상태를 읽을 수 없습니다')
    for key, low, high in (('bright', 1, 100), ('ct', 1700, 6500), ('rgb', 0, 16777215),
                           ('hue', 0, 359), ('sat', 0, 100)):
        try:
            valid = low <= int(state[key]) <= high
        except ValueError:
            valid = False
        if not valid and (key in ('bright', 'rgb') or key == 'ct' and state['color_mode'] == '2'
                          or key in ('hue', 'sat') and state['color_mode'] == '3'):
            raise ValueError(f'이전 조명 {key} 값을 안전하게 저장할 수 없습니다')
    return state


class Ambient(threading.Thread):
    """Reserve lamps while capturing the configured output and restore them on release."""
    def __init__(self, manager, profile_path=None):
        super().__init__(name='yeelight-ambient', daemon=True)
        self.manager = manager
        self.event = threading.Event()
        self.occupied = set()
        self.commands = deque()
        self.key = self.manual = None
        self.change = 0
        self.phase, self.error = 'off', None
        self.profile = None
        self.profile_error = None
        self.enabled_path = manager.state_path.with_name('ambient-enabled.json')
        self.journal = manager.state_path.with_name('ambient-restore.json')
        self.saved = {}
        self.enabled = False
        try:
            if profile_path is None:
                profile_path = (Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config')))
                                / 'yuru-yeelight/ambient.json')
            self.profile = Profile.read(profile_path)
            self.focus = Focus(self.profile)
            try:
                self.enabled = json.loads(self.enabled_path.read_text()).get('enabled') is True
            except FileNotFoundError:
                pass
            try:
                self.saved = {k: checked_state(v) for k, v in json.loads(self.journal.read_text()).items()
                              if k in self.profile.lamps}
            except FileNotFoundError:
                pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.profile_error = f'화면 동기화 설정 읽기 실패: {exc}'
            self.phase, self.error = 'error', self.profile_error

    def status(self):
        return dict(available=True, enabled=self.enabled, phase=self.phase, error=self.error,
                    leased=len(self.occupied))

    def set_enabled(self, value):
        if type(value) is not bool:
            raise ValueError('화면 동기화 설정값이 잘못됐습니다')
        if self.profile_error:
            raise ValueError(self.profile_error)
        atomic_json(self.enabled_path, {'enabled': value})
        if value != self.enabled:
            self.change += 1
        self.enabled = value
        self.manual = None
        if self.phase not in ('active', 'starting', 'restoring'):
            self.phase = 'waiting' if value else 'off'
            self.error = None
        self.event.set()

    def defer_manual(self, data):
        target = data['id']
        mac = self.manager.devices[target].mac if target != 'all' else None
        if not self.occupied or target != 'all' and mac not in self.occupied:
            return False
        if data['action'] == 'command':
            validate_command(data.get('method'), data.get('params'))
        elif type(data.get('delta')) is not int or data['delta'] not in (-5, 5):
            raise ValueError('잘못된 밝기 변경값')
        if len(self.commands) == 24:
            raise ValueError('조명 복원 중입니다. 잠시 후 다시 조절해 주세요')
        if self.profile.application is None and self.enabled:
            self.set_enabled(False)
        self.commands.append(data)
        self.manual = self.key
        self.event.set()
        return True

    def set_phase(self, value, error=None):
        with self.manager.lock:
            self.phase, self.error = value, error

    def keep_running(self, focus, change):
        with self.manager.lock:
            return (not self.manager.stop.is_set() and self.enabled and self.manual != focus
                    and self.change == change)

    def remember(self, mac, state):
        with self.manager.lock:
            saved = {**self.saved, mac: state}
            atomic_json(self.journal, saved)
            self.saved = saved

    def forget(self, mac):
        with self.manager.lock:
            saved = {k: v for k, v in self.saved.items() if k != mac}
            if saved:
                atomic_json(self.journal, saved)
            else:
                self.journal.unlink(missing_ok=True)
            self.saved = saved

    def reserve(self, peers, recovering=False):
        with self.manager.lock:
            lamps = []
            for d in self.manager.devices.values():
                if not d.mac or d.mac not in self.profile.lamps or peers.get(d.mac) != d.address[0]:
                    continue
                if recovering != (d.mac in self.saved):
                    continue
                if not recovering and (d.confirmed_power() == 'off' or len(d.sent) > 27
                                       or len(self.manager.sent) > 85):
                    continue
                # Some lamps need a second LAN read on the same socket. A stale
                # cached status is OK only because prime queries and verifies a
                # fresh snapshot before writing anything, on a MAC-verified peer.
                if not d.lease(snapshot=True):
                    continue
                lamp = Lamp(self.manager, d, self.profile.lamps[d.mac],
                            resolve_peer=lambda mac: self.profile.network()[1].get(mac))
                self.occupied.add(lamp.mac)
                lamps.append(lamp)
            return lamps

    def release(self, lamps):
        if not lamps:
            return
        self.set_phase('restoring')
        for lamp in lamps:
            lamp.close()

        def restore(lamp):
            try:
                if lamp.mac in self.saved:
                    state = lamp.restore(self.saved[lamp.mac])
                    self.forget(lamp.mac)
                    return state
                with lamp.control() as lan:
                    return lamp.read(lan)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                LOG.warning('Ambient restore: %s', exc)
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            states = list(pool.map(restore, lamps))
        with self.manager.lock:
            for lamp, state in zip(lamps, states):
                lamp.device.release(state, lamp.address)
                self.occupied.discard(lamp.mac)
            while not self.occupied and self.commands:
                data = self.commands.popleft()
                try:
                    failed = set(self.saved)
                    if failed and (data['id'] == 'all' or self.manager.devices[data['id']].mac in failed):
                        raise ValueError('일부 조명 복원이 아직 끝나지 않아 조작을 보낼 수 없습니다')
                    self.manager.dispatch(data, resumed=True)
                except (KeyError, ValueError) as exc:
                    self.error = str(exc)

    def live(self, key, change, host, peers):
        lamps = []
        self.set_phase('starting')
        try:
            with capture(key[0], self.focus.env) as next_frame, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((host, self.profile.port))
                listener.listen(8)
                frame = next_frame(5)
                if not self.keep_running(key, change) or self.focus.current() != key:
                    return
                lamps = self.reserve(peers)
                if not lamps:
                    self.set_phase('waiting')
                    return
                active = []
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [(lamp, pool.submit(lamp.prime, self.remember)) for lamp in lamps]
                    for lamp, future in futures:
                        try:
                            future.result()
                            if self.keep_running(key, change):
                                lamp.attach(listener, host, self.profile.port, lambda: self.keep_running(key, change))
                            if lamp.music:
                                active.append(lamp)
                        except (OSError, ValueError, KeyError, TypeError) as exc:
                            LOG.warning('Ambient start: %s', exc)
                failed = [lamp for lamp in lamps if lamp not in active]
                self.release(failed)
                lamps = active
                if not active:
                    if self.keep_running(key, change):
                        self.set_phase('error', '조명과 Music Mode 연결을 열지 못했습니다')
                    return
                error = '일부 조명과 Music Mode 연결을 열지 못했습니다' if failed else None
                self.set_phase('active', error)
                last = due = time.monotonic()
                count = 0
                while self.keep_running(key, change):
                    frame = next_frame(1.8)
                    now = time.monotonic()
                    if now >= due:
                        if self.focus.current() != key:
                            break
                        due = now + .4
                    # The encoder has buffered old frames during the handshake.
                    # Drain them without sending light commands faster than 10 Hz.
                    elapsed = now - last
                    if elapsed < .085:
                        continue
                    last = now
                    count += 1
                    color = scene(frame, key[2], self.profile.hdr_ambient_white)
                    for lamp in active[:]:
                        try:
                            lamp.render(color, min(.3, elapsed))
                            if select.select([lamp.music], [], [], 0)[0] and not lamp.music.recv(4096):
                                raise ConnectionError('Music Mode 연결이 끊겼습니다')
                        except OSError:
                            active.remove(lamp)
                            self.release([lamp])
                            self.set_phase('active' if active else 'error', '조명 연결이 끊겨 복원했습니다')
                    if not active:
                        break
                LOG.info('Ambient processed %d frames', count)
        finally:
            self.release(lamps)

    def run(self):
        if self.profile_error:
            return
        retry_at = -1.
        while not self.manager.stop.is_set():
            try:
                if self.saved:
                    _, peers = self.profile.network()
                    self.release(self.reserve(peers, recovering=True))
                    if self.saved:
                        self.set_phase('restoring', '연결이 돌아오면 이전 조명 상태를 복원합니다')
                        self.event.wait(2)
                        self.event.clear()
                        continue
                key = self.focus.current() if self.enabled else None
                with self.manager.lock:
                    if key != self.key:
                        self.manual = None
                        self.key = key
                        retry_at = -1.
                    change, manually_held = self.change, key is not None and self.manual == key
                if key is None or manually_held:
                    self.set_phase('manual' if manually_held else 'waiting' if self.enabled else 'off')
                elif time.monotonic() >= retry_at:
                    host, peers = self.profile.network()
                    self.live(key, change, host, peers)
                    retry_at = time.monotonic() + 2
                else:
                    # Recheck focus while backing off so the next focus doesn't inherit a failure.
                    if self.phase in ('active', 'starting', 'restoring'):
                        self.set_phase('waiting')
            except (OSError, ValueError, KeyError, TypeError, ImportError, subprocess.SubprocessError) as exc:
                LOG.warning('Ambient: %s', exc)
                self.set_phase('error', str(exc))
                retry_at = time.monotonic() + 4
            self.event.wait(.35)
            self.event.clear()
