import asyncio
import logging
import os
import struct
import zlib
from collections import deque
from itertools import chain, islice
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

try:
    import aiohttp
    import discord
    from pypresence import AioPresence
    from pypresence.exceptions import PyPresenceException

    from core.clients import AccountError, Auth, RobloxError
    from core.console import ConsoleExit, Option, PlainConsole, create_console
    from core.console_panel import PICTURE_HEIGHT, PICTURE_WIDTH, ConsolePanel
    from core.constants import PRESENCE_BOT_ID, URL_REPOSITORY
    from core.detection import (PriceBook, get_assets_thumbnails, get_items_details, get_resellable_ids,
                                get_user_inventory)
    from core.instances import Item
    from core.main_tools import BuyChecker, ConfigLoader
    from core.picture import render_aside
    from core.setup import Setup
    from core.utils import ConfigFile, FileSync, send_webhook
    from core.visuals import Display
    from discord_bot import start as discord_bot_start
except ModuleNotFoundError as error:
    raise SystemExit(f"Missing {error.name}. Run: python -m pip install -r requirements.txt") from error

ROOT = Path(__file__).resolve().parent
# The lowest offer for an item that was loaded in advance is checked again after this time.
QUOTE_LIFETIME = timedelta(minutes=1)
# Seconds an item stays open before its offers are looked up.
PLACE_DELAY = 0.7
# Settings that only a new start can apply. All others change while AutoSeller runs.
RESTART_SETTINGS = ("auto_sell", "sort_items_by", "creators_blacklist", "discord_bot", "bot_token", "bot_prefix",
                    "buy_webhook", "presence_enabled")
logger = logging.getLogger(__name__)


@dataclass
class Listing:
    """Progress of listing one item. Listings run one at a time, in the order they were requested."""
    pending: bool = True
    started: bool = False
    cancelled: bool = False
    count: int = 0
    error: str | None = None

    @property
    def queued(self):
        return self.pending and not self.started

    @property
    def completed(self):
        return not self.pending and not self.error and not self.cancelled

    @property
    def summary(self):
        if self.queued:
            return "Waiting in the queue"
        if self.pending:
            return f"Stopping after this copy, {self.count} listed" if self.cancelled else f"Listing now, {self.count} done"
        if self.error:
            return f"{f'{self.count} listed, then failed' if self.count else 'Not listed'}: {self.error}"
        if self.cancelled:
            return f"Cancelled, {self.count} listed"
        return f"Listed {self.count} copies" if self.count else "No copies needed listing"


class AutoSeller(ConfigLoader):
    cookie_check_interval = 2
    batch_limit = 50
    # So many items are loaded before the user gets to them. Roblox allows loading 50 a minute, and a few of those
    # stay free for other requests, such as refreshing prices.
    items_ahead = 40
    items_at_once = 4
    pictures_at_once = 3
    # Seconds before loading the inventory is tried again.
    inventory_retries = 5, 30
    # Roblox allows ten requests for details of 100 items.
    batches_a_minute = 8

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
        self.cookie_expired = False
        self._closing = False
        if config_file:
            self.auth.save_cookie = self._save_cookie
            self.auth.find_cookie = self._wait_for_cookie
        self.blacklist = blacklist
        self.seen = seen
        self._items = {}
        self._pending_items = deque()
        self._inventory_task = None
        self._checked = set()
        self._found = asyncio.Event()
        self.inventory_loading = False
        self._advance_pending = False
        self.advance_error = None
        self._advance_task = None
        self._prefetch_task = None
        self._ahead_task = None
        self._item_tasks = {}
        self._picture_tasks = set()
        self._presence_lock = asyncio.Lock()
        self._presence_item = None
        self._place_item = None
        self._place_lock = asyncio.Lock()
        self._listing_lock = asyncio.Lock()
        self._listing_tasks = set()
        self._side_tasks = set()
        self.listings = {}
        self.current_index = 0
        self.done = False
        self.total_sold = 0
        self.loaded_time = None
        self.control_panel = None
        self.setup = Setup(self)
        self.price_book = PriceBook(self.auth)
        self.console_panel = ConsolePanel(self)
        self.rich_presence = None
        self.action_lock = asyncio.Lock()
        self.item_changed = asyncio.Event()

    @property
    def items(self):
        return list(self._items.values())

    @property
    def current(self):
        return self.items[self.current_index]

    @property
    def pending_item_count(self):
        return len(self._pending_items)

    @property
    def item_count(self):
        """All items of this run. Those that turn out to have no copies to sell are taken away while they load."""
        return len(self._items) + len(self._pending_items)

    @property
    def checked_count(self):
        """How many things in the inventory have been looked at."""
        return len(self._checked)

    @property
    def shown_total(self):
        return f"{self.item_count}{'+' if self.inventory_loading else ''}"

    @property
    def left_count(self):
        """How many items still wait for a decision, with the current one."""
        ahead = self.items[self.last_page:]
        return len(self._pending_items) + sum(item.id not in self.listings for item in ahead)

    @property
    def advancing(self):
        return self._advance_pending

    @property
    def last_page(self):
        """Index of the last page a panel can open. It is past the current item while the next one loads, and at the end."""
        return self.current_index + int(self.advancing or self.done)

    @property
    def queued_count(self):
        return sum(listing.queued for listing in self.listings.values())

    @property
    def pending_listings(self):
        return sum(listing.pending for listing in self.listings.values())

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
            if self.loaded_time is None or name not in RESTART_SETTINGS:
                setattr(self, name, value)
        self.auth.authenticator = self.authenticator
        if undercut != (self.under_cut_amount, self.under_cut_type):
            for item in self.items:
                # A price the user typed stays.
                if item.id not in self.listings and item.price_to_sell == item.suggest_price(*undercut):
                    item.price_to_sell = item.suggest_price(self.under_cut_amount, self.under_cut_type)

    def price_suggestions(self, item):
        return item.price_suggestions(self.under_cut_amount, self.under_cut_type)

    def get_item(self, asset_id):
        return self._items.get(asset_id)

    async def _load_items(self):
        """Open the first item. The rest of the inventory loads in the background."""
        Display.info("Loading inventory")
        self.inventory_loading, self._checked = True, set()
        self._inventory_task = asyncio.create_task(self._load_inventory())
        await self._load_next_eligible_item()
        if not self.items:
            await self._inventory_task  # Raises the error if that is why there are no items.
        self.loaded_time = datetime.now(timezone.utc)

    async def _load_inventory(self):
        try:
            for delay in (*self.inventory_retries, None):
                try:
                    await self._find_items()
                    break
                except RobloxError as error:
                    if delay is None or not self.item_count or isinstance(error, AccountError):
                        raise
                    Display.error(f"Could not load the whole inventory: {error}. Trying again in {delay} seconds")
                await asyncio.sleep(delay)
            Display.info(f"The inventory is loaded, {self.item_count} items to sell")
        except Exception as error:
            if not self.item_count:
                raise
            if not isinstance(error, RobloxError):
                logger.exception("Could not load the inventory")
            Display.error(f"Some items are missing, because the inventory did not load: {error or type(error).__name__}")
        finally:
            self.inventory_loading = False
            self._found.set()

    async def _find_items(self):
        """Look through the inventory and add its items. After an error, go on with those not checked yet."""
        waiting, starts = {}, deque(maxlen=self.batches_a_minute)
        async for page in get_user_inventory(self.auth):
            waiting.update((asset_id, None) for asset_id in page if asset_id not in self._checked)
            # Full batches save requests, but the first item should open soon.
            while len(waiting) >= 100 or (waiting and not self.item_count):
                # Prices of the loaded items need the same quota. Nobody waits for this batch while there are more items.
                while self._pending_items and len(starts) == starts.maxlen and (wait := starts[0] + 60 - monotonic()) > 0:
                    await asyncio.sleep(min(wait, 1))
                starts.append(monotonic())
                await self._check_assets(list(islice(waiting, 100)), waiting)
        if waiting:
            await self._check_assets(list(waiting), waiting)

    async def _check_assets(self, ids, waiting):
        await self._add_items([asset_id for asset_id in ids if asset_id not in self.blacklist
                               and not (self.save_progress and asset_id in self.seen)])
        self._checked.update(ids)
        for asset_id in ids:
            del waiting[asset_id]

    async def _add_items(self, ids):
        """Add the limiteds among the assets that can be sold to the items still to be shown."""
        details = await get_items_details(ids, self.auth)
        limiteds = [item for item in details.values() if item.get("collectibleItemId")
                    and {"Collectible", "Limited", "LimitedUnique"}.intersection(item.get("itemRestrictions") or ())
                    and item["creatorTargetId"] not in self.creators_blacklist]
        allowed = await get_resellable_ids(limiteds, self.auth)
        images = await get_assets_thumbnails(sorted(allowed), self.auth)
        candidates = [Item(item, self.auth, images.get(int(item["id"]))) for item in limiteds
                      if int(item["id"]) in allowed]
        for item in candidates:
            item.price_book = self.price_book
            if self.console.live and (urlsplit(item.thumbnail).hostname or "").endswith(".rbxcdn.com"):
                item.picture = []
        self.price_book.remember(details[item.id] for item in candidates)
        # Items that are loading now keep their places at the front.
        loading = [item for item in self._pending_items if item.id in self._item_tasks]
        others = [*(item for item in self._pending_items if item.id not in self._item_tasks), *candidates]
        key = {"name": "name", "creator": "creator_name", "price": "price"}[self.sort_items_by]
        others.sort(key=lambda item: (getattr(item, key) is None, getattr(item, key), item.id))
        self._pending_items = deque([*loading, *others])
        self.price_book.arrange(item.id for item in (*self.items, *self._pending_items))
        self._found.set()
        self.load_pictures()

    async def _wait_for_items(self):
        """Return whether there is an item to load, after waiting for the inventory if necessary."""
        while not self._pending_items and self.inventory_loading:
            self._found.clear()
            await self._found.wait()
        return bool(self._pending_items)

    async def _load_next_eligible_item(self):
        while await self._wait_for_items():
            item = self._pending_items[0]
            try:
                await self._start_loading(item)
            finally:
                del self._item_tasks[item.id]  # After an error the next try starts again.
            self._pending_items.popleft()
            if item.eligible_copies(self.keep_copy, self.keep_serials):
                self._items[item.id] = item
                return True
        return False

    def _start_loading(self, item):
        task = self._item_tasks.get(item.id)
        if task is None or (task.done() and (task.cancelled() or task.exception())):
            task = self._item_tasks[item.id] = asyncio.create_task(self._load_item(item))
        return task

    async def _load_item(self, item):
        await item.fetch_collectibles()
        if item.eligible_copies(self.keep_copy, self.keep_serials):
            await item.prepare(self.under_cut_amount, self.under_cut_type)

    async def _update_presence(self):
        async with self._presence_lock:
            item = self.current
            # Several items may have passed while the previous update was on its way.
            if self.rich_presence is None or self._presence_item is item:
                return
            self._presence_item = item
            try:
                await self.rich_presence.update(
                    state=f"Item {self.current_index + 1} of {self.shown_total}",
                    details=f"Selling {item.name}", large_image=item.thumbnail,
                    buttons=[{"url": item.link, "label": "Selling Item"},
                             {"url": URL_REPOSITORY, "label": "AutoSeller"}],
                    start=int(self.loaded_time.timestamp()),
                )
            except (OSError, PyPresenceException, asyncio.TimeoutError):
                self.rich_presence = None
                Display.info("Discord Rich Presence disconnected")

    def _save_cookie(self, old, new):
        try:
            saved = self.config_file.read_cookie() == new or self.config_file.replace_cookie(old, new)
        except OSError as error:
            Display.error(f"There is a new cookie, but config.json could not be updated ({type(error).__name__})")
            return
        if saved:
            Display.success("Saved the new Roblox cookie to config.json")
        else:
            Display.error("The new Roblox cookie is for this run only, because config.json holds a different one")

    async def watch_cookie_file(self, rejected):
        """Return a cookie the user saves in config.json while AutoSeller is running, or None when it closes."""
        while not self._closing:
            cookie = self.config_file.read_cookie()
            if cookie and cookie not in rejected:
                return cookie
            await asyncio.sleep(self.cookie_check_interval)

    async def _wait_for_cookie(self, rejected):
        self._set_cookie_expired(True)
        try:
            if self.console.live:
                return await self.console.interject(self.setup.ask_new_cookie(rejected))
            Display.error("The Roblox cookie has expired. Paste a new one into Cookie in config.json and save the "
                          "file. AutoSeller will continue by itself")
            return await self.watch_cookie_file(rejected)
        finally:
            self._set_cookie_expired(False)

    def _run_aside(self, work):
        task = asyncio.create_task(work)
        self._side_tasks.add(task)
        task.add_done_callback(self._side_tasks.discard)
        return task

    def load_pictures(self):
        """Draw the pictures of the next items in the background, even before their prices are known."""
        for _ in range(self.pictures_at_once - len(self._picture_tasks)):
            task = self._run_aside(self._load_pictures())
            self._picture_tasks.add(task)
            task.add_done_callback(self._picture_tasks.discard)

    async def _load_pictures(self):
        while True:
            # Look again each time, because the user may have moved on.
            upcoming = islice(chain(self.items[self.current_index:], self._pending_items), self.items_ahead + 1)
            item = next((item for item in upcoming if item.picture == [] and not item.picture_started), None)
            if item is None:
                return
            item.picture_started = True
            await self._load_picture(item)

    async def _load_picture(self, item):
        """Draw the thumbnail for the console. A missing picture never affects selling."""
        try:
            # Thumbnails are public, so this request carries no Roblox cookie.
            async with self.auth.session.get(item.thumbnail) as response:
                response.raise_for_status()
                if (response.content_length or 0) > 1_000_000:
                    raise ValueError("Thumbnail is too large")
                data = await response.read()
            item.picture = await render_aside(data, PICTURE_WIDTH, PICTURE_HEIGHT, **self.console.picture_options)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, struct.error, zlib.error) as error:
            logger.info("No picture for %s (%s)", item.name, type(error).__name__)
            item.picture = None

    def _set_cookie_expired(self, expired):
        self.cookie_expired = expired
        if self.control_panel and not self._closing:
            # Not awaited: the panel may itself be waiting for the action that needs the cookie.
            self._run_aside(self.control_panel.refresh())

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
                await self._load_items()
            if not self.items:
                Display.info("No eligible copies after inventory, progress and resale filters")
                if self.console.live:
                    return await self.console_panel.nothing_to_sell()
                if self.save_progress and self.seen:
                    await self._ask_reset()
                return

            if self.presence_enabled:
                try:
                    self.rich_presence = AioPresence(PRESENCE_BOT_ID)
                    await asyncio.wait_for(self.rich_presence.connect(), timeout=5)
                    await self._update_presence()
                except (OSError, PyPresenceException, asyncio.TimeoutError):
                    self.rich_presence = None
                    Display.info("Discord Rich Presence unavailable. Continuing in console.")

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
            self._closing = True
            self.cancel_all()
            try:
                navigation = [task for task in (self._inventory_task, self._advance_task, self._ahead_task, self._prefetch_task,
                                                *self._item_tasks.values(), *self._side_tasks) if task]
                for task in navigation:
                    task.cancel()
                with self.console.busy("Finishing the current copy. Press Ctrl+C to stop at once"
                                       if self.pending_listings else "Closing"):
                    await asyncio.gather(*navigation, *self._listing_tasks, return_exceptions=True)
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

    def load_ahead(self):
        """Load the next items in the background, so that each of them opens at once."""
        if self._ahead_task is None or self._ahead_task.done():
            self._ahead_task = asyncio.create_task(self._load_ahead())
        self.load_pictures()

    async def _load_ahead(self):
        try:
            while (missing := self.current_index + 1 + self.items_ahead - len(self._items)) > 0 and not self.done:
                # Several items load at the same time, but they always open in their order.
                for item in islice(self._pending_items, min(missing, self.items_at_once)):
                    self._start_loading(item)
                if not await self._load_position(len(self._items)):
                    return
        except RobloxError as error:
            # Loading is tried again when the user gets there, and then the error is shown.
            logger.info("Could not load items in advance (%s)", error)

    async def _load_position(self, position):
        """Load items until the one at `position` is available. Return False if the inventory ends before it."""
        while len(self._items) <= position:
            # Only one task loads items at a time. It goes on if the caller is cancelled, so no item gets lost.
            if self._prefetch_task is None:
                self._prefetch_task = asyncio.create_task(self._load_next_eligible_item())
            task = self._prefetch_task
            try:
                if not await asyncio.shield(task):
                    return False
            finally:
                if task.done() and self._prefetch_task is task:
                    self._prefetch_task = None
        return True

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
            self._run_aside(self._look_up_place(item))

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
            while (loaded := await self._load_position(position)) and self.items[position].id in self.listings:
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
                self.load_ahead()
                self._run_aside(self._update_presence())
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
            self._run_aside(self.control_panel.refresh())

    async def _list_item(self, item, listing):
        try:
            await self._list_copies(item, listing)
        finally:
            # The next item in the queue does not wait for this message.
            if listing.count and self.sale_webhook:
                await self.send_sale_webhook(item, listing.count)

    async def _list_copies(self, item, listing):
        async with self._listing_lock:
            if listing.cancelled:
                return
            listing.started = True
            async with aclosing(item.sell_collectibles(
                keep_copy=self.keep_copy, keep_serials=self.keep_serials,
                skip_on_sale=self.skip_on_sale, skip_if_cheapest=self.skip_if_cheapest,
                cancelled=lambda: listing.cancelled,
            )) as copies:
                async for copy in copies:
                    self.total_sold += 1
                    listing.count += 1
                    Display.success(f"Listed {item.name} ({copy.instance_id}) for {item.price_to_sell} Robux")
            if listing.cancelled:
                return
            if self.save_progress and item.eligible_copies(self.keep_copy, self.keep_serials):
                self.seen.add(item.id)

    async def _list_in_background(self, item, listing, report):
        try:
            await self._list_item(item, listing)
        except (ValueError, RobloxError) as error:
            listing.error = str(error)
            if isinstance(error, AccountError):
                self.stop_queue(f"the queue stopped at {item.name}")
        except Exception:
            logger.exception("Could not finish listing %s", item.name)
            listing.error = "Could not finish listing. Check your listings before retrying."
        finally:
            listing.pending = False
        if not listing.started:
            return
        if listing.error:
            Display.error(f"{item.name}: {listing.error}")
        elif listing.cancelled:
            Display.info(f"{item.name}: stopped after {listing.count} listed")
        elif not listing.count:
            Display.info(f"{item.name}: no copies needed listing")
        await report(item, listing)

    def _track_listing(self, work):
        task = asyncio.create_task(work)
        self._listing_tasks.add(task)
        task.add_done_callback(self._listing_tasks.discard)
        return task

    def _queue_listing(self, item, report):
        listing = self.listings[item.id] = Listing()
        self._track_listing(self._list_in_background(item, listing, report))

    async def _list_now(self, item):
        """List the item and wait for it. Leaving the program stops the wait, but not the copy being listed."""
        listing = self.listings[item.id] = Listing()
        task = self._track_listing(self._list_item(item, listing))
        try:
            await asyncio.shield(task)
        except (ValueError, RobloxError) as error:
            listing.error = str(error)
            raise
        finally:
            if task.done():
                listing.pending = False

    def cancel_listing(self, item):
        """Cancel a queued listing, or stop a running one after the current copy. Return False if neither applies."""
        listing = self.listings.get(item.id)
        if not listing or not listing.pending or listing.cancelled:
            return False
        listing.cancelled = True
        if not listing.started:
            listing.pending = False
            Display.info(f"{item.name}: listing cancelled")
        return True

    def stop_queue(self, reason=None):
        """Cancel every listing that has not started. Return how many there were."""
        queued = [listing for listing in self.listings.values() if listing.queued]
        for listing in queued:
            listing.cancelled, listing.pending, listing.error = True, False, reason
        if queued:
            Display.info(f"Removed {len(queued)} items from the queue. They stay unlisted")
        return len(queued)

    def cancel_all(self):
        """Empty the queue and stop the running listing after its current copy."""
        self.stop_queue()
        for item in self.items:
            self.cancel_listing(item)

    async def take_off_sale(self, item):
        """Take every own copy of the item off sale and return how many there were."""
        async with self.action_lock:
            listing = self.listings.get(item.id)
            if listing and listing.pending:
                raise ValueError("Cancel the listing in progress first")
            count = 0
            async with aclosing(item.take_off_sale()) as copies:
                async for copy in copies:
                    count += 1
                    Display.success(f"Took {item.name} ({copy.instance_id}) off sale")
            # The item can be sold again, now and in the next run.
            self.listings.pop(item.id, None)
            self.seen.discard(item.id)
            return count

    async def plan_batch(self, count, stop=None, progress=None):
        """Load up to `count` unsold items with a price, starting with the current one."""
        planned, position = [], self.current_index
        while len(planned) < count and not (stop and stop.is_set()):
            try:
                if not await self._load_position(position):
                    break
            except RobloxError as error:
                if not planned:
                    raise
                Display.error(f"Stopped loading items: {error}")
                break
            item = self.items[position]
            position += 1
            if item.price_to_sell is not None and item.id not in self.blacklist and item.id not in self.listings:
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
                if item.price_to_sell != price or item.id in self.blacklist or item.id in self.listings:
                    raise ValueError(f"{item.name} has changed. Review the list again")
            for item, _ in entries:
                self._queue_listing(item, report)
            if self.current.id in self.listings:
                self._advance_pending = True
                self.request_panel_advance()

    async def apply_action(self, item, action, price=None, *, report=None):
        async with self.action_lock:
            from_panel = report is not None
            at_front = not self.done and item is self.current
            if self.get_item(item.id) is not item or (not from_panel and not at_front):
                return False
            if at_front and self._advance_pending:
                if from_panel:
                    self.request_panel_advance()
                elif self._advance_task is None or self._advance_task.done():
                    await self._advance()
                return False
            previous = self.listings.get(item.id)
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
                    self._queue_listing(item, report)
                else:
                    await self._list_now(item)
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
            self.load_ahead()
            finished = await self.console_panel.run()
            with self.console.busy(lambda: f"Finishing listings: {self.pending_listings} left"):
                await asyncio.gather(*self._listing_tasks)
        Display.success(f"Listed {self.total_sold} copies")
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
        if await self.console.choose("All items are done. Show the processed ones again next time?", [
            Option("keep", "No, keep my progress"), Option("reset", "Yes, reset saved progress"),
        ]) == "reset":
            self.seen.clear()
            Display.success("Cleared selling progress")
            return True
        return False

    async def refresh_item(self, item):
        async with self.action_lock:
            listing = self.listings.get(item.id)
            if listing and listing.pending:
                raise ValueError("Prices cannot change while the item is being listed")
            await item.fetch_collectibles()
            await item.prepare(self.under_cut_amount, self.under_cut_type, exact=True)
        Display.info(f"{item.name}: prices updated, yours is {item.display_value(item.price_to_sell)}")

    async def send_sale_webhook(self, item, count):
        embed = discord.Embed(title="Item listed for resale", url=item.link,
                              description=f"{item.name} · {count} copies at {item.price_to_sell} Robux each")
        try:
            await send_webhook(self.sale_webhook_url, {"content": self.user_to_ping, "embeds": [embed.to_dict()]})
        except (aiohttp.ClientError, RuntimeError, asyncio.TimeoutError) as error:
            Display.error(f"Listing notification failed ({type(error).__name__})")


async def main():
    config_file = ConfigFile(ROOT / "config.json", ROOT / "config.example.json")
    config_file.load()  # Report a typo in the file before the screen opens.
    console = create_console()
    with console.session():
        while await AutoSeller(config_file.load(), FileSync(ROOT / "blacklist/blacklist.json"),
                               FileSync(ROOT / "blacklist/seen.json"), console, config_file).start():
            Display.info("Starting again with the new settings")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, ConsoleExit):
        print("Stopped")
    except (ValueError, OSError, RobloxError, discord.DiscordException, EOFError) as error:
        raise SystemExit(str(error) or type(error).__name__) from None
