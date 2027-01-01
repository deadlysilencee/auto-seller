import asyncio
import os
import re
import struct
import unittest
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp

from core.console import HOVER, Click
from core.console.terminal import ask_graphics, parse_graphics, parse_input
from core.graphics.picture import BASIC_BLOCKS, Graphics, Pixels, decode_png, render, render_aside
from core.roblox.item import Item
from core.screens.panel import PICTURE_HEIGHT, PICTURE_MIN_COLUMNS, PICTURE_MIN_LINES, PICTURE_WIDTH
from core.seller import AutoSeller
from tests.test_console import FakeConsole

CDN = "https://tr.rbxcdn.com/picture/150/150/Hat/Png"


def make_png(rows, filters=(0,), color=6, interlaced=0):
    """Encode rows of pixel tuples, using the given PNG filters in turn."""
    size, raw, above = len(rows[0][0]), b"", None
    for number, row in enumerate(rows):
        line = [value for pixel in row for value in pixel]
        above = above or [0] * len(line)
        kind = filters[number % len(filters)]
        raw += bytes([kind])
        for index, value in enumerate(line):
            left = line[index - size] if index >= size else 0
            up, corner = above[index], above[index - size] if index >= size else 0
            guess = left + up - corner
            paeth = min((left, up, corner), key=lambda option: abs(guess - option))
            raw += bytes([(value - (0, left, up, (left + up) // 2, paeth)[kind]) & 255])
        above = line
    header = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, color, 0, 0, interlaced)
    chunks = ((b"IHDR", header), (b"IDAT", zlib.compress(raw)), (b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data)) for kind, data in chunks)


class PictureTests(unittest.TestCase):
    def test_every_filter_is_decoded(self):
        rows = [[((x * 37 + y * 11) % 256, (x * y * 5) % 256, (200 - y * 9) % 256, 255 - x) for x in range(9)]
                for y in range(12)]
        def flat(rows):
            return [bytearray(value for pixel in row for value in pixel) for row in rows]
        self.assertEqual(decode_png(make_png(rows, filters=(0, 1, 2, 3, 4))), (9, 12, 4, flat(rows)))
        solid = [[pixel[:3] for pixel in row] for row in rows]
        self.assertEqual(decode_png(make_png(solid, filters=(4, 3, 1, 2), color=2)), (9, 12, 3, flat(solid)))

    def test_block_characters_follow_shapes_and_transparency(self):
        red, blue, clear = (255, 0, 0, 255), (0, 0, 255, 255), (9, 9, 9, 0)
        # Each character covers 2 x 4 of these pixels.
        columns = ([red] * 4, [blue] * 4, [red] * 2 + [blue] * 2, [red] * 2 + [blue] * 2, [clear] * 2 + [blue] * 2, [clear] * 4,
                   [red] * 4, [red] * 4)
        data = make_png([list(row) for row in zip(*columns)])
        self.assertEqual(render(data, 4, 1), [[
            ("▌▀", "\x1b[38;2;255;0;0;48;2;0;0;255m"), ("▖", "\x1b[38;2;0;0;255m"), ("█", "\x1b[38;2;255;0;0m")]])
        basic = "".join(text for text, _ in render(data, 4, 1, blocks=BASIC_BLOCKS)[0])
        self.assertLessEqual(set(basic), {*BASIC_BLOCKS.values(), " "})

    def draw(self, sixel):
        """Read Sixel data back into rows of colors, as a terminal does."""
        header, colors, body = re.fullmatch(r'\x1bP0;1;0q"1;1;(\d+;\d+)((?:#\d+;2;\d+;\d+;\d+)*)(.*)\x1b\\', sixel).groups()
        width, height = map(int, header.split(";"))
        palette = {number: tuple(map(int, color)) for number, *color in re.findall(r"#(\d+);2;(\d+);(\d+);(\d+)", colors)}
        self.assertLessEqual(len(palette), 256)
        rows = [[None] * width for _ in range(height)]
        for band, content in enumerate(body.split("-")):
            for number, layer in re.findall(r"#(\d+)([^#$]*)", content):
                x = 0
                for count, char in re.findall(r"(?:!(\d+))?([?-~])", layer):
                    for x in range(x, x + int(count or 1)):
                        for bit in range(6):
                            if ord(char) - 63 >> bit & 1:
                                self.assertIsNone(rows[band * 6 + bit][x])
                                rows[band * 6 + bit][x] = palette[number]
                    x += 1
        return rows

    def test_pixels_are_exact_where_the_terminal_can_show_them(self):
        red, blue, clear = (255, 0, 0, 255), (0, 0, 255, 255), (0, 0, 0, 0)
        # 8 x 8 pixels for 2 x 2 cells of 4 x 4 pixels: nothing is resized.
        rows = [[red if x == y else blue if x > y else clear for x in range(8)] for y in range(8)]
        picture = render(make_png(rows), 2, 2, Graphics(4, 4))
        drawn = []
        for line in picture:
            (text, style, pixels), = line
            self.assertEqual((text, style), ("  ", ""))
            drawn += self.draw(pixels.data)
        names = {red: (100, 0, 0), blue: (0, 0, 100), clear: None}
        self.assertEqual(drawn, [[names[pixel] for pixel in row] for row in rows])

    def test_many_colors_share_the_closest_ones(self):
        rows = [[(x * 4, y * 12, 255 - x * 2, 255) for x in range(64)] for y in range(20)]
        drawn = self.draw(render(make_png(rows), 8, 1, Graphics(8, 20))[0][0][2].data)
        wrong = [abs(value / 2.55 - shown) for row, line in zip(rows, drawn) for pixel, color in zip(row, line)
                 for value, shown in zip(pixel, color)]
        self.assertLess(sum(wrong) / len(wrong), 3)
        self.assertLess(max(wrong), 12)

    def test_edges_blend_into_a_known_background(self):
        rows = [[(200, 100, 0, 255), (200, 100, 0, 102)], [(200, 100, 0, 255), (200, 100, 0, 255)]]
        known = self.draw(render(make_png(rows), 1, 1, Graphics(2, 2, (0, 0, 100)))[0][0][2].data)
        self.assertEqual(known[0], [(78, 39, 0), (31, 16, 24)])
        self.assertEqual(self.draw(render(make_png(rows), 1, 1, Graphics(2, 2))[0][0][2].data)[0], [(78, 39, 0), None])

    def test_terminal_answers(self):
        windows = "\x1b]11;rgb:0c0c/0c0c/0c0c\x1b\\\x1b[6;20;10t\x1b[?61;4;6;7;14c"
        graphics = parse_graphics(windows)
        self.assertEqual((graphics.cell_width, graphics.cell_height), (10, 20))
        self.assertEqual([round(part) for part in graphics.background], [12, 12, 12])
        self.assertEqual(parse_graphics("\x1b[?62;4c"), Graphics(10, 20))
        for reply in ("", "\x1b[?61;1;6;7;21;22c", "\x1b[?4;6c", "\x1b[6;0;0t\x1b[?61;4c", "4;4;4"):
            self.assertIsNone(parse_graphics(reply), reply)
        self.assertEqual(list(parse_input(windows + "5")), ["5"])

    def test_silent_terminal_does_not_hold_up_the_start(self):
        with patch("core.console.terminal.GRAPHICS_TIMEOUT", 0.05), patch("sys.stdout"):
            self.assertIsNone(ask_graphics(lambda: ""))
            parts = iter(("\x1b[6;20;", "10t\x1b[?61;4", ";6c"))
            self.assertEqual(ask_graphics(lambda: next(parts)), Graphics(10, 20))

    def test_margins_are_cropped_and_size_is_fixed(self):
        clear, green = (0, 0, 0, 0), (0, 200, 0, 255)
        rows = [[green if 20 <= x < 30 and 20 <= y < 30 else clear for x in range(50)] for y in range(50)]
        picture = render(make_png(rows), 10, 5)
        self.assertEqual(picture, [[("█" * 10, "\x1b[38;2;0;200;0m")]] * 5)
        empty = render(make_png([[clear] * 3] * 3), 6, 2)
        self.assertEqual(empty, [[(" " * 6, "")]] * 2)

    def test_unusable_files_are_rejected(self):
        good = make_png([[(1, 2, 3, 4)] * 4] * 4)
        for data in (b"", b"<html>", good[:40], good[:8], make_png([[(1, 2, 3, 4)]], interlaced=1)):
            with self.subTest(data=data[:10]), self.assertRaises((ValueError, struct.error, zlib.error)):
                decode_png(data)


class ProcessTests(unittest.IsolatedAsyncioTestCase):
    png = make_png([[(255, x * 5, 0, 255) for x in range(40)]] * 40)

    async def test_picture_from_another_process_is_the_same(self):
        for options in ({"blocks": BASIC_BLOCKS}, {"graphics": Graphics(10, 20, (12, 12, 12))}):
            with self.subTest(options):
                self.assertEqual(await render_aside(self.png, 10, 5, **options), render(self.png, 10, 5, **options))
        with self.assertRaises(ValueError):
            await render_aside(b"<html>", 10, 5)

    async def test_picture_is_drawn_here_when_no_process_can_start(self):
        with patch("asyncio.create_subprocess_exec", side_effect=PermissionError):
            self.assertEqual(await render_aside(self.png, 10, 5), render(self.png, 10, 5))

    async def test_closing_stops_the_process(self):
        process = Mock(returncode=None, communicate=AsyncMock(side_effect=asyncio.CancelledError), wait=AsyncMock())
        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
            with self.assertRaises(asyncio.CancelledError):
                await render_aside(self.png, 10, 5)
        process.kill.assert_called_once_with()
        process.wait.assert_awaited_once_with()


class CardTests(unittest.IsolatedAsyncioTestCase):
    def make_seller(self, *, columns=100, lines=40):
        seller = AutoSeller({"Cookie": "secret"}, set(), set(), FakeConsole(columns=columns, lines=lines))
        self.addAsyncCleanup(seller.auth.close_session)
        item = Item({"id": 11, "name": "Example", "collectibleItemId": "item-a", "creatorTargetId": 5},
                    seller.auth, CDN)
        item.price_floor, item.price_to_sell, item.lowest_resale_price = 5, 98_000, 100_000
        seller.inventory._items[item.id] = item
        return seller, item

    @staticmethod
    def reply(body=b"", error=None):
        response = SimpleNamespace(raise_for_status=Mock(side_effect=error), content_length=len(body),
                                   read=AsyncMock(return_value=body))
        return Mock(return_value=Mock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None)))

    async def test_picture_is_loaded_without_the_cookie_and_shown_beside_the_prices(self):
        seller, item = self.make_seller(columns=PICTURE_MIN_COLUMNS)
        seller.auth.session.get = get = self.reply(make_png([[(255, 0, 0, 255)] * 8] * 8))
        await seller.pictures._load_picture(item)
        get.assert_called_once_with(CDN)
        rows = ["".join(text for text, *_ in line) for line in seller.console_panel.view(seller.console.size())]
        card = [row for row in rows if row.startswith("  █")]
        self.assertEqual(len(card), PICTURE_HEIGHT)
        self.assertEqual(card[0].rstrip(), "  " + "█" * PICTURE_WIDTH + "   Example")
        self.assertLess(max(map(len, rows)), PICTURE_MIN_COLUMNS)

    async def test_card_keeps_its_height_while_loading_and_hides_the_picture_when_it_does_not_fit(self):
        seller, item = self.make_seller()
        item.picture = []
        loading = seller.console_panel.view(seller.console.size())
        item.picture = render(make_png([[(255, 0, 0, 255)]]), PICTURE_WIDTH, PICTURE_HEIGHT)
        self.assertEqual(len(seller.console_panel.view(seller.console.size())), len(loading))
        for columns, lines in ((PICTURE_MIN_COLUMNS - 1, 40), (100, PICTURE_MIN_LINES - 1)):
            seller.console.dimensions = type(seller.console.dimensions)((columns, lines))
            self.assertNotIn("█", str(seller.console_panel.view(seller.console.size())))
        self.assertNotIn("█", str(seller.console_panel.view(None)))

    async def test_pixels_are_drawn_after_the_text_and_again_when_their_line_changes(self):
        seller, item = self.make_seller()
        console = seller.console
        console.terminal.graphics = Graphics(10, 20, (12, 12, 12))
        seller.auth.session.get = self.reply(make_png([[(255, 0, 0, 255)] * 8] * 8))
        await seller.pictures._load_picture(item)
        strip = item.picture[0][0][2]
        self.assertIsInstance(strip, Pixels)
        with console.screen(seller.console_panel.view):
            console.draw()
            self.assertEqual(console.output[-1].count("\x1bP"), PICTURE_HEIGHT)
            self.assertIn("Example\x1b[0m", console.output[-1])
            self.assertIn(f"\x1b[K\x1b[3G{strip.data}", console.output[-1])
            count = len(console.output)
            console.draw()
            self.assertEqual(len(console.output), count)
            item.name = "Renamed"
            console.draw()
            # The picture takes long to draw, so a change to the right of it must leave it alone.
            self.assertEqual(console.output[-1].count("\x1bP"), 0)
            self.assertIn(f"\x1b[5;{PICTURE_WIDTH + 6}H", console.output[-1])
            item.picture = [*item.picture[:3], *item.picture[4:], item.picture[3]]
            item.picture[3] = [("  ", "", Pixels("OTHER"))]
            console.draw()
            self.assertIn("OTHER", console.output[-1])
            self.assertEqual(console._find_buttons([[("  ", "", strip)]]), {})
            console.dimensions = os.terminal_size((120, 40))
            console.draw()
            self.assertEqual(console.output[-1].count("\x1bP"), PICTURE_HEIGHT - 1)

    async def test_pointing_at_a_button_keeps_the_picture_in_its_line(self):
        console = FakeConsole()
        strip, button = ("  ", "", Pixels("PIXELS")), ("Period", "", Click("key", "p"))
        with console.screen(lambda size: [[button, strip]]):
            console.draw()
            console._pointer = 3, 0
            console.draw()
        self.assertEqual(len(console.output), 2)
        self.assertIn("PIXELS", console.output[1])
        self.assertIn(f"{HOVER}Period", console.output[1])

    async def test_broken_picture_is_ignored(self):
        seller, item = self.make_seller()
        for get in (self.reply(b"<html>"), self.reply(error=aiohttp.ClientError()), Mock(side_effect=asyncio.TimeoutError)):
            item.picture = []
            seller.auth.session.get = get
            await seller.pictures._load_picture(item)
            self.assertIsNone(item.picture)
