"""Going on to the next item at once, and what the card tells about the run and the user's own offer."""
import asyncio
import unittest
from datetime import timedelta
from time import monotonic
from unittest.mock import AsyncMock, patch

from core.clients import Auth, RobloxError
from core.console import DIM
from core.console_panel import EMPTY, READY
from core.instances import Item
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
        seller.load_ahead()
        await seller._ahead_task
        self.assertEqual(len(seller.items), 1 + seller.items_ahead)
        self.market.calls.clear()
        self.market.pause.clear()  # Roblox is slow to list, which must not hold up the user.
        for number in range(1, 6):
            self.assertEqual(seller.current.id, number)
            await seller.apply_action(seller.current, "sell", report=self.report)
            await seller._advance_task
        self.assertEqual((seller.current.id, seller.pending_listings), (6, 5))
        self.assertFalse(self.requests_for(6))
        await seller._ahead_task
        self.assertEqual(len(seller.items), 6 + seller.items_ahead)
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
        seller.load_ahead()
        await seller._ahead_task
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
        seller.load_ahead()
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual((running, len(seller.items)), ({2, 3, 4, 5}, 1))
        first_loaded.set()
        await seller._ahead_task
        self.assertEqual([item.id for item in seller.items], [1, 2, 4, 5, 6, 7, 8])
        self.assertFalse(seller._item_tasks)
        self.assertEqual(self.requests_for(5).count("resellable-instances"), 1)

    async def test_old_failure_of_a_later_item_is_not_shown(self):
        seller = await self.load_many(count=4)
        request, failures = seller.auth.request, {2: RobloxError("HTTP 500"), 3: RobloxError("HTTP 503")}

        async def failing(method, url, **options):
            if error := failures.pop(int(url.split("/item-")[1].split("/")[0]), None):
                raise error
            return await request(method, url, **options)
        seller.auth.request = failing
        seller.load_ahead()
        await seller._ahead_task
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
        with patch("main.get_assets_thumbnails", new=images), patch("main.AutoSeller._load_picture", new=draw):
            seller = await self.load_many()
            self.assertEqual(seller.current.picture, [])
            await seller._load_position(20)
            self.assertEqual(drawn, [1, 2, 3])
            seller.current_index = 10
            go_on.set()
            while seller._picture_tasks:
                await asyncio.sleep(0)
            # Prices are known for 21 items only, but pictures do not have to wait for them.
            self.assertEqual(drawn, [1, 2, 3, *range(11, 52)])
            seller.current_index = 11
            seller.load_pictures()
            while seller._picture_tasks:
                await asyncio.sleep(0)
            self.assertEqual(drawn[-1], 52)
            self.assertEqual(len(drawn), len(set(drawn)))

    async def test_slow_discord_message_does_not_hold_up_the_queue(self):
        seller = await self.load_many(count=3)
        sent = asyncio.Event()

        async def send(*_):
            await sent.wait()
        seller.sale_webhook, seller.send_sale_webhook = True, AsyncMock(side_effect=send)
        for _ in range(2):
            await seller.apply_action(seller.current, "sell", report=self.report)
            await seller._advance_task
        async with asyncio.timeout(2):
            while len(self.market.changes) < 2:
                await asyncio.sleep(0)
        sent.set()
        await self.settle()
        self.assertEqual(seller.send_sale_webhook.await_count, 2)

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
        seller.rich_presence = AsyncMock()
        await asyncio.gather(*(seller._update_presence() for _ in range(3)))
        self.assertEqual(seller.rich_presence.update.await_count, 1)
        self.assertEqual(seller.rich_presence.update.await_args.kwargs["state"], "Item 1 of 2")


class ProgressTests(SellerCase):
    def bar(self, columns=130):
        line = self.seller.console_panel._progress(type(self.console.dimensions)((columns, 50)), self.seller.console_panel.item)
        return [len(part) for part, *_ in line if part and not part.strip("━")], text(line)

    def styles(self):
        line = self.seller.console_panel._progress(self.console.dimensions, self.seller.console_panel.item)
        return [style for part, style, *_ in line if part and not part.strip("━")]

    async def test_progress_counts_listed_queued_skipped_and_remaining_items(self):
        seller = await self.load(market=Market(count=8))
        self.assertEqual(self.bar()[0], [40])
        self.assertIn("Item 1 of 8 · 8 left · listed so far: 0", self.bar()[1])
        for action in ("sell", "skip", "sell"):
            if seller.current.id == 3:
                await self.settle()
                self.market.pause.clear()
            await seller.apply_action(seller.current, action, report=self.report)
            await seller._advance_task
        lengths, line = self.bar()
        self.assertEqual(lengths, [5, 5, 5, 25])
        self.assertIn("Item 4 of 8 · 5 left · listed so far: 1 · 1 in the queue", line)
        self.assertLessEqual(len(self.bar(80)[1]), 80)

    async def test_bar_is_full_only_at_the_end(self):
        seller = await self.load(market=Market(count=100))
        while not seller.done:
            await seller.apply_action(seller.current, "skip", report=self.report)
            await seller._advance_task
            if not seller.done:
                self.assertEqual(self.styles()[-1], EMPTY, seller.left_count)
        self.assertEqual((seller.left_count, self.bar()[0], self.styles()), (0, [40], [DIM]))

    async def test_loaded_items_are_shown_on_the_bar(self):
        seller = await self.load(market=Market(count=60))
        self.assertNotIn("loaded", self.bar()[1])
        seller.load_ahead()
        await seller._ahead_task
        self.assertEqual((self.bar()[0], self.styles()), ([27, 13], [READY, EMPTY]))
        self.assertIn("Item 1 of 60 · 60 left · 40 loaded · listed so far: 0", self.bar()[1])
        # The bar itself is more useful than the number in a small window.
        self.assertNotIn("loaded", self.bar(60)[1])
        self.assertEqual(self.styles(), [READY, EMPTY])

    async def test_items_without_copies_leave_the_total(self):
        market = Market(count=3)
        market.copies[2] = []
        seller = await self.load(market=market)
        self.assertEqual((seller.item_count, seller.left_count), (3, 3))
        await seller._load_position(1)
        self.assertEqual((seller.item_count, seller.left_count), (2, 2))


class OwnOfferTests(SellerCase):
    def setUp(self):
        super().setUp()
        delay = patch("main.PLACE_DELAY", 0)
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
        await seller._load_position(1)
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
        await seller._load_position(1)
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
