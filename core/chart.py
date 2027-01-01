"""Price and sales history of an item, drawn as console text or as a PNG image for Discord."""
import math
import struct
import zlib
from datetime import date, timedelta
from typing import NamedTuple

from .visuals import BaseColors

PERIODS = (180, 90, 30)

LINE = str(BaseColors.success)
MUTED = str(BaseColors.info)
BARS = "▁▂▃▄▅▆▇█"
# Braille dots by column and row inside one character.
DOTS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))


class History(NamedTuple):
    prices: list  # (date, average price of that day), oldest first
    sales: list  # (date, copies sold that day), oldest first


def read_history(data):
    """Read Roblox resale data, dropping malformed points. Days without sales have no points."""
    def points(name):
        days = {}
        for point in data.get(name) or []:
            try:
                value = point["value"]
                if value >= 0:
                    days[date.fromisoformat(point["date"][:10])] = value
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(days.items())
    return History(points("priceDataPoints"), points("volumeDataPoints"))


def round_up(value):
    """Return a round axis limit that is not below `value`."""
    if value <= 10:
        return 10
    power = 10 ** math.floor(math.log10(value))
    return next(int(step * power) for step in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10) if step * power >= value)


def _prices_within(prices, start, end):
    """Return the points from `start` to `end`. A line that crosses `start` begins exactly there."""
    inside = [(day, value) for day, value in prices if start <= day <= end]
    before = [(day, value) for day, value in prices if day < start]
    if before and inside and inside[0][0] > start:
        (day, value), (next_day, next_value) = before[-1], inside[0]
        inside.insert(0, (start, value + (next_value - value) * (start - day).days / (next_day - day).days))
    return inside


def _month_starts(start, end):
    """Return the first days of months for the date axis, or every tenth day of a short period."""
    if (end - start).days < 45:
        return [start + timedelta(days=offset) for offset in range(5, (end - start).days, 10)]
    days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    return [day for day in days if day.day == 1]


class Plot:
    """The part of a history shown for one period."""

    def __init__(self, history, days, today=None):
        self.days = days
        self.end = today or date.today()
        self.start = self.end - timedelta(days=days - 1)
        self.prices = _prices_within(history.prices, self.start, self.end)
        self.sales = [(day, value) for day, value in history.sales if self.start <= day <= self.end]
        self.top = round_up(max((value for _, value in self.prices), default=0))
        self.sold = sum(value for _, value in self.sales)
        self.ticks = _month_starts(self.start, self.end)

    def position(self, day):
        """Return where the day is on the time axis, from 0 to 1."""
        return (day - self.start).days / max(1, self.days - 1)


def _braille_line(plot, columns, rows):
    cells = [[0] * columns for _ in range(rows)]
    width, height = columns * 2 - 1, rows * 4 - 1
    points = [(round(plot.position(day) * width), round((1 - value / plot.top) * height)) for day, value in plot.prices]
    for (x1, y1), (x2, y2) in zip(points, points[1:] or points):
        steps = max(abs(x2 - x1), abs(y2 - y1), 1)
        for step in range(steps + 1):
            x, y = round(x1 + (x2 - x1) * step / steps), round(y1 + (y2 - y1) * step / steps)
            cells[y // 4][x // 2] |= DOTS[x % 2][y % 4]
    return ["".join(chr(0x2800 + cell) if cell else " " for cell in row) for row in cells]


def _sales_bars(plot, columns):
    totals, days = [0] * columns, [0] * columns
    for offset in range(plot.days):
        days[round(plot.position(plot.start + timedelta(days=offset)) * (columns - 1))] += 1
    for day, value in plot.sales:
        totals[round(plot.position(day) * (columns - 1))] += value
    # One column may cover several days, so show the sales per day in it.
    rates = [total / max(1, count) for total, count in zip(totals, days)]
    highest = max(rates, default=0)
    return "".join(BARS[math.ceil(rate / highest * len(BARS)) - 1] if rate else " " for rate in rates)


def text_chart(history, days, columns, rows=5, today=None):
    """Return console lines of (text, style) parts: the price line, the date axis and the sales per day."""
    plot = Plot(history, days, today)
    if not plot.prices:
        return [[(f"No sales in the last {days} days", MUTED)]]
    labels = {0: f"{plot.top:,}", rows - 1: "0"}
    margin = max(5, len(labels[0]))
    width = columns - margin - 1
    lines = [[(f"{labels.get(row, ''):>{margin}} ", MUTED), (line, LINE)]
             for row, line in enumerate(_braille_line(plot, width, rows))]
    axis = [" "] * width
    for day in plot.ticks:
        label = f"{day:%m/%d}"
        at = min(round(plot.position(day) * (width - 1)), width - len(label))
        if not "".join(axis[max(0, at - 1):at + len(label) + 1]).strip():
            axis[at:at + len(label)] = label
    return [*lines, [(" " * (margin + 1) + "".join(axis), MUTED)],
            [(f"{'Sold':>{margin}} ", MUTED), (_sales_bars(plot, width), "")]]


# The image is drawn without an imaging library, so it brings its own 5x7 letters.
GLYPHS = {
    "0": "0e11131519110e", "1": "040c040404040e", "2": "0e11010204081f", "3": "1f02040201110e", "4": "02060a121f0202",
    "5": "1f101e0101110e", "6": "0608101e11110e", "7": "1f010204080808", "8": "0e11110e11110e", "9": "0e11110f01020c",
    ",": "00000000060204", "/": "00010204081000", " ": "00000000000000",
    "A": "0e11111f111111", "C": "0e11101010110e", "D": "1c12111111121c", "E": "1f10101e10101f", "G": "0e11101711110f",
    "I": "0e04040404040e", "L": "1010101010101f", "O": "0e11111111110e", "P": "1e11111e101010", "R": "1e11111e141211",
    "S": "0f10100e01011e", "V": "11111111110a04", "Y": "1111110a040404",
}
BACKGROUND, GRID, INK = (43, 45, 49), (70, 73, 80), (181, 186, 193)
PRICE_COLOR, SALES_COLOR = (0, 176, 111), (148, 155, 164)


class Canvas:
    def __init__(self, width, height):
        self.width, self.height = width, height
        self.rows = [bytearray(bytes(BACKGROUND) * width) for _ in range(height)]

    def blend(self, x, y, color, opacity=1.0):
        if 0 <= x < self.width and 0 <= y < self.height:
            row = self.rows[y]
            for part in range(3):
                old = row[x * 3 + part]
                row[x * 3 + part] = round(old + (color[part] - old) * opacity)

    def fill(self, left, top, right, bottom, color):
        for y in range(top, bottom):
            for x in range(left, right):
                self.blend(x, y, color)

    def text(self, x, y, text, color=INK, scale=2):
        for char in text:
            glyph = bytes.fromhex(GLYPHS[char])
            for row, bits in enumerate(glyph):
                for column in range(5):
                    if bits & (16 >> column):
                        left, top = x + column * scale, y + row * scale
                        self.fill(left, top, left + scale, top + scale, color)
            x += 6 * scale

    def line(self, points, color, thickness=2.5):
        """Draw connected segments with smooth edges."""
        coverage = {}
        reach = thickness / 2 + 1
        for (x1, y1), (x2, y2) in zip(points, points[1:] or points):
            length = (x2 - x1) ** 2 + (y2 - y1) ** 2
            for x in range(math.floor(min(x1, x2) - reach), math.ceil(max(x1, x2) + reach) + 1):
                for y in range(math.floor(min(y1, y2) - reach), math.ceil(max(y1, y2) + reach) + 1):
                    along = ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / length if length else 0
                    along = min(1, max(0, along))
                    distance = math.hypot(x - x1 - along * (x2 - x1), y - y1 - along * (y2 - y1))
                    opacity = min(1, thickness / 2 + 0.5 - distance)
                    if opacity > coverage.get((x, y), 0):
                        coverage[x, y] = opacity
        for (x, y), opacity in coverage.items():
            self.blend(x, y, color, opacity)

    def png(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        header = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        pixels = b"".join(b"\0" + row for row in self.rows)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels, 9)) + chunk(b"IEND", b"")


def png_chart(history, days, today=None):
    """Return a PNG image with the price line above and the sales per day below, or None without sales."""
    plot = Plot(history, days, today)
    if not plot.prices:
        return None
    canvas = Canvas(800, 340)
    left, right, top, bottom = 84, 780, 44, 210
    bars_top, bars_bottom = 268, 320
    canvas.fill(left, 20, left + 20, 24, PRICE_COLOR)
    canvas.text(left + 28, 15, "AVERAGE PRICE")
    for value, y in ((plot.top, top), (plot.top / 2, (top + bottom) // 2), (0, bottom)):
        canvas.fill(left, y, right, y + 1, GRID)
        if value == int(value):
            label = f"{int(value):,}"
            canvas.text(left - 10 - 12 * len(label), y - 6, label)

    def column(day):
        return left + plot.position(day) * (right - left - 1)

    last = 0
    for day in plot.ticks:
        label = f"{day:%m/%d}"
        x = min(round(column(day)) - 29, right - 58)
        if x > last:
            canvas.text(x, bottom + 12, label)
            last = x + 70
    canvas.line([(column(day), bottom - value / plot.top * (bottom - top)) for day, value in plot.prices], PRICE_COLOR)

    highest = max((value for _, value in plot.sales), default=0)
    canvas.text(left, bars_top - 24, "SOLD PER DAY")
    canvas.fill(left, bars_bottom, right, bars_bottom + 1, GRID)
    if highest:
        label = f"{highest:,}"
        canvas.text(left - 10 - 12 * len(label), bars_top, label)
    width = max(2, (right - left) // plot.days - 1)
    for day, value in plot.sales:
        if value:
            x = min(round(column(day)), right - width)
            canvas.fill(x, bars_bottom - max(1, round(value / highest * (bars_bottom - bars_top))), x + width,
                        bars_bottom, SALES_COLOR)
    return canvas.png()
