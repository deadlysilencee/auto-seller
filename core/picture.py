"""Draws item thumbnails with colored half blocks, which work in any terminal with 24-bit color."""
import struct
import zlib

MAX_SIDE = 1024


def decode_png(data):
    """Return (width, height, rows of (r, g, b, a) tuples) for the PNG kinds Roblox serves."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Not a PNG file")
    header, compressed, position = None, b"", 8
    while position + 8 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, position)
        chunk = data[position + 8:position + 8 + length]
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"IDAT":
            compressed += chunk
        position += length + 12
    if header is None:
        raise ValueError("Missing PNG header")
    width, height, depth, color, _, _, interlaced = header
    if depth != 8 or color not in (2, 6) or interlaced or not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise ValueError("Unsupported PNG format")

    size = 4 if color == 6 else 3
    stride = width * size
    expected = (stride + 1) * height
    raw = zlib.decompressobj().decompress(compressed, expected)
    if len(raw) != expected:
        raise ValueError("Incomplete PNG data")
    rows, above = [], bytearray(stride)
    for start in range(0, expected, stride + 1):
        kind, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        for index in range(stride):
            left = line[index - size] if index >= size else 0
            up = above[index]
            if kind == 1:
                predicted = left
            elif kind == 2:
                predicted = up
            elif kind == 3:
                predicted = (left + up) // 2
            elif kind == 4:
                corner = above[index - size] if index >= size else 0
                predicted = min((left, up, corner), key=lambda value: abs(left + up - corner - value))
            else:
                break
            line[index] = (line[index] + predicted) & 255
        rows.append([(*line[index:index + 3], line[index + 3] if size == 4 else 255)
                     for index in range(0, stride, size)])
        above = line
    return width, height, rows


def _shrink(width, height, rows, columns, lines):
    """Average the picture down to fit columns x lines pixels. Transparent pixels become None."""
    visible = [(x, y) for y, row in enumerate(rows) for x, pixel in enumerate(row) if pixel[3] > 127]
    if not visible:
        return [[None] * columns for _ in range(lines)]
    # Roblox leaves wide transparent margins, so zoom in on the item itself.
    left, right = min(x for x, _ in visible), max(x for x, _ in visible) + 1
    top, bottom = min(y for _, y in visible), max(y for _, y in visible) + 1
    scale = max((right - left) / columns, (bottom - top) / lines)
    left -= (columns * scale - (right - left)) / 2
    top -= (lines * scale - (bottom - top)) / 2

    def average(column, line):
        x1, y1 = left + column * scale, top + line * scale
        xs = range(max(0, int(x1)), min(width, max(int(x1) + 1, int(x1 + scale))))
        ys = range(max(0, int(y1)), min(height, max(int(y1) + 1, int(y1 + scale))))
        pixels = [rows[y][x] for y in ys for x in xs]
        weight = sum(pixel[3] for pixel in pixels)
        if not pixels or weight < 127 * len(pixels):
            return None
        return tuple(round(sum(pixel[part] * pixel[3] for pixel in pixels) / weight) for part in range(3))

    return [[average(column, line) for column in range(columns)] for line in range(lines)]


def render(data, columns, lines):
    """Turn PNG bytes into `lines` console lines of (text, style) parts, `columns` cells wide."""
    # One cell shows two pixels: the upper half block takes the text color, the rest is background.
    pixels = _shrink(*decode_png(data), columns, lines * 2)
    picture = []
    for upper, lower in zip(pixels[::2], pixels[1::2]):
        parts = []
        for top, bottom in zip(upper, lower):
            if top and bottom:
                cell = "▀", "\x1b[38;2;{};{};{};48;2;{};{};{}m".format(*top, *bottom)
            elif top or bottom:
                cell = "▀" if top else "▄", "\x1b[38;2;{};{};{}m".format(*(top or bottom))
            else:
                cell = " ", ""
            if parts and parts[-1][1] == cell[1]:
                parts[-1] = (parts[-1][0] + cell[0], cell[1])
            else:
                parts.append(cell)
        picture.append(parts)
    return picture
