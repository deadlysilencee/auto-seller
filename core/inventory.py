"""The items of this run: finding them in the inventory, and loading them before the user gets to them."""
import asyncio
import logging
from collections import deque
from datetime import datetime, timezone
from itertools import islice
from time import monotonic
from urllib.parse import urlsplit

from core.display import Display
from core.roblox.catalog import (PriceBook, get_assets_thumbnails, get_items_details, get_resellable_ids,
                                 get_user_inventory)
from core.roblox.client import AccountError, RobloxError
from core.roblox.item import Item

logger = logging.getLogger(__name__)


class Inventory:
    # So many items are loaded before the user gets to them. Roblox allows loading 50 a minute, and a few of those
    # stay free for other requests, such as refreshing prices.
    items_ahead = 40
    items_at_once = 4
    # Seconds before loading the inventory is tried again.
    retries = 5, 30
    # Roblox allows ten requests for details of 100 items.
    batches_a_minute = 8

    def __init__(self, seller):
        self.seller = seller
        self.price_book = PriceBook(seller.auth)
        self.loading = False
        self.opened_at = None
        # Items found in the inventory whose copies and prices are still unknown, in the order they will be shown.
        self.pending = deque()
        self._items = {}
        self._checked = set()
        self._found = asyncio.Event()
        self._item_tasks = {}
        self.search_task = None
        self.ahead_task = None
        self.next_task = None

    @property
    def tasks(self):
        """Everything that loads in the background."""
        return [task for task in (self.search_task, self.ahead_task, self.next_task, *self._item_tasks.values()) if task]

    @property
    def items(self):
        return list(self._items.values())

    @property
    def total(self):
        """All items of this run. Those that turn out to have no copies to sell are taken away while they load."""
        return len(self._items) + len(self.pending)

    @property
    def shown_total(self):
        return f"{self.total}{'+' if self.loading else ''}"

    @property
    def pending_count(self):
        return len(self.pending)

    @property
    def checked_count(self):
        """How many things in the inventory have been looked at."""
        return len(self._checked)

    def get(self, asset_id):
        return self._items.get(asset_id)

    async def open(self):
        """Open the first item. The rest of the inventory loads in the background."""
        Display.info("Loading inventory")
        self.loading, self._checked = True, set()
        self.search_task = asyncio.create_task(self._search())
        await self._load_next()
        if not self.items:
            await self.search_task  # Raises the error if that is why there are no items.
        self.opened_at = datetime.now(timezone.utc)

    async def _search(self):
        try:
            for delay in (*self.retries, None):
                try:
                    await self._find_items()
                    break
                except RobloxError as error:
                    if delay is None or not self.total or isinstance(error, AccountError):
                        raise
                    Display.error(f"Could not load the whole inventory: {error}. Trying again in {delay} seconds")
                await asyncio.sleep(delay)
            Display.info(f"The inventory is loaded, {self.total} items to sell")
        except Exception as error:
            if not self.total:
                raise
            if not isinstance(error, RobloxError):
                logger.exception("Could not load the inventory")
            Display.error(f"Some items are missing, because the inventory did not load: {error or type(error).__name__}")
        finally:
            self.loading = False
            self._found.set()

    async def _find_items(self):
        """Look through the inventory and add its items. After an error, go on with those not checked yet."""
        waiting, starts = {}, deque(maxlen=self.batches_a_minute)
        async for page in get_user_inventory(self.seller.auth):
            waiting.update((asset_id, None) for asset_id in page if asset_id not in self._checked)
            # Full batches save requests, but the first item should open soon.
            while len(waiting) >= 100 or (waiting and not self.total):
                # Prices of the loaded items need the same quota. Nobody waits for this batch while there are more items.
                while self.pending and len(starts) == starts.maxlen and (wait := starts[0] + 60 - monotonic()) > 0:
                    await asyncio.sleep(min(wait, 1))
                starts.append(monotonic())
                await self._check_assets(list(islice(waiting, 100)), waiting)
        if waiting:
            await self._check_assets(list(waiting), waiting)

    async def _check_assets(self, ids, waiting):
        await self._add_items([asset_id for asset_id in ids if asset_id not in self.seller.blacklist
                               and not (self.seller.save_progress and asset_id in self.seller.seen)])
        self._checked.update(ids)
        for asset_id in ids:
            del waiting[asset_id]

    async def _add_items(self, ids):
        """Add the limiteds among the assets that can be sold to the items still to be shown."""
        details = await get_items_details(ids, self.seller.auth)
        limiteds = [item for item in details.values() if item.get("collectibleItemId")
                    and {"Collectible", "Limited", "LimitedUnique"}.intersection(item.get("itemRestrictions") or ())
                    and item["creatorTargetId"] not in self.seller.creators_blacklist]
        allowed = await get_resellable_ids(limiteds, self.seller.auth)
        images = await get_assets_thumbnails(sorted(allowed), self.seller.auth)
        candidates = [Item(item, self.seller.auth, images.get(int(item["id"]))) for item in limiteds
                      if int(item["id"]) in allowed]
        for item in candidates:
            item.price_book = self.price_book
            if self.seller.console.live and (urlsplit(item.thumbnail).hostname or "").endswith(".rbxcdn.com"):
                item.picture = []
        self.price_book.remember(details[item.id] for item in candidates)
        # Items that are loading now keep their places at the front.
        loading = [item for item in self.pending if item.id in self._item_tasks]
        others = [*(item for item in self.pending if item.id not in self._item_tasks), *candidates]
        key = {"name": "name", "creator": "creator_name", "price": "price"}[self.seller.sort_items_by]
        others.sort(key=lambda item: (getattr(item, key) is None, getattr(item, key), item.id))
        self.pending = deque([*loading, *others])
        self.price_book.arrange(item.id for item in (*self.items, *self.pending))
        self._found.set()
        self.seller.pictures.load()

    async def _wait_for_items(self):
        """Return whether there is an item to load, after waiting for the inventory if necessary."""
        while not self.pending and self.loading:
            self._found.clear()
            await self._found.wait()
        return bool(self.pending)

    async def _load_next(self):
        while await self._wait_for_items():
            item = self.pending[0]
            try:
                await self._start_loading(item)
            finally:
                del self._item_tasks[item.id]  # After an error the next try starts again.
            self.pending.popleft()
            if item.eligible_copies(self.seller.keep_copy, self.seller.keep_serials):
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
        if item.eligible_copies(self.seller.keep_copy, self.seller.keep_serials):
            await item.prepare(self.seller.under_cut_amount, self.seller.under_cut_type)

    async def load_position(self, position):
        """Load items until the one at `position` is available. Return False if the inventory ends before it."""
        while len(self._items) <= position:
            # Only one task loads items at a time. It goes on if the caller is cancelled, so no item gets lost.
            if self.next_task is None:
                self.next_task = asyncio.create_task(self._load_next())
            task = self.next_task
            try:
                if not await asyncio.shield(task):
                    return False
            finally:
                if task.done() and self.next_task is task:
                    self.next_task = None
        return True

    def load_ahead(self):
        """Load the next items in the background, so that each of them opens at once."""
        if self.ahead_task is None or self.ahead_task.done():
            self.ahead_task = asyncio.create_task(self._load_ahead())
        self.seller.pictures.load()

    async def _load_ahead(self):
        try:
            while not self.seller.done:
                missing = self.seller.current_index + 1 + self.items_ahead - len(self._items)
                if missing <= 0:
                    return
                # Several items load at the same time, but they always open in their order.
                for item in islice(self.pending, min(missing, self.items_at_once)):
                    self._start_loading(item)
                if not await self.load_position(len(self._items)):
                    return
        except RobloxError as error:
            # Loading is tried again when the user gets there, and then the error is shown.
            logger.info("Could not load items in advance (%s)", error)
