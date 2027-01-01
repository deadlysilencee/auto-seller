"""Draws item thumbnails in the console: as real pixels where the terminal can show them, otherwise with block characters."""
import asyncio
import pickle
import re
import struct
import subprocess
import sys
import zlib
from collections import Counter
from itertools import accumulate
from pathlib import Path
from typing import NamedTuple

MAX_SIDE = 1024
# A Sixel picture has at most 256 colors. Each console row is a picture of its own, so that is enough for smooth shades.
SIXEL_COLORS = 256
REPEATS = re.compile(r"(.)\1{3,}")

# Block characters by the quarters they fill: 1 upper left, 2 upper right, 4 lower left, 8 lower right.
# The full block comes first, because the first of equally good ones is used.
BLOCKS = {15: "█", **dict(enumerate("▘▝▀▖▌▞▛▗▚▐▜▄▙▟", 1))}
# The fonts of the classic Windows console have only these.
BASIC_BLOCKS = {mask: BLOCKS[mask] for mask in (15, 3, 5, 10, 12)}


class Graphics(NamedTuple):
    """What a terminal with Sixel support says about itself."""
    cell_width: int
    cell_height: int
    background: tuple | None = None


class Pixels(NamedTuple):
    """One console row of a picture as Sixel data. It is drawn over the blank text of its part of the line."""
    data: str


def decode_png(data):
    """Return (width, height, bytes per pixel, rows of bytes) for the PNG kinds Roblox serves."""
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
        line = bytearray(raw[start + 1:start + 1 + stride])
        _undo_filter(raw[start], line, above, size)
        rows.append(line)
        above = line
    return width, height, size, rows


def _undo_filter(kind, line, above, size):
    """Restore a line that PNG stores as differences from its neighbors."""
    if kind == 1:
        for index in range(size, len(line)):
            line[index] = (line[index] + line[index - size]) & 255
    elif kind == 2:
        line[:] = bytes([(value + up) & 255 for value, up in zip(line, above)])
    elif kind == 3:
        for index, up in enumerate(above):
            line[index] = (line[index] + (((line[index - size] if index >= size else 0) + up) >> 1)) & 255
    elif kind == 4:
        for index in range(size):
            line[index] = (line[index] + above[index]) & 255
        for index in range(size, len(line)):
            left, up, corner = line[index - size], above[index], above[index - size]
            to_left, to_up, to_corner = abs(up - corner), abs(left - corner), abs(left + up - 2 * corner)
            line[index] = (line[index] + (left if to_left <= to_up and to_left <= to_corner
                                          else up if to_up <= to_corner else corner)) & 255


def _find_item(width, rows, size):
    """Return the (left, top, right, bottom) of what is visible, or None. Roblox leaves wide transparent margins."""
    if size == 3:
        return 0, 0, width, len(rows)
    visible = bytes(alpha > 127 for alpha in range(256))
    spans = [(number, span.find(1), span.rfind(1) + 1)
             for number, row in enumerate(rows) if 1 in (span := row[3::4].translate(visible))]
    if not spans:
        return None
    return min(left for _, left, _ in spans), spans[0][0], max(right for *_, right in spans), spans[-1][0] + 1


def _resize(width, rows, size, box, columns, lines, ratio):
    """Return lines x columns averaged (red, green, blue, opacity) pixels with the item in the middle.

    `ratio` is the height of an output pixel divided by its width.
    """
    left, top, right, bottom = box
    step = max((right - left) / columns, (bottom - top) / (lines * ratio))
    tall = step * ratio
    left -= (columns * step - (right - left)) / 2
    top -= (lines * tall - (bottom - top)) / 2
    edges = [min(width, max(0, left + column * step)) for column in range(columns + 1)]
    edges = [(int(edge), edge - int(edge)) for edge in edges]

    def squeeze(row):
        """Average a source row across, separately for each color and the opacity."""
        opacity = row[3::4] if size == 4 else b"\xff" * width
        planes = [[value * alpha for value, alpha in zip(row[part::size], opacity)] for part in range(3)]
        for plane in (*planes, list(opacity)):
            plane.append(0)
            # The sum up to an edge, minus the sum up to the previous one, covers parts of pixels exactly.
            sums = list(accumulate(plane, initial=0))
            marks = [sums[whole] + plane[whole] * part for whole, part in edges]
            yield [after - before for before, after in zip(marks, marks[1:])]

    squeezed = {}
    result = []
    for line in range(lines):
        start, end = max(0, top + line * tall), min(len(rows), top + (line + 1) * tall)
        totals = [[0] * columns for _ in range(4)]
        for number in range(int(start), min(len(rows), int(end) + 1)):
            share = min(end, number + 1) - max(start, number)
            if share <= 0:
                continue
            if number not in squeezed:
                squeezed[number] = list(squeeze(rows[number]))
            totals = [[total + value * share for total, value in zip(*pair)] for pair in zip(totals, squeezed[number])]
        area = step * tall * 255
        result.append([(red / alpha, green / alpha, blue / alpha, alpha / area) if alpha else (0, 0, 0, 0)
                       for red, green, blue, alpha in zip(*totals)])
    return result


# Real pixels

def _limit_colors(pixels):
    """Map every color to one of at most SIXEL_COLORS. Close colors share one, and rare ones give way first."""
    counts = Counter(color for row in pixels for color in row if color)
    if len(counts) <= SIXEL_COLORS:
        return {color: color for color in counts}

    def spread(box):
        ranges = [max(values) - min(values) for values in zip(*box)]
        widest = max(range(3), key=ranges.__getitem__)
        return ranges[widest] * sum(counts[color] for color in box) ** 0.5, widest

    scored = [(*spread(list(counts)), list(counts))]
    while len(scored) < SIXEL_COLORS:
        position = max(range(len(scored)), key=lambda index: scored[index][0])
        _, widest, box = scored.pop(position)
        box.sort(key=lambda color: color[widest])
        half = len(box) // 2
        scored += [(*spread(part), part) for part in (box[:half], box[half:])]
    mapping = {}
    for *_, box in scored:
        weight = sum(counts[color] for color in box)
        shared = tuple(round(sum(color[part] * counts[color] for color in box) / weight) for part in range(3))
        mapping.update(dict.fromkeys(box, shared))
    return mapping


def _encode_sixel(pixels):
    """Encode rows of (red, green, blue) percentages, or None for pixels that stay as they are."""
    width, mapping = len(pixels[0]), _limit_colors(pixels)
    registers = {color: number for number, color in enumerate(dict.fromkeys(mapping.values()))}
    numbers = {color: registers[shared] for color, shared in mapping.items()}
    bands = []
    to_text = bytes(63 + bits % 64 for bits in range(256))  # Each character stands for six pixels in a column.
    for start in range(0, len(pixels), 6):
        layers = {}
        for bit, row in enumerate(pixels[start:start + 6]):
            for x, color in enumerate(row):
                if color:
                    number = numbers[color]
                    if number not in layers:
                        layers[number] = bytearray(width)
                    layers[number][x] |= 1 << bit
        bands.append("$".join(
            f"#{number}" + REPEATS.sub(lambda run: f"!{len(run[0])}{run[1]}",
                                       layer.rstrip(b"\0").translate(to_text).decode())
            for number, layer in layers.items()))
    palette = "".join("#{};2;{};{};{}".format(number, *color) for color, number in registers.items())
    return f"\x1bP0;1;0q\"1;1;{width};{len(pixels)}{palette}{'-'.join(bands)}\x1b\\"


def _draw_pixels(source, columns, lines, graphics):
    wide, tall, background = graphics
    pixels = _resize(*source, columns * wide, lines * tall, 1)

    def finish(red, green, blue, opacity):
        if background:  # Blend the edge of the item into the console, so that it looks smooth.
            if opacity < 0.03:
                return None
            opacity = min(1, opacity)
            red, green, blue = (value * opacity + behind * (1 - opacity)
                                for value, behind in zip((red, green, blue), background))
        elif opacity < 0.5:
            return None
        return round(red / 2.55), round(green / 2.55), round(blue / 2.55)

    pixels = [[finish(*pixel) for pixel in row] for row in pixels]
    strips = [pixels[start:start + tall] for start in range(0, len(pixels), tall)]
    return [[(" " * columns, "", Pixels(_encode_sixel(strip)))] if any(map(any, strip)) else [(" " * columns, "")]
            for strip in strips]


# Block characters

def _choose_block(quarters, blocks):
    """Return the (character, style) that comes closest to four pixels."""
    solid = [tuple(map(round, pixel[:3])) if pixel[3] >= 0.5 else None for pixel in quarters]
    if not any(solid):
        return " ", ""

    def paint(group):
        """Return the best color for a group of pixels, None for transparent, and how wrong it is."""
        colors = [color for color in group if color]
        wrong = 50_000  # Worth a clearly visible difference in color
        if not colors or len(colors) * 2 < len(group):
            return None, wrong * len(colors)
        mean = tuple(sum(values) / len(colors) for values in zip(*colors))
        return mean, wrong * (len(group) - len(colors)) + sum(
            (value - middle) ** 2 for color in colors for value, middle in zip(color, mean))

    best = None
    for mask, character in blocks.items():
        front, front_error = paint([color for bit, color in enumerate(solid) if mask >> bit & 1])
        back, back_error = paint([color for bit, color in enumerate(solid) if not mask >> bit & 1])
        if front and (best is None or front_error + back_error < best[0]):
            best = front_error + back_error, character, front, back
    if best is None:
        return " ", ""
    _, character, front, back = best
    style = "38;2;{};{};{}".format(*map(round, front))
    if back:
        style += ";48;2;{};{};{}".format(*map(round, back))
    return character, f"\x1b[{style}m"


def _draw_blocks(source, columns, lines, blocks):
    # A cell is twice as high as wide, and so are its quarters.
    pixels = _resize(*source, columns * 2, lines * 2, 2)
    picture = []
    for upper, lower in zip(pixels[::2], pixels[1::2]):
        parts = []
        for x in range(0, columns * 2, 2):
            cell = _choose_block((upper[x], upper[x + 1], lower[x], lower[x + 1]), blocks)
            if parts and parts[-1][1] == cell[1]:
                parts[-1] = parts[-1][0] + cell[0], cell[1]
            else:
                parts.append(cell)
        picture.append(parts)
    return picture


def render(data, columns, lines, graphics=None, blocks=BLOCKS):
    """Turn PNG bytes into `lines` console lines of parts, `columns` cells wide."""
    width, _, size, rows = decode_png(data)
    box = _find_item(width, rows, size)
    if box is None:
        return [[(" " * columns, "")] for _ in range(lines)]
    source = width, rows, size, box
    return _draw_pixels(source, columns, lines, graphics) if graphics else _draw_blocks(source, columns, lines, blocks)


WORKER = f"""import pickle, sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from core.graphics.picture import render
data, sizes, options = pickle.load(sys.stdin.buffer)
sys.stdout.buffer.write(pickle.dumps(render(data, *sizes, **options)))"""


async def render_aside(data, *sizes, **options):
    """Run `render` in its own process. A thread would share one processor core with the console and slow it down."""
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", WORKER, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, NotImplementedError):  # No new processes here, so a slower console is better than no picture.
        return await asyncio.to_thread(render, data, *sizes, **options)
    try:
        drawing, _ = await process.communicate(pickle.dumps((data, sizes, options)))
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise ValueError("The picture cannot be drawn")
    return pickle.loads(drawing)
