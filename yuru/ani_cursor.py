#!/usr/bin/env python3
"""Install Windows .ani cursors as a local Xcursor theme, enlarged to match Adwaita.

Artwork is never part of this repository: pass the author's downloaded ZIP.
"""
import argparse
import os
from pathlib import Path
import shutil
import struct
import tempfile
import zipfile

# The source arrow is 8x14 px; Adwaita's at size 24 is 12x20. Scaling by 3/2
# matches it, while the nominal size keeps inherited shapes at their usual 24 px.
SCALE = 3, 2
NOMINAL = 24

# Source number -> cursor names. Other shapes are inherited from the parent theme.
ROLES = {
    1: 'default left_ptr arrow top_left_arrow',
    2: 'progress left_ptr_watch half-busy 00000000000000020006000e7e9ffc3f '
       '08e8e1c95fe2fc01f976f1e063a24ccd 3ecb610c1bf2410f44200f48c40d3599',
    3: 'wait watch',
    4: 'text xterm ibeam',
    5: 'pointer hand1 hand2 pointing_hand 9d800788f1b08800ae810202380a0822 '
       'e29285e634086352946a0e7090d73106',
    6: 'help question_arrow whats_this 5c6cd98b3f3ebcb1f9c7f1c204630408 '
       'd9ce0ab605698f320427677b458ad60b',
}


def chunks(data, start, end):
    while start + 8 <= end:
        name, size = struct.unpack_from('<4sI', data, start)
        body = start + 8
        if body + size > end:
            raise ValueError('Truncated RIFF chunk')
        if name == b'LIST':
            yield from chunks(data, body + 4, body + size)
        else:
            yield name, data[body:body + size]
        start = body + size + (size & 1)


def decode_icon(data):
    """Return width, height, hotspot and ARGB pixels of an 8-bit CUR image."""
    _, kind, count = struct.unpack_from('<HHH', data)
    if (kind, count) != (2, 1):
        raise ValueError('Expected one cursor image per frame')
    hot_x, hot_y, _, offset = struct.unpack_from('<HHII', data, 10)
    header, width, double, _, bpp, compression = struct.unpack_from('<IiiHHI', data, offset)
    height = double // 2
    if bpp != 8 or compression or not (0 < width <= 256 and 0 < height <= 256):
        raise ValueError('Only uncompressed 8-bit cursors are supported')
    colors = struct.unpack_from('<I', data, offset + 32)[0] or 256
    palette = struct.unpack_from(f'<{colors}I', data, offset + header)
    xor = offset + header + colors * 4
    xor_stride, and_stride = (width + 3) // 4 * 4, (width + 31) // 32 * 4
    mask = xor + xor_stride * height
    pixels = []
    for y in reversed(range(height)):
        for x in range(width):
            clear = data[mask + y * and_stride + x // 8] >> (7 - x % 8) & 1
            color = palette[data[xor + y * xor_stride + x]] & 0xffffff
            pixels.append(0 if clear else 0xff000000 | color)
    return width, height, hot_x, hot_y, pixels


def decode_ani(data):
    """Return (image, milliseconds) steps in playback order."""
    if data[:4] != b'RIFF' or data[8:12] != b'ACON':
        raise ValueError('Not an ANI file')
    found, icons = {}, []
    for name, body in chunks(data, 12, len(data)):
        if name == b'icon':
            icons.append(decode_icon(body))
        else:
            found[name] = body
    _, _, steps, _, _, _, _, rate, _ = struct.unpack_from('<9I', found[b'anih'])
    table = lambda key, default: (struct.unpack_from(f'<{steps}I', found[key])
                                  if key in found else default)
    order = table(b'seq ', range(steps))
    rates = table(b'rate', [rate] * steps)
    # ANI durations are jiffies of 1/60 second.
    return [(icons[i], round(r * 1000 / 60)) for i, r in zip(order, rates)]


def enlarge(image, up, down):
    """Area-average a nearest-neighbour upscale, keeping premultiplied alpha."""
    width, height, hot_x, hot_y, pixels = image
    if width * up % down or height * up % down:
        raise ValueError('Scaled cursor size must be whole pixels')
    new_width, new_height = width * up // down, height * up // down
    result = []
    for y in range(new_height):
        for x in range(new_width):
            block = [pixels[(y * down + j) // up * width + (x * down + i) // up]
                     for j in range(down) for i in range(down)]
            result.append(sum(round(sum(p >> shift & 255 for p in block) / len(block)) << shift
                              for shift in (0, 8, 16, 24)))
    return new_width, new_height, hot_x * up // down, hot_y * up // down, result


def encode_xcursor(steps):
    steps = [(enlarge(image, *SCALE), delay) for image, delay in steps]
    images = [struct.pack('<9I', 36, 0xfffd0002, NOMINAL, 1, w, h, x, y, delay)
              + struct.pack(f'<{w * h}I', *pixels) for (w, h, x, y, pixels), delay in steps]
    position = 16 + 12 * len(images)
    table = b''
    for image in images:
        table += struct.pack('<3I', 0xfffd0002, NOMINAL, position)
        position += len(image)
    return struct.pack('<4s3I', b'Xcur', 16, 0x10000, len(images)) + table + b''.join(images)


def install(archive, character, theme, parent, icons):
    source = {Path(n.replace('\\', '/')).name: n for n in archive.namelist()}
    built = {n: encode_xcursor(decode_ani(archive.read(source[f'{character}-{n}.ani']))) for n in ROLES}
    icons.mkdir(parents=True, exist_ok=True)
    target = icons / theme
    if target.exists() and not (target / '.ani-cursor').exists():
        raise RuntimeError(f'Not managed by this script: {target}')
    work = Path(tempfile.mkdtemp(prefix=f'.{theme}-', dir=icons))
    try:
        work.chmod(0o755)
        (work / 'cursors').mkdir()
        for number, names in ROLES.items():
            first, *aliases = names.split()
            (work / 'cursors' / first).write_bytes(built[number])
            for alias in aliases:
                (work / 'cursors' / alias).symlink_to(first)
        (work / 'index.theme').write_text(f'[Icon Theme]\nName={theme}\nInherits={parent}\n')
        (work / '.ani-cursor').touch()
        if target.exists():
            shutil.rmtree(target)
        os.rename(work, target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('zip', type=Path)
    parser.add_argument('--character', default='rin')
    parser.add_argument('--theme', default='Shimarin-Cursors')
    parser.add_argument('--parent', default='Adwaita')
    parser.add_argument('--icons', type=Path, default=Path.home() / '.local/share/icons')
    args = parser.parse_args()
    with zipfile.ZipFile(args.zip) as archive:
        print(install(archive, args.character, args.theme, args.parent, args.icons))
