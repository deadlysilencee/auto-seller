import asyncio
import struct
import unittest
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp

from core.console_panel import PICTURE_HEIGHT, PICTURE_MIN_COLUMNS, PICTURE_MIN_LINES, PICTURE_WIDTH
from core.instances import Item
from core.picture import decode_png, render
from main import AutoSeller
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
        self.assertEqual(decode_png(make_png(rows, filters=(0, 1, 2, 3, 4))), (9, 12, rows))
        solid = [[pixel[:3] for pixel in row] for row in rows]
        self.assertEqual(decode_png(make_png(solid, filters=(4, 3, 1), color=2))[2][3][4], (*solid[3][4], 255))

    def test_half_blocks_colors_and_transparency(self):
        red, blue, clear = (255, 0, 0, 255), (0, 0, 255, 255), (9, 9, 9, 0)
        picture = render(make_png([[red, red, clear, red], [blue, clear, blue, clear]]), 4, 1)
        self.assertEqual(picture, [[("▀", "\x1b[38;2;255;0;0;48;2;0;0;255m"), ("▀", "\x1b[38;2;255;0;0m"),
                                    ("▄", "\x1b[38;2;0;0;255m"), ("▀", "\x1b[38;2;255;0;0m")]])

    def test_margins_are_cropped_and_size_is_fixed(self):
        clear, green = (0, 0, 0, 0), (0, 200, 0, 255)
        rows = [[green if 20 <= x < 30 and 20 <= y < 30 else clear for x in range(50)] for y in range(50)]
        picture = render(make_png(rows), 10, 5)
        self.assertEqual(picture, [[("▀" * 10, "\x1b[38;2;0;200;0;48;2;0;200;0m")]] * 5)
        empty = render(make_png([[clear] * 3] * 3), 6, 2)
        self.assertEqual(empty, [[(" " * 6, "")]] * 2)

    def test_unusable_files_are_rejected(self):
        good = make_png([[(1, 2, 3, 4)] * 4] * 4)
        for data in (b"", b"<html>", good[:40], good[:8], make_png([[(1, 2, 3, 4)]], interlaced=1)):
            with self.subTest(data=data[:10]), self.assertRaises((ValueError, struct.error, zlib.error)):
                decode_png(data)


class CardTests(unittest.IsolatedAsyncioTestCase):
    def make_seller(self, *, columns=100, lines=40):
        seller = AutoSeller({"Cookie": "secret"}, set(), set(), FakeConsole(columns=columns, lines=lines))
        self.addAsyncCleanup(seller.auth.close_session)
        item = Item({"id": 11, "name": "Example", "collectibleItemId": "item-a", "creatorTargetId": 5},
                    seller.auth, CDN)
        item.price_floor, item.price_to_sell, item.lowest_resale_price = 5, 98_000, 100_000
        seller._items[item.id] = item
        return seller, item

    @staticmethod
    def reply(body=b"", error=None):
        response = SimpleNamespace(raise_for_status=Mock(side_effect=error), content_length=len(body),
                                   read=AsyncMock(return_value=body))
        return Mock(return_value=Mock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None)))

    async def test_picture_is_loaded_without_the_cookie_and_shown_beside_the_prices(self):
        seller, item = self.make_seller()
        seller.auth.session.get = get = self.reply(make_png([[(255, 0, 0, 255)] * 8] * 8))
        await seller._load_picture(item)
        get.assert_called_once_with(CDN)
        rows = ["".join(text for text, *_ in line) for line in seller.console_panel.view(seller.console.size())]
        card = [row for row in rows if row.startswith("  ▀")]
        self.assertEqual(len(card), PICTURE_HEIGHT)
        self.assertEqual(card[0].rstrip(), "  " + "▀" * PICTURE_WIDTH + "   Example")
        self.assertLess(max(map(len, rows)), PICTURE_MIN_COLUMNS)

    async def test_card_keeps_its_height_while_loading_and_hides_the_picture_when_it_does_not_fit(self):
        seller, item = self.make_seller()
        item.picture = []
        loading = seller.console_panel.view(seller.console.size())
        item.picture = render(make_png([[(255, 0, 0, 255)]]), PICTURE_WIDTH, PICTURE_HEIGHT)
        self.assertEqual(len(seller.console_panel.view(seller.console.size())), len(loading))
        for columns, lines in ((PICTURE_MIN_COLUMNS - 1, 40), (100, PICTURE_MIN_LINES - 1)):
            seller.console.dimensions = type(seller.console.dimensions)((columns, lines))
            self.assertNotIn("▀", str(seller.console_panel.view(seller.console.size())))
        self.assertNotIn("▀", str(seller.console_panel.view(None)))

    async def test_broken_picture_is_ignored(self):
        seller, item = self.make_seller()
        for get in (self.reply(b"<html>"), self.reply(error=aiohttp.ClientError()), Mock(side_effect=asyncio.TimeoutError)):
            item.picture = []
            seller.auth.session.get = get
            await seller._load_picture(item)
            self.assertIsNone(item.picture)
