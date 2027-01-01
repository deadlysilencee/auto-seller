import asyncio
import io
import re
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import patch

from core.console import ConsoleExit, Mouse
from core.display import Display
from core.roblox.client import AccountError, RobloxError
from core.seller import AutoSeller
from tests.test_console import FakeConsole
from tests.test_marketplace import SECRET, copy_row

TODAY = datetime.now()
HISTORY = {"recentAveragePrice": 150.4, **{
    name: [{"value": value, "date": f"{TODAY - timedelta(days=ago):%Y-%m-%d}T00:00:00Z"} for ago in range(90)]
    for name, value in (("priceDataPoints", 140), ("volumeDataPoints", 3))}}


class Market:
    """A fake Roblox with several items. `pause` holds listings back until the test sets it."""

    def __init__(self, count=4, copies=1):
        self.copies = {number: [dict(copy_row(f"{number}{name}"), collectibleItemId=f"item-{number}")
                                for name in "abc"[:copies]] for number in range(1, count + 1)}
        self.lowest = dict.fromkeys(self.copies, 101)
        self.catalog = {}
        self.offers = {}
        self.page_size = 1000
        self.inventory_errors = []
        self.next_pages = asyncio.Event()  # Holds back every inventory page but the first.
        self.next_pages.set()
        self.calls = []
        self.errors = {}
        self.pause = asyncio.Event()
        self.pause.set()
        self.changes = []

    async def request(self, method, url, params=None, json=None, **_):
        self.calls.append(url)
        if url.endswith("/authenticated"):
            return {"id": 42, "name": "seller"}
        if url.endswith("/users/42/configuration"):
            return {"methods": [{"mediaType": 2, "enabled": True}]}
        if url.endswith("/inventory"):
            start = int((params or {}).get("cursor", 0))
            if start:
                await self.next_pages.wait()
                if self.inventory_errors:
                    raise self.inventory_errors.pop()
            numbers, end = list(self.copies), start + self.page_size
            return {"data": [{"assetId": number} for number in numbers[start:end]],
                    "nextPageCursor": str(end) if end < len(numbers) else None}
        if url.endswith("/catalog/items/details"):
            return {"data": [{"id": number, "name": f"Hat {number}", "collectibleItemId": f"item-{number}", "price": 10,
                              "creatorTargetId": 1, "totalQuantity": 1000, "unitsAvailableForConsumption": 100,
                              "itemRestrictions": ["Collectible"],
                              **({"lowestResalePrice": self.catalog[number]} if number in self.catalog else {})}
                             for number in self.copies if {"itemType": "Asset", "id": number} in json["items"]]}
        if url.endswith("/marketplace-items/v1/items/details"):
            return [{"itemTargetId": number, "errorCode": None, "resaleRestriction": 1} for number in self.copies]
        if "thumbnails" in url:
            return {"data": []}
        number = int(re.search(r"/item-(\d+)", url)[1])
        if url.endswith("/resellable-instances"):
            return {"itemInstances": [dict(row) for row in self.copies[number]], "nextPageCursor": None}
        if url.endswith("/get-resale-parameters"):
            return {"priceFloor": 95}
        if url.endswith("/resellers") and number in self.offers:
            return {"data": [{"collectibleItemInstanceId": copy, "price": price} for copy, price in self.offers[number]]}
        if url.endswith("/resellers"):
            return {"data": [{"price": self.lowest[number]}] if self.lowest[number] else []}
        if url.endswith("/resale-data"):
            return HISTORY
        if method == "PATCH":
            await self.pause.wait()
            if number in self.errors:
                raise self.errors[number]
            row = next(row for row in self.copies[number] if row["collectibleInstanceId"] in url)
            row.update(saleState="OnSale" if json["isOnSale"] else "OffSale", price=json.get("price"))
            self.changes.append((row["collectibleInstanceId"], json.get("price")))
            return None
        raise AssertionError((method, url))


class SellerCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        settle = patch("core.console.live.SETTLE_SECONDS", 0)
        settle.start()
        self.addCleanup(settle.stop)

    def make(self, *events, market=None, auto=False, **size):
        config = {"Cookie": "test", "Authenticator_2FA": {"Secret": SECRET}, "Auto_Sell": {"Ask_Before_Sell": not auto,
                                                  "Under_Cut": {"Type": "robux", "Value": 1}}}
        self.console = FakeConsole(*events, **{"columns": 130, "lines": 50, **size})
        self.seller = AutoSeller(config, set(), set(), self.console)
        self.market = market or Market()
        self.seller.auth.request = self.market.request
        self.reports = []
        return self.seller

    async def load(self, **settings):
        seller = self.make(**settings)
        await seller.auth.fetch_user_info()
        await seller.inventory.open()
        self.addAsyncCleanup(self.close)
        return seller

    async def close(self):
        self.market.pause.set()
        if self.seller.inventory.search_task:
            self.seller.inventory.search_task.cancel()
        self.seller.inventory.loading = False
        self.seller.inventory._found.set()
        await asyncio.gather(*self.seller.queue.tasks, *filter(None, (self.seller.inventory.next_task,)),
                             return_exceptions=True)
        await self.seller.auth.close_session()

    async def report(self, item, listing):
        self.reports.append((item.id, listing.summary))

    async def settle(self):
        await asyncio.wait_for(asyncio.gather(*self.seller.queue.tasks), 2)
        if self.seller._advance_task:
            await asyncio.wait_for(self.seller._advance_task, 2)

    async def start(self, timeout=5):
        with redirect_stdout(io.StringIO()) as printed:
            try:
                async with asyncio.timeout(timeout):
                    with self.console.session():
                        await self.seller.start()
            finally:
                self.printed = printed.getvalue()
        return "".join(self.console.output)


class PriceTests(SellerCase):
    """Most prices come from the catalog, where one request covers 100 items."""

    async def open_all(self, count=6, **lowest):
        self.make(market=Market(count=count))
        self.market.catalog = dict.fromkeys(self.market.copies, 200)
        self.market.calls = []
        await self.seller.auth.fetch_user_info()
        await self.seller.inventory.open()
        return self.seller

    def count(self, ending):
        return sum(url.endswith(ending) for url in self.market.calls)

    async def test_one_request_prices_every_item(self):
        seller = await self.open_all()
        self.assertEqual(len(await seller.plan_batch(6)), 6)
        self.assertEqual({item.price_to_sell for item in seller.items}, {199})
        self.assertEqual((self.count("/catalog/items/details"), self.count("/resellers")), (1, 0))

    async def test_old_prices_are_renewed_together(self):
        seller = await self.open_all()
        self.market.catalog = dict.fromkeys(self.market.copies, 300)
        seller.inventory.price_book.lifetime = timedelta(0)
        seller.inventory.price_book._offers = {number: (price, when - timedelta(hours=1))
                                     for number, (price, when) in seller.inventory.price_book._offers.items()}
        seller.inventory.price_book.lifetime = timedelta(minutes=1)
        planned = await seller.plan_batch(6)
        self.assertEqual([item.price_to_sell for item in planned], [199, *[299] * 5])
        self.assertEqual(self.count("/catalog/items/details"), 2)

    async def test_items_without_offers_or_catalog_price(self):
        self.make(market=Market(count=3))
        self.market.catalog, self.market.calls = {1: 0, 2: 150}, []
        await self.seller.auth.fetch_user_info()
        await self.seller.inventory.open()
        await self.seller.inventory.load_position(2)
        # Nobody sells the first one. The catalog says nothing about the third, so its list of offers counts.
        self.assertEqual([item.price_to_sell for item in self.seller.items], [None, 149, 100])
        self.assertEqual(self.count("/resellers"), 1)

    async def test_refresh_reads_the_exact_offers(self):
        seller = await self.open_all()
        await seller.refresh_item(seller.current)
        self.assertEqual((seller.current.price_to_sell, self.count("/resellers")), (100, 1))


class QueueTests(SellerCase):
    async def test_queued_listing_is_cancelled_before_it_starts(self):
        seller = await self.load()
        self.market.pause.clear()
        first = seller.current
        await seller.apply_action(first, "sell", report=self.report)
        await seller._advance_task
        second = seller.current
        await seller.apply_action(second, "sell", report=self.report)
        await asyncio.sleep(0)
        self.assertEqual((seller.queue.listings[first.id].summary, seller.queue.listings[second.id].summary),
                         ("Listing now, 0 done", "Waiting in the queue"))
        self.assertTrue(seller.queue.cancel(second))
        self.assertFalse(seller.queue.cancel(second))
        self.market.pause.set()
        await self.settle()
        self.assertEqual(self.market.changes, [("1a", 100)])
        self.assertTrue(await seller.apply_action(second, "sell", report=self.report))
        await self.settle()
        self.assertEqual(self.market.changes, [("1a", 100), ("2a", 100)])

    async def test_running_listing_stops_after_the_current_copy_and_can_be_taken_off_sale(self):
        seller = await self.load(market=Market(copies=3))
        self.market.pause.clear()
        item = seller.current
        await seller.apply_action(item, "sell", report=self.report)
        await asyncio.sleep(0.01)
        with self.assertRaisesRegex(ValueError, "Cancel the listing"):
            await seller.take_off_sale(item)
        self.assertTrue(seller.queue.cancel(item))
        self.market.pause.set()
        await self.settle()
        self.assertEqual(self.market.changes, [("1a", 100)])
        self.assertEqual(self.reports, [(1, "Cancelled, 1 listed")])
        self.assertFalse(seller.seen)

        self.market.copies[1][2].update(saleState="OnSale", price=500)  # Listed earlier, on the website.
        self.assertEqual(await seller.take_off_sale(item), 2)
        self.assertEqual(self.market.changes[1:], [("1a", None), ("1c", None)])
        self.assertFalse(item.copies_on_sale)
        self.assertTrue(await seller.apply_action(item, "sell", report=self.report))

    async def test_taking_off_sale_offers_the_item_again_in_the_next_run(self):
        seller = await self.load()
        item = seller.current
        await seller.apply_action(item, "sell", report=self.report)
        await self.settle()
        self.assertEqual(seller.seen, {1})
        await seller.take_off_sale(item)
        self.assertFalse(seller.seen)
        self.assertNotIn(item.id, seller.queue.listings)

    async def test_series_lists_the_confirmed_items_and_offers_the_others(self):
        market = Market(count=5)
        market.lowest[2] = None
        seller = await self.load(market=market)
        planned = await seller.plan_batch(3)
        self.assertEqual([item.id for item in planned], [1, 3, 4])
        entries = [(item, item.price_to_sell) for item in planned]
        planned[1].price_to_sell = 999
        with self.assertRaisesRegex(ValueError, "Hat 3 has changed"):
            await seller.sell_batch(entries, self.report)
        self.assertFalse(seller.queue.listings)
        planned[1].price_to_sell = 100
        await seller.sell_batch(entries[:2], self.report)
        await self.settle()
        self.assertEqual(self.market.changes, [("1a", 100), ("3a", 100)])
        order = []
        while not seller.done:
            order.append(seller.current.id)
            await seller.apply_action(seller.current, "skip", report=self.report)
            await seller._advance_task
        self.assertEqual(order, [2, 4, 5])

    async def test_account_error_stops_the_series_but_other_errors_do_not(self):
        market = Market(count=4)
        market.errors = {1: RobloxError("HTTP 400"), 3: AccountError("Needs attention")}
        seller = await self.load(market=market)
        planned = await seller.plan_batch(10)
        await seller.sell_batch([(item, item.price_to_sell) for item in planned], self.report)
        await self.settle()
        self.assertEqual(self.market.changes, [("2a", 100)])
        self.assertEqual([seller.queue.listings[number].error for number in (1, 2, 3, 4)],
                         ["HTTP 400", None, "Needs attention", "the queue stopped at Hat 3"])
        self.assertTrue(seller.done)

    async def test_item_loaded_long_ago_gets_new_prices_before_it_is_shown(self):
        seller = await self.load()
        self.assertTrue(await seller.inventory.load_position(1))
        self.market.lowest[2] = 300
        seller.items[1].quoted_at -= timedelta(minutes=5)
        await seller.apply_action(seller.current, "skip", report=self.report)
        await seller._advance_task
        self.assertEqual((seller.current.id, seller.current.price_to_sell), (2, 299))

    async def test_suggested_prices(self):
        seller = await self.load()
        item = seller.current
        self.assertEqual(seller.price_suggestions(item), [("Average", 150), ("Lowest", 101), ("Undercut", 100),
                                                          ("Minimum", 95)])
        item.lowest_resale_price = None
        self.assertEqual(seller.price_suggestions(item), [("Average", 150), ("Minimum", 95)])


class ConsoleSellingTests(SellerCase):
    def click(self, text):
        """Return an event that clicks the button with this text, wherever it is on screen now."""
        def event():
            self.console.draw()
            lines = [re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line) for line in self.console._last_lines]
            row, line = next((row, line) for row, line in enumerate(lines) if text in line)
            return Mouse("click", line.index(text) + 1, row)
        return event

    def expect(self, *texts):
        """Return an event that checks what is on screen and presses nothing."""
        def event():
            self.console.draw()
            for text in texts:
                self.assertIn(text, "\n".join(self.console._last_lines))
        return event

    def wait_for_listings(self):
        """Return an event that holds the script back until the queue is empty."""
        def event():
            if self.seller.queue.pending_count:
                self.console.terminal.events.insert(0, event)
        return event

    async def test_typed_price_is_used_and_shown_all_the_time(self):
        self.make("1", "2", "0", "enter", "enter", "enter", market=Market(count=1, copies=2))
        screen = await self.start()
        self.assertEqual(self.market.changes, [("1a", 120), ("1b", 120)])
        for text in ("Hat 1", "Sell for 100 Robux", "Sell for 120 Robux", "19 above lowest", "180 days", "Sold 900",
                     "Recent activity"):
            self.assertIn(text, screen)
        self.assertIn("Listed 2 copies", self.printed)

    async def test_very_low_price_is_listed_without_a_question(self):
        market = Market(count=1)
        market.lowest[1] = 1000
        self.make("1", "0", "0", "enter", "enter", "enter", market=market)
        self.assertIn("900 below lowest", await self.start())
        self.assertEqual(self.market.changes, [("1a", 100)])

    async def test_suggested_price_is_chosen_with_the_arrows_only(self):
        self.make(market=Market(count=2))
        self.console.terminal.events[:] = [
            "up", "left", "left", self.expect("Sell for 150 Robux"), "enter", "enter", "up", "right",
            self.expect("Sell for 95 Robux"), "down", "enter", self.wait_for_listings(), "enter", "enter"]
        await self.start()
        self.assertEqual(self.market.changes, [("1a", 150), ("2a", 95)])

    async def test_mouse_price_button_then_back_to_take_off_sale(self):
        self.make(market=Market(count=2))
        self.console.terminal.events[:] = [
            self.click("Average 150"), self.click("Sell for 150"), self.wait_for_listings(), "left",
            self.click("Take off sale"), self.click("Exit")]
        await self.start()
        self.assertEqual(self.market.changes, [("1a", 150), ("1a", None)])

    async def test_series_from_the_menu_with_one_item_left_out(self):
        self.make(market=Market(count=3))
        self.console.terminal.events[:] = [
            self.click("Sell several items"), "3", "enter", self.expect("List 3 items", "up to 300 Robux"),
            self.click("Hat 2"), self.expect("List 2 items", "[ ] Hat 2"), self.click("List 2 items"),
            self.wait_for_listings(), self.expect("Hat 2", "Item 2"), self.click("Exit")]
        await self.start()
        self.assertEqual(self.market.changes, [("1a", 100), ("3a", 100)])

    async def test_chart_period_switches(self):
        self.make(market=Market(count=1))
        self.console.terminal.events[:] = [self.expect("180 days"), "P", self.expect("90 days"),
                                           self.click("90 days"), self.expect("30 days"), self.click("Exit")]
        await self.start()
        self.assertEqual(self.seller.console_panel.days, 30)

    async def test_exit_with_a_queue_asks_and_leaves_the_rest_unlisted(self):
        self.make(market=Market(count=4))
        self.market.pause.clear()

        def exit_now():
            asyncio.get_running_loop().call_later(0.2, self.market.pause.set)
            return self.click("Exit now")()
        self.console.terminal.events[:] = ["enter", "enter", self.expect("2 in the queue"), self.click("Exit"),
                                           self.expect("2 listings are not finished"), exit_now]
        await self.start()
        self.assertEqual(self.market.changes, [("1a", 100)])

    async def finish_with_a_refusal(self, *answers):
        """Sell three items, press Finish while they are queued, and let Roblox refuse the second one."""
        self.make(market=Market(count=3))
        self.market.pause.clear()
        self.market.errors[2] = AccountError("Refused")
        shown, answers = [], iter(answers)

        async def choose(title, options, **_):
            if "want to do" in title:
                return "sell"
            options = {option.value: option.hint for option in (options() if callable(options) else options)}
            shown.append((title, options))
            self.market.pause.set()
            if (answer := next(answers)) == "retry":
                self.market.errors.clear()
            self.assertIn(answer, options)
            return answer
        self.console.choose = choose
        await self.start()
        return shown

    async def test_listings_that_fail_after_finish_can_be_tried_again(self):
        shown = await self.finish_with_a_refusal("finish", "retry", "finish", "keep")
        self.assertEqual([title for title, _ in shown], [
            *["No items left"] * 3, "All items are done. Show the processed ones again next time?"])
        self.assertEqual(shown[0][1]["finish"], "waits for 3 listings")
        self.assertEqual((shown[1][1]["retry"], shown[1][1]["finish"]), ("2 items", "failed items come back next time"))
        self.assertEqual([copy for copy, _ in self.market.changes], ["1a", "2a", "3a"])
        self.assertEqual(self.seller.seen, {1, 2, 3})

    async def test_unlisted_items_are_not_called_done_and_come_back(self):
        shown = await self.finish_with_a_refusal("finish", "finish", "keep")
        self.assertRegex(shown[-1][0], "^2 items were not listed and come back next time")
        self.assertEqual(self.seller.seen, {1})
        bar = "".join(part for part, *_ in self.seller.console_panel._progress(self.console.dimensions, None))
        self.assertTrue(bar.endswith("0 left · 1 listed · 2 failed"), bar)

    async def test_partly_listed_item_counts_as_failed(self):
        seller = await self.load()
        await seller.apply_action(seller.current, "sell", report=self.report)
        await self.settle()
        seller.queue.listings[1].error = "HTTP 403"
        seller.seen.clear()
        bar = "".join(part for part, *_ in seller.console_panel._progress(self.console.dimensions, None))
        self.assertRegex(bar, "left · 1 failed")
        self.assertNotIn("listed", bar)
        self.assertEqual(seller.failed_items, [seller.items[0]])

    async def test_ctrl_c_finishes_the_current_copy_in_both_modes(self):
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.make(market=Market(count=3, copies=2), auto=auto)
                self.market.pause.clear()
                self.console.terminal.events[:] = ([] if auto else ["enter", "enter"])

                async def leave():
                    while not self.seller.queue.listings:
                        await asyncio.sleep(0.01)
                    await asyncio.sleep(0.2)
                    self.console.interrupt()
                    await asyncio.sleep(0.05)
                    self.console.interrupt()
                    await asyncio.sleep(0.05)
                    self.market.pause.set()
                helper = asyncio.create_task(leave())
                with self.assertRaises(ConsoleExit):
                    await self.start()
                await helper
                self.assertEqual(self.market.changes, [("1a", 100)])
                self.assertFalse(self.seller.seen)
                self.assertIsNone(Display.sink)

    async def test_everything_fits_common_windows(self):
        seller = await self.load()
        item = seller.current
        await seller.apply_action(seller.current, "price", 120, report=self.report)
        item.picture = [[("#" * 22, "")] for _ in range(11)]
        panel = seller.console_panel
        self.console._screens[None] = panel.view, True
        for (columns, lines), picture, chart in (((120, 30), True, True), ((100, 30), False, True), ((80, 30), True, False),
                                                 ((80, 45), True, True), ((60, 20), False, False),
                                                 ((130, 34), True, True), ((180, 42), True, True), ((180, 70), True, True)):
            with self.subTest(columns=columns, lines=lines):
                self.console.dimensions = type(self.console.dimensions)((columns, lines))
                rows = ["".join(text for text, *_ in line) for line in panel.view(self.console.size())]
                if columns >= 78:
                    self.assertLess(max(map(len, rows)), columns)
                self.assertEqual(any("####" in row for row in rows), picture)
                self.assertEqual(any("180 days" in row for row in rows), chart)
                Display.sink = self.console.add_event
                task = asyncio.create_task(self.console.choose(
                    f"Sell {item.name}?", lambda: panel._menu(item), field=panel._usable_field, keys={"right": "right"}))
                await asyncio.sleep(0.05)
                shown = "\n".join(self.console._last_lines)
                Display.sink = None
                task.cancel()
                self.assertLessEqual(len(self.console._last_lines), lines)
                for text in ("Price", "Sell for 120 Robux", "Exit", "Hat 1", *(["AutoSeller"] if lines >= 30 else [])):
                    self.assertIn(text, shown)

    async def test_chart_uses_the_room_next_to_the_header(self):
        seller = await self.load()
        seller.current.picture = [[("#" * 22, "")] for _ in range(11)]

        def rows(lines, columns=160):
            self.console.dimensions = type(self.console.dimensions)((columns, lines))
            return ["".join(text for text, *_ in line) for line in seller.console_panel.view(self.console.size())]

        def place(shown):
            heading = next(number for number, row in enumerate(shown) if "180 days" in row)
            return heading, next(number for number, row in enumerate(shown) if "01" in row and "/01" in row) - heading - 1
        shown = rows(42)
        self.assertRegex(shown[1], r"AutoSeller v.*Settings \(S\).*Average price by day .* 180 days")
        self.assertEqual(place(shown), (1, 16))
        self.assertEqual([place(rows(lines)) for lines in (30, 50, 90)], [(1, 9), (1, 24), (1, 30)])
        seller.cookie.expired = True  # This message is wider than the room on the left.
        shown = rows(42)
        self.assertTrue(shown[4].endswith("save it"))
        self.assertEqual(place(shown), (5, 14))
        seller.cookie.expired = False
        # Without the picture the line with the account needs the whole width.
        seller.current.picture = None
        self.assertEqual(place(rows(42))[0], 3)
