"""The course of a run: settings, the current item, the user's decisions, and moving on to the next item."""
import asyncio
import logging
import os
from contextlib import aclosing
from datetime import datetime, timedelta

import aiohttp
import discord

from core.config import ConfigLoader
from core.console import ConsoleExit, Option, PlainConsole
from core.cookie import CookieKeeper
from core.display import Display
from core.inventory import Inventory
from core.listings import ListingQueue
from core.pictures import PictureLoader
from core.presence import Presence
from core.purchases import BuyChecker
from core.roblox.client import AccountError, Auth, RobloxError
from core.screens.panel import ConsolePanel
from core.screens.setup import Setup
from discord_bot import start as discord_bot_start

# The lowest offer for an item that was loaded in advance is checked again after this time.
QUOTE_LIFETIME = timedelta(minutes=1)
# Seconds an item stays open before its offers are looked up.
PLACE_DELAY = 0.7
# Settings that only a new start can apply. All others change while AutoSeller runs.
RESTART_SETTINGS = ("auto_sell", "sort_items_by", "creators_blacklist", "discord_bot", "bot_token", "bot_prefix",
                    "buy_webhook", "presence_enabled")
logger = logging.getLogger(__name__)


class AutoSeller(ConfigLoader):
    batch_limit = 50

    def __init__(self, config, blacklist, seen, console=None, config_file=None):
        super().__init__(config)
        # What config.json holds now. Some of it may apply only after a restart.
        self.saved_settings = ConfigLoader(config)
        self.restart_requested = False
        self.console = console or PlainConsole()
        self.discord_state = "connecting" if self.discord_bot else "off"
        self.auth = Auth((os.environ.get("ROBLOX_COOKIE") or config.get("Cookie", "")).strip(),
                         self.authenticator)
        self.config_file = config_file
        self.blacklist = blacklist
        self.seen = seen
        self.closing = False
        self.cookie = CookieKeeper(self)
        if config_file:
            self.auth.save_cookie = self.cookie.save
            self.auth.find_cookie = self.cookie.wait_for_new
        self.inventory = Inventory(self)
        self.pictures = PictureLoader(self)
        self.queue = ListingQueue(self)
        self.presence = Presence(self)
        self.setup = Setup(self)
        self.console_panel = ConsolePanel(self)
        self.control_panel = None

        self.current_index = 0
        self.done = False
        self.advance_error = None
        self.item_changed = asyncio.Event()
        self.action_lock = asyncio.Lock()
        self._advance_pending = False
        self._advance_task = None
        self._place_item = None
        self._place_lock = asyncio.Lock()
        self._side_tasks = set()

    @property
    def items(self):
        return self.inventory.items

    @property
    def current(self):
        return self.items[self.current_index]

    @property
    def left_count(self):
        """How many items still wait for a decision, with the current one."""
        ahead = self.items[self.last_page:]
        return len(self.inventory.pending) + sum(item.id not in self.queue.listings for item in ahead)

    @property
    def failed_items(self):
        """Items that could not be listed, or only in part. Those the user has skipped or blacklisted since are left out."""
        listings = self.queue.listings
        return [item for item in self.items if item.id in listings and listings[item.id].error
                and not listings[item.id].pending and item.id not in self.blacklist and item.id not in self.seen]

    @property
    def advancing(self):
        return self._advance_pending

    @property
    def last_page(self):
        """Index of the last page a panel can open. It is past the current item while the next one loads, and at the end."""
        return self.current_index + int(self.advancing or self.done)

    @property
    def needs_restart(self):
        return any(getattr(self, name) != getattr(self.saved_settings, name) for name in RESTART_SETTINGS)

    def save_settings(self, changes):
        """Store settings in config.json, and apply those that can change while AutoSeller runs."""
        undercut = self.under_cut_amount, self.under_cut_type
        self.saved_settings = ConfigLoader(self.config_file.save(changes))
        if self.authenticator and self.saved_settings.authenticator \
                and self.authenticator.key == self.saved_settings.authenticator.key:
            # Keep the one in use, because it knows which codes are spent.
            self.saved_settings.authenticator = self.authenticator
        for name, value in vars(self.saved_settings).items():
            if self.inventory.opened_at is None or name not in RESTART_SETTINGS:
                setattr(self, name, value)
        self.auth.authenticator = self.authenticator
        if undercut != (self.under_cut_amount, self.under_cut_type):
            for item in self.items:
                # A price the user typed stays.
                if item.id not in self.queue.listings and item.price_to_sell == item.suggest_price(*undercut):
                    item.price_to_sell = item.suggest_price(self.under_cut_amount, self.under_cut_type)

    def price_suggestions(self, item):
        return item.price_suggestions(self.under_cut_amount, self.under_cut_type)

    def run_aside(self, work):
        task = asyncio.create_task(work)
        self._side_tasks.add(task)
        task.add_done_callback(self._side_tasks.discard)
        return task

    async def _run_service(self, name, service):
        """Run an optional service whose failure must not stop selling."""
        try:
            await service()
        except (discord.DiscordException, aiohttp.ClientError, OSError) as error:
            Display.error(f"{name} is off: {error or type(error).__name__}")
        except Exception:
            logger.exception("%s stopped unexpectedly", name)

    async def _run_discord_bot(self):
        self.discord_state = "connecting"
        try:
            await discord_bot_start(self)
        finally:
            self.discord_state = "off"

    async def start(self):
        """Run until the user is done. Return True if AutoSeller should start again with the saved settings."""
        with self.console.screen(self.console_panel.view):
            await self._run()
        return self.restart_requested

    async def _run(self):
        try:
            await self.setup.run()
            await self._check_settings()
            if self.restart_requested:
                return
            with self.console.busy("Loading your inventory"):
                await self.inventory.open()
            if not self.items:
                Display.info("No eligible copies after inventory, progress and resale filters")
                if self.console.live:
                    return await self.console_panel.nothing_to_sell()
                if self.save_progress and self.seen:
                    await self._ask_reset()
                return

            if self.presence_enabled:
                await self.presence.connect()

            services = []
            if self.buy_webhook:
                services.append(asyncio.create_task(self._run_service("Purchase checker", BuyChecker(self).start)))
            if self.discord_bot:
                services.append(asyncio.create_task(self._run_service("Discord bot", self._run_discord_bot)))
            try:
                await self.start_selling()
            finally:
                for service in services:
                    service.cancel()
                await asyncio.gather(*services, return_exceptions=True)
        finally:
            self.closing = True
            self.queue.cancel_all()
            try:
                navigation = [task for task in (*self.inventory.tasks, self._advance_task, *self._side_tasks) if task]
                for task in navigation:
                    task.cancel()
                with self.console.busy("Finishing the current copy. Press Ctrl+C to stop at once"
                                       if self.queue.pending_count else "Closing"):
                    await asyncio.gather(*navigation, *self.queue.tasks, return_exceptions=True)
            finally:
                await self.auth.close_session()

    async def _check_settings(self):
        """Let the user repair settings that do not work, such as a deleted webhook."""
        while True:
            try:
                with self.console.busy("Checking settings"):
                    return await self.validate_config()
            except ValueError as error:
                if not self.console.live:
                    raise
                problem = str(error)
            answer = await self.console.choose(f"A setting does not work: {problem}", [
                Option("settings", "Open the settings"), Option("retry", "Check again"), Option("quit", "Exit")])
            if answer == "quit":
                raise ConsoleExit
            if answer == "settings":
                await self.console_panel.open_settings()
                if self.restart_requested:
                    return

    async def _renew_quote(self, item):
        """Check the lowest offer again if the item was loaded long before it is shown."""
        if item.quoted_at and datetime.now() - item.quoted_at > QUOTE_LIFETIME:
            try:
                await item.renew_offer(self.under_cut_amount, self.under_cut_type)
            except RobloxError as error:
                Display.error(f"{item.name}: could not update prices ({error})")

    def look_up_place(self, item):
        """Find out in the background where the user's own offer stands among all offers."""
        self._place_item = item
        if item.copies_on_sale and item.offers_outdated:
            self.run_aside(self._look_up_place(item))

    async def _look_up_place(self, item):
        # Roblox allows ten of these requests a minute, so leave out items the user only passes by.
        await asyncio.sleep(PLACE_DELAY)
        async with self._place_lock:
            if self._place_item is not item or not item.offers_outdated:
                return
            try:
                await item.fetch_offers()
            except RobloxError as error:
                logger.info("Could not load the offers for %s (%s)", item.name, error)
                return
        if self.control_panel:
            await self.control_panel.refresh()

    async def _advance(self):
        try:
            position = self.current_index + 1
            # Items sold as part of a series are already in the queue.
            while (loaded := await self.inventory.load_position(position)) and self.items[position].id in self.queue.listings:
                position += 1
            if loaded:
                await self._renew_quote(self.items[position])
                self.current_index = position
            else:
                self.current_index = position - 1
                self.done = True
            self._advance_pending = False
            self.advance_error = None
            if loaded:
                self.inventory.load_ahead()
                self.run_aside(self.presence.update())
        finally:
            self.item_changed.set()
            self.item_changed = asyncio.Event()

    def request_panel_advance(self):
        if self._advance_pending and (self._advance_task is None or self._advance_task.done()):
            self.advance_error = None
            self._advance_task = asyncio.create_task(self._advance_panel())

    async def _advance_panel(self):
        try:
            if self._advance_pending:
                await self._advance()
        except RobloxError as error:
            self.advance_error = str(error)
        except Exception:
            logger.exception("Could not load the next resale item")
            self.advance_error = "Could not load the next item. Try again."
        if self.control_panel:
            # Not awaited, because the console must not wait for Discord.
            self.run_aside(self.control_panel.refresh())

    async def take_off_sale(self, item):
        """Take every own copy of the item off sale and return how many there were."""
        async with self.action_lock:
            listing = self.queue.listings.get(item.id)
            if listing and listing.pending:
                raise ValueError("Cancel the listing in progress first")
            count = 0
            async with aclosing(item.take_off_sale()) as copies:
                async for copy in copies:
                    count += 1
                    Display.success(f"Took {item.name} ({copy.instance_id}) off sale")
            # The item can be sold again, now and in the next run.
            self.queue.listings.pop(item.id, None)
            self.seen.discard(item.id)
            return count

    async def plan_batch(self, count, stop=None, progress=None):
        """Load up to `count` unsold items with a price, starting with the current one."""
        planned, position = [], self.current_index
        while len(planned) < count and not (stop and stop.is_set()):
            try:
                if not await self.inventory.load_position(position):
                    break
            except RobloxError as error:
                if not planned:
                    raise
                Display.error(f"Stopped loading items: {error}")
                break
            item = self.items[position]
            position += 1
            if item.price_to_sell is not None and item.id not in self.blacklist and item.id not in self.queue.listings:
                planned.append(item)
            if progress:
                progress(len(planned))
        return planned

    async def sell_batch(self, entries, report):
        """Queue (item, price) pairs the user has confirmed. Nothing is queued if any of them has changed since."""
        async with self.action_lock:
            if self.done or self._advance_pending:
                raise ValueError("The current item has changed. Review the list again")
            for item, price in entries:
                if item.price_to_sell != price or item.id in self.blacklist or item.id in self.queue.listings:
                    raise ValueError(f"{item.name} has changed. Review the list again")
            for item, _ in entries:
                self.queue.add(item, report)
            if self.current.id in self.queue.listings:
                self._advance_pending = True
                self.request_panel_advance()

    async def apply_action(self, item, action, price=None, *, report=None):
        async with self.action_lock:
            from_panel = report is not None
            at_front = not self.done and item is self.current
            if self.inventory.get(item.id) is not item or (not from_panel and not at_front):
                return False
            if at_front and self._advance_pending:
                if from_panel:
                    self.request_panel_advance()
                elif self._advance_task is None or self._advance_task.done():
                    await self._advance()
                return False
            previous = self.queue.listings.get(item.id)
            if previous and (previous.pending or (previous.count and previous.completed)):
                return False
            if action in ("price", "sell") and item.price_floor is None:
                raise RobloxError(f"Waiting for a resale quote for {item.name}")
            if action == "price":
                if type(price) is not int or price < item.price_floor:
                    raise ValueError(f"Minimum listing price is {item.price_floor} Robux")
                item.price_to_sell = price
                return True

            if action == "sell":
                if item.id in self.blacklist:
                    raise ValueError(f"{item.name} is blacklisted")
                if item.price_to_sell is None or item.price_to_sell < item.price_floor:
                    raise ValueError(f"Enter a price of at least {item.price_floor} Robux")
                if from_panel:
                    self.queue.add(item, report)
                else:
                    await self.queue.list_now(item)
            elif action == "blacklist":
                self.blacklist.add(item.id)
            elif action == "unblacklist":
                self.blacklist.discard(item.id)
                return True
            elif self.save_progress and action == "skip":
                self.seen.add(item.id)
            if at_front:
                self._advance_pending = True
                if from_panel:
                    self.request_panel_advance()
                else:
                    await self._advance()
            return True

    async def start_selling(self):
        finished = True
        if self.auto_sell and self.console.live:
            finished = await self.console_panel.run_auto(self._auto_selling())
        elif self.auto_sell:
            await self._auto_selling()
        else:
            self.inventory.load_ahead()
            while True:
                finished, failed = await self.console_panel.run(), len(self.failed_items)
                with self.console.busy(lambda: f"Finishing listings: {self.queue.pending_count} left"):
                    await asyncio.gather(*self.queue.tasks)
                # If more listings failed meanwhile, show the menu again, where they can be tried once more.
                if not finished or len(self.failed_items) <= failed:
                    break
        Display.success(f"Listed {self.queue.total_sold} copies")
        if not finished:
            return
        if self.save_progress and self.seen:
            if await self._ask_reset():
                return
        if self.buy_webhook:
            await self.console.choose("Watching for purchases", [Option("quit", "Exit")])

    async def _auto_selling(self):
        failures = 0
        while not self.done:
            item = self.current
            action = "pass" if failures or item.price_to_sell is None else "sell"
            if item.price_to_sell is None and not failures:
                Display.skipping(f"No reseller price for {item.name}. Set a price in manual mode.")
            try:
                await self.apply_action(item, action)
                failures = 0
            except AccountError:
                raise
            except (ValueError, RobloxError) as error:
                # Leave a failed item for a later run. Stop once moving on keeps failing too.
                failures += 1
                if failures == 3:
                    raise
                Display.error(f"{item.name}: {error}")

    async def _ask_reset(self):
        failed = len(self.failed_items)
        state = f"{failed} items were not listed and come back next time. Show the processed ones again too?" \
            if failed else "All items are done. Show the processed ones again next time?"
        if await self.console.choose(state, [
            Option("keep", "No, keep my progress"), Option("reset", "Yes, reset saved progress"),
        ]) == "reset":
            self.seen.clear()
            Display.success("Cleared selling progress")
            return True
        return False

    async def refresh_item(self, item):
        async with self.action_lock:
            listing = self.queue.listings.get(item.id)
            if listing and listing.pending:
                raise ValueError("Prices cannot change while the item is being listed")
            await item.fetch_collectibles()
            await item.prepare(self.under_cut_amount, self.under_cut_type, exact=True)
        Display.info(f"{item.name}: prices updated, yours is {item.display_value(item.price_to_sell)}")
