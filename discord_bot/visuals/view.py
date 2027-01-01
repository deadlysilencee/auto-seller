import asyncio
import logging
from functools import partial
from io import BytesIO

import discord
from discord.ui import Select, View, button, select

from core.graphics.chart import PERIODS, png_chart
from core.roblox.client import RobloxError
from discord_bot.visuals.embeds import custom_embed
from discord_bot.visuals.popups import NumberPopup

logger = logging.getLogger(__name__)

# Discord allows this many options in one menu.
MAX_OPTIONS = 25


class ControlPanel(View):
    def __init__(self, seller, channel, ctx):
        super().__init__(timeout=None)
        self.seller = seller
        self.channel = channel
        self.client_message = ctx
        self.message = None
        self.index = seller.current_index
        self.days = PERIODS[0]
        self.closed = asyncio.Event()
        self._running = asyncio.Lock()
        self._refresh_waiting = False
        self._chart_key = self._chart = None

    @property
    def item(self):
        if self.index <= self.seller.current_index:
            return self.seller.items[self.index]
        return None

    @property
    def last_page(self):
        return self.seller.last_page

    async def start(self):
        embed, files = await self._content()
        self.message = await self.channel.send(embed=embed, files=files, view=self,
                                               content=self.client_message.author.mention)
        self.seller.control_panel = self
        self._look_up_place()
        if not self.seller.advancing:
            self.seller.inventory.load_ahead()

    def stop(self):
        self.closed.set()
        super().stop()

    async def interaction_check(self, interaction):
        if interaction.user.id == self.client_message.author.id:
            return True
        await interaction.response.send_message("Only the panel owner can use these buttons.", ephemeral=True)
        return False

    # What the panel shows

    def _can_attach(self):
        guild = getattr(self.channel, "guild", None)
        return guild is None or self.channel.permissions_for(guild.me).attach_files

    async def _content(self):
        """Return the embed and a list with the chart image it shows, if there is one."""
        embed, item = self.make_embed(), self.item
        if item is None or not item.history:
            return embed, []
        if not self._can_attach():
            embed.add_field(name="Price chart", value="Allow the bot to attach files to see it.", inline=False)
            return embed, []
        key = item.id, item.quoted_at, self.days
        if key != self._chart_key:
            self._chart_key, self._chart = key, await asyncio.to_thread(png_chart, item.history, self.days)
        if not self._chart:
            embed.add_field(name="Price chart", value=f"No sales in the last {self.days} days.", inline=False)
            return embed, []
        embed.set_image(url="attachment://chart.png")
        return embed, [discord.File(BytesIO(self._chart), "chart.png")]

    def make_embed(self):
        embed = self._make_item_embed()
        if self.seller.cookie.expired:
            embed.add_field(name="Roblox cookie expired", inline=False,
                            value="Paste a new one into the console. AutoSeller will continue by itself.")
        return embed

    def _update_controls(self, item, listing):
        pending = bool(listing and listing.pending)
        blacklisted = bool(item and item.id in self.seller.blacklist)
        locked = item is None or pending or bool(listing and listing.completed and listing.count)

        self.sell_button.label = f"Sell for {item.price_to_sell:,}" if item and item.price_to_sell else "Sell"
        self.sell_button.disabled = locked or blacklisted or not item.price_to_sell
        self.price_button.disabled = locked or blacklisted
        self.blacklist_button.label = "Allow again" if blacklisted else "Blacklist"
        self.blacklist_button.disabled = self.skip_button.disabled = locked
        self.unlist_button.label = "Cancel listing" if pending else "Take off sale"
        self.unlist_button.disabled = listing.cancelled if pending else not (item and item.copies_on_sale)
        self.refresh_button.disabled = item is None or pending
        self.period_button.label = f"{self.days} days"
        self.period_button.disabled = item is None or not item.history

        suggestions = [] if locked or blacklisted else self.seller.price_suggestions(item)
        self.suggestion_select.options = [
            discord.SelectOption(label=f"{price:,} Robux", value=str(price), default=price == item.price_to_sell,
                                 description=f"{label} · {item.compare_price(price)}")
            for label, price in suggestions] or [discord.SelectOption(label="No suggestions")]
        self.suggestion_select.disabled = not suggestions

        self.back_button.disabled = self.index == 0
        self.next_button.disabled = self.index >= self.last_page and not (item is None and self.seller.advance_error)
        self.several_button.disabled = self.seller.done or self.seller.advancing
        self.queue_button.disabled = not self.seller.queue.queued_count
        # The ID carries what the button did when it was drawn, so a late click cannot act on another item or price.
        for control in (self.sell_button, self.price_button, self.blacklist_button, self.skip_button,
                        self.unlist_button, self.refresh_button, self.suggestion_select):
            name = getattr(control, "label", None) or "Suggestions"
            control.custom_id = f"autoseller:{name}:{item.id if item else 'none'}"

    def _make_item_embed(self):
        item = self.item
        listing = self.seller.queue.listings.get(item.id) if item else None
        self._update_controls(item, listing)
        pending = self.seller.queue.pending_count
        if item is None:
            if self.seller.done:
                return custom_embed("End of inventory", f"Listed {self.seller.queue.total_sold} copies · {pending} pending")
            if self.seller.advance_error:
                return custom_embed("Could not load the next item", f"{self.seller.advance_error}\nUse → to retry.")
            return custom_embed("Loading next item", f"{pending} listings pending")

        price = f"{item.display_value(item.price_to_sell)} Robux" if item.price_to_sell else "not set"
        embed = discord.Embed(title=item.name, url=item.link, color=self._color(listing),
                              description=f"**Your price: {price}** · {item.compare_price(item.price_to_sell)}")
        embed.add_field(name="Lowest offer", value=item.define_lowest_resale_price())
        embed.add_field(name="Average (RAP)", value=item.define_recent_average_price())
        embed.add_field(name="Latest daily price", value=item.define_latest_sale())
        embed.add_field(name="Minimum price", value=item.display_value(item.price_floor))
        embed.add_field(name="Owned copies", value=str(len(item.collectibles)))
        count, offer = len(item.copies_on_sale), item.describe_own_offer()
        embed.add_field(name=f"Your {count} lots" if count > 1 else "Your lot", value=offer[0] if offer else "Not on sale")
        if listing:
            embed.add_field(name="Status", value=listing.summary[:1024], inline=False)
        elif item.id in self.seller.blacklist:
            embed.add_field(name="Status", value="Blacklisted", inline=False)
        embed.set_author(name=f"{item.kind} · {item.creator_name}", url=item.creator_link)
        embed.set_thumbnail(url=item.thumbnail)
        checked = f" · prices from {item.quoted_at:%H:%M}" if item.quoted_at else ""
        total, left = self.seller.inventory.total, self.seller.left_count
        filled = (total - left) * 10 // total
        embed.set_footer(text=f"{'▰' * filled}{'▱' * (10 - filled)} Item {self.index + 1} of {self.seller.inventory.shown_total} · {left} left · "
                              f"{pending} pending{checked}")
        return embed

    @staticmethod
    def _color(listing):
        if listing is None:
            return discord.Color.blurple()
        if listing.error:
            return discord.Color.red()
        return discord.Color.gold() if listing.pending or listing.cancelled else discord.Color.green()

    def _look_up_place(self):
        if self.item:
            self.seller.look_up_place(self.item)

    async def _render(self):
        self._look_up_place()
        try:
            embed, files = await self._content()
            await self.message.edit(embed=embed, attachments=files, view=self)
        except discord.NotFound:
            if self.seller.control_panel is self:
                self.seller.control_panel = None
            self.stop()
        except discord.HTTPException:
            logger.exception("Could not update the Discord resale panel")

    async def refresh(self):
        # A redraw shows everything that has happened before it starts, so one waiting redraw is enough.
        if self._refresh_waiting:
            return
        self._refresh_waiting = True
        try:
            await self._running.acquire()
        finally:
            self._refresh_waiting = False
        try:
            if not self.closed.is_set():
                await self._render()
        finally:
            self._running.release()

    async def report_listing(self, interaction, item, listing):
        if listing.error:
            message = f"{item.name}: {listing.count} listed. {listing.error}"
            try:
                await interaction.followup.send(message[:2000], ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                logger.info("Could not send the listing result for %s to Discord", item.name)
        panel = self.seller.control_panel
        if panel:
            await panel.refresh()

    # What the buttons do

    def _matches(self, interaction, component):
        return component is None or interaction.data.get("custom_id") == component.custom_id

    async def _run(self, interaction, item, component, work):
        """Run `work(item)` if the click still belongs to the item on screen, then redraw the panel."""
        await interaction.response.defer(ephemeral=True)
        async with self._running:
            if self.closed.is_set() or item is None or item is not self.item or not self._matches(interaction, component):
                await interaction.followup.send("The selected item has changed.", ephemeral=True)
                return
            try:
                await work(item)
            except (ValueError, RobloxError) as error:
                await interaction.followup.send(str(error), ephemeral=True)
            await self._render()

    async def apply(self, interaction, item, action, price=None, *, component=None):
        async def work(item):
            applied = await self.seller.apply_action(item, action, price,
                                                     report=partial(self.report_listing, interaction))
            if not applied:
                await interaction.followup.send("This item already has an action in progress or completed.", ephemeral=True)
            elif action in ("sell", "skip", "blacklist"):
                self.index = min(self.index + 1, self.last_page)
        await self._run(interaction, item, component, work)

    @button(label="Sell", style=discord.ButtonStyle.green, row=0)
    async def sell_button(self, interaction, component):
        await self.apply(interaction, self.item, "sell", component=component)

    @button(label="Set price", style=discord.ButtonStyle.gray, row=0)
    async def price_button(self, interaction, component):
        item = self.item
        if self.closed.is_set() or item is None or not self._matches(interaction, component):
            await interaction.response.send_message("The selected item has changed.", ephemeral=True)
            return

        async def submit(answer, price):
            await self.apply(answer, item, "price", price)
        await interaction.response.send_modal(NumberPopup(
            "Set listing price", f"Price in Robux, at least {item.display_value(item.price_floor)}", submit,
            item.price_to_sell))

    @button(label="Skip", style=discord.ButtonStyle.blurple, row=0)
    async def skip_button(self, interaction, component):
        await self.apply(interaction, self.item, "skip", component=component)

    @button(label="Blacklist", style=discord.ButtonStyle.gray, row=0)
    async def blacklist_button(self, interaction, component):
        action = "unblacklist" if self.item and self.item.id in self.seller.blacklist else "blacklist"
        await self.apply(interaction, self.item, action, component=component)

    @button(label="Take off sale", style=discord.ButtonStyle.danger, row=0)
    async def unlist_button(self, interaction, component):
        async def work(item):
            # While the item is being listed, this button says "Cancel listing".
            listing = self.seller.queue.listings.get(item.id)
            if listing and listing.pending:
                self.seller.queue.cancel(item)
            else:
                await self.seller.take_off_sale(item)
        await self._run(interaction, self.item, component, work)

    @select(placeholder="Suggested prices", options=[discord.SelectOption(label="No suggestions")], row=1)
    async def suggestion_select(self, interaction, component):
        await self.apply(interaction, self.item, "price", int(component.values[0]), component=component)

    @button(label="←", style=discord.ButtonStyle.gray, row=2)
    async def back_button(self, interaction, _):
        await interaction.response.defer()
        async with self._running:
            if not self.closed.is_set():
                self.index = max(0, self.index - 1)
                await self._render()

    @button(label="→", style=discord.ButtonStyle.gray, row=2)
    async def next_button(self, interaction, _):
        await interaction.response.defer()
        async with self._running:
            if not self.closed.is_set():
                if self.item is None and self.seller.advance_error:
                    self.seller.request_panel_advance()
                else:
                    self.index = min(self.last_page, self.index + 1)
                await self._render()

    @button(label="Refresh prices", style=discord.ButtonStyle.gray, row=2)
    async def refresh_button(self, interaction, component):
        await self._run(interaction, self.item, component, self.seller.refresh_item)

    @button(label="180 days", style=discord.ButtonStyle.gray, row=2)
    async def period_button(self, interaction, _):
        await interaction.response.defer()
        async with self._running:
            if not self.closed.is_set():
                self.days = PERIODS[(PERIODS.index(self.days) + 1) % len(PERIODS)]
                await self._render()

    @button(label="Sell several", style=discord.ButtonStyle.green, row=3)
    async def several_button(self, interaction, _):
        seller = self.seller
        if self.closed.is_set() or seller.done:
            await interaction.response.send_message("No items left to sell.", ephemeral=True)
            return
        limit = min(seller.batch_limit, len(seller.items) - seller.current_index + seller.inventory.pending_count)
        await interaction.response.send_modal(NumberPopup(
            "Sell several items", f"How many items, 1 to {limit}", partial(self._plan_batch, limit), min(10, limit)))

    async def _plan_batch(self, limit, interaction, count):
        if not 1 <= count <= limit:
            await interaction.response.send_message(f"Enter a number from 1 to {limit}.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            planned = await self.seller.plan_batch(count)
        except RobloxError as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return
        if not planned:
            await interaction.followup.send("No items with a price to sell. Set a price for each of them by hand.",
                                            ephemeral=True)
            return
        review = BatchReview(self, [(item, item.price_to_sell) for item in planned])
        await interaction.followup.send(embed=review.make_embed(), view=review, ephemeral=True)

    @button(label="Stop queue", style=discord.ButtonStyle.danger, row=3)
    async def queue_button(self, interaction, _):
        await interaction.response.defer()
        self.seller.queue.stop()
        await self.refresh()

    @button(label="Close panel", style=discord.ButtonStyle.danger, row=3)
    async def stop_button(self, interaction, _):
        await interaction.response.defer()
        async with self._running:
            if not self.closed.is_set():
                self.seller.control_panel = None
                self.stop()
                await self.message.delete()


class BatchReview(View):
    """Lists several items with their prices. Nothing is listed on Roblox until the user confirms."""

    def __init__(self, panel, entries):
        super().__init__(timeout=600)
        self.panel = panel
        self.entries = entries
        self.chosen = {item.id for item, _ in entries}
        self.picker = None
        if 1 < len(entries) <= MAX_OPTIONS:
            self.picker = Select(placeholder="Items to list", min_values=0, max_values=len(entries), row=0, options=[
                discord.SelectOption(label=item.name[:100], value=str(item.id), description=f"{price:,} Robux",
                                     default=True) for item, price in entries])
            self.picker.callback = self._pick
            self.add_item(self.picker)

    @property
    def kept(self):
        return [entry for entry in self.entries if entry[0].id in self.chosen]

    def make_embed(self):
        seller, kept = self.panel.seller, self.kept
        copies = {item.id: len(item.eligible_copies(seller.keep_copy, seller.keep_serials)) for item, _ in kept}
        rows = []
        for item, price in kept:
            amount = f" × {copies[item.id]}" if copies[item.id] > 1 else ""
            rows.append(f"{discord.utils.escape_markdown(item.name[:40])}: **{price:,}**{amount}")
        total = sum(price * copies[item.id] for item, price in kept)
        embed = custom_embed(f"List {len(kept)} items?", "\n".join(rows) or "Choose at least one item.")
        embed.set_footer(text=f"Up to {total:,} Robux before Roblox fees")
        self.confirm_button.label = f"List {len(kept)} items"
        self.confirm_button.disabled = not kept
        return embed

    async def _pick(self, interaction):
        self.chosen = {int(value) for value in self.picker.values}
        for option in self.picker.options:
            option.default = int(option.value) in self.chosen
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    async def _close(self, interaction, text):
        self.stop()
        await interaction.edit_original_response(content=text, embed=None, view=None)

    @button(label="List items", style=discord.ButtonStyle.green, row=1)
    async def confirm_button(self, interaction, _):
        await interaction.response.defer()
        if self.is_finished():
            return
        kept = self.kept
        try:
            await self.panel.seller.sell_batch(kept, partial(self.panel.report_listing, interaction))
        except (ValueError, RobloxError) as error:
            await self._close(interaction, str(error))
            return
        await self._close(interaction, f"Added {len(kept)} items to the queue. The panel shows their progress.")
        if self.panel.seller.control_panel:
            self.panel.index = self.panel.last_page
            await self.panel.refresh()

    @button(label="Cancel", style=discord.ButtonStyle.gray, row=1)
    async def cancel_button(self, interaction, _):
        await interaction.response.defer()
        await self._close(interaction, "Nothing was listed.")
