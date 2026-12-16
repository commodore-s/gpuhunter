"""Draws the GPU Hunter icon (a green crosshair on a dark rounded square) and writes
assets/icon.ico (16-256 px) plus assets/icon.png. Pure stdlib - no Pillow.

    .venv\\Scripts\\python.exe tools\\make_icon.py
"""
import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / 'assets'
SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]
SUPERSAMPLE = 4

BG_TOP = (30, 41, 59)       # slate-800
BG_BOTTOM = (11, 18, 32)
EDGE = (51, 65, 85)         # faint rim so it shows on dark taskbars
GREEN = (74, 222, 128)      # same green the app uses for "in stock"


def coverage_rounded_rect(x, y, s, radius):
    """Signed distance (px) from the rounded-square edge; negative = inside."""
    half = s / 2
    qx, qy = abs(x - half) - (half - radius), abs(y - half) - (half - radius)
    outside = math.hypot(max(qx, 0), max(qy, 0))
    return outside + min(max(qx, qy), 0) - radius


def draw(size):
    s = size
    c = s / 2
    # Line weights scale with size but never drop below ~1.3 px, so 16 px stays crisp.
    w = max(s * 0.075, 1.35)
    ring_r = s * 0.29
    tick_in, tick_out = s * 0.13, s * 0.44
    dot_r = max(s * 0.055, 1.0)
    radius = s * 0.22
    rim = max(s * 0.02, 0.6)

    px = bytearray()
    n = SUPERSAMPLE
    for py in range(s):
        for pxl in range(s):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sy in range(n):
                for sx in range(n):
                    x = pxl + (sx + 0.5) / n
                    y = py + (sy + 0.5) / n
                    d_bg = coverage_rounded_rect(x, y, s, radius)
                    if d_bg > 0:
                        continue  # transparent corner
                    t = y / s
                    col = [BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t for i in range(3)]
                    if d_bg > -rim:
                        col = list(EDGE)
                    dx, dy = x - c, y - c
                    r = math.hypot(dx, dy)
                    on_ring = abs(r - ring_r) <= w / 2
                    # Four ticks along the axes, from inside the ring to near the edge.
                    on_tick = ((abs(dx) <= w / 2 and tick_in <= abs(dy) <= tick_out) or
                               (abs(dy) <= w / 2 and tick_in <= abs(dx) <= tick_out))
                    on_dot = r <= dot_r
                    if on_ring or on_tick or on_dot:
                        col = list(GREEN)
                    acc[0] += col[0]; acc[1] += col[1]; acc[2] += col[2]; acc[3] += 255
            k = n * n
            a = acc[3] / k
            if a:
                px += bytes((round(acc[0] / (acc[3] / 255)), round(acc[1] / (acc[3] / 255)),
                             round(acc[2] / (acc[3] / 255)), round(a)))
            else:
                px += b'\0\0\0\0'
    return bytes(px)  # RGBA, top-down


def png(size, rgba):
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)
    rows = b''.join(b'\0' + rgba[y * size * 4:(y + 1) * size * 4] for y in range(size))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', size, size, 8, 6, 0, 0, 0)) +
            chunk(b'IDAT', zlib.compress(rows, 9)) + chunk(b'IEND', b''))


def dib(size, rgba):
    """Classic BMP icon entry (32-bit BGRA, bottom-up, plus AND mask) - read by every
    Windows API, unlike PNG entries which some older code paths reject below 256 px."""
    header = struct.pack('<IiiHHIIiiII', 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    pixels = bytearray()
    for y in reversed(range(size)):
        for x in range(size):
            r, g, b, a = rgba[(y * size + x) * 4:(y * size + x) * 4 + 4]
            pixels += bytes((b, g, r, a))
    mask_row = ((size + 31) // 32) * 4
    mask = bytearray()
    for y in reversed(range(size)):
        row = bytearray(mask_row)
        for x in range(size):
            if rgba[(y * size + x) * 4 + 3] == 0:
                row[x // 8] |= 0x80 >> (x % 8)
        mask += row
    return header + bytes(pixels) + bytes(mask)


def main():
    OUT.mkdir(exist_ok=True)
    images = {s: draw(s) for s in SIZES}
    entries = [(s, png(s, images[s]) if s >= 256 else dib(s, images[s])) for s in SIZES]
    offset = 6 + 16 * len(entries)
    head, body = struct.pack('<HHH', 0, 1, len(entries)), b''
    for s, data in entries:
        head += struct.pack('<BBBBHHII', s % 256, s % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
        body += data
    (OUT / 'icon.ico').write_bytes(head + body)
    (OUT / 'icon.png').write_bytes(png(256, images[256]))
    print(f"wrote {OUT / 'icon.ico'} ({len(head + body):,} bytes, sizes {SIZES})")


if __name__ == '__main__':
    main()
