"""Price and sales history of an item, drawn as console text or as a PNG image for Discord."""
import math
import struct
import zlib
from datetime import date, timedelta
from itertools import groupby
from typing import NamedTuple

from core.console.parts import YELLOW, Area
from core.display import BaseColors

PERIODS = (180, 90, 30)

LINE = str(BaseColors.success)
MUTED = str(BaseColors.info)
JUMP = YELLOW
# The background of the column under the mouse.
POINTED = "\x1b[48;2;80;80;80m"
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


class Axis(NamedTuple):
    """The price range of a chart, with round numbers to label inside it."""
    bottom: float
    top: float
    ticks: list

    def height(self, value):
        """Return how high the value is, from 0 at the bottom to 1 at the top."""
        return (value - self.bottom) / (self.top - self.bottom)


def make_axis(low, high, count):
    """Return an axis that fits the prices closely and has at most `count` ticks."""
    # Small changes of a steady price should not look like jumps.
    spare = max(high * 0.1, 4, high - low) * 1.08 - (high - low)
    bottom = max(0, low - spare / 2)
    top = bottom + high - low + spare
    for power in range(20):
        for step in (10 ** power, 2 * 10 ** power, 25 * 10 ** power // 10, 5 * 10 ** power):
            ticks = list(range(math.ceil(bottom / step) * step, math.floor(top) + 1, step)) if (top - bottom) / step < 50 else []
            if 0 < len(ticks) <= count:
                return Axis(bottom, top, ticks)
    raise ValueError("Prices are out of range")


def usual_range(prices):
    """Return the lowest and the highest price without rare jumps that would squeeze the line into half of the chart."""
    prices = sorted(prices)
    first, middle, third = (prices[round((len(prices) - 1) * part)] for part in (0.25, 0.5, 0.75))
    reach = 3 * max(third - first, middle * 0.1)
    usual = [price for price in prices if first - reach <= price <= third + reach]
    low, high = usual[0], usual[-1]
    room = max(high - low, middle * 0.1) / 2
    near = [price for price in prices if low - room <= price <= high + room]
    return near[0], near[-1]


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


def _clip(start, end, height):
    """Return the part of a line segment that lies between 0 and `height`, or None."""
    (x1, y1), (x2, y2) = start, end
    if y1 == y2:
        return (start, end) if 0 <= y1 <= height else None
    enter, leave = sorted((-y1 / (y2 - y1), (height - y1) / (y2 - y1)))
    enter, leave = max(0, enter), min(1, leave)
    if enter > leave:
        return None
    return tuple((x1 + (x2 - x1) * part, y1 + (y2 - y1) * part) for part in (enter, leave))


class Plot:
    """The part of a history shown for one period."""

    def __init__(self, history, days, ticks, today=None):
        self.days = days
        self.end = today or date.today()
        self.start = self.end - timedelta(days=days - 1)
        self.line = _prices_within(history.prices, self.start, self.end)
        self.prices, self.sales = ({day: value for day, value in points if self.start <= day <= self.end}
                                   for points in history)
        self.axis = make_axis(*usual_range([value for _, value in self.line]), ticks) if self.line else None
        self.months = _month_starts(self.start, self.end)
        # The days with the highest and the lowest price, if these are off the chart.
        self.jumps = []
        for mark, extreme, outside in (("▲", max, lambda value: value > self.axis.top),
                                       ("▼", min, lambda value: value < self.axis.bottom)):
            days_outside = [day for day, value in self.prices.items() if outside(value)]
            if days_outside:
                self.jumps.append((mark, extreme(days_outside, key=self.prices.get), days_outside))

    def position(self, day):
        """Return where the day is on the time axis, from 0 to 1."""
        return (day - self.start).days / max(1, self.days - 1)

    def segments(self, width, height):
        """Return the visible parts of the price line in a field of this size. The top is 0."""
        points = [(self.position(day) * width, (1 - self.axis.height(value)) * height) for day, value in self.line]
        parts = (_clip(start, end, height) for start, end in zip(points, points[1:] or points))
        return [part for part in parts if part]


class TextChart:
    """Console lines of (text, style) parts: the price line, the date axis and the sales per day."""

    def __init__(self, history, days, columns, rows=7, today=None):
        self.plot = plot = Plot(history, days, (rows + 1) // 2, today)
        self.rows = rows
        labels = [f"{value:,}" for value in plot.axis.ticks] if plot.axis else []
        self.margin = max(5, *map(len, labels), 0)
        self.columns = columns - self.margin - 1
        # The days each column stands for. In a short period several columns share a day.
        self._days = [[] for _ in range(self.columns)]
        for offset in range(days):
            day = plot.start + timedelta(days=offset)
            self._days[self._column(day)].append(day)
        for column, group in enumerate(self._days):
            if not group:
                offset = round(column / (self.columns - 1) * (days - 1))
                group.append(plot.start + timedelta(days=offset))

    def _column(self, day):
        # A character is two dots wide.
        return round(self.plot.position(day) * (self.columns * 2 - 1)) // 2

    def _price_rows(self):
        width, height = self.columns * 2 - 1, self.rows * 4 - 1
        dots = [[0] * self.columns for _ in range(self.rows)]
        for (x1, y1), (x2, y2) in self.plot.segments(width, height):
            steps = max(1, math.ceil(max(abs(x2 - x1), abs(y2 - y1))))
            for step in range(steps + 1):
                x, y = round(x1 + (x2 - x1) * step / steps), round(y1 + (y2 - y1) * step / steps)
                dots[y // 4][x // 2] |= DOTS[x % 2][y % 4]
        rows = [[(chr(0x2800 + cell) if cell else " ", LINE) for cell in row] for row in dots]
        for mark, _, days in self.plot.jumps:
            for day in days:
                rows[0 if mark == "▲" else -1][self._column(day)] = mark, JUMP
        return rows

    def _sales_row(self):
        # A column may stand for several days, so show the sales per day.
        rates = [sum(self.plot.sales.get(day, 0) for day in days) / len(days) for days in self._days]
        highest = max(rates)
        return [(BARS[math.ceil(rate / highest * len(BARS)) - 1] if rate else " ", "") for rate in rates]

    def _date_row(self):
        row = [" "] * self.columns
        for day in self.plot.months:
            label = f"{day:%m/%d}"
            at = min(self._column(day), self.columns - len(label))
            if not "".join(row[max(0, at - 1):at + len(label) + 1]).strip():
                row[at:at + len(label)] = label
        return [(char, MUTED) for char in row]

    def lines(self, pointed=None):
        """Draw the chart. `pointed` is the column under the mouse."""
        if not self.plot.line:
            return [[(f"No sales in the last {self.plot.days} days", MUTED)]]
        labels = {round((1 - self.plot.axis.height(value)) * (self.rows * 4 - 1)) // 4: f"{value:,}"
                  for value in self.plot.axis.ticks}
        labels[self.rows + 1] = "Sold"
        lines = []
        for number, row in enumerate((*self._price_rows(), self._date_row(), self._sales_row())):
            if pointed is not None and pointed < self.columns:
                row[pointed] = row[pointed][0], row[pointed][1] + POINTED
            line, column = [(f"{labels.get(number, ''):>{self.margin}} ", MUTED)], 0
            for style, group in groupby(row, key=lambda cell: cell[1]):
                text = "".join(char for char, _ in group)
                line.append((text, style, Area("chart", column)))
                column += len(text)
            lines.append(line)
        return lines

    def describe(self, pointed):
        """Return the dates, prices and sales of a column."""
        days = self._days[min(pointed, self.columns - 1)]
        prices = [self.plot.prices[day] for day in days if day in self.plot.prices]
        dates = "–".join(f"{day:%m/%d}" for day in dict.fromkeys((days[0], days[-1])))
        if not prices:
            return f"{dates} · no sales"
        price = "–".join(f"{value:,}" for value in dict.fromkeys((min(prices), max(prices))))
        return f"{dates} · {price} Robux · {sum(self.plot.sales.get(day, 0) for day in days):,} sold"

    def describe_jumps(self):
        """Return what the marks on the chart stand for."""
        return " · ".join(f"{mark} {self.plot.prices[day]:,} on {day:%m/%d}" for mark, day, _ in self.plot.jumps)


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
PRICE_COLOR, SALES_COLOR, JUMP_COLOR = (0, 176, 111), (148, 155, 164), (255, 190, 0)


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

    def line(self, segments, color, thickness=2.5):
        """Draw a line of segments with smooth edges."""
        coverage = {}
        reach = thickness / 2 + 1
        for (x1, y1), (x2, y2) in segments:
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
    plot = Plot(history, days, 6, today)
    if not plot.line:
        return None
    canvas = Canvas(800, 420)
    left, right, top, bottom = 84, 780, 68, 272
    bars_top, bars_bottom = 344, 400
    canvas.fill(left, 20, left + 20, 24, PRICE_COLOR)
    canvas.text(left + 28, 15, "AVERAGE PRICE")
    for value in plot.axis.ticks:
        y = round(bottom - plot.axis.height(value) * (bottom - top))
        canvas.fill(left, y, right, y + 1, GRID)
        label = f"{value:,}"
        canvas.text(left - 10 - 12 * len(label), y - 6, label)

    def column(day):
        return left + plot.position(day) * (right - left - 1)

    last = 0
    for day in plot.months:
        label = f"{day:%m/%d}"
        x = min(round(column(day)) - 29, right - 58)
        if x > last:
            canvas.text(x, bottom + 28, label)
            last = x + 70
    canvas.line([tuple((left + x, top + y) for x, y in segment)
                 for segment in plot.segments(right - left - 1, bottom - top)], PRICE_COLOR)
    for mark, day, outside in plot.jumps:
        # Triangles show where the line leaves the chart. The one for the biggest jump has its price.
        for x in (round(column(other)) for other in outside):
            for row in range(8):
                y = top - 14 + row if mark == "▲" else bottom + 14 - row
                canvas.fill(x - row, y, x + row + 1, y + 1, JUMP_COLOR)
        x, label = round(column(day)), f"{plot.prices[day]:,}"
        at = x + 14 if x + 14 + 12 * len(label) <= right else x - 14 - 12 * len(label)
        canvas.text(at, top - 18 if mark == "▲" else bottom + 5, label, JUMP_COLOR)

    highest = max(plot.sales.values(), default=0)
    canvas.text(left, bars_top - 24, "SOLD PER DAY")
    canvas.fill(left, bars_bottom, right, bars_bottom + 1, GRID)
    if highest:
        label = f"{highest:,}"
        canvas.text(left - 10 - 12 * len(label), bars_top, label)
    width = max(2, (right - left) // plot.days - 1)
    for day, value in plot.sales.items():
        if value:
            x = min(round(column(day)), right - width)
            canvas.fill(x, bars_bottom - max(1, round(value / highest * (bars_bottom - bars_top))), x + width,
                        bars_bottom, SALES_COLOR)
    return canvas.png()
