import unittest
from datetime import date, timedelta

from core.chart import BACKGROUND, PRICE_COLOR, History, Plot, png_chart, read_history, round_up, text_chart
from core.picture import decode_png

TODAY = date(2027, 1, 1)


def history(*points):
    """Build a history from (days ago, price, copies sold)."""
    days = sorted((TODAY - timedelta(days=ago), price, sold) for ago, price, sold in points)
    return History([(day, price) for day, price, _ in days], [(day, sold) for day, _, sold in days])


class ChartTests(unittest.TestCase):
    def test_reads_roblox_data_and_drops_broken_points(self):
        result = read_history({
            "priceDataPoints": [{"value": 812, "date": "2026-12-31T00:00:00Z"}, {"value": 700, "date": "2026-12-30T00:00:00Z"},
                                {"value": None, "date": "2026-12-29T00:00:00Z"}, {"value": 1}, {"value": 1, "date": "soon"}],
            "volumeDataPoints": None})
        self.assertEqual(result, History([(date(2026, 12, 30), 700), (date(2026, 12, 31), 812)], []))
        self.assertEqual(read_history({}), History([], []))

    def test_axis_limits(self):
        self.assertEqual([round_up(value) for value in (0, 7, 11, 470, 877, 1000, 1001, 2120)],
                         [10, 10, 15, 500, 1000, 1000, 1500, 2500])

    def test_period_starts_on_the_line_between_known_prices(self):
        plot = Plot(history((39, 100, 1), (19, 300, 2), (0, 50, 3)), 30, TODAY)
        self.assertEqual(plot.prices[0], (TODAY - timedelta(days=29), 200))
        self.assertEqual((plot.sold, plot.top), (5, 300))
        self.assertEqual((plot.position(plot.start), plot.position(TODAY)), (0, 1))

    def test_console_chart_has_one_width_and_labels(self):
        points = [(ago, 100 + ago, ago % 4) for ago in range(0, 180, 3)]
        for columns in (36, 50, 74):
            lines = ["".join(text for text, _ in line) for line in text_chart(history(*points), 180, columns, today=TODAY)]
            self.assertEqual({len(line) for line in lines}, {columns})
            self.assertEqual(lines[0].split()[0], "300")
            self.assertIn("12/01", lines[5])
            self.assertIn("█", lines[6])

    def test_price_level_is_drawn_at_the_right_height(self):
        top, bottom = (text_chart(history((20, price, 1), (0, price, 1), (5, 100, 1)), 30, 40, today=TODAY)
                       for price in (100, 1))
        self.assertTrue(top[0][1][0].strip())
        self.assertFalse(top[4][1][0].strip())
        self.assertTrue(bottom[4][1][0].strip())

    def test_period_without_sales(self):
        old = history((200, 100, 1))
        self.assertIn("No sales in the last 180 days", text_chart(old, 180, 50, today=TODAY)[0][0][0])
        self.assertIsNone(png_chart(old, 180, TODAY))

    def test_image_is_a_valid_png_with_the_line(self):
        for data in (history((10, 50, 0)), history(*((ago, 500 + ago, 2) for ago in range(200)))):
            width, height, size, rows = decode_png(png_chart(data, 90, TODAY))
            self.assertEqual((width, height), (800, 340))
            colors = {tuple(row[x:x + 3]) for row in rows[40:215] for x in range(0, len(row), size)}
            self.assertIn(PRICE_COLOR, colors)
            self.assertEqual(tuple(rows[0][:3]), BACKGROUND)
