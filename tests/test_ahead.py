"""Going on to the next item at once, and what the card tells about the run and the user's own offer."""
import asyncio
import re
import unittest
from contextlib import nullcontext
from datetime import timedelta
from time import monotonic
from unittest.mock import AsyncMock, patch

from core.roblox.client import AccountError, Auth, RobloxError
from core.roblox.item import Item
from core.screens.panel import LOADED, WAITING, ConsolePanel
from tests.test_selling import Market, SellerCase

CDN = "https://tr.rbxcdn.com/picture.png"


def text(line):
    return "".join(part for part, *_ in line)


class AheadTests(SellerCase):
    async def load_many(self, count=60, **options):
        market = Market(count=count, **options)
        market.catalog = dict.fromkeys(market.copies, 200)
        return await self.load(market=market)

    def make(self, **options):
        seller = super().make(**options)
        seller.sort_items_by = "price"  # All prices are the same, so the items come in the order of their numbers.
        return seller

    def requests_for(self, number):
        return [url.rsplit("/", 1)[-1] for url in self.market.calls if f"/item-{number}/" in url]

    async def test_next_items_are_ready_before_the_user_gets_there(self):
        seller = await self.load_many()
        seller.inventory.load_ahead()
        await seller.inventory.ahead_task
        self.assertEqual(len(seller.items), 1 + seller.inventory.items_ahead)
        self.market.calls.clear()
        self.market.pause.clear()  # Roblox is slow to list, which must not hold up the user.
        for number in range(1, 6):
            self.assertEqual(seller.current.id, number)
            await seller.apply_action(seller.current, "sell", report=self.report)
            await seller._advance_task
        self.assertEqual((seller.current.id, seller.queue.pending_count), (6, 5))
        self.assertFalse(self.requests_for(6))
        await seller.inventory.ahead_task
        self.assertEqual(len(seller.items), 6 + seller.inventory.items_ahead)
        self.market.pause.set()
        await self.settle()
        self.assertEqual(self.market.changes, [(f"{number}a", 199) for number in range(1, 6)])

    async def test_failed_loading_in_advance_is_repeated_when_the_item_is_needed(self):
        seller = await self.load_many(count=3)
        request, failures = seller.auth.request, [RobloxError("HTTP 503")] * 2  # One is retried at once.

        async def failing(method, url, **options):
            if "/item-2/" in url and failures:
                raise failures.pop()
            return await request(method, url, **options)
        seller.auth.request = failing
        seller.inventory.load_ahead()
        await seller.inventory.ahead_task
        self.assertEqual(len(seller.items), 1)
        await seller.apply_action(seller.current, "skip", report=self.report)
        await seller._advance_task
        self.assertEqual((seller.current.id, seller.advance_error), (2, None))

    async def test_items_load_together_and_keep_their_order(self):
        market = Market(count=8)
        market.copies[3] = []
        seller = await self.load(market=market)
        request, first_loaded, running = seller.auth.request, asyncio.Event(), set()
        self.addCleanup(first_loaded.set)

        async def slow(method, url, **options):
            number = int(url.split("/item-")[1].split("/")[0])
            running.add(number)
            if number == 2:
                await first_loaded.wait()
            return await request(method, url, **options)
        seller.auth.request = slow
        seller.inventory.load_ahead()
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual((running, len(seller.items)), ({2, 3, 4, 5}, 1))
        first_loaded.set()
        await seller.inventory.ahead_task
        self.assertEqual([item.id for item in seller.items], [1, 2, 4, 5, 6, 7, 8])
        self.assertFalse(seller.inventory._item_tasks)
        self.assertEqual(self.requests_for(5).count("resellable-instances"), 1)

    async def test_old_failure_of_a_later_item_is_not_shown(self):
        seller = await self.load_many(count=4)
        request, failures = seller.auth.request, {2: RobloxError("HTTP 500"), 3: RobloxError("HTTP 503")}

        async def failing(method, url, **options):
            if error := failures.pop(int(url.split("/item-")[1].split("/")[0]), None):
                raise error
            return await request(method, url, **options)
        seller.auth.request = failing
        seller.inventory.load_ahead()
        await seller.inventory.ahead_task
        self.assertFalse(failures)
        for number in (2, 3):
            await seller.apply_action(seller.current, "skip", report=self.report)
            await seller._advance_task
            self.assertEqual((seller.current.id, seller.advance_error), (number, None))

    async def test_pictures_are_drawn_in_advance_and_the_nearest_first(self):
        drawn, go_on = [], asyncio.Event()

        async def draw(seller, item):
            drawn.append(item.id)
            await go_on.wait()
            item.picture = [[("#", "")]]
        images = AsyncMock(return_value=dict.fromkeys(range(1, 61), CDN))
        with patch("core.inventory.get_assets_thumbnails", new=images), patch("core.pictures.PictureLoader._load_picture", new=draw):
            seller = await self.load_many()
            self.assertEqual(seller.current.picture, [])
            await seller.inventory.load_position(20)
            self.assertEqual(drawn, [1, 2, 3])
            seller.current_index = 10
            go_on.set()
            while seller.pictures.tasks:
                await asyncio.sleep(0)
            # Prices are known for 21 items only, but pictures do not have to wait for them.
            self.assertEqual(drawn, [1, 2, 3, *range(11, 52)])
            seller.current_index = 11
            seller.pictures.load()
            while seller.pictures.tasks:
                await asyncio.sleep(0)
            self.assertEqual(drawn[-1], 52)
            self.assertEqual(len(drawn), len(set(drawn)))

    async def test_slow_discord_message_does_not_hold_up_the_queue(self):
        seller = await self.load_many(count=3)
        sent = asyncio.Event()

        async def send(*_):
            await sent.wait()
        seller.sale_webhook, seller.queue.send_sale_webhook = True, AsyncMock(side_effect=send)
        for _ in range(2):
            await seller.apply_action(seller.current, "sell", report=self.report)
            await seller._advance_task
        async with asyncio.timeout(2):
            while len(self.market.changes) < 2:
                await asyncio.sleep(0)
        sent.set()
        await self.settle()
        self.assertEqual(seller.queue.send_sale_webhook.await_count, 2)

    async def test_copies_are_checked_again_only_when_that_matters(self):
        for name, keep_copy, lifetime, expected in (("fresh", 0, 5, 1), ("old", 0, 0, 2), ("one to keep", 1, 5, 2)):
            with self.subTest(name), patch.object(Item, "copies_lifetime", timedelta(minutes=lifetime)):
                seller = await self.load_many(count=1, copies=2)
                seller.keep_copy = keep_copy
                await seller.apply_action(seller.current, "sell", report=self.report)
                await self.settle()
                self.assertEqual(self.requests_for(1).count("resellable-instances"), expected)
                self.assertEqual(len(self.market.changes), 2 - keep_copy)

    async def test_copies_are_checked_again_after_a_failure(self):
        seller = await self.load_many(count=1)
        self.market.errors[1] = RobloxError("HTTP 400")
        item = seller.current
        await seller.apply_action(item, "sell", report=self.report)
        await self.settle()
        self.market.errors.clear()
        await seller.apply_action(item, "sell", report=self.report)
        await self.settle()
        self.assertEqual(self.requests_for(1).count("resellable-instances"), 2)
        self.assertEqual(self.market.changes, [("1a", 199)])

    async def test_presence_is_updated_once_for_each_item(self):
        seller = await self.load_many(count=2)
        seller.presence.client = AsyncMock()
        await asyncio.gather(*(seller.presence.update() for _ in range(3)))
        self.assertEqual(seller.presence.client.update.await_count, 1)
        self.assertEqual(seller.presence.client.update.await_args.kwargs["state"], "Item 1 of 2")


class InventoryTests(SellerCase):
    """The first item opens while the rest of the inventory is still loading."""

    def make(self, **options):
        seller = super().make(**options)
        seller.sort_items_by = "price"
        seller.inventory.retries = 0, 0
        return seller

    async def load_pages(self, numbers, page_size, *errors):
        market = Market(count=max(numbers))
        market.copies = {number: market.copies[number] for number in numbers}
        market.page_size, market.inventory_errors = page_size, list(errors)
        market.next_pages.clear()
        return await self.load(market=market)

    def details(self):
        return sum(url.endswith("/catalog/items/details") for url in self.market.calls)

    async def test_first_item_opens_before_the_rest_is_found(self):
        seller = await self.load_pages(range(1, 251), 100)
        self.assertEqual((seller.current.id, seller.inventory.total, seller.inventory.checked_count), (1, 100, 100))
        self.assertEqual((seller.inventory.shown_total, seller.inventory.loading), ("100+", True))
        line = text(seller.console_panel._progress(self.console.dimensions, seller.current))
        self.assertRegex(line, r"━··· +Item 1 of 100\+ · 100 left · 1 loaded · 99 not loaded · loading inventory: 100 checked$")
        self.market.pause.clear()
        await seller.apply_action(seller.current, "sell", report=self.report)
        await seller._advance_task
        await seller.inventory.ahead_task
        line = text(seller.console_panel._progress(self.console.dimensions, seller.current))
        self.assertIn("99 left · 1 in the queue · 41 loaded · 58 not loaded · loading inventory", line)
        self.market.next_pages.set()
        await seller.inventory.search_task
        self.assertEqual((seller.inventory.shown_total, seller.inventory.checked_count, self.details()), ("250", 250, 3))
        line = text(seller.console_panel._progress(self.console.dimensions, seller.current))
        self.assertNotRegex(line, "···|loading inventory")

    async def test_small_pages_are_checked_together(self):
        seller = await self.load_pages(range(1, 251), 30)
        self.assertEqual(seller.inventory.total, 30)
        self.market.next_pages.set()
        await seller.inventory.search_task
        self.assertEqual((seller.inventory.total, self.details()), (250, 4))

    async def test_user_who_is_faster_than_the_inventory_waits_for_it(self):
        seller = await self.load_pages((1, 2), 1)
        await seller.apply_action(seller.current, "skip", report=self.report)
        await asyncio.sleep(0.01)
        self.assertEqual((seller.advancing, seller.done), (True, False))
        self.market.next_pages.set()
        await asyncio.wait_for(seller._advance_task, 2)
        self.assertEqual((seller.current.id, seller.done), (2, False))
        await seller.apply_action(seller.current, "skip", report=self.report)
        await asyncio.wait_for(seller._advance_task, 2)
        self.assertTrue(seller.done)

    async def test_later_items_are_sorted_in_without_disturbing_those_that_load(self):
        seller = await self.load_pages((5, 6, 7, 1, 2), 3)
        request, go_on = seller.auth.request, asyncio.Event()
        self.addCleanup(go_on.set)

        async def slow(method, url, **options):
            if "/item-6/" in url:
                await go_on.wait()
            return await request(method, url, **options)
        seller.auth.request, seller.inventory.items_at_once = slow, 1
        seller.inventory.load_ahead()
        await asyncio.sleep(0.01)
        self.market.next_pages.set()
        await seller.inventory.search_task
        self.assertEqual([item.id for item in seller.inventory.pending], [6, 1, 2, 7])
        go_on.set()
        await seller.inventory.ahead_task
        self.assertEqual([item.id for item in seller.items], [5, 6, 1, 2, 7])

    async def test_failed_page_is_tried_again_without_repeating_items(self):
        seller = await self.load_pages(range(1, 6), 2, RobloxError("HTTP 503"), RobloxError("HTTP 500"))
        self.market.next_pages.set()
        await seller.inventory.search_task
        self.assertEqual((seller.inventory.total, seller.inventory.checked_count), (5, 5))
        await seller.inventory.load_position(9)
        self.assertEqual([item.id for item in seller.items], [1, 2, 3, 4, 5])

    async def test_selling_goes_on_when_the_rest_cannot_be_loaded(self):
        for errors, left in (([RobloxError("HTTP 503")] * 5, 2), ([AccountError("Cookie")] * 5, 4), ([KeyError("data")] * 5, 4)):
            with self.subTest(errors[0]), self.assertLogs(level="ERROR") if left == 4 and "data" in str(errors[0]) else nullcontext():
                seller = await self.load_pages(range(1, 6), 2, *errors)
                self.market.next_pages.set()
                await seller.inventory.search_task
                self.assertEqual((len(self.market.inventory_errors), seller.inventory.shown_total), (left, "2"))
                self.assertFalse(await seller.inventory.load_position(2))

    async def test_error_before_the_first_item_is_raised(self):
        seller = self.make(market=Market(count=1))
        seller.auth.request = AsyncMock(side_effect=RobloxError("HTTP 503"))
        self.addAsyncCleanup(seller.auth.close_session)
        with self.assertRaisesRegex(RobloxError, "503"):
            await seller.inventory.open()
        self.assertEqual((seller.inventory.loading, seller.auth.request.await_count), (False, 1))

    async def test_inventory_leaves_requests_for_prices(self):
        with patch("core.inventory.Inventory.batches_a_minute", 1):
            seller = await self.load_pages(range(1, 301), 100)
            self.market.next_pages.set()
            await asyncio.sleep(0.05)
            self.assertEqual(self.details(), 1)
            seller.inventory.pending.clear()  # Now the user has to wait for the inventory.
            async with asyncio.timeout(3):
                while self.details() == 1:
                    await asyncio.sleep(0.05)

    async def test_prices_are_updated_in_the_order_of_the_items(self):
        seller = self.make()
        self.addAsyncCleanup(seller.auth.close_session)
        seller.inventory.price_book.remember({"id": number, "lowestResalePrice": number * 10} for number in (5, 6, 1, 2))
        seller.inventory.price_book.arrange([1, 9, 2, 5])
        self.assertEqual(list(seller.inventory.price_book._offers), [1, 2, 5, 6])
        self.assertEqual(seller.inventory.price_book._offers[5][0], 50)


class ProgressTests(SellerCase):
    def bar(self, columns=130):
        line = self.seller.console_panel._progress(type(self.console.dimensions)((columns, 50)), self.seller.console_panel.item)
        return [len(part) for part, *_ in line if part and not part.strip("━")], text(line)

    def styles(self):
        line = self.seller.console_panel._progress(self.console.dimensions, self.seller.console_panel.item)
        return [style for part, style, *_ in line if part and not part.strip("━")]

    async def test_progress_explains_every_colour_in_the_order_of_the_bar(self):
        seller = await self.load(market=Market(count=8))
        self.assertEqual(self.bar(160), ([5, 35], "  " + "━" * 40 + "  Item 1 of 8 · 8 left · 1 loaded · 7 not loaded"))
        for action in ("sell", "skip", "sell", "sell"):
            if seller.current.id == 3:
                await self.settle()
                self.market.pause.clear()
            await seller.apply_action(seller.current, action, report=self.report)
            await seller._advance_task
        seller.queue.listings[4].pending, seller.queue.listings[4].error = False, "HTTP 500"
        lengths, line = self.bar(160)
        self.assertEqual(lengths, [5, 5, 5, 5, 20])  # The skipped item has no part.
        self.assertTrue(line.endswith(
            "Item 5 of 8 · 4 left · 1 listed · 1 in the queue · 1 failed · 1 loaded · 3 not loaded"), line)
        parts = seller.console_panel._progress(type(self.console.dimensions)((160, 50)), seller.current)
        colours = [style for part, style in parts if part.strip() and not part.strip("━")]
        names = [style for part, style in parts if re.match(r"\d+ (?!left)", part)]
        self.assertEqual((colours, len(set(colours))), (names, 5))
        for columns in (60, 80, 100, 120):
            lengths, line = self.bar(columns)
            self.assertEqual(sum(lengths), max(12, columns // 4))
            self.assertLessEqual(len(line), columns - 1)
        self.assertIn("  Item 5 of 8", self.bar(120)[1])
        self.assertIn("  1 listed", self.bar(100)[1])

    async def test_skipped_and_blacklisted_items_are_not_on_the_bar(self):
        seller = await self.load(market=Market(count=6))
        for action in ("blacklist", "skip", "sell", "sell"):
            await seller.apply_action(seller.current, action, report=self.report)
            await seller._advance_task
        await self.settle()
        for failed in (3, 4):
            seller.queue.listings[failed].count, seller.queue.listings[failed].error = 0, "HTTP 500"
            seller.seen.discard(failed)
        ending = "Item 5 of 6 · 2 left · {}1 loaded · 1 not loaded"
        self.assertTrue(self.bar(160)[1].endswith(ending.format("2 failed · ")), self.bar(160)[1])
        # Giving up on a failed item takes it off the bar too.
        await seller.apply_action(seller.items[2], "blacklist", report=self.report)
        await seller.apply_action(seller.items[3], "skip", report=self.report)
        lengths, line = self.bar(160)
        self.assertTrue(line.endswith("  " + ending.format("")), line)
        self.assertEqual((lengths, self.styles()), ([20, 20], [LOADED, WAITING]))

    async def test_more_items_make_the_parts_narrower_and_not_the_bar_longer(self):
        seller = await self.load(market=Market(count=60))
        seller.inventory.load_ahead()
        await seller.inventory.ahead_task
        self.assertEqual((self.bar(160)[0], self.styles()), ([28, 12], [LOADED, WAITING]))
        seller.inventory.pending.extend([seller.items[-1]] * 1000)
        self.assertEqual(self.bar(160)[0], [1, 39])
        seller.inventory.loading = True
        lengths, line = self.bar(160)
        self.assertEqual((sum(lengths), line.count("·", 0, 42)), (37, 3))

    def test_bar_always_has_its_length_and_shows_every_state(self):
        share = ConsolePanel._share
        for counts in ([1], [1, 1, 1, 1, 1, 9999], [45, 45, 7, 1, 1, 1], [20, 20, 20, 20, 19, 1], [1000, 1]):
            for width in (9, 12, 37, 40):
                lengths = share(counts, width)
                self.assertEqual((sum(lengths), min(lengths) > 0), (width, True), (counts, width))
        self.assertEqual(share([], 40), [])

    async def test_bar_shows_no_waiting_part_only_at_the_end(self):
        seller = await self.load(market=Market(count=100))
        while not seller.done:
            await seller.apply_action(seller.current, "skip", report=self.report)
            await seller._advance_task
            if not seller.done:
                self.assertIn(self.styles()[-1], (LOADED, WAITING), seller.left_count)
        self.assertEqual((seller.left_count, self.bar(160)[0], self.styles()), (0, [40], [WAITING]))

    async def test_items_without_copies_leave_the_total(self):
        market = Market(count=3)
        market.copies[2] = []
        seller = await self.load(market=market)
        self.assertEqual((seller.inventory.total, seller.left_count), (3, 3))
        await seller.inventory.load_position(1)
        self.assertEqual((seller.inventory.total, seller.left_count), (2, 2))


class OwnOfferTests(SellerCase):
    def setUp(self):
        super().setUp()
        delay = patch("core.seller.PLACE_DELAY", 0)
        delay.start()
        self.addCleanup(delay.stop)

    async def load_listed(self, *own, offers=None, lowest=101, count=2):
        market = Market(count=count, copies=max(1, len(own)))
        for row, price in zip(market.copies[1], own):
            row.update(saleState="OnSale", price=price)
        market.lowest[1], market.catalog = lowest, {1: lowest, 2: 101}
        if offers:
            market.offers[1] = offers
        return await self.load(market=market)

    async def look_up(self, item):
        self.seller.look_up_place(item)
        while self.seller._side_tasks:
            await asyncio.sleep(0)

    def resellers(self):
        return sum(url.endswith("/resellers") for url in self.market.calls)

    async def test_own_offer_compared_with_others(self):
        for own, offers, before, after in (
            ((950,), [("1a", 950), ("x", 950), ("y", 998)], ("950 · lowest price", True), ("950 · first, next 950", True)),
            ((950,), [("x", 950), ("1a", 950)], ("950 · lowest price", True), ("950 · #2, same as lowest", False)),
            ((1021,), [("x", 950), ("y", 998), ("1a", 1021)], ("1,021 · 71 above lowest", False),
             ("1,021 · #3, 71 above lowest", False)),
            ((950, 990), [("1a", 950), ("1b", 990)], ("from 950 · lowest price", True),
             ("from 950 · first, no other offers", True)),
        ):
            with self.subTest(after=after):
                seller = await self.load_listed(*own, offers=offers, lowest=950)
                item = seller.current
                self.assertEqual(item.describe_own_offer(), before)
                price = item.price_to_sell
                await self.look_up(item)
                self.assertEqual(item.describe_own_offer(), after)
                self.assertEqual(item.price_to_sell, price)

    async def test_place_is_looked_up_only_for_own_offers_and_not_repeated(self):
        seller = await self.load_listed(950, lowest=950)
        first = seller.current
        await seller.inventory.load_position(1)
        await self.look_up(seller.items[1])
        self.assertEqual((self.resellers(), seller.items[1].describe_own_offer()), (0, None))
        seller.look_up_place(first)
        await self.look_up(seller.items[1])  # The user has passed by the first item.
        self.assertEqual(self.resellers(), 0)
        self.seller.auth.request = AsyncMock(side_effect=RobloxError("HTTP 500"))
        for _ in range(3):
            await self.look_up(first)
        self.assertEqual(seller.auth.request.await_count, 1)
        self.assertEqual(first.describe_own_offer(), ("950 · lowest price", True))

    async def test_new_listing_is_shown_as_the_own_offer(self):
        seller = await self.load_listed(lowest=101, offers=[("1a", 100), ("x", 101)])
        item = seller.current
        await seller.apply_action(item, "sell", report=self.report)
        await self.settle()
        self.assertEqual(item.describe_own_offer(), ("100 · lowest price", True))
        await self.look_up(item)
        self.assertEqual(item.describe_own_offer(), ("100 · first, next 101", True))
        await seller.take_off_sale(item)
        self.assertIsNone(item.describe_own_offer())

    async def test_card_shows_the_kind_and_the_own_offer(self):
        seller = await self.load_listed(950, lowest=950)
        card = [text(line) for line in seller.console_panel._card(seller.current)]
        self.assertIn(" UGC Limited  by ", card[1])
        self.assertIn(" Your lot  950 · lowest price", card)
        await seller.inventory.load_position(1)
        self.assertIn("not on sale", text(seller.console_panel._card(seller.items[1])[-1]))

    def test_kind_follows_the_restrictions(self):
        for restrictions, kind in ((["Collectible"], "UGC Limited"), (["Limited"], "Limited"),
                                   (["LimitedUnique"], "Limited"), (["Collectible", "Limited"], "Limited")):
            with self.subTest(restrictions):
                item = Item({"id": 1, "name": "Hat", "collectibleItemId": "item-1", "creatorTargetId": 1,
                             "itemRestrictions": restrictions}, None)
                self.assertEqual(item.kind, kind)

    async def test_only_a_wait_that_holds_up_the_user_is_announced(self):
        seller = await self.load_listed(lowest=101)
        auth, panel = Auth("test"), seller.console_panel
        seller.auth.quota_wait = auth.quota_wait
        self.addAsyncCleanup(auth.close_session)

        def announced():
            return "Roblox allows no more requests" in "".join(map(text, panel.view(self.console.dimensions)))
        for method, name, listing in (("GET", "resale-data", False), ("PATCH", "resale", True)):
            auth._resume_at[method, "apis.roblox.com", name] = monotonic() + 60
            waiting = asyncio.create_task(auth.request(method, f"https://apis.roblox.com/item/{name}"))
            await asyncio.sleep(0)
            waiting.cancel()
            self.assertEqual(announced(), listing)
            panel._refreshing = True
            self.assertTrue(announced())
            panel._refreshing = False


if __name__ == "__main__":
    unittest.main()
