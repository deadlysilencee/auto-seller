import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from core.config import FileSync
from core.purchases import BuyChecker
from core.roblox.client import AccountError, Auth, RobloxError
from core.roblox.item import Item, define_sale_price
from core.seller import AutoSeller
from discord_bot import start as start_discord
from discord_bot.visuals.view import ControlPanel

# The shared secret from the RFC 6238 test vectors.
SECRET = "GEZD GNBV GY3T QOJQ GEZD GNBV GY3T QOJQ"


def copy_row(instance, serial=None, held=False, price=None):
    return {"collectibleItemId": "item-a", "collectibleInstanceId": instance,
            "collectibleProductId": f"product-{instance}", "serialNumber": serial,
            "saleState": "OffSale" if price is None else "OnSale", "price": price, "isHeld": held}


class MarketplaceFixture:
    """Script the wire formats and record only simulated listing requests."""
    def __init__(self):
        self.copies = [copy_row("held", 1, held=True), copy_row("a"), copy_row("b")]
        self.patches = []
        self.lowest = 101
        self.fail_instance = None
        self.fail_page = False
        self.catalog_request = []
        self.inventory_params = []

    async def request(self, method, url, params=None, json=None):
        params = params or {}
        if url.endswith("/authenticated"):
            return {"id": 42, "name": "seller"}
        if url.endswith("/users/42/configuration"):
            return {"methods": [{"mediaType": "Authenticator", "enabled": True}]}
        if url.endswith("/users/42/inventory"):
            self.inventory_params.append(params)
            if params.get("cursor") == "more&items":
                return {"data": [{"assetId": 22}, {"assetId": 11}], "nextPageCursor": None}
            return {"data": [{"assetId": 11}], "nextPageCursor": "more&items"}
        if url.endswith("/catalog/items/details"):
            self.catalog_request += json["items"]
            return {"data": [
                {"id": 22, "itemRestrictions": []},
                {"id": 11, "name": "Example", "collectibleItemId": "item-a", "creatorTargetId": 5,
                 "itemRestrictions": ["Collectible"]},
            ]}
        if url.endswith("/marketplace-items/v1/items/details"):
            return [{"itemTargetId": 11, "errorCode": None, "resaleRestriction": 1}]
        if "thumbnails.roblox.com" in url:
            return {"data": []}
        if url.endswith("/resellable-instances"):
            if params.get("cursor"):
                if self.fail_page:
                    raise RobloxError("HTTP 503")
                return {"itemInstances": self.copies[1:], "nextPageCursor": None}
            return {"itemInstances": self.copies[:1], "nextPageCursor": "more copies"}
        if url.endswith("/get-resale-parameters"):
            return {"priceFloor": 95}
        if url.endswith("/resellers"):
            return {"data": [{"price": self.lowest}] if self.lowest else []}
        if url.endswith("/resale-data"):
            return {"priceDataPoints": [], "recentAveragePrice": 0}
        if method == "PATCH":
            instance = url.split("/")[-2]
            if instance == self.fail_instance:
                raise RobloxError("HTTP 403")
            self.patches.append((url, json))
            for row in self.copies:
                if row["collectibleInstanceId"] == instance:
                    row.update(saleState="OnSale", price=json["price"])
            return None
        raise AssertionError((method, url))


class SellingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = {"Cookie": "test", "Authenticator_2FA": {"Secret": SECRET}, "Discord_Bot": {}, "Webhook": {"OnBuy": {}, "OnSale": {}},
                  "Auto_Sell": {"Ask_Before_Sell": False, "Keep_Copy": 1, "Under_Cut": {"Type": "robux", "Value": 5}}}
        self.seller = AutoSeller(config, set(), set())
        self.api = MarketplaceFixture()
        self.seller.auth.request = self.api.request
        self.addAsyncCleanup(self.seller.auth.close_session)

    async def load(self):
        await self.seller.auth.fetch_user_info()
        await self.seller.inventory.open()

    async def test_entry_point_lists_copies_once_and_exits(self):
        self.seller.console.choose = AsyncMock(return_value="keep")
        await asyncio.wait_for(self.seller.start(), 2)
        self.assertTrue(self.seller.auth.session.closed)
        self.assertEqual([{"itemType": "Asset", "id": i} for i in (11, 22)], self.api.catalog_request)
        self.assertIn("Hat", self.api.inventory_params[0]["assetTypes"])
        self.assertEqual(self.api.inventory_params[1]["cursor"], "more&items")
        self.assertEqual(self.seller.queue.total_sold, 2)
        self.assertEqual(self.seller.seen, {11})
        self.assertEqual(self.api.patches, [
            (f"https://apis.roblox.com/marketplace-sales/v1/item/item-a/instance/{i}/resale",
             {"collectibleProductId": f"product-{i}", "isOnSale": True, "sellerId": 42,
              "sellerType": "User", "price": 96}) for i in ("a", "b")
        ])

    async def test_partial_failure_and_retry(self):
        await self.load()
        self.api.fail_instance = "b"
        self.seller.sale_webhook = True
        self.seller.queue.send_sale_webhook = AsyncMock()
        with self.assertRaisesRegex(RobloxError, "403"):
            await self.seller.apply_action(self.seller.current, "sell")
        self.seller.queue.send_sale_webhook.assert_awaited_once_with(self.seller.current, 1)
        self.assertEqual(self.seller.queue.total_sold, 1)
        self.assertFalse(self.seller.seen)
        self.api.fail_instance = None
        await self.seller.apply_action(self.seller.current, "sell")
        self.assertEqual(len(self.api.patches), 2)
        self.assertEqual(self.seller.seen, {11})

    async def test_next_item_loads_after_sale_and_can_retry_without_relisting(self):
        details = {
            asset_id: {"id": asset_id, "name": name, "collectibleItemId": item_id,
                       "creatorTargetId": 5, "itemRestrictions": ["Collectible"]}
            for asset_id, name, item_id in ((11, "First", "item-a"), (22, "Second", "item-b"))
        }
        next_checks = 0

        async def request(method, url, **kwargs):
            nonlocal next_checks
            if url.endswith("/item-b/resellable-instances"):
                next_checks += 1
                if next_checks == 1:
                    raise RobloxError("HTTP 503")
                rows = [dict(copy_row(instance), collectibleItemId="item-b") for instance in ("c", "d")]
                return {"itemInstances": rows, "nextPageCursor": None}
            return await self.api.request(method, url, **kwargs)

        self.seller.auth.request = request
        async def get_details(ids, auth):
            return {asset_id: details[asset_id] for asset_id in ids}

        with patch("core.inventory.get_items_details", new=get_details), \
             patch("core.inventory.get_resellable_ids", new=AsyncMock(return_value={11, 22})):
            await self.load()

        first = self.seller.current
        self.assertEqual(first.id, 11)
        self.assertEqual(self.seller.inventory.pending_count, 1)
        self.assertEqual(next_checks, 0)
        with self.assertRaisesRegex(RobloxError, "503"):
            await self.seller.apply_action(first, "sell")
        self.assertEqual(self.seller.seen, {11})
        self.assertEqual(self.seller.current, first)

        self.assertFalse(await self.seller.apply_action(first, "sell"))
        self.assertEqual(self.seller.current.id, 22)
        self.assertEqual(self.seller.current.price_to_sell, 96)
        self.assertEqual(self.seller.inventory.pending_count, 0)
        self.assertEqual(next_checks, 2)
        self.assertEqual(len(self.api.patches), 2)

    async def test_failed_page_does_not_replace_inventory_or_list(self):
        await self.load()
        item = self.seller.current
        original = list(item.collectibles)
        self.api.fail_page = True
        with self.assertRaisesRegex(RobloxError, "503"):
            await self.seller.apply_action(item, "sell")
        self.assertEqual(original, item.collectibles)
        self.assertFalse(self.api.patches)
        self.assertFalse(self.seller.seen)

    async def test_no_anchors_in_auto_and_manual_price_floor(self):
        self.api.lowest = None
        await self.load()
        item = self.seller.current
        self.assertIsNone(item.price_to_sell)
        with self.assertRaisesRegex(ValueError, "95"):
            await self.seller.apply_action(item, "price", 94)
        await self.seller.apply_action(item, "price", 110)
        self.assertEqual(item.price_to_sell, 110)
        await item.prepare(5, "robux")
        await self.seller.start_selling()
        self.assertTrue(self.seller.done)
        self.assertFalse(self.seller.seen)
        self.assertFalse(self.api.patches)

    async def test_serials_reserves_and_existing_listings(self):
        self.api.copies = [copy_row("rare", 1), copy_row("second", 2), copy_row("third", 3),
                           copy_row("listed", 4, price=101), copy_row("unknown")]
        self.seller.keep_serials = 1
        self.seller.keep_copy = 3
        self.seller.skip_if_cheapest = True
        await self.load()
        await self.seller.apply_action(self.seller.current, "sell")
        self.assertEqual([body["collectibleProductId"] for _, body in self.api.patches], ["product-third"])

    async def test_own_cheapest_listing_is_matched_not_undercut(self):
        for own, lowest, expected in ((101, 101, 101), (120, 101, 96), (100, 101, 100), (90, 90, 95)):
            with self.subTest(own=own, lowest=lowest):
                self.api.copies = [copy_row("mine", price=own), copy_row("a"), copy_row("b")]
                self.api.lowest = lowest
                self.seller.inventory._items.clear()
                await self.load()
                self.assertEqual(self.seller.current.price_to_sell, expected)

    async def test_other_copies_join_own_cheapest_listing(self):
        self.api.copies = [copy_row("mine", price=101), copy_row("a"), copy_row("b")]
        self.seller.keep_copy = 0
        self.seller.skip_if_cheapest = True
        await self.load()
        await self.seller.apply_action(self.seller.current, "sell")
        self.assertEqual([(body["collectibleProductId"], body["price"]) for _, body in self.api.patches],
                         [("product-a", 101), ("product-b", 101)])

    async def test_concurrent_actions_cannot_list_item_twice(self):
        await self.load()
        item = self.seller.current
        applied = await asyncio.gather(self.seller.apply_action(item, "sell"), self.seller.apply_action(item, "sell"))
        self.assertEqual(applied, [True, False])
        self.assertEqual(self.seller.queue.total_sold, 2)

    async def test_manual_console_sets_an_explicit_price_with_no_offers(self):
        self.api.lowest = None
        self.seller.auto_sell = False
        answers = patch("core.console.plain.aioconsole.ainput", new=AsyncMock(side_effect=["1", "2", "90", "125", "1", "1", "1"]))
        with answers as ainput:
            await self.seller.start()
        self.assertEqual(ainput.await_count, 7)
        self.assertEqual([body["price"] for _, body in self.api.patches], [125, 125])

    async def test_blacklisted_card_in_catalog_response_is_never_listed(self):
        self.seller.blacklist.add(11)
        await self.seller.start()
        self.assertEqual(self.seller.queue.total_sold, 0)
        self.assertFalse(self.seller.seen)
        self.assertFalse(self.api.patches)

    async def test_held_since_loading_remains_retryable(self):
        await self.load()
        for row in self.api.copies:
            row["isHeld"] = True
        await self.seller.apply_action(self.seller.current, "sell")
        self.assertFalse(self.seller.seen)
        self.assertFalse(self.api.patches)

    async def test_discord_hybrid_command_registers(self):
        with patch("discord_bot.Bot.start", new_callable=AsyncMock) as connect:
            await start_discord(self.seller)
        connect.assert_awaited_once_with(self.seller.bot_token)

    def queue_second_item(self):
        second = Item({"id": 22, "name": "Second", "collectibleItemId": "item-b", "creatorTargetId": 5},
                      self.seller.auth)
        self.seller.inventory.pending.append(second)

        async def request(method, url, **kwargs):
            if url.endswith("/item-b/resellable-instances"):
                rows = [dict(copy_row(instance), collectibleItemId="item-b") for instance in ("c", "d")]
                return {"itemInstances": rows, "nextPageCursor": None}
            return await self.api.request(method, url, **kwargs)

        self.seller.auth.request = request

    async def test_auto_mode_continues_after_one_item_fails(self):
        await self.load()
        self.queue_second_item()
        self.api.fail_instance = "a"
        await self.seller._auto_selling()
        self.assertTrue(self.seller.done)
        self.assertEqual(self.seller.seen, {22})
        self.assertEqual([body["collectibleProductId"] for _, body in self.api.patches], ["product-d"])

    async def test_auto_mode_stops_when_the_account_needs_attention(self):
        await self.load()
        self.queue_second_item()
        self.seller.current.sell_collectibles = Mock(side_effect=AccountError("Cookie expired"))
        with self.assertRaisesRegex(AccountError, "Cookie expired"):
            await self.seller._auto_selling()
        self.assertEqual(self.seller.current.id, 11)
        self.assertFalse(self.api.patches)

    async def test_auto_mode_gives_up_when_the_next_item_never_loads(self):
        await self.load()
        self.seller.inventory._load_next = AsyncMock(side_effect=RobloxError("HTTP 503"))
        with self.assertRaisesRegex(RobloxError, "503"):
            await self.seller._auto_selling()
        self.assertEqual(self.seller.inventory._load_next.await_count, 3)
        self.assertEqual(len(self.api.patches), 2)

    async def test_failed_listing_can_be_retried_at_the_end(self):
        await self.load()
        self.api.fail_instance = "b"

        async def choose(title, options, **_):
            await asyncio.gather(*self.seller.queue.tasks)
            values = [option.value for option in (options() if callable(options) else options)]
            if "retry" in values:
                self.api.fail_instance = None
                return "retry"
            return "finish" if "finish" in values else "sell"

        self.seller.console.choose = choose
        with patch("core.display.Display.error") as error:
            self.assertTrue(await asyncio.wait_for(self.seller.console_panel.run(), 2))
        error.assert_called_once_with("Example: HTTP 403")
        self.assertEqual([body["collectibleProductId"] for _, body in self.api.patches], ["product-a", "product-b"])
        self.assertEqual(self.seller.seen, {11})

    async def test_failed_advance_offers_a_retry(self):
        await self.load()
        self.seller.inventory._load_next = AsyncMock(side_effect=[RobloxError("HTTP 503"), False])
        self.seller.console.choose = AsyncMock(side_effect=["sell", "reload", "finish"])
        self.assertTrue(await asyncio.wait_for(self.seller.console_panel.run(), 2))
        self.assertIn("Could not load the next item", self.seller.console.choose.await_args_list[1].args[0])
        await asyncio.gather(*self.seller.queue.tasks)
        self.assertEqual(len(self.api.patches), 2)

    async def test_refresh_updates_the_price(self):
        await self.load()
        self.api.lowest = 200
        await self.seller.refresh_item(self.seller.current)
        self.assertEqual(self.seller.current.price_to_sell, 195)

    async def test_discord_failure_does_not_stop_selling(self):
        self.seller.auto_sell = False
        self.seller.discord_bot, self.seller.bot_token, self.seller.bot_prefix = True, "token", "!"
        failed = asyncio.Event()

        async def choose(title, options, **_):
            await asyncio.wait_for(failed.wait(), 1)
            await asyncio.sleep(0)
            return "sell" if "want to do" in title else "finish" if title == "No items left" else "keep"

        async def fail(bot, token):
            failed.set()
            raise discord.LoginFailure("Improper token has been passed.")

        self.seller.console.choose = choose
        with patch("discord_bot.Bot.start", autospec=True, side_effect=fail), patch("core.display.Display.error") as error:
            await asyncio.wait_for(self.seller.start(), 2)
        error.assert_called_once_with("Discord bot is off: Improper token has been passed.")
        self.assertEqual(self.seller.discord_state, "off")
        self.assertEqual(self.seller.queue.total_sold, 2)

    async def test_discord_without_message_content_intent_uses_slash_commands(self):
        intents = []

        async def connect(bot, token):
            intents.append(bot.intents.message_content)
            if bot.intents.message_content:
                raise discord.PrivilegedIntentsRequired(None)
            self.assertIsNotNone(bot.tree.get_command("start"))

        with patch("discord_bot.Bot.start", autospec=True, side_effect=connect):
            await start_discord(self.seller)
        self.assertEqual(intents, [True, False])

    async def test_malformed_sale_does_not_stop_the_purchase_checker(self):
        checker = BuyChecker(self.seller, interval=0)
        checker.check_sales = AsyncMock(side_effect=[KeyError("agent"), asyncio.CancelledError])
        with self.assertRaises(asyncio.CancelledError):
            await checker.start()
        self.assertEqual(checker.check_sales.await_count, 2)

    async def test_panel_without_an_owner_list_is_limited_to_the_application_owner(self):
        self.seller.auto_sell = False
        await self.load()
        ctx = SimpleNamespace(author=SimpleNamespace(id=7), defer=AsyncMock(), reply=AsyncMock(),
                              channel=SimpleNamespace(send=AsyncMock()))

        async def open_panel(bot, token):
            bot.owner_id = 42
            await bot.get_command("start").callback(ctx)

        with patch("discord_bot.Bot.start", autospec=True, side_effect=open_panel):
            await start_discord(self.seller)
        self.assertIn("permission", ctx.reply.await_args.args[0])
        ctx.channel.send.assert_not_awaited()

    async def test_discord_start_replies_when_panel_permissions_are_missing(self):
        self.seller.auto_sell = False
        self.seller.owners_list = [42]
        await self.load()
        response = SimpleNamespace(status=403, reason="Forbidden")
        error = discord.Forbidden(response, {"code": 50013, "message": "Missing Permissions"})
        ctx = SimpleNamespace(author=SimpleNamespace(id=42, mention="<@42>"), defer=AsyncMock(), reply=AsyncMock(),
                              channel=SimpleNamespace(send=AsyncMock(side_effect=error)))

        async def open_panel(bot, token):
            await bot.get_command("start").callback(ctx)

        with patch("discord_bot.Bot.start", autospec=True, side_effect=open_panel):
            await start_discord(self.seller)
        ctx.defer.assert_awaited_once()
        ctx.reply.assert_awaited_once()
        self.assertIn("Send Messages", ctx.reply.await_args.args[0])
        self.assertIsNone(self.seller.control_panel)

    async def test_discord_sale_advances_before_listing_and_back_allows_retry(self):
        await self.load()
        first = self.seller.current
        second = Item({"id": 22, "name": "Second", "collectibleItemId": "item-b", "creatorTargetId": 5},
                      self.seller.auth)
        self.seller.inventory.pending.append(second)
        allow_next = asyncio.Event()
        allow_sale = asyncio.Event()
        listing_started = asyncio.Event()
        self.api.fail_instance = "b"

        async def request(method, url, **kwargs):
            if url.endswith("/item-b/resellable-instances"):
                await allow_next.wait()
                rows = [dict(copy_row(instance), collectibleItemId="item-b") for instance in ("c", "d")]
                return {"itemInstances": rows, "nextPageCursor": None}
            if method == "PATCH":
                listing_started.set()
                await allow_sale.wait()
            return await self.api.request(method, url, **kwargs)

        def click(control, *, custom_id=None):
            return SimpleNamespace(data={"custom_id": custom_id or control.custom_id},
                                   response=SimpleNamespace(defer=AsyncMock()),
                                   followup=SimpleNamespace(send=AsyncMock()))

        self.seller.auth.request = request
        message = SimpleNamespace(edit=AsyncMock())
        panel = ControlPanel(self.seller, SimpleNamespace(send=AsyncMock(return_value=message)),
                             SimpleNamespace(author=SimpleNamespace(mention="<@42>")))
        await panel.start()
        try:
            first_button = panel.sell_button.custom_id
            original_click = click(panel.sell_button)
            await asyncio.wait_for(panel.sell_button.callback(original_click), 1)
            await asyncio.wait_for(listing_started.wait(), 1)
            self.assertIsNone(panel.item)
            self.assertTrue(self.seller.queue.listings[first.id].pending)
            self.assertFalse(self.seller.seen)

            await panel.back_button.callback(click(panel.back_button))
            self.assertIs(panel.item, first)
            self.assertTrue(panel.sell_button.disabled)
            await panel.next_button.callback(click(panel.next_button))
            allow_next.set()
            await asyncio.wait_for(self.seller._advance_task, 1)
            self.assertIs(panel.item, second)
            await panel.sell_button.callback(click(panel.sell_button, custom_id=first_button))
            self.assertNotIn(second.id, self.seller.queue.listings)
            self.assertFalse(self.api.patches)

            allow_sale.set()
            await asyncio.wait_for(asyncio.gather(*self.seller.queue.tasks), 1)
            self.assertIn("HTTP 403", original_click.followup.send.await_args.args[0])
            self.assertFalse(self.seller.seen)
            await panel.back_button.callback(click(panel.back_button))
            self.assertIs(panel.item, first)
            self.assertFalse(panel.sell_button.disabled)

            self.api.fail_instance = None
            await panel.sell_button.callback(click(panel.sell_button))
            self.assertIs(panel.item, second)
            await asyncio.wait_for(asyncio.gather(*self.seller.queue.tasks), 1)
            self.assertEqual(self.seller.seen, {first.id})
            self.assertEqual([body["collectibleProductId"] for _, body in self.api.patches],
                             ["product-a", "product-b"])

            await panel.skip_button.callback(click(panel.skip_button))
            await asyncio.wait_for(self.seller._advance_task, 1)
            self.assertTrue(self.seller.done)
            await panel.back_button.callback(click(panel.back_button))
            self.assertIs(panel.item, second)
        finally:
            panel.stop()
            tasks = [task for task in (self.seller._advance_task, self.seller.inventory.next_task,
                                       *self.seller.queue.tasks) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def test_price_floor_and_exact_odd_prices(self):
        self.assertEqual(define_sale_price(5, "percent", 95, 100), 95)
        self.assertEqual(define_sale_price(12, "robux", 95, 100), 95)
        self.assertEqual(define_sale_price(0, "robux", 1, 101), 101)
        self.assertEqual(define_sale_price(5, "percent", 1, 101), 96)
        self.assertEqual(define_sale_price(5, "percent", 1, 5), 4)
        self.assertEqual(define_sale_price(0, "percent", 1, 5), 5)
        self.assertEqual(define_sale_price(5, "percent", 1, 1), 1)

    def test_missing_progress_file_starts_empty(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "seen.json"
            progress = FileSync(path)
            self.assertFalse(progress)
            progress.add(5)
            self.assertEqual(FileSync(path), {5})


class Response:
    def __init__(self, status, headers=None):
        self.status = status
        self.headers = headers or {}
        self.cookies = {}
        self.reason = "Forbidden"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def read(self):
        return b""

    async def json(self):
        return {"errors": [{"message": "Denied"}]}


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def auth_with_responses(self, *responses):
        session = SimpleNamespace(request=Mock(side_effect=responses))
        with patch("core.roblox.client.ClientSession", return_value=session):
            return Auth("test")

    async def test_refreshes_csrf_once_and_honors_rate_limit(self):
        auth = self.auth_with_responses(Response(403, {"x-csrf-token": "next"}),
                                        Response(429, {"Retry-After": "0"}), Response(204))
        await auth.request("PATCH", "https://apis.roblox.com/example", json={"price": 5})
        calls = auth.session.request.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0].kwargs["headers"], {})
        self.assertEqual(calls[-1].kwargs["headers"]["x-csrf-token"], "next")
        self.assertFalse(calls[-1].kwargs["allow_redirects"])

    async def test_forbidden_and_foreign_origin(self):
        auth = self.auth_with_responses(Response(403))
        with self.assertRaisesRegex(RobloxError, "403"):
            await auth.request("PATCH", "https://apis.roblox.com/example")
        with self.assertRaises(ValueError):
            await auth.request("POST", "https://discord.com/api/webhooks/123/test")
        self.assertEqual(auth.session.request.call_count, 1)

    async def test_quota_is_shared_across_item_ids_but_not_other_routes(self):
        auth = self.auth_with_responses(
            Response(200, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "47"}),
            Response(200), Response(200),
        )
        base = "https://apis.roblox.com/marketplace-sales/v1/item"
        clock = [10.0]

        async def advance(seconds):
            clock[0] += seconds

        with patch("core.roblox.client.monotonic", side_effect=lambda: clock[0]), \
             patch("core.roblox.client.asyncio.sleep", side_effect=advance) as sleep:
            await auth.request("GET", f"{base}/one/resellable-instances")
            await auth.request("GET", f"{base}/one/resellers")
            sleep.assert_not_awaited()
            await auth.request("GET", f"{base}/two/resellable-instances")
            sleep.assert_awaited_once_with(47.25)

    async def test_429_waits_for_server_reset_or_backs_off_without_headers(self):
        auth = self.auth_with_responses(Response(429), Response(429, {
            "Retry-After": "2", "x-ratelimit-reset": "62",
        }), Response(200))
        clock = [0.0]
        waits = []

        async def advance(seconds):
            waits.append(seconds)
            clock[0] += seconds

        with patch("core.roblox.client.monotonic", side_effect=lambda: clock[0]), \
             patch("core.roblox.client.asyncio.sleep", side_effect=advance):
            await auth.request("GET", "https://apis.roblox.com/example")
        self.assertEqual(waits, [5.25, 62.25])

    async def test_invalid_owner_request_exposes_roblox_message(self):
        response = Response(400)
        response.json = AsyncMock(return_value="Invalid request body.")
        auth = self.auth_with_responses(response)
        with self.assertRaisesRegex(RobloxError, r"HTTP 400 \(Invalid request body\.\)"):
            await auth.request("GET", "https://apis.roblox.com/example")

    async def test_reads_are_retried_but_listings_are_not(self):
        with patch("core.roblox.client.asyncio.sleep", new=AsyncMock()) as sleep:
            auth = self.auth_with_responses(Response(503), TimeoutError(), Response(200))
            await auth.request("GET", "https://apis.roblox.com/example")
            self.assertEqual([call.args[0] for call in sleep.await_args_list], [2, 4])
            auth = self.auth_with_responses(Response(503), Response(503), Response(503))
            with self.assertRaisesRegex(RobloxError, "503"):
                await auth.request("GET", "https://apis.roblox.com/example")
            auth = self.auth_with_responses(Response(503))
            with self.assertRaisesRegex(RobloxError, "503"):
                await auth.request("PATCH", "https://apis.roblox.com/example")

    async def test_expired_cookie_and_validation_errors_are_readable(self):
        auth = self.auth_with_responses(Response(401), Response(401))
        with self.assertRaisesRegex(AccountError, "cookie is invalid or expired"):
            await auth.request("GET", "https://apis.roblox.com/example")
        response = Response(400)
        response.json = AsyncMock(return_value={"title": "Invalid price", "errors": {"price": ["Too low"]}})
        auth = self.auth_with_responses(response)
        with self.assertRaisesRegex(RobloxError, "Invalid price"):
            await auth.request("PATCH", "https://apis.roblox.com/example")

    async def test_verification_required_points_to_roblox(self):
        response = Response(403)
        response.json = AsyncMock(return_value={
            "errors": [{"message": "Challenge is required to authorize the request"}],
        })
        auth = self.auth_with_responses(response)
        with self.assertRaisesRegex(RobloxError, "Open the item on Roblox"):
            await auth.request("PATCH", "https://apis.roblox.com/example")
        auth.session.request.assert_called_once()
