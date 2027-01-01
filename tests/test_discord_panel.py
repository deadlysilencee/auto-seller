import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.graphics.picture import decode_png
from discord_bot.visuals.view import BatchReview, ControlPanel
from tests.test_selling import Market, SellerCase


class DiscordPanelTests(SellerCase):
    async def open(self, **settings):
        seller = await self.load(**settings)
        self.message = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        self.channel = SimpleNamespace(send=AsyncMock(return_value=self.message))
        self.panel = ControlPanel(seller, self.channel, SimpleNamespace(author=SimpleNamespace(id=42, mention="<@42>")))
        await self.panel.start()
        self.addCleanup(self.panel.stop)
        return seller

    def interaction(self, control=None):
        return SimpleNamespace(
            data={"custom_id": getattr(control, "custom_id", None)}, user=SimpleNamespace(id=42),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock(), edit_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())

    async def click(self, control):
        interaction = self.interaction(control)
        await asyncio.wait_for(control.callback(interaction), 2)
        return interaction

    def fields(self):
        embed = self.message.edit.await_args.kwargs["embed"]
        return embed, {field.name: field.value for field in embed.fields}

    async def test_chart_is_attached_and_follows_the_period(self):
        await self.open()
        sent = self.channel.send.await_args.kwargs
        self.assertEqual(sent["embed"].image.url, "attachment://chart.png")
        self.assertEqual(decode_png(sent["files"][0].fp.read())[:2], (800, 420))
        with patch("discord_bot.visuals.view.png_chart", return_value=None) as draw:
            await self.click(self.panel.period_button)
        self.assertEqual((draw.call_args.args[1], self.panel.period_button.label), (90, "90 days"))
        embed, fields = self.fields()
        self.assertIsNone(embed.image.url)
        self.assertEqual(self.message.edit.await_args.kwargs["attachments"], [])
        self.assertIn("No sales in the last 90 days", fields["Price chart"])

    async def test_panel_works_without_the_permission_to_attach_files(self):
        await self.open()
        self.channel.guild = SimpleNamespace(me=object())
        self.channel.permissions_for = Mock(return_value=SimpleNamespace(attach_files=False))
        await self.panel.refresh()
        embed, fields = self.fields()
        self.assertIn("attach files", fields["Price chart"])
        self.assertIsNone(embed.image.url)

    async def test_suggested_price_then_sell_cancel_and_take_off_sale(self):
        seller = await self.open(market=Market(count=2, copies=2))
        panel, item = self.panel, seller.current
        stale = self.interaction(panel.sell_button)
        self.assertEqual([option.value for option in panel.suggestion_select.options], ["150", "101", "100", "95"])
        panel.suggestion_select._values = ["150"]
        await self.click(panel.suggestion_select)
        self.assertEqual((item.price_to_sell, panel.sell_button.label), (150, "Sell for 150"))
        # A click made while the button still said "Sell for 100" must not sell for another price.
        await panel.sell_button.callback(stale)
        self.assertIn("changed", stale.followup.send.await_args.args[0])
        self.assertFalse(seller.queue.listings)

        self.market.pause.clear()
        await self.click(panel.sell_button)
        await seller._advance_task
        await self.click(panel.back_button)
        self.assertEqual((panel.item, panel.unlist_button.label), (item, "Cancel listing"))
        await self.click(panel.unlist_button)
        self.assertTrue(panel.unlist_button.disabled)
        self.market.pause.set()
        await self.settle()
        self.assertEqual(self.market.changes, [("1a", 150)])
        self.assertEqual(self.fields()[1]["Status"], "Cancelled, 1 listed")
        self.assertEqual(panel.unlist_button.label, "Take off sale")
        await self.click(panel.unlist_button)
        self.assertEqual(self.market.changes[-1], ("1a", None))
        self.assertTrue(panel.unlist_button.disabled)
        self.assertFalse(panel.sell_button.disabled)

    async def test_blacklist_can_be_undone_and_prices_refreshed(self):
        seller = await self.open()
        item = seller.current
        await self.click(self.panel.blacklist_button)
        await seller._advance_task
        await self.click(self.panel.back_button)
        self.assertEqual(self.panel.blacklist_button.label, "Allow again")
        self.assertTrue(self.panel.sell_button.disabled and self.panel.suggestion_select.disabled)
        await self.click(self.panel.blacklist_button)
        self.assertFalse(seller.blacklist)
        self.assertIs(self.panel.item, item)
        self.market.lowest[1] = 500
        await self.click(self.panel.refresh_button)
        self.assertEqual(self.panel.sell_button.label, "Sell for 499")

    async def test_own_offer_kind_and_progress_are_shown(self):
        market = Market(count=4)
        market.copies[1][0].update(saleState="OnSale", price=300)
        market.catalog = dict.fromkeys(market.copies, 290)
        market.offers = {1: [("x", 290), ("1a", 300), ("y", 310)]}
        with patch("core.seller.PLACE_DELAY", 0):
            seller = await self.open(market=market)
            while seller._side_tasks:
                await asyncio.sleep(0)
        embed, fields = self.fields()
        self.assertEqual(fields["Your lot"], "300 · #2, 10 above lowest")
        self.assertTrue(embed.author.name.startswith("UGC Limited · "))
        self.assertIn("Item 1 of 4 · 4 left", embed.footer.text)
        await self.click(self.panel.skip_button)
        await seller._advance_task
        await self.panel.refresh()
        embed, fields = self.fields()
        self.assertEqual(fields["Your lot"], "Not on sale")
        self.assertIn("▰▰▱▱▱▱▱▱▱▱ Item 2 of 4 · 3 left", embed.footer.text)

    async def test_many_changes_at_once_redraw_the_panel_only_twice(self):
        await self.open()
        async def slow(**_):
            await asyncio.sleep(0.01)
        self.message.edit.side_effect = slow
        await asyncio.gather(*(self.panel.refresh() for _ in range(10)))
        self.assertEqual(self.message.edit.await_count, 2)
        await self.panel.refresh()
        self.assertEqual(self.message.edit.await_count, 3)

    async def test_price_dialog(self):
        seller = await self.open()
        opened = await self.click(self.panel.price_button)
        popup = opened.response.send_modal.await_args.args[0]
        self.assertEqual(popup.number.default, "100")
        for value, price in (("abc", 100), ("94", 100), ("321", 321)):
            popup.number._value = value
            await popup.on_submit(self.interaction())
            self.assertEqual(seller.current.price_to_sell, price)

    async def test_series_is_reviewed_before_anything_is_listed(self):
        seller = await self.open(market=Market(count=5))
        opened = await self.click(self.panel.several_button)
        popup = opened.response.send_modal.await_args.args[0]
        popup.number._value = "99"
        refused = self.interaction()
        await popup.on_submit(refused)
        self.assertIn("1 to 5", refused.response.send_message.await_args.args[0])
        popup.number._value = "3"
        answer = self.interaction()
        await popup.on_submit(answer)
        review = answer.followup.send.await_args.kwargs["view"]
        self.assertEqual(answer.followup.send.await_args.kwargs["embed"].title, "List 3 items?")
        self.assertFalse(self.market.changes)

        review.picker._values = ["1", "3"]
        await review._pick(self.interaction())
        self.assertEqual(review.confirm_button.label, "List 2 items")
        confirmed = self.interaction(review.confirm_button)
        await review.confirm_button.callback(confirmed)
        await review.confirm_button.callback(self.interaction(review.confirm_button))
        await self.settle()
        self.assertEqual(self.market.changes, [("1a", 100), ("3a", 100)])
        self.assertIn("Added 2 items", confirmed.edit_original_response.await_args.kwargs["content"])
        self.assertEqual(self.panel.item.id, 2)

    async def test_cancelled_or_outdated_series_lists_nothing(self):
        seller = await self.open()
        for change in (False, True):
            review = BatchReview(self.panel, [(item, item.price_to_sell) for item in await seller.plan_batch(2)])
            if change:
                seller.items[1].price_to_sell = 999
            interaction = self.interaction()
            await (review.confirm_button if change else review.cancel_button).callback(interaction)
            self.assertIn("has changed" if change else "Nothing was listed",
                          interaction.edit_original_response.await_args.kwargs["content"])
        self.assertFalse(seller.queue.listings)

    async def test_stop_queue_button(self):
        seller = await self.open(market=Market(count=3))
        self.assertTrue(self.panel.queue_button.disabled)
        self.market.pause.clear()
        await seller.sell_batch([(item, 100) for item in await seller.plan_batch(3)], self.report)
        await asyncio.sleep(0.01)
        await self.panel.refresh()
        self.assertFalse(self.panel.queue_button.disabled)
        await self.click(self.panel.queue_button)
        self.market.pause.set()
        await self.settle()
        self.assertEqual(self.market.changes, [("1a", 100)])

    async def test_largest_review_fits_discord_limits(self):
        seller = await self.open(market=Market(count=60))
        planned = await seller.plan_batch(seller.batch_limit)
        self.assertEqual(len(planned), 50)
        for item in planned:
            item.name = "_*Very long name*_ " * 10
        review = BatchReview(self.panel, [(item, 999_999_999) for item in planned])
        self.assertIsNone(review.picker)
        self.assertLessEqual(len(review.make_embed().description), 4096)
        self.assertLessEqual(len(review.make_embed()), 6000)
