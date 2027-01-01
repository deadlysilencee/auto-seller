import unittest
from datetime import date, timedelta
from time import perf_counter

from core.graphics.chart import (BACKGROUND, JUMP_COLOR, POINTED, PRICE_COLOR, History, Plot, TextChart, make_axis,
                                 png_chart, read_history, usual_range)
from core.graphics.picture import decode_png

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

    def test_axis_fits_the_prices_and_has_round_labels(self):
        for low, high, count, ticks in ((532, 988, 4, [600, 800, 1000]), (0, 3, 3, [0, 2, 4]), (95, 95, 4, [90, 95, 100]),
                                        (900, 2100, 6, [1000, 1200, 1400, 1600, 1800, 2000]), (40_000, 90_000, 3, [40_000, 60_000, 80_000])):
            with self.subTest(low=low, high=high):
                axis = make_axis(low, high, count)
                self.assertEqual(axis.ticks, ticks)
                self.assertTrue(0 <= axis.bottom <= low <= high <= axis.top)
                self.assertGreaterEqual(axis.height(high) - axis.height(low), 0.9 if high - low > 100 else 0)
        # Noise around a steady price stays small.
        steady = make_axis(950, 960, 4)
        self.assertLess(steady.height(960) - steady.height(950), 0.15)

    def test_rare_jumps_do_not_set_the_scale(self):
        usual = [700 + 20 * (number % 8) for number in range(60)]
        self.assertEqual(usual_range([*usual, 17_353]), (700, 840))
        self.assertEqual(usual_range([*usual, 17_353, 3]), (700, 840))
        self.assertEqual(usual_range([*usual, 900, 1400, 17_353]), (700, 900))
        growing = [500 * 1.05 ** number for number in range(60)]
        self.assertEqual(usual_range(growing), (growing[0], growing[-1]))
        self.assertEqual([usual_range(prices) for prices in ([5], [5, 9000], [0, 0, 0])], [(5, 5), (5, 9000), (0, 0)])

    def test_jump_is_marked_and_the_other_days_stay_readable(self):
        data = history(*((ago, 17_353 if ago == 19 else 700 + 20 * (ago % 8), 2) for ago in range(180)))
        chart = TextChart(data, 180, 74, 7, TODAY)
        rows = ["".join(text for text, *_ in line) for line in chart.lines()]
        self.assertEqual(chart.describe_jumps(), "▲ 17,353 on 12/13")
        self.assertEqual("".join(rows).count("▲"), 1)
        column = rows[0].index("▲") - chart.margin - 1
        self.assertIn("17,353 Robux", chart.describe(column))
        drawn = sum(any("\u2800" < char <= "\u28ff" for char in row[10:column]) for row in rows[:7])
        self.assertGreaterEqual(drawn, 6)
        self.assertEqual(TextChart(history((1, 700, 1), (0, 720, 1)), 30, 40, 7, TODAY).describe_jumps(), "")

    def test_huge_jump_is_drawn_quickly(self):
        data = history(*((ago, 10 ** 12 if ago == 9 else 700, 1) for ago in range(30)))
        began = perf_counter()
        TextChart(data, 30, 74, 12, TODAY).lines()
        png_chart(data, 30, TODAY)
        self.assertLess(perf_counter() - began, 5)

    def test_period_starts_on_the_line_between_known_prices(self):
        plot = Plot(history((39, 100, 1), (19, 300, 2), (0, 50, 3)), 30, 4, TODAY)
        self.assertEqual(plot.line[0], (TODAY - timedelta(days=29), 200))
        self.assertEqual(plot.sales, {TODAY - timedelta(days=19): 2, TODAY: 3})
        self.assertEqual((plot.position(plot.start), plot.position(TODAY)), (0, 1))

    def test_console_chart_has_one_width_and_labels(self):
        points = [(ago, 100 + ago, ago % 4) for ago in range(0, 180, 3)]
        for columns, height in ((36, 5), (50, 7), (98, 12)):
            lines = ["".join(text for text, *_ in line)
                     for line in TextChart(history(*points), 180, columns, height, TODAY).lines()]
            self.assertEqual(len(lines), height + 2)
            self.assertEqual({len(line) for line in lines}, {columns})
            self.assertTrue({"150", "200", "250"} & {line.split()[0] for line in lines if line.strip()})
            self.assertIn("12/01", lines[-2])
            self.assertIn("█", lines[-1])

    def test_price_level_is_drawn_at_the_right_height(self):
        for price, row in ((100, 0), (60, 2), (20, 4)):
            data = history((29, price, 1), (15, price, 1), (10, 100, 1), (7, 20, 1), (4, 100, 1), (1, 20, 1))
            lines = TextChart(data, 30, 40, 5, TODAY).lines()
            self.assertEqual([bool("".join(text for text, *_ in line)[10:14].strip()) for line in lines[:5]],
                             [number == row for number in range(5)], price)

    def test_pointing_at_a_column_shows_its_days(self):
        data = history((29, 50, 3), (10, 80, 1), (9, 60, 4), (0, 70, 2))
        short = TextChart(data, 30, 66, 7, TODAY)
        self.assertEqual(short.describe(0), "12/03 · 50 Robux · 3 sold")
        self.assertEqual(short.describe(short.columns - 1), "01/01 · 70 Robux · 2 sold")
        self.assertIn("no sales", short.describe(20))
        # Every day can be reached, also where one column stands for several.
        described = ""
        for days, columns in ((30, 66), (180, 36), (180, 98)):
            chart = TextChart(data, days, columns, 7, TODAY)
            shown = {day for group in chart._days for day in group}
            self.assertEqual(len(shown), days)
            described += " ".join(map(chart.describe, range(chart.columns)))
        self.assertIn("60–80 Robux · 5 sold", described)

    def test_pointed_column_is_highlighted_in_every_row(self):
        chart = TextChart(history((29, 50, 3), (0, 70, 2)), 30, 50, 5, TODAY)
        for line in chart.lines(7):
            lit = [(text, extra[0].column) for text, style, *extra in line if POINTED in style]
            self.assertEqual([(len(text), column) for text, column in lit], [(1, 7)])
        self.assertNotIn(POINTED, str(chart.lines(500)))

    def test_period_without_sales(self):
        old = history((200, 100, 1))
        self.assertIn("No sales in the last 180 days", TextChart(old, 180, 50, 7, TODAY).lines(3)[0][0][0])
        self.assertIsNone(png_chart(old, 180, TODAY))

    def test_image_is_a_valid_png_with_the_line(self):
        for data, jump in ((history((10, 50, 0)), False), (history(*((ago, 500 + ago, 2) for ago in range(200))), False),
                           (history(*((ago, 9000 if ago == 1 else 500 + ago, 2) for ago in range(200))), True)):
            width, height, size, rows = decode_png(png_chart(data, 90, TODAY))
            self.assertEqual((width, height), (800, 420))
            colors = {tuple(row[x:x + 3]) for row in rows[40:280] for x in range(0, len(row), size)}
            self.assertIn(PRICE_COLOR, colors)
            self.assertEqual(JUMP_COLOR in colors, jump)
            self.assertEqual(tuple(rows[0][:3]), BACKGROUND)
